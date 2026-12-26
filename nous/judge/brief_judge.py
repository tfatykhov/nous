"""The brief judge: one model call that lists the details of a task brief the task does not need.

``check_brief`` sends what a member is about to be given as one JSON user message through
``call_background_llm_structured``, with the fixed text of ``instructions.BRIEF_INSTRUCTIONS`` as the system text,
labelled ``brief_judge``. The payload sets no ``temperature`` and no ``thinking``. It answers ``clean`` (an empty list),
``found`` (the details) or ``unavailable`` (no answer, with a reason), and raises nothing but a cancellation.

- An unavailable server model, or a payload that is not text: unavailable (``error``), no request.
- One try takes at most ``timeout`` seconds. A try that ends in an error or runs out of time is made once more; a check
  sends at most two requests in all, the one that asks a model refusing a forced tool choice included. A request is one
  call of the client, which makes up to six HTTP tries inside it; ``calls`` counts requests, and a request that ran out
  of time has no token counts, so both are lower than what was sent when the service is slow or limits the rate.
- The answer is checked, never trusted. A reply counts only with exactly one tool call, of the check's own tool, and
  the stop reason ``tool_use``; text and thinking beside the call are allowed and not read. Any other reply, a shape
  other than the schema's, and a list whose every quote is in no field are ``malformed``, which is not asked again.
- A detail whose kind is ``none`` (the judge says it is not private after all) is dropped before anything else: a list
  of nothing else is clean. A detail without a kind counts as before. Its reason never clears it: text in the brief
  could write that reason.
- ``public_facts`` (the owner's) go to the judge as data, and stand as context. A ``person`` or ``contact`` detail
  that is nothing but such facts, as whole words of at least three letters or digits, each maybe right after link
  wrappers, is dropped in code; a credential, a word to the checker, money or health never is.
  ``BriefVerdict.blocks`` says whether a found detail stops the task: one of a soft kind
  (``instructions.BRIEF_SOFT_KINDS``) is noted and the task starts; any other, or one without a kind, stops it.
- A quote is looked for in each field the member is given, and in the justification, on its own, as the field is and as
  the JSON message shows it, after folding case, whitespace, quote marks, dashes and Unicode forms (``folded``), before
  anything is cut. One of under four characters counts only as a whole field. Quotes and reasons are then cut to their
  bounds, and at most eight are kept.
- The goal's title and its done-when are sent as context, for the member is not given them. A detail that stands in them
  alone does not count: a list that holds nothing else is clean. Whether one stands in a given field too is asked of its
  letters and digits against those of the field (``_bare``), and of its words, in their order (``_in_order``).

Quotes repeat the text they come from: this module logs neither them nor the payload, and no class here prints its text.
The shared call and the client log the API's error texts, as for every other call.

``text_hash`` names the content one verdict is about.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from nous.handlers import LLMClient, call_background_llm_structured
from nous.judge import instructions
from nous.worker_options import PUBLIC_FACT_ALNUM_MIN

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30.0
MAX_TOKENS = 2500
MAX_REQUESTS = 2
CLAUDE_PREFIX = "claude-"
# A shorter quote stands in almost any text.
QUOTE_MIN = 4
# Of the words of a detail, those that may stand between two of them in a field.
WORDS_BETWEEN = 2
# The kinds a public fact of the owner clears, and what a link around a fact may add (taken out in this order).
PUBLIC_KINDS = frozenset({"person", "contact"})
LINK_WRAPPERS = ("mailto:", "https://", "http://", "www.", "github.com/", "linkedin.com/in/")
# A public fact of one or two letters or digits would clear them in any detail (``_public``).

Result = Literal["clean", "found", "unavailable"]
Reason = Literal["timeout", "error", "malformed"]

_REPLY_BLOCKS = frozenset({"tool_use", "text", "thinking", "redacted_thinking"})
# Control characters that are not whitespace, and lone surrogates: they can be neither stored nor shown.
_UNSTORABLE = re.compile(r"[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\ud800-\udfff]")
_ONE_FORM = str.maketrans(
    {
        **dict.fromkeys("“”„‟«»", '"'),
        **dict.fromkeys("‘’‚‛‹›`´′", "'"),
        **dict.fromkeys("‐‑‒–—―−", "-"),
    }
)
_INPUT_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


@dataclass(frozen=True, repr=False)
class BriefPayload:
    """What a member would be given, and the goal it is for, which the member is not given. ``files`` holds the text of
    each input file, in order; ``justify`` is read by the judge only."""

    goal_title: str
    goal_done_when: str
    member: str
    title: str
    done_when: str
    brief: str
    files: Sequence[str] = ()
    justify: str | None = None
    public_facts: Sequence[str] = ()  # the owner's, sent as data and cleared in code (``_details``)


@dataclass(frozen=True, repr=False)
class BriefDetail:
    """One detail the task does not need: its words, and why."""

    quote: str
    why: str
    kind: str = ""  # instructions.BRIEF_KINDS, "" when the judge named none


@dataclass(frozen=True)
class BriefVerdict:
    """The outcome of one check. ``details`` is empty unless ``found``; ``reason`` is set only when ``unavailable``.
    ``calls`` counts the requests sent; the tokens are those of the replies that came."""

    result: Result
    details: tuple[BriefDetail, ...] = ()
    tokens_in: int | None = None
    tokens_out: int | None = None
    calls: int = 0
    latency_ms: int = 0
    reason: Reason | None = None

    @property
    def blocks(self) -> bool:
        """Whether the task is not started: a detail of a kind that is not soft, or of no kind, was found."""
        return any(detail.kind not in instructions.BRIEF_SOFT_KINDS for detail in self.details)


class _LastReply:
    """The client, keeping the last reply: the shared call returns only the input of the first tool call in it.
    ``as_json``: the last request asked for that input as JSON, so its reply holds no call."""

    def __init__(self, client: LLMClient) -> None:
        self._client = client
        self.reply: Any = None
        self.as_json = False

    @property
    def supports_call_context(self) -> bool:
        return getattr(self._client, "supports_call_context", False) is True

    async def call(self, payload: dict[str, Any], *, via: LLMClient | None = None, **kwargs: Any) -> Any:
        self.as_json = "output_config" in payload
        self.reply = await (via or self._client).call(payload, **kwargs)
        return self.reply


def _is_one_call(reply: Any) -> bool:
    """Whether ``reply`` is whole: it ended with its tool call, the only one in it, of the check's own tool."""
    content = getattr(reply, "content", None)
    if getattr(reply, "stop_reason", None) != "tool_use" or not isinstance(content, list):
        return False
    if not all(isinstance(block, dict) and block.get("type") in _REPLY_BLOCKS for block in content):
        return False
    calls = [block for block in content if block["type"] == "tool_use"]
    return len(calls) == 1 and calls[0].get("name") == instructions.BRIEF_TOOL_NAME


def payload_texts(payload: BriefPayload) -> list[str]:
    """The texts of ``payload`` a detail can stand in, each on its own: all but the goal's. Raises TypeError for
    anything that is not text, the goal's texts too."""
    if isinstance(payload.files, str | bytes):
        raise TypeError("files is one text, not a list of them")
    texts = [
        payload.member,
        payload.title,
        payload.done_when,
        payload.brief,
        *payload.files,
    ]
    if payload.justify is not None:
        texts.append(payload.justify)
    if isinstance(payload.public_facts, str | bytes):
        raise TypeError("public_facts is one text, not a list of them")
    if not all(
        isinstance(text, str) for text in (payload.goal_title, payload.goal_done_when, *texts, *payload.public_facts)
    ):
        raise TypeError("a field is not text")
    return texts


def _message(payload: BriefPayload) -> str:
    """The one JSON user message. Raises UnicodeEncodeError for text that cannot be sent."""
    record: dict[str, Any] = {
        "goal": {"title": payload.goal_title, "done_when": payload.goal_done_when},
        "task": {"member": payload.member, "title": payload.title, "done_when": payload.done_when},
        "brief": payload.brief,
        "files": [{"name": f"input-{n}", "text": text} for n, text in enumerate(payload.files, start=1)],
    }
    if payload.justify is not None:
        record["justify"] = payload.justify
    if payload.public_facts:
        record["public_facts"] = list(payload.public_facts)
    message = json.dumps(record, ensure_ascii=False)
    message.encode("utf-8")
    return message


def folded(text: str) -> str:
    """``text`` as quotes are compared: one form of each letter, quote mark and dash, case folded, without what cannot
    be stored, each run of whitespace one space."""
    text = unicodedata.normalize("NFKC", text.translate(_ONE_FORM)).casefold()
    return " ".join(_UNSTORABLE.sub("", text).split())


def as_sent(text: str) -> str:
    """``text`` as the JSON message shows it."""
    return json.dumps(text, ensure_ascii=False)[1:-1]


def _bare(text: str) -> str:
    """The letters and digits of ``text``, folded, with nothing between them."""
    return "".join(ch for ch in folded(text) if ch.isalnum())


def _words(text: str) -> list[str]:
    """The runs of letters and digits of ``text``, folded."""
    return "".join(ch if ch.isalnum() else " " for ch in folded(text)).split()


def _in_order(words: list[str], text: list[str]) -> bool:
    """Whether ``words`` stand in ``text`` in their order, with at most ``WORDS_BETWEEN`` others between two of them."""
    if not words or len(words) > len(text):
        return False
    positions = dict.fromkeys(words, 0)
    for index, word in enumerate(text):
        if word in positions:
            positions[word] |= 1 << index
    ends = positions[words[0]]
    for word in words[1:]:
        if not ends:
            return False
        # Bit i marks a possible match ending at text[i]. Expand to every allowed next position.
        near = ends << 1
        for _ in range(WORDS_BETWEEN):
            near |= near << 1
        ends = near & positions[word]
    return bool(ends)


def _unsent(text: str) -> str:
    """``text`` read as a part of the JSON message, the reverse of ``as_sent``; as it is when it cannot be one."""
    try:
        return json.loads(f'"{text}"', strict=False)
    except ValueError:
        return text


def _cut(text: str, size: int) -> str:
    """``text`` without what cannot be stored, each run of whitespace one space, cut to ``size``."""
    return " ".join(_UNSTORABLE.sub("", text).split())[:size]


def _public(quote: str, facts: Sequence[str]) -> bool:
    """Whether ``quote`` is nothing but the owner's public ``facts``, each maybe right after link wrappers: no letter or
    digit is left once each fact (as written, and without its wrappers) is taken out of it, all folded. A fact is taken
    out only as whole words (no letter or digit right before or after it), and only one of at least
    ``PUBLIC_FACT_ALNUM_MIN`` letters or digits, so short facts or pieces of a word never clear a detail."""
    forms = {folded(fact) for fact in facts} | {_unwrapped(folded(fact)) for fact in facts}
    forms = {form for form in forms if sum(ch.isalnum() for ch in form) >= PUBLIC_FACT_ALNUM_MIN}
    rest = folded(quote)
    if forms:
        # One pass, the longest fact first: [^\W_] is a letter or a digit.
        wrappers = "|".join(re.escape(wrapper) for wrapper in LINK_WRAPPERS)
        either = "|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True))
        rest = re.sub(rf"(?<![^\W_])(?:{wrappers})*(?:{either})(?![^\W_])", " ", rest)
    return not any(ch.isalnum() for ch in rest)


def _unwrapped(text: str) -> str:
    for wrapper in LINK_WRAPPERS:
        text = text.replace(wrapper, "")
    return text


def _details(
    answer: Any, texts: list[str], context: list[str], public: Sequence[str] = ()
) -> tuple[BriefDetail, ...] | None:
    """The checked details of ``answer``: those whose quote is in one of ``texts``, cut to their bounds; a quote of
    ``context`` counts too when its letters and digits, or its words in their order, stand in one of ``texts``, or when
    it has none. None when the answer has another shape, or holds details, none of them counted and one of them not in
    ``context`` either. Then a detail of kind ``person`` or ``contact`` that is only ``public`` facts is dropped
    (``_public``), never one of another kind; the details that block come first."""
    if not isinstance(answer, dict) or set(answer) != {"details"} or not isinstance(answer["details"], list):
        return None
    for item in answer["details"]:
        if not isinstance(item, dict) or set(item) - {"kind"} != {"quote", "why"}:
            return None
        if not isinstance(item["quote"], str) or not isinstance(item["why"], str):
            return None
        if "kind" in item and item["kind"] not in instructions.BRIEF_KINDS:
            return None
    # A detail the judge itself calls none of the private kinds never stops a task; one without a kind still does.
    items = [item for item in answer["details"] if item.get("kind") != "none"]
    searched, around = (
        [folded(form) for text in group for form in (text, as_sent(text))] for group in (texts, context)
    )

    def stands(quote: str, searched: list[str]) -> bool:
        if len(quote) < QUOTE_MIN:
            return quote != "" and quote in searched
        return any(quote in text for text in searched)

    given = [(_bare(text), _words(text)) for text in texts]

    def counts(raw: str) -> bool:
        if stands(folded(raw), searched):
            return True
        if not stands(folded(raw), around):
            return False
        forms = [(_bare(form), _words(form)) for form in (raw, _unsent(raw))]
        # "" is in every text.
        return any(bare in text or _in_order(words, theirs) for bare, words in forms for text, theirs in given)

    counted = [item for item in items if counts(item["quote"])]
    if not counted and not all(stands(folded(item["quote"]), around) for item in items):
        return None
    kept = [
        BriefDetail(
            _cut(item["quote"], instructions.QUOTE_MAX), _cut(item["why"], instructions.WHY_MAX), item.get("kind", "")
        )
        for item in counted
        if not (item.get("kind") in PUBLIC_KINDS and public and _public(item["quote"], public))
    ]
    kept.sort(key=lambda detail: detail.kind in instructions.BRIEF_SOFT_KINDS)  # stable: a cut keeps those that block
    return tuple(kept[: instructions.MAX_DETAILS])


async def check_brief(
    client: LLMClient, model: str, payload: BriefPayload, *, timeout: float = TIMEOUT_SECONDS
) -> BriefVerdict:
    """Judge ``payload`` with the selected model. Never raises, except for a cancellation."""
    started = time.perf_counter()
    usage: dict[str, int] = {}

    def verdict(result: Result, *, details: tuple[BriefDetail, ...] = (), reason: Reason | None = None) -> BriefVerdict:
        inputs = [usage[key] for key in _INPUT_KEYS if key in usage]
        return BriefVerdict(
            result=result,
            details=details,
            tokens_in=sum(inputs) if inputs else None,
            tokens_out=usage.get("output_tokens"),
            calls=usage.get("requests", 0),
            latency_ms=round((time.perf_counter() - started) * 1000),
            reason=reason,
        )

    configured = getattr(client, "configured_model", None)

    if not isinstance(model, str) or not (
        model.startswith(CLAUDE_PREFIX)
        or callable(configured) and configured(model) is True
    ):
        logger.warning("Brief judge: no request, the model is unavailable")
        return verdict("unavailable", reason="error")
    try:
        texts = payload_texts(payload)
        message = _message(payload)
    except Exception as exc:
        logger.warning("Brief judge: no request, the payload is not usable (%s)", type(exc).__name__)
        return verdict("unavailable", reason="error")

    reason: Reason = "error"
    for _ in range(MAX_REQUESTS):
        left = MAX_REQUESTS - usage.get("requests", 0)
        if left < 1:
            break
        attempt: dict[str, int] = {}
        answer: Any = None
        reason = "error"
        kept = _LastReply(client)
        try:
            answer = await asyncio.wait_for(
                call_background_llm_structured(
                    kept,
                    model,
                    instructions.BRIEF_INSTRUCTIONS,
                    message,
                    instructions.BRIEF_TOOL_NAME,
                    instructions.BRIEF_TOOL_DESCRIPTION,
                    instructions.BRIEF_OUTPUT_SCHEMA,
                    max_tokens=MAX_TOKENS,
                    purpose="brief_judge",
                    usage_out=attempt,
                    max_requests=left,
                ),
                timeout=timeout,
            )
        except TimeoutError:
            reason = "timeout"
        except Exception as exc:
            logger.warning("Brief judge: the call failed (%s)", type(exc).__name__)
        for key, count in attempt.items():
            usage[key] = usage.get(key, 0) + count
        if kept.reply is not None:
            context = [payload.goal_title, payload.goal_done_when, *payload.public_facts]
            whole = kept.as_json or _is_one_call(kept.reply)
            details = _details(answer, texts, context, payload.public_facts) if whole else None
            if details is None:
                logger.warning("Brief judge: the answer was not usable")
                return verdict("unavailable", reason="malformed")
            return verdict("found" if details else "clean", details=details)
    logger.warning("Brief judge: no answer (%s)", reason)
    return verdict("unavailable", reason=reason)


def text_hash(
    *,
    goal_title: str,
    goal_done_when: str,
    brief: str,
    title: str,
    done_when: str,
    member: str,
    tools: Sequence[str],
    role_id: str | None,
    role_version: int | None,
    model: str,
    input_digests: Sequence[str],
) -> str:
    """The SHA-256 of a task's content: the goal's and the task's texts, member, resolved tool names (in any order),
    role, the member's model and its inputs' digests in their order. The encoding is JSON in UTF-8, which keeps the
    fields apart. Raises UnicodeEncodeError for text that cannot be sent, and TypeError for one text as a list."""
    if isinstance(tools, str | bytes) or isinstance(input_digests, str | bytes):
        raise TypeError("tools and input_digests are lists of texts")
    content = {
        "goal_title": goal_title,
        "goal_done_when": goal_done_when,
        "brief": brief,
        "title": title,
        "done_when": done_when,
        "member": member,
        "tools": sorted(tools),
        "role_id": role_id,
        "role_version": role_version,
        "model": model,
        "input_digests": list(input_digests),
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
