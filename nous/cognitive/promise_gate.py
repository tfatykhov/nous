"""F111 PR A: the turn-close promise gate.

A reply that says "I'll do X later" leaves nothing behind unless the turn created an artifact. At turn close the gate
finds the reply's promises (``PromiseDetector``, deterministic, stage 1 of spec D.4), checks which ones an artifact
created in the same turn backs (``BackingResolver``: a ``schedule_task``, ``dag_create``, ``spawn_task``,
``propose_action``, ``commit`` or ``heartbeat_check_create`` result with a parseable id), writes one
``brain.commitments`` row per unbacked promise and one ``nous_system.promise_gate_log`` row per turn, and in ``warn``
returns one footer line for the caller to show (never to store).

What it never does: send anything, create a schedule, DAG or spawn, or act on parsed prose. ``enforce`` (re-entry
with a repair message) is PR B; here it is handled as ``warn``. The caller (``AgentRunner._promise_gate_step``) wraps
every call: an exception anywhere in it is logged at WARNING and the reply is delivered unchanged.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from nous.brain.commitments import (
    MAX_DUE_DAYS,
    SOURCE_KIND_BY_CONTEXT,
    CommitmentStore,
    clean_text,
    format_short_id,
    normalise_what,
)

logger = logging.getLogger(__name__)

# v2: F111 PR B1 added the passive rule. v3: owner-gated offers are awaiting_user, a named live C-id backs a sentence.
# v4: no noun-like imperative ("Review is done and I'll"), no bare "in"/"live session", an imperative after a
# clause and "and you merge" are owner-gated, a commit of the turn backs a sentence it does not repeat.
DETECTOR_VERSION = "stage1-v4"
SENTENCE_MAX = 500
# The detector reads the end of a reply's prose only (where a promise is made): it runs on the event loop, where the
# gate's timeout cannot stop it, so its cost must not grow with NOUS_MAX_TOKENS. The code, quotes and quote blocks are
# stripped from the whole reply first (linear patterns), so a cut never lands inside a fence.
SCAN_MAX_CHARS = 32_000

# ---------------------------------------------------------------------------
# Stage 1 detector (spec D.4)
# ---------------------------------------------------------------------------

_APOS = "['’]"
# An agent-subject future form. "Doing X" and "next step" count only at the start of a sentence.
_FUTURE_RE = re.compile(
    rf"\b(?:I{_APOS}ll|I\s+will|I{_APOS}m\s+going\s+to|I\s+am\s+going\s+to|I\s+plan\s+to|I{_APOS}m\s+planning\s+to"
    rf"|we{_APOS}ll|we\s+will|I\s+intend\s+to"
    r"|will\s+be\s+(?:re-?)?(?:launched|started|scheduled|merged|sent|run|queued|deployed|applied|removed|retried))\b"
    r"|^\s*(?:next\s+step\b|the\s+next\s+step\s+is\b|doing\s+\w+)",
    re.IGNORECASE,
)

# Strong deferral markers: any one suffices.
_STRONG_RES = [
    # A preposition and HH:MM is a time with or without a zone ("at 18:15"); a bare number is one only with am/pm or
    # a zone: "by 10 percent", "at 3:1" and "at 9" are not deadlines.
    re.compile(r"\b(?:at|by|around|before|until)\s+\d{1,2}:\d{2}\b", re.I),
    re.compile(r"\b(?:at|by|around|before)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm|z|utc|gmt)\b", re.I),
    re.compile(r"\b\d{1,2}:\d{2}\s*(?:z|utc|gmt|am|pm)\b", re.I),
    re.compile(r"\b(?:tomorrow|tonight|this\s+(?:evening|afternoon|weekend)|next\s+(?:week|month))\b", re.I),
    re.compile(
        r"\b(?:by|on|this|next|until)\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday"
        r"|end\s+of\s+(?:day|week)|eod|eow)\b",
        re.I,
    ),
    re.compile(r"\b(?:on|by|before|until)\s+\d{4}-\d{2}-\d{2}\b", re.I),  # not "the 2026-11-10 snapshot"
    re.compile(r"\bin\s+(?:\d+|an?|one|two|a\s+few|half\s+an)\s+(?:minute|min|hour|hr|day|week)s?\b", re.I),
    re.compile(r"\bwithin\s+(?:the|an?|\d+)\s*(?:minute|min|hour|hr|day)s?\b", re.I),
    re.compile(r"\bnext\s+step\b", re.I),
]
# Whole month names or their abbreviations ("2 decision PRs" names no December).
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?"
    r"|nov(?:ember)?|dec(?:ember)?)\b"
)
# What may follow a future form and make it no promise of the agent's: a negation ("I will not restart it", but not
# "I'll not only fix it"), filler ("I'll be honest", "we'll see"), and for the passive form a third party ("will be
# sent by the vendor"; "by then", "by morning" and "by November 20" are times).
_NEGATED_RE = re.compile(r"\s+(?:not(?!\s+only\b)|never|no\s+longer)\b", re.I)
_FILLER_RE = re.compile(
    r"\s+(?:be\s+(?:honest|frank|candid|clear|brief|upfront)|bet)\b"
    r"|\s+see\b(?=\s*(?:[,.;:!]|$|(?:tomorrow|later|then|how|what|if|whether)\b))",  # not "see that it ships"
    re.I,
)
_THIRD_PARTY_RE = re.compile(
    r"\s+by\s+(?!(?:the\s+)?(?:end|close|start|weekend)\b|eod\b|eow\b|tomorrow|tonight|today|noon|midnight|next\b"
    r"|this\b|then\b|morning|afternoon|evening|monday|tuesday|wednesday|thursday|friday|saturday|sunday|\d"
    rf"|{_MONTH}"
    r"|(?:me|us|e-?mail|mail|slack|telegram|ci|cron|the\s+pipeline)\b)\w",  # a means, or the agent itself
    re.I,
)
# "Next step" whose subject is the owner ("Next step: you approve the PR", "Next step is yours"): not a promise.
_NEXT_STEP_YOURS_RE = re.compile(
    r"^\s*(?:the\s+)?next\s+step\s*(?:is\b|[:,])?\s*(?:(?:for|on)\s+)?(?:you|yours|your)\b", re.I
)


def _agent_future_form(sentence: str) -> bool:
    """True when some future form in the sentence is the agent's own: not negated, not filler, and (passive) not
    done by someone else."""
    for m in _FUTURE_RE.finditer(sentence):
        rest = sentence[m.end() :]
        if _NEGATED_RE.match(rest) or _FILLER_RE.match(rest):
            continue
        if m.group(0).lower().startswith("will") and _THIRD_PARTY_RE.match(rest):
            continue
        return True
    return False


# Consent by silence: strong, and recorded as consent='silence'.
_SILENCE_RE = re.compile(
    r"\b(?:unless\s+you\s+(?:object|say\s+otherwise|prefer\s+otherwise|tell\s+me(?:\s+otherwise)?|stop\s+me"
    rf"|say\s+no|disagree)|if\s+you\s+don{_APOS}t\s+object|if\s+I\s+don{_APOS}t\s+hear"
    r"|absent\s+(?:an\s+)?objection)\b",
    re.IGNORECASE,
)
# Weak markers count only with an action verb.
_WEAK_RE = re.compile(r"\b(?:today|later|then|when|after|once|soon|shortly|afterwards|next)\b", re.I)
# The action verbs a weak marker needs (spec D.4; a module constant to tune from shadow data).
ACTION_VERBS: tuple[str, ...] = (
    "launch", "relaunch", "start", "restart", "schedule", "run", "re-run", "rerun", "merge", "send", "email", "build",
    "spawn", "queue", "kick off", "follow up", "check back", "retry", "apply", "remove", "delete", "create", "deploy",
    "fix", "draft", "resume", "look into",
)  # fmt: skip
_VERB_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(v).replace(r"\ ", r"(?:s|es|ed|ing)?\s+") for v in sorted(ACTION_VERBS, key=len, reverse=True))
    + r")(?:s|es|ed|d|ing|ning)?\b",
    re.IGNORECASE,
)


def _participle(verb: str) -> str:
    """The past participle of an ``ACTION_VERBS`` entry ("send" -> "sent", "kick off" -> "kicked off")."""
    head, _, rest = verb.partition(" ")
    irregular = {"run": "run", "rerun": "rerun", "re-run": "re-run", "send": "sent", "build": "built"}
    if head in irregular:
        done = irregular[head]
    elif head.endswith("y") and head[-2:-1] not in "aeiou":
        done = head[:-1] + "ied"
    elif head.endswith("e"):
        done = head + "d"
    else:
        done = head + "ed"
    return f"{done} {rest}" if rest else done


# F111 PR B1: a future passive of an action verb with a "by <time>" deadline is the agent's own promise ("The fix will
# be deployed by tomorrow."), when _due_at reads that deadline (scan checks): an unread one ("by morning", "by November
# 20") would get the default due, and the watcher would ping long before the stated date. The verb must be in
# ACTION_VERBS and the "by" must name a time, never someone ("will be reviewed by Tim"); a past passive ("was merged by
# Tim") has no future form. Two patterns, never one spanning both (a lazy gap between them rescanned the clause from
# every head: quadratic, on the event loop): _passive_deadline matches the head, then looks for the deadline once after
# it, in the same clause. A head followed by someone or a negation ("will be deployed by Tim by tomorrow", "by Tim,
# not by tomorrow") is no promise of the agent's, as in _agent_future_form.
_PASSIVE_HEAD_RE = re.compile(
    rf"\b(?:will|{_APOS}ll|(?:is|are|{_APOS}s|{_APOS}re)\s+going\s+to)\s+be\s+"
    r"(?:"
    + "|".join(re.escape(_participle(v)).replace(r"\ ", r"\s+") for v in sorted(ACTION_VERBS, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)
_PASSIVE_TAIL_RE = re.compile(
    r"by\s+(?:"
    r"(?:the\s+)?(?:morning|tonight|tomorrow|noon|midnight|eod|eow|end\s+of\s+(?:the\s+)?(?:day|week))\b"
    r"|(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    rf"|{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}"
    r"|\d{4}-\d{2}-\d{2}\b|\d{1,2}(?::\d{2})?\s*(?:am|pm|z|utc|gmt)\b|\d{1,2}:\d{2}\b)",
    re.IGNORECASE,
)
_BY_RE = re.compile(r"\bby\b", re.IGNORECASE)
_CLAUSE_END_RE = re.compile(r"[.!?;]")


def _passive_deadline(sentence: str) -> bool:
    """True when a clause of the sentence has a future passive of an action verb, done by no one else and not negated,
    followed by a ``by <time>``. Per clause only the first such head is tried (a later one sees a subset of the same
    "by"s), and every check is a match in place: linear in the sentence."""
    pos = 0
    while (head := _PASSIVE_HEAD_RE.search(sentence, pos)) is not None:
        if _THIRD_PARTY_RE.match(sentence, head.end()) or _NEGATED_RE.match(sentence, head.end()):
            pos = head.end()
            continue
        end = _CLAUSE_END_RE.search(sentence, head.end())
        clause_end = end.start() if end else len(sentence)
        # The deadline starts in the clause; it may run past a clause mark of its own ("by Nov. 20").
        for by in _BY_RE.finditer(sentence, head.end(), clause_end):
            if _PASSIVE_TAIL_RE.match(sentence, by.start()):
                return True
        pos = clause_end + 1
    return False


# An offer to the owner is not a promise ("if you want, I can launch it").
_OFFER_RE = re.compile(
    rf"\b(?:if\s+you(?:{_APOS}d)?\s+(?:want|like|prefer|wish)|want\s+me\s+to|should\s+I|shall\s+I|would\s+you\s+like"
    r"|do\s+you\s+want)",
    re.IGNORECASE,
)
# The next move is the owner's: stored as kind='awaiting_user', never pinged (spec R3).
_AWAITING_USER_RE = re.compile(
    rf"\b(?:once|when|after|if|as\s+soon\s+as)\s+you(?:{_APOS}re|\s+are|{_APOS}ve|\s+have)?\s+"
    r"(?:confirm|approve|decide|ready|say|reply|answer|give|agree|ok|okay|sign|tell|let\s+me\s+know|green-?light"
    r"|review|send|choose|pick|merge|share|provide|upload|forward|paste|test|try"
    r"|next\s+in\b|(?:next\s+)?(?:back|online|around|here|available)\b)"
    # "Once CI is green and you merge, I'll": the owner's step in a condition's second half.
    r"|\b(?:once|when|after|if|as\s+soon\s+as)\b[^,.;!?]{0,80}?\band\s+you\s+"
    r"(?:confirm|approve|decide|say|reply|agree|sign|merge|review|send|share|test)\b"
    # An imperative offer, at the start or after a clause: "Say yes and I'll send them", "When the tickets are booked,
    # send them over and I'll file them". No verb that also reads as a noun ("Review is done and I'll ...") or opens an
    # idiom ("After lunch, give or take an hour, and I'll ...").
    r"|(?:^\s*|,\s*)(?:just\s+|please\s+)?(?:reply|say|approve|confirm|tell|let\s+me\s+know|ok|okay"
    r"|send\s+(?:it|them|those|these|me)\b)"
    rf"\b[^.;!?]{{0,120}}?\band\s+(?:I|we)(?:{_APOS}ll|\s+will)\b"
    r"|\bin\s+(?:our|the)\s+next\s+live\s+session\b",
    re.IGNORECASE,
)

_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_CID_CODE_RE = re.compile(r"`(C-\d{1,12})`")
# A commitment id named in a promise sentence ("When it lands I'll close C-0042"): a live row of that id backs it.
_CID_RE = re.compile(r"\bC-(\d{1,12})\b")


def named_short_ids(text: str) -> set[int]:
    """The commitment short ids a sentence names (``C-0042`` -> 42)."""
    return {int(m.group(1)) for m in _CID_RE.finditer(text) if int(m.group(1)) > 0}


# Neither quote class may contain an opening mark: "“[^”]*”" rescanned the line from every unclosed “ (quadratic).
_QUOTED_RE = re.compile(r"\"[^\"\n]*\"|“[^“”\n]*”")
# A sentence ends at . ! ? and a space, but not after an abbreviation ("Dr. Smith", "e.g. bash", "No. 3"): split
# there and neither half of the promise has both its future form and its marker.
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<=[.!?])(?<!\bdr\.)(?<!\bmr\.)(?<!\bms\.)(?<!\bmrs\.)(?<!\bprof\.)(?<!\bst\.)(?<!\bvs\.)(?<!\be\.g\.)"
    r"(?<!\bi\.e\.)"
    r"(?<!\bno\.(?=\s\d))\s+|\n+",
    re.IGNORECASE,
)

# Due-time extraction for the cases the detector can resolve without guessing; anything else gets the default.
_REL_RE = re.compile(r"\bin\s+(\d+|an?|one|two|half\s+an)\s+(minute|min|hour|hr|day|week)s?\b", re.I)
_WITHIN_HOUR_RE = re.compile(r"\bwithin\s+(?:the|an?)\s+hour\b", re.I)
_CLOCK_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*(z|utc|gmt)?\b", re.I)
# A day word binds to a clock time anywhere in its sentence ("Tomorrow I'll relaunch at 18:15 UTC"); a possessive
# ("tomorrow's run") names a thing, not the day of the deadline.
_DAY_RE = re.compile(r"\b(today|tonight|tomorrow)\b(?!['’]s)", re.I)
# A time of day the parser does not read (am/pm, or a colon time without a zone): with one in the sentence, a day
# word alone does not make a parsed deadline ("at 6 PM UTC tomorrow" is not "now + 1 day").
_UNREAD_TIME_RE = re.compile(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)|\b\d{1,2}:\d{2}\b", re.I)
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
# A date this parser cannot bind to a clock time: with one in the sentence the deadline is the unparsed default,
# never a parsed "today" (a weekday, "next week", a month-day date, "the day after tomorrow").
_UNBOUND_DATE_RE = re.compile(
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|weekend|next\s+(?:week|month|year)"
    r"|end\s+of\s+(?:the\s+)?(?:week|month)|eow|day\s+after\s+tomorrow"
    rf"|{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b"
    r"|\d{1,2}/\d{1,2})",
    re.I,
)
_UNIT_MINUTES = {"minute": 1, "min": 1, "hour": 60, "hr": 60, "day": 1440, "week": 10080}
# A relative time is capped here (the gate clamps the row to MAX_DUE_DAYS anyway): "in 3000000 days" is no
# OverflowError, which would lose every promise of the reply.
_REL_MAX_MINUTES = (MAX_DUE_DAYS + 1) * 1440
_WORD_NUM = {"a": 1, "an": 1, "one": 1, "two": 2}


@dataclass(frozen=True)
class Promise:
    """One promise sentence."""

    text: str  # the sentence, cleaned and redacted whole, then cut to SENTENCE_MAX characters
    what: str  # the normalised one-liner stored in brain.commitments.what
    due_at: datetime
    due_parsed: bool  # False: the default due (no time in the sentence the detector could resolve)
    consent: Literal["none", "silence"]
    kind: Literal["action", "awaiting_user"]


def _strip_non_prose(text: str) -> str:
    """The reply without code fences, inline code, quote-block lines and quoted strings."""
    text = _FENCE_RE.sub(" ", text)
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    text = "\n".join(lines)
    text = _CID_CODE_RE.sub(r"\1", text)  # a commitment id in backticks is a reference, kept for the backing check
    text = _INLINE_CODE_RE.sub(" ", text)
    return _QUOTED_RE.sub(" ", text)


def _due_at(sentence: str, now: datetime, default_minutes: int) -> tuple[datetime, bool]:
    """The deadline a sentence names, else ``now + default_minutes``. Relative times count from ``now`` (so a replay
    of a stored reply reads as it did then); a clock time is read only with an explicit UTC marker (no owner zone is
    known to the code, and a guessed zone would move the deadline by hours)."""
    m = _REL_RE.search(sentence)
    if m:
        raw, unit_minutes = m.group(1).lower(), _UNIT_MINUTES[m.group(2).lower()]
        if raw.startswith("half"):
            return now + timedelta(minutes=30), True
        amount = int(raw) if raw.isdigit() else _WORD_NUM.get(raw, 1)
        if amount > 0:
            return now + timedelta(minutes=min(amount * unit_minutes, _REL_MAX_MINUTES)), True
    if _WITHIN_HOUR_RE.search(sentence):
        return now + timedelta(hours=1), True
    default = (now + timedelta(minutes=default_minutes), False)
    if _UNBOUND_DATE_RE.search(sentence):
        return default
    iso = _ISO_DATE_RE.search(sentence)
    days = {d.group(1).lower().replace("tonight", "today") for d in _DAY_RE.finditer(sentence)}
    m = _CLOCK_RE.search(sentence)
    if m and m.group(3):
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour >= 24 or minute >= 60:
            return default
        if iso:
            # An explicit date binds to the clock time ("on 2026-11-20 at 18:15 UTC").
            try:
                at = datetime(*(int(g) for g in iso.groups()), hour, minute, tzinfo=UTC)
            except ValueError:
                return default
            return (at, True) if at > now else default
        if len(days) > 1:
            return default  # "today" and "tomorrow" both: which one the time belongs to is a guess
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if days == {"tomorrow"}:
            return at + timedelta(days=1), True
        if at > now:
            return at, True
        if days == {"today"}:
            # "today" at a time already past is unreadable: the default, not tomorrow (a deadline a day late would
            # hide the miss).
            return default
        return at + timedelta(days=1), True  # a bare clock time is its next occurrence
    if iso or _UNREAD_TIME_RE.search(sentence):
        return default  # a date without a time it binds to, or a time it cannot read: either is a guess
    if days == {"tomorrow"}:
        return now + timedelta(days=1), True
    return default


class PromiseDetector:
    """Stage 1 (spec D.4): a sentence is a promise iff it has an agent-subject future form and a deferral marker
    (a strong one, or a weak one with an action verb). Questions, offers, code, quotes and quote blocks are not."""

    def __init__(self, default_due_minutes: int = 1440) -> None:
        self._default_due_minutes = default_due_minutes

    def scan(self, response_text: str, now: datetime | None = None) -> list[Promise]:
        """The promises in the whole sentences of the last ``SCAN_MAX_CHARS`` of a reply's prose, one per sentence,
        in order (empty for none)."""
        if not response_text:
            return []
        now = now or datetime.now(UTC)
        promises: list[Promise] = []
        cleaned_by_sentence: dict[str, str] = {}  # a sentence repeated in the reply is cleaned once
        prose = _strip_non_prose(response_text)
        if len(prose) > SCAN_MAX_CHARS:
            # The cap can fall inside a sentence, even inside a key no pattern matches without its start: scan from
            # the first sentence end after the cap, and nothing if the tail has none.
            boundary = _SENTENCE_SPLIT_RE.search(prose, len(prose) - SCAN_MAX_CHARS)
            prose = prose[boundary.end() :] if boundary else ""
        for raw in _SENTENCE_SPLIT_RE.split(prose):
            sentence = raw.strip(" \t-*•")
            if not sentence or sentence.endswith("?"):
                continue
            probe = _NEXT_STEP_YOURS_RE.sub("", sentence)  # the owner's next step is no future form or marker
            # A future form and a deadline in one, counted only when the deadline is one _due_at reads.
            passive = _passive_deadline(probe) and _due_at(sentence, now, self._default_due_minutes)[1]
            if not (passive or _agent_future_form(probe)) or _OFFER_RE.search(sentence):
                continue
            silence = _SILENCE_RE.search(sentence) is not None
            strong = silence or passive or any(r.search(probe) for r in _STRONG_RES)
            awaiting = _AWAITING_USER_RE.search(sentence) is not None
            weak = _WEAK_RE.search(sentence) is not None or awaiting
            if not (strong or (weak and _VERB_RE.search(sentence))):
                continue
            due_at, parsed = _due_at(sentence, now, self._default_due_minutes)
            # Cleaned and redacted whole before either cut: a key across a cut would leave a fragment that no
            # pattern matches.
            cleaned = cleaned_by_sentence.get(sentence)
            if cleaned is None:
                cleaned = cleaned_by_sentence[sentence] = clean_text(sentence)
            promises.append(
                Promise(
                    text=cleaned[:SENTENCE_MAX],
                    what=normalise_what(cleaned),
                    due_at=due_at,
                    due_parsed=parsed,
                    consent="silence" if silence else "none",
                    kind="awaiting_user" if awaiting and not silence else "action",
                )
            )
        return promises


# ---------------------------------------------------------------------------
# Backing (spec D.4): by artifact id only
# ---------------------------------------------------------------------------

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_HEX8 = r"[0-9a-f]{8}"
# The success text of each backing tool (read from the handlers; tests pin each shape).
_ID_PATTERNS: dict[str, tuple[str, list[re.Pattern[str]]]] = {
    "schedule_task": ("schedule", [re.compile(rf"Schedule created\.\s*\n\s*ID: ({_UUID})", re.I)]),
    "spawn_task": (
        "subtask",
        [re.compile(rf"Subtask spawned\.\s*\n\s*ID: ({_UUID})", re.I), re.compile(rf"\[Subtask ({_HEX8}) completed\]")],
    ),
    "dag_create": ("dag", [re.compile(rf"Created DAG '.*?' \(({_HEX8})\)", re.S)]),
    "propose_action": ("proposal", [re.compile(rf"Staged proposal ({_HEX8}) ")]),
    "heartbeat_check_create": ("check", [re.compile(rf"Created dynamic check: .*?\"id\": \"({_UUID})\"", re.S)]),
    "commit": ("commitment", [re.compile(r"Commitment (C-\d+) recorded")]),
}
BACKING_TOOLS: frozenset[str] = frozenset(_ID_PATTERNS)
# The arguments whose words a backing call is matched on. propose_action's are tool, arguments (an object: its values
# are read) and rationale (nous/handlers/continuation_runner.py PROPOSE_ACTION_SCHEMA).
_MATCH_ARGS = (
    "what", "task", "intent", "name", "description", "goal", "prompt", "title", "summary", "check_prompt",
    "tool", "arguments", "rationale",
)  # fmt: skip


def _match_text(args: dict[str, Any]) -> str:
    """The text of a backing call's matched arguments; a nested object (propose_action's ``arguments``) is read one
    level down."""
    parts: list[str] = []
    for key in _MATCH_ARGS:
        value = args.get(key)
        if isinstance(value, dict):
            parts.extend(str(v) for v in value.values())
        elif value:
            parts.append(str(value))
    return " ".join(parts)


_STOP = frozenset(
    "the and for with that this then when once after today tomorrow tonight unless you object later will ill i'll "
    "i'm going plan next step from into your our are was have has not nothing yet soon just also all any its it's "
    "there their them they what which who about over under before until within hour hours minute minutes".split()
)
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'_-]*")


@dataclass(frozen=True)
class Artifact:
    tool: str
    kind: str  # schedule | subtask | dag | proposal | check | commitment
    id: str
    words: frozenset[str]


def _words(text: str) -> frozenset[str]:
    out = set()
    for w in _WORD_RE.findall(text.lower()):
        w = w.strip("'-_")
        if len(w) < 3 or w in _STOP:
            continue
        out.add(w[:-1] if len(w) > 4 and w.endswith("s") else w)
    return frozenset(out)


def parse_artifact(tool_name: str, result: str | None) -> tuple[str, str] | None:
    """``(kind, id)`` from a backing tool's success text, or None when the text carries no id this parser knows."""
    spec = _ID_PATTERNS.get(tool_name)
    if spec is None or not result:
        return None
    kind, patterns = spec
    for pattern in patterns:
        m = pattern.search(result)
        if m:
            return kind, m.group(1)
    return None


class BackingResolver:
    """Splits promises into backed and unbacked by the artifacts this turn created.

    One backing call other than ``commit`` backs every promise (a schedule, a DAG or a spawn may well do all of it);
    otherwise a promise is backed by a call whose argument words overlap the promise's by at least ``MIN_OVERLAP``, and
    failing that by a ``commit`` of the turn when the turn has no more promises than commits (the agent recorded its
    promise: no second row for it). ``record_decision``,
    ``learn_fact``, ``create_censor``, reads, error results and results without a parseable id never back anything."""

    MIN_OVERLAP = 0.3

    def artifacts(self, tool_results: list[Any]) -> list[Artifact]:
        """The artifacts this turn created: one per backing call with a non-error result and a parseable id."""
        found: list[Artifact] = []
        for tr in tool_results:
            name = getattr(tr, "tool_name", None)
            if name not in BACKING_TOOLS or getattr(tr, "error", None):
                continue
            parsed = parse_artifact(name, getattr(tr, "result", None))
            if parsed is None:
                logger.debug("promise gate: no id in the %s result; it backs nothing", name)
                continue
            args = getattr(tr, "arguments", None) or {}
            words = _words(_match_text(args))
            found.append(Artifact(tool=name, kind=parsed[0], id=parsed[1], words=words))
        return found

    def split(
        self, promises: list[Promise], tool_results: list[Any]
    ) -> tuple[list[tuple[Promise, Artifact]], list[Promise]]:
        """``(backed, unbacked)``: each backed promise with the artifact that backs it."""
        artifacts = self.artifacts(tool_results)
        backed: list[tuple[Promise, Artifact]] = []
        unbacked: list[Promise] = []
        for promise in promises:
            match = self._match(promise, artifacts, len(promises))
            if match is None:
                unbacked.append(promise)
            else:
                backed.append((promise, match))
        return backed, unbacked

    def _match(self, promise: Promise, artifacts: list[Artifact], n_promises: int) -> Artifact | None:
        if not artifacts:
            return None
        if len(artifacts) == 1 and artifacts[0].tool != "commit":
            return artifacts[0]
        pw = _words(promise.what)
        best, best_score = None, 0.0
        for art in artifacts:
            score = len(pw & art.words) / len(pw) if pw else 0.0
            if score > best_score:
                best, best_score = art, score
        if best_score >= self.MIN_OVERLAP:
            return best
        # A commit in the turn backs a sentence it does not repeat word for word: the agent recorded the promise, and
        # a second row for it would be woken twice (C-0205). Only while the turn has no more promises than commits: a
        # commit records one promise, and the turn's other sentences keep their own rows. Counted by commitment id: a
        # repeated call returns the same row (Codex P2 on PR #1039).
        commits = list({art.id: art for art in artifacts if art.tool == "commit"}.values())
        return commits[0] if commits and n_promises <= len(commits) else None


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------

GateMode = Literal["off", "shadow", "warn", "enforce"]


@dataclass
class GateOutcome:
    """What the gate decided for one turn. ``footer`` is for display only: the caller never stores it."""

    outcome: Literal["clean", "footer", "error", "off"] = "clean"
    detected: int = 0
    backed: int = 0
    unbacked: int = 0
    footer: str | None = None
    labels: list[str] = field(default_factory=list)  # C-ids of the rows written this turn
    latency_ms: int = 0  # stage 1 (scan and resolve) only


def source_kind_for(path: str, context_kind: str | None) -> str:
    """The ledger's ``source_kind`` for a turn: its background kind, else the chat path it ran on."""
    if context_kind in SOURCE_KIND_BY_CONTEXT:
        return SOURCE_KIND_BY_CONTEXT[context_kind]
    return "chat_stream" if path == "stream" else "chat_turn"


def _due_phrase(due_at: datetime, now: datetime) -> str:
    """'in 60 min (20:15 UTC)': relative first, so it reads right in any zone."""
    minutes = max(0, round((due_at - now).total_seconds() / 60))
    rel = f"in {minutes} min" if minutes < 120 else f"in {round(minutes / 60)} h"
    if minutes >= 1440:
        return f"{due_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
    return f"{rel} ({due_at.astimezone(UTC):%H:%M} UTC)"


def render_footer(rows: list[tuple[str, datetime]], now: datetime) -> str:
    """One line, whatever the number of rows (spec: at most one footer per turn): each row's label with its own
    deadline, as stored (a far promise is clamped). No 'committed' wording: the claim verifier's vcs_commit check reads
    that word."""
    listed = ", ".join(f"{label} due {_due_phrase(due_at, now)}" for label, due_at in rows)
    plural = "commitments" if len(rows) > 1 else "commitment"
    return f"⏱ Recorded as {plural} {listed}; nothing is scheduled for it yet. /drop {rows[0][0]} to cancel."


# The report argument of each terminal tool (TERMINAL_EXTRA_TOOLS in nous/api/runner.py). A turn that ends with one
# returns a fixed marker ("Report submitted.") as its text, so the gate reads the report the call carried.
_REPORT_ARGS: dict[str, str] = {"submit_final_report": "summary", "resolve_intention": "note"}


def turn_text(response_text: str, tool_results: list[Any]) -> str:
    """What the gate scans for a turn: the report of the turn's last successful terminal-tool call (a subtask's
    ``submit_final_report`` summary, a continuation's ``resolve_intention`` note), else the reply text."""
    for tr in reversed(tool_results):
        key = _REPORT_ARGS.get(getattr(tr, "tool_name", None) or "")
        if key is None or getattr(tr, "error", None):
            continue
        report = (getattr(tr, "arguments", None) or {}).get(key)
        if isinstance(report, str) and report.strip():
            return report
    return response_text


class PromiseGate:
    """Detect, resolve, record. Async because it writes; the caller bounds and guards it."""

    def __init__(self, store: CommitmentStore, settings: Any, classifier: Any = None) -> None:
        self._store = store
        self._settings = settings
        # F111 PR B1: stage 2 (a ``ClassifierScheduler``); each written row is handed to it after the write.
        self._classifier = classifier
        self.detector = PromiseDetector(default_due_minutes=settings.promise_gate_default_due_minutes)
        self.resolver = BackingResolver()

    @property
    def mode(self) -> GateMode:
        """The effective mode: ``off`` whenever the gate is disabled."""
        if not self._settings.promise_gate_enabled:
            return "off"
        return self._settings.promise_gate_mode

    async def run(
        self,
        response_text: str,
        tool_results: list[Any],
        *,
        path: Literal["stream", "run_turn"],
        session_id: str | None,
        turn_id: str | None,
        context_kind: str | None,
        now: datetime | None = None,
    ) -> GateOutcome:
        """Detect, resolve and record one turn (rows and log row in one transaction); the footer in warn."""
        mode = self.mode
        if mode == "off":
            return GateOutcome(outcome="off")
        now = now or datetime.now(UTC)
        started = time.perf_counter()
        promises = self.detector.scan(turn_text(response_text, tool_results), now=now)
        # The same sentence twice is one promise: the store would write one row for it (one dedupe key), and the log
        # and the footer must not count or name it twice.
        unique: dict[str, Promise] = {}
        for promise in promises:
            unique.setdefault(promise.what.lower(), promise)
        promises = list(unique.values())
        backed, unbacked = self.resolver.split(promises, tool_results)
        named = {p.text: named_short_ids(p.text) for p in unbacked}
        if any(named.values()):
            # A sentence that names a live commitment ("When it reports I'll close C-0042") is that row's step.
            live = await self._store.live_short_ids(set().union(*named.values()))
            still: list[Promise] = []
            for promise in unbacked:
                hit = min(named[promise.text] & live, default=None)
                if hit is None:
                    still.append(promise)
                else:
                    backed.append((promise, Artifact("commit", "commitment", format_short_id(hit), frozenset())))
            unbacked = still
        result = GateOutcome(
            detected=len(promises),
            backed=len(backed),
            unbacked=len(unbacked),
            latency_ms=round((time.perf_counter() - started) * 1000),
        )
        if mode == "enforce":
            # PR A has no re-entry: enforce acts as warn (spec scope decision 8).
            logger.info("promise gate: mode enforce is handled as warn until the re-entry ships (PR B)")
        source_kind = source_kind_for(path, context_kind)
        if source_kind == "heartbeat":
            # Nobody reads a heartbeat turn as it is written: its "unless you object" is no consent, and what it
            # promises waits for the owner.
            unbacked = [replace(p, kind="awaiting_user", consent="none") for p in unbacked]
        latest = now + timedelta(days=MAX_DUE_DAYS) - timedelta(minutes=1)  # a far promise is clamped, not lost
        # The turn's kind (ExecutionContext.kind): only a row of an interactive turn may be woken.
        evidence_extra = {"turn_kind": context_kind} if context_kind else {}
        specs = [
            {
                "source_kind": source_kind,
                "detected_by": "gate",
                "promise_text": promise.text,
                "what": promise.what,
                "due_at": min(promise.due_at, latest),
                "session_id": session_id,
                "turn_id": turn_id,
                "kind": promise.kind,
                "consent": promise.consent,
                "grace_seconds": self._settings.promise_gate_grace_seconds,
                "detector_version": DETECTOR_VERSION,
                "evidence": {"due_parsed": promise.due_parsed, **evidence_extra},
                "now": now,
            }
            for promise in unbacked
        ]
        footer_wanted = mode in ("warn", "enforce") and any(p.kind == "action" for p in unbacked)
        result.outcome = "footer" if footer_wanted else "clean"
        rows = await self._store.record_gate_turn(
            specs,
            {
                "path": path,
                "mode": mode,
                "detected": result.detected,
                "backed": result.backed,
                "unbacked": result.unbacked,
                "outcome": result.outcome,
                "session_id": session_id,
                "turn_id": turn_id,
                "context_kind": context_kind,
                "latency_ms": result.latency_ms,
            },
        )
        result.labels = [r.label for r in rows if r is not None]
        if self._classifier is not None:
            # After the write returned: the turn never waits for stage 2 (submit only starts a task). Not an
            # awaiting_user row: the watcher never reads one, so its verdict would decide nothing.
            for row in rows:
                if row is not None and row.kind != "awaiting_user":
                    self._classifier.submit(row)
        shown = [(p, r) for p, r in zip(unbacked, rows, strict=True) if r is not None and p.kind == "action"]
        if footer_wanted and shown:
            result.footer = render_footer([(r.label, r.due_at) for _, r in shown], now)
        return result

    async def log_error(
        self, *, path: str, session_id: str | None, turn_id: str | None, context_kind: str | None
    ) -> None:
        """Best effort: the gate failed for this turn; the row says so. Never raises."""
        try:
            await self._store.log_gate_turn(
                path=path,
                mode=self.mode,
                detected=0,
                backed=0,
                unbacked=0,
                outcome="error",
                session_id=session_id,
                turn_id=turn_id,
                context_kind=context_kind,
            )
        except Exception:
            logger.warning("promise gate: could not log the error row either", exc_info=True)
