"""The brief judge: one model call that lists the details of a task brief the task does not need.

``check_brief`` sends what a member is about to be given as one JSON user message through
``call_background_llm_structured``, with the fixed text of ``instructions.BRIEF_INSTRUCTIONS`` as the system text,
labelled ``brief_judge``. The payload sets no ``temperature`` and no ``thinking``. It answers ``clean`` (an empty list),
``found`` (the details) or ``unavailable`` (no answer, with a reason), and raises nothing but a cancellation.

- A model id that does not start with ``claude-``, or a payload that is not text: unavailable (``error``), no request.
- One try takes at most ``timeout`` seconds. A try that ends in an error or runs out of time is made once more; a check
  sends at most two requests in all, the one that asks a model refusing a forced tool choice included.
- The answer is checked, never trusted. A shape other than the schema's, a reply cut off or refused, and a list whose
  every quote is in no field are ``malformed``, which is not asked again. A quote is looked for in each field on its
  own, after folding case and collapsing whitespace, before anything is cut. Quotes and reasons are then cut to their
  bounds, and at most eight are kept.

Quotes repeat the text they come from: neither they nor the payload are logged, and no class here prints its text.

``text_hash`` names the content one verdict is about.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from nous.handlers import LLMClient, call_background_llm_structured
from nous.judge import instructions

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30.0
MAX_TOKENS = 2500
MAX_REQUESTS = 2
CLAUDE_PREFIX = "claude-"

Result = Literal["clean", "found", "unavailable"]
Reason = Literal["timeout", "error", "malformed"]

_INPUT_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


@dataclass(frozen=True, repr=False)
class BriefPayload:
    """What a member would be given, and the goal it is for. ``files`` holds the text of each input file, in order;
    ``justify`` is read by the judge only."""

    goal_title: str
    goal_done_when: str
    member: str
    title: str
    done_when: str
    brief: str
    files: Sequence[str] = ()
    justify: str | None = None


@dataclass(frozen=True, repr=False)
class BriefDetail:
    """One detail the task does not need: its words, and why."""

    quote: str
    why: str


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


def payload_texts(payload: BriefPayload) -> list[str]:
    """Every text of ``payload``, each on its own. Raises TypeError for anything that is not text."""
    if isinstance(payload.files, str | bytes):
        raise TypeError("files is one text, not a list of them")
    texts = [
        payload.goal_title,
        payload.goal_done_when,
        payload.member,
        payload.title,
        payload.done_when,
        payload.brief,
        *payload.files,
    ]
    if payload.justify is not None:
        texts.append(payload.justify)
    if not all(isinstance(text, str) for text in texts):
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
    message = json.dumps(record, ensure_ascii=False)
    message.encode("utf-8")
    return message


def folded(text: str) -> str:
    """``text`` as quotes are compared: case folded, each run of whitespace one space."""
    return " ".join(text.casefold().split())


def _cut(text: str, size: int) -> str:
    """``text`` with each run of whitespace one space, cut to ``size``."""
    return " ".join(text.split())[:size]


def _details(answer: Any, texts: list[str]) -> tuple[BriefDetail, ...] | None:
    """The checked details of ``answer``: those whose quote is in one of ``texts``, cut to their bounds. None when the
    answer has another shape, or holds details and none of their quotes is in a text."""
    if not isinstance(answer, dict) or set(answer) != {"details"} or not isinstance(answer["details"], list):
        return None
    items = answer["details"]
    for item in items:
        if not isinstance(item, dict) or set(item) != {"quote", "why"}:
            return None
        if not isinstance(item["quote"], str) or not isinstance(item["why"], str):
            return None
    searched = [folded(text) for text in texts]
    kept = tuple(
        BriefDetail(_cut(item["quote"], instructions.QUOTE_MAX), _cut(item["why"], instructions.WHY_MAX))
        for item in items
        if (quote := folded(item["quote"])) and any(quote in text for text in searched)
    )
    if items and not kept:
        return None
    return kept[: instructions.MAX_DETAILS]


async def check_brief(
    client: LLMClient, model: str, payload: BriefPayload, *, timeout: float = TIMEOUT_SECONDS
) -> BriefVerdict:
    """Judge ``payload`` with ``model``, a Claude model. Never raises, except for a cancellation."""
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

    if not isinstance(model, str) or not model.startswith(CLAUDE_PREFIX):
        logger.warning("Brief judge: no request, the model is not a Claude model")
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
        try:
            answer = await asyncio.wait_for(
                call_background_llm_structured(
                    client,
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
        # The helper answers None for a call without a reply and for a reply it could not use; only the second one
        # counted tokens.
        if answer is not None or attempt.keys() - {"requests"}:
            details = _details(answer, texts)
            if details is None:
                logger.warning("Brief judge: the answer was not usable")
                return verdict("unavailable", reason="malformed")
            return verdict("found" if details else "clean", details=details)
    logger.warning("Brief judge: no answer (%s)", reason)
    return verdict("unavailable", reason=reason)


def text_hash(
    *,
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
    """The SHA-256 of a task's content: its texts, member, resolved tool names (in any order), role, the member's model
    and its inputs' digests in their order. The encoding is JSON, so no two contents share one."""
    content = {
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
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode("ascii")).hexdigest()
