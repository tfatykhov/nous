"""Event handlers for Nous.

Handlers listen to bus events and react asynchronously.
Each handler registers itself on specific event types during __init__.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import uuid
from functools import partial
from types import SimpleNamespace
from typing import Any, Protocol, runtime_checkable

import jsonschema

from nous.api.preamble import CLAUDE_CODE_PREAMBLE
from nous.api.strict_schema import report_format
from nous.config import Settings
from nous.events import Event, EventBus
from nous.llm.router import job_model, routed
from nous.observability.model_calls import CallContext, context_kwargs

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Background LLM helper — shared by all handlers that need LLM calls
# ---------------------------------------------------------------------------

@runtime_checkable
class LLMClient(Protocol):
    """Minimal protocol matching AnthropicClient.call()."""

    async def call(self, payload: dict[str, Any], *, call_context: CallContext | None = None) -> Any: ...


async def call_background_llm(
    client: LLMClient,
    model: str,
    system_prompt: str,
    user_message: str,
    max_tokens: int = 800,
    *,
    purpose: str = "unlabelled",
    session_id: str | None = None,
) -> str | None:
    """Call LLM for background tasks using the same API contract as the runner.

    Builds a proper payload with system blocks + cache_control (on the
    preamble and the system prompt only), then delegates to client.call()
    which handles auth, retries, HTTP/2, and beta headers. ``purpose`` (one of
    ``PURPOSES``) and ``session_id`` label the call's ``model_call_log`` row.

    Returns the text content from the response, or None on failure.
    """
    payload: dict[str, Any] = {
        "model": job_model(client, purpose, model),
        "max_tokens": max_tokens,
        "system": [
            {
                "type": "text",
                "text": CLAUDE_CODE_PREAMBLE,
                "cache_control": {"type": "ephemeral"},
            },
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            },
        ],
        # No cache breakpoint on the message: it differs on every call, so a cached copy would never be read.
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": user_message,
                    }
                ],
            }
        ],
    }

    try:
        ctx = CallContext(purpose=purpose, session_id=session_id)
        response = await client.call(payload, **context_kwargs(client, ctx))
        # Extract text from response content blocks
        for block in response.content:
            if isinstance(block, dict) and block.get("type") == "text":
                return block.get("text", "")
        return None
    except Exception as e:
        logger.warning("Background LLM call failed: %s", e)
        return None


# Models that answer a forced tool_choice with "not supported for this model": the two known ones Nous runs on, so
# that the first request after a start is not a refused one, and each other model that answers so, for the life of
# the process.
KNOWN_TO_REJECT_FORCED_TOOL_CHOICE = frozenset(
    {"claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-5-6", "claude-sonnet-5-6"}
)
_REJECTS_FORCED_TOOL_CHOICE: set[str] = set(KNOWN_TO_REJECT_FORCED_TOOL_CHOICE)


def _rejects_forced_tool_choice(error: Exception) -> bool:
    """True only for the API's refusal of a forced tool_choice, as both backends word it."""
    message = str(error)
    return (
        "invalid_request_error" in message
        and "tool_choice: type" in message
        and "not supported for this model" in message
    )


def _asking_for_the_tool(payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` without its forced tool_choice, with the system prompt asking for the tool instead."""
    instruction = (
        f"Respond only by calling the {payload['tool_choice']['name']} tool. Do not write any text before or "
        "after the call: work through any steps silently and put only the result in the call."
    )
    asked = {key: value for key, value in payload.items() if key != "tool_choice"}
    system = payload["system"]
    if isinstance(system, str):
        asked["system"] = f"{system}\n\n{instruction}" if system else instruction
    else:
        asked["system"] = [*system, {"type": "text", "text": instruction}]
    return asked


def _asking_for_json(payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` asking for its strict tool's input as the text of the reply, in JSON held to the same schema."""
    (tool,) = payload["tools"]
    instruction = f"The {tool['name']} tool cannot be called now. Answer with its input alone, as one JSON object."
    return {
        **payload,
        "system": [*payload["system"], {"type": "text", "text": instruction}],
        "tool_choice": {"type": "none"},
        "output_config": {
            **payload.get("output_config", {}),
            "format": {"type": "json_schema", "schema": tool["input_schema"]},
        },
    }


class UnusableToolReply(Exception):
    """A reply that is no whole call of the requested tool: cut off, refused, without the call or a required key, or
    (a strict tool's) with a value its schema does not allow."""


class ToolNotCalled(UnusableToolReply):
    """A reply that ended normally, with words only."""


class RequestBoundReached(Exception):
    """The call would send more requests than its ``max_requests`` allows; that request is not sent."""


def _as_listed(value: Any, schema: dict[str, Any]) -> Any:
    """``value`` with each text that differs from a value of its ``enum`` only in case written as listed there: the API
    does not guarantee the case of an enum's values."""
    if isinstance(value, dict):
        fields = schema.get("properties", {})
        return {key: _as_listed(item, fields.get(key, {})) for key, item in value.items()}
    if isinstance(value, list):
        return [_as_listed(item, schema.get("items", {})) for item in value]
    if isinstance(value, str):
        return next((known for known in schema.get("enum", []) if str(known).lower() == value.lower()), value)
    return value


def _strict_value(value: Any, schema: dict[str, Any]) -> dict[str, Any]:
    """The input ``value`` of a strict tool checked against the schema sent: types, required fields, enums, no other
    field. The limits strict takes no part in (lengths, ranges, list sizes) are its caller's to check. The error names
    the field and the rule, never the value."""
    value = _as_listed(value, schema)
    error = next(jsonschema.Draft202012Validator(schema).iter_errors(value), None)
    if error is not None:
        raise UnusableToolReply(f"schema: {error.json_path} breaks {error.validator}")
    return value


def _tool_input(response: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """The input of the reply's call of ``payload``'s one tool, if the reply is a whole answer."""
    (tool,) = payload["tools"]
    stop_reason = getattr(response, "stop_reason", None)
    missing: list[str] = []
    called = False
    # A tool call cut off at max_tokens lacks the fields not yet written; a refusal is no answer, nor is a reply that
    # never matched its strict schema (models later than Claude 5.5).
    if stop_reason not in ("max_tokens", "refusal", "schema_enforcement_failed"):
        # Extract the tool_use block; an unforced reply may open with text or thinking
        for block in response.content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                called = True
                # A reply without a required key is no answer either: only a strict tool's schema is enforced.
                missing = [key for key in tool["input_schema"].get("required", []) if key not in block["input"]]
                if not missing:
                    return _strict_value(block["input"], tool["input_schema"]) if tool.get("strict") else block["input"]
                break
    blocks = [block.get("type") for block in response.content if isinstance(block, dict)]
    unusable = ToolNotCalled if stop_reason == "end_turn" and not called else UnusableToolReply
    raise unusable(f"stop_reason={stop_reason}, blocks={blocks}, missing={missing}")


def _json_input(response: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """The same input, from a reply to ``_asking_for_json``."""
    (tool,) = payload["tools"]
    stop_reason = getattr(response, "stop_reason", None)
    if stop_reason != "end_turn":  # cut off or refused: the text need not match the schema
        raise UnusableToolReply(f"as JSON: stop_reason={stop_reason}")
    text = "".join(b.get("text", "") for b in response.content if isinstance(b, dict) and b.get("type") == "text")
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        raise UnusableToolReply("as JSON: the text is no JSON") from None
    return _strict_value(value, tool["input_schema"])


# The token counts of a reply that ``usage_out`` sums: uncached input, output, cache reads and cache writes.
USAGE_KEYS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def _count_request(usage_out: dict[str, int] | None) -> None:
    """Count one request in ``usage_out["requests"]``, before it is sent (one that fails is counted too)."""
    if usage_out is not None:
        usage_out["requests"] = usage_out.get("requests", 0) + 1


def _add_usage(usage_out: dict[str, int] | None, response: Any) -> None:
    """Add the response's token counts (``USAGE_KEYS``) into ``usage_out`` (nothing when it is None, or when the
    response reports no usage or a count that is not a whole number)."""
    if usage_out is None:
        return
    usage = getattr(response, "usage", None)
    if not isinstance(usage, dict):
        return
    for key in USAGE_KEYS:
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            usage_out[key] = usage_out.get(key, 0) + value


async def call_with_tool_choice(
    client: LLMClient,
    payload: dict[str, Any],
    *,
    purpose: str = "unlabelled",
    usage_out: dict[str, int] | None = None,
    max_requests: int | None = None,
    goal_root: uuid.UUID | None = None,
    private_mail: bool = False,
) -> dict[str, Any]:
    """Send a request that forces its one tool, or asks for it where the model rejects forcing; return the call's input.

    The first request for a model is ``payload`` exactly, unless the model is one of
    ``KNOWN_TO_REJECT_FORCED_TOOL_CHOICE``. If the API answers that a forced tool_choice
    is not supported for the model, the model is remembered and this and every later
    request for it go without tool_choice, the system prompt asking for the tool. Any other
    error is raised, and a reply that is no whole call of the tool raises UnusableToolReply.

    Each request is labelled ``purpose``; the requests of one call share a ``group_id``,
    and the one asking for the tool in the prompt is marked ``is_fallback``. With a dict as
    ``usage_out``, ``requests`` counts each request sent and each reply's token counts
    (``USAGE_KEYS``) are added into it, before the reply is checked. With ``max_requests``,
    a request past that many is not sent: RequestBoundReached is raised instead (None:
    no bound, the request asking for the tool follows a rejected forced one).

    A model of ``KNOWN_TO_REJECT_FORCED_TOOL_CHOICE`` that ends with words instead of calling a
    strict tool is asked once more, for the same input as JSON (``_asking_for_json``), where
    ``max_requests`` leaves room: no call sends more than two requests.
    """
    forced = CallContext(purpose=purpose, group_id=uuid.uuid4(), goal_root=goal_root, private_mail=private_mail)
    router = routed(client)
    if router and router.routes(purpose):
        counts = usage_out if usage_out is not None else {}
        before = counts.get("requests", 0)
        bound = min(2, max_requests) if max_requests is not None else 2

        def remaining():
            return bound - (counts.get("requests", 0) - before)

        async def structured(provider, request, context):
            if client is not router:  # the wrapper sees each reply of the server that was chosen
                provider = SimpleNamespace(call=partial(client.call, via=provider), supports_call_context=True)
            return await _request_tool(provider, request, context, counts, remaining())

        return await router.route(payload, forced, structured=structured, has_room=lambda n: remaining() >= n)
    return await _request_tool(client, payload, forced, usage_out, max_requests)


async def _request_tool(client, payload, forced, usage_out, max_requests):
    model = payload["model"]
    sent = 0
    if model not in _REJECTS_FORCED_TOOL_CHOICE:
        if max_requests is not None and sent >= max_requests:
            raise RequestBoundReached(f"max_requests={max_requests}")
        sent += 1
        try:
            _count_request(usage_out)
            response = await client.call(payload, **context_kwargs(client, forced))
        except Exception as e:
            if not _rejects_forced_tool_choice(e):
                raise
            _REJECTS_FORCED_TOOL_CHOICE.add(model)
            logger.info("Model %s rejects a forced tool_choice; asking for the tool in the prompt", model)
        else:
            _add_usage(usage_out, response)
            return _tool_input(response, payload)
    asked = dataclasses.replace(forced, is_fallback=True)
    if max_requests is not None and sent >= max_requests:
        raise RequestBoundReached(f"max_requests={max_requests}")
    _count_request(usage_out)
    response = await client.call(_asking_for_the_tool(payload), **context_kwargs(client, asked))
    _add_usage(usage_out, response)
    try:
        return _tool_input(response, payload)
    except ToolNotCalled:
        strict = payload["tools"][0].get("strict") and model in KNOWN_TO_REJECT_FORCED_TOOL_CHOICE
        if not strict or (max_requests is not None and sent + 1 >= max_requests):
            raise
    logger.info("Model %s answered without the tool; asking for its input as JSON", model)
    _count_request(usage_out)
    response = await client.call(_asking_for_json(payload), **context_kwargs(client, asked))
    _add_usage(usage_out, response)
    return _json_input(response, payload)


async def call_background_llm_structured(
    client: LLMClient,
    model: str,
    system_prompt: str,
    user_message: str,
    tool_name: str,
    tool_description: str,
    output_schema: dict[str, Any],
    max_tokens: int = 1500,
    *,
    purpose: str = "unlabelled",
    usage_out: dict[str, int] | None = None,
    max_requests: int | None = None,
    failure_out: list[str] | None = None,
    log_failure: bool = True,
    goal_root: uuid.UUID | None = None,
    private_mail: bool = False,
) -> dict[str, Any] | None:
    """Call LLM using tool_use trick for structured JSON output.

    Defines a fake tool whose input_schema matches the desired output schema,
    then forces the model to "call" it via tool_choice; on a model that rejects
    a forced tool_choice, call_with_tool_choice asks for the tool in the system
    prompt instead. ``purpose`` (one of ``PURPOSES``) labels the call. With a dict
    as ``usage_out``, the requests sent and the token counts of every reply are added
    into it, and ``max_requests`` bounds the requests sent (each passed on to
    call_with_tool_choice only when given).

    The tool is strict, so the API holds the input to the schema, where strict can
    express it (``report_format``); a schema it cannot is sent as it is. Strict takes no
    lengths, ranges or list sizes: the caller checks those.

    Returns the structured dict, or None on failure: an error, or a reply cut off
    at max_tokens, refused, without a tool call, without a required key or (strict)
    with a value the schema does not allow. The reason is logged unless the caller aggregates failures, and added to
    ``failure_out`` when one is given.
    """
    shape = report_format(output_schema)
    takes = {"input_schema": output_schema} if shape is None else {"strict": True, "input_schema": shape["schema"]}
    payload: dict[str, Any] = {
        "model": job_model(client, purpose, model),
        "max_tokens": max_tokens,
        "system": [
            {
                "type": "text",
                "text": CLAUDE_CODE_PREAMBLE,
                "cache_control": {"type": "ephemeral"},
            },
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            },
        ],
        # No cache breakpoint on the message: it differs on every call, so a cached copy would never be read.
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": user_message,
                    }
                ],
            }
        ],
        "tools": [
            {
                "name": tool_name,
                "description": tool_description,
                **takes,
            }
        ],
        "tool_choice": {"type": "tool", "name": tool_name},
    }

    passed_on: dict[str, Any] = {} if usage_out is None else {"usage_out": usage_out}
    if max_requests is not None:
        passed_on["max_requests"] = max_requests
    try:
        if private_mail:
            passed_on["private_mail"] = True
        if goal_root is not None:
            passed_on["goal_root"] = goal_root
        return await call_with_tool_choice(client, payload, purpose=purpose, **passed_on)
    except UnusableToolReply as e:
        if log_failure:
            logger.warning("Structured LLM call %s (model=%s) not used: %s", tool_name, model, e)
        failure = str(e)
    except Exception as e:
        if log_failure:
            logger.warning("Structured LLM call %s (model=%s) failed: %s", tool_name, model, e)
        failure = f"the call failed ({type(e).__name__})"
    if failure_out is not None:
        failure_out.append(failure)
    return None


def _extract_braces(text: str, opener: str, closer: str) -> str | None:
    """Extract the first balanced {…} or […] from text, respecting JSON strings.

    Tracks whether we're inside a double-quoted string so that braces
    within string values don't break the depth counter.
    """
    start = text.find(opener)
    if start < 0:
        return None

    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            if in_string:
                escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _repair_json(text: str) -> str:
    """Attempt to fix common LLM JSON errors before json.loads.

    Handles: trailing commas before } or ], control characters in strings.
    """
    # Strip trailing commas before } or ] (common LLM mistake)
    repaired = re.sub(r',\s*([}\]])', r'\1', text)
    # Replace bare control characters (tabs, newlines inside strings break json.loads)
    # Only replace control chars that aren't \n or \r at the structural level
    # This is a best-effort repair
    return repaired


def _try_parse_json(candidate: str, context: str) -> Any | None:
    """Try json.loads, then try with repairs. Returns parsed result or None."""
    try:
        return json.loads(candidate)
    except json.JSONDecodeError as e:
        logger.debug("json.loads failed (%s) on %s candidate (%d chars): %s",
                     e.msg, context, len(candidate), candidate[:300])
    # Try with repairs
    repaired = _repair_json(candidate)
    if repaired != candidate:
        try:
            result = json.loads(repaired)
            logger.info("JSON parse succeeded after repair (%s)", context)
            return result
        except json.JSONDecodeError:
            pass
    return None


_ECHO_SHINGLE_WORDS = 6


def _normalize_for_echo(text: str) -> str:
    """Lowercase + strip punctuation + collapse whitespace for echo matching."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def _is_prompt_echo(content: str, normalized_prompts: list[str]) -> bool:
    """True when ``content`` shares a 6-word verbatim run with a prompt template.

    Facts shorter than the shingle length fall back to a whole-content
    substring check (catches short verbatim echoes like "Return ONLY valid
    JSON" without loosening the long-fact criterion).
    """
    norm = _normalize_for_echo(content)
    if not norm:
        return False
    words = norm.split()
    if len(words) < _ECHO_SHINGLE_WORDS:
        return any(norm in p for p in normalized_prompts)
    for i in range(len(words) - _ECHO_SHINGLE_WORDS + 1):
        shingle = " ".join(words[i : i + _ECHO_SHINGLE_WORDS])
        if any(shingle in p for p in normalized_prompts):
            return True
    return False


def drop_prompt_echo_facts(
    candidates: list,
    prompt_templates: tuple[str, ...] | list[str],
    source: str = "",
    transcript: str | None = None,
) -> list:
    """S2 (2026-07-02 MAB audit): drop candidate facts that echo the extraction
    prompt itself.

    When instruction-like input makes the extractor LLM misread its transcript
    as instructions, it regurgitates its own prompt as facts (observed: 11/11
    stored facts were verbatim summarizer-prompt echoes, 0 content facts).
    This is the deterministic backstop behind the <transcript> data/instruction
    boundary — it catches verbatim echoes; fully-paraphrased echoes are left to
    the boundary guard. Compares against the STATIC templates only (never the
    formatted prompt — that contains the transcript, and transcript-derived
    facts must not be dropped). Precision-first: a 6-word verbatim run is the
    drop criterion because false drops are permanent data loss.

    ``transcript`` allowlist (codex P2): a user-stated rule can legitimately
    mirror template wording ("return only valid JSON, no markdown..."). Real
    echoes come from the prompt, not the conversation — DB-verified: 0/528
    stored chunks contained the echoed phrases. So a prompt-matching fact that
    ALSO shares a verbatim run with the transcript is transcript-derived and
    kept.
    """
    normalized = [_normalize_for_echo(t) for t in prompt_templates if t]
    norm_transcript = [_normalize_for_echo(transcript)] if transcript else []
    kept = []
    for cand in candidates:
        content = cand.get("content", "") if isinstance(cand, dict) else ""
        if content and _is_prompt_echo(content, normalized):
            if norm_transcript and _is_prompt_echo(content, norm_transcript):
                kept.append(cand)  # present in the conversation itself
                continue
            logger.warning(
                "S2 echo guard (%s): dropped prompt-echo candidate fact: %.80s",
                source, content,
            )
            continue
        kept.append(cand)
    return kept


# Exact-day dates (temporal_exact_day_dates_enabled, under W): the one date-precision rule,
# shared by the summarizer's and the enumerative extractor's exact-day prompts. Plain text with no braces:
# the enumerative prompt goes through str.format.
EXACT_DAY_DATE_RULE = (
    "Dates are exact calendar days only. Give a date only when the text states a day "
    "(\"June 9, 2024\") or a relative day (\"yesterday\", \"last Tuesday\") that resolves "
    "against the conversation date (the episode start or observation date above), when one is given. "
    "A month, a year or a season is not a day: "
    "\"in March 2024\", \"since March 2024\", \"since 2018\", \"during March 2024\", "
    "\"early March 2024\" and \"sometime in March 2024\" get no event_date, no valid_from and "
    "no valid_to; keep the words in the fact text. Never turn a month or a year into its first "
    "or last day, and never use the conversation date as a start the text does not state. "
    "A day the text says already happened, written without a year (\"I moved on March 9\"), takes the conversation "
    "date's year, or the year before when that would put it after the conversation date. That year completes a "
    "day the text states, so \"never use the conversation date as a start\" does not forbid it. No date when "
    "there is no conversation date, when the text leaves the year unclear, when the day does not exist in that "
    "year (February 29 outside a leap year), or for a planned or future event written without a year. With the "
    "conversation on 2026-01-05, \"I moved to Porto on December 30\" gives valid_from 2025-12-30 and \"we met on "
    "January 3\" gives event_date 2026-01-03. "
    "This overrides any earlier instruction to give every dated event an event_date: "
    "with exact days, a lasting state that starts on a day is an open state: valid_from only, "
    "no valid_to and no event_date. \"From 2024-05-12 the office is in Bilbao\" and \"the office "
    "moved to Bilbao on 2024-05-12\" give valid_from 2024-05-12; \"the Salta office opened on "
    "2024-04-27\" gives valid_from 2024-04-27; \"since June 9, 2024\" gives valid_from 2024-06-09. "
    "A one-day event that does not last gets event_date only: \"we visited Bilbao on 2024-05-12\" "
    "gives event_date 2024-05-12. \"From November 4, 2024 until December 16, 2024\" is a closed "
    "span (valid_from 2024-11-04, valid_to 2024-12-16).\n"
)


def cap_candidate_facts(candidates: list, settings: Any) -> list:
    """Partition candidate_facts into dated/stable pools and apply per-pool caps.

    Single source of truth for the F075 dated/stable partition + the
    coverage-fix stable cap, shared by the summarizer (``_merge_summaries``) and
    both FactExtractor storage paths so the cap can never drift between them
    (the 2026-06-14 coverage fix raised the merge cap but the storage paths
    re-truncated to 5 — codex P1). Dated facts cap at
    ``candidate_facts_event_limit`` (default 30); stable (non-dated) facts cap at
    ``candidate_facts_stable_limit`` (default 15) when
    ``extraction_coverage_broadened`` is on, else the legacy 5. ``settings`` may
    be None (test ``__new__`` paths) — getattr defaults apply.

    097 flag W (``temporal_intervals_enabled``): a span or a state carries
    ``valid_from`` and no ``event_date``, and counts as dated too.
    """
    intervals = getattr(settings, "temporal_intervals_enabled", False) is True

    def _dated(c: object) -> bool:
        return isinstance(c, dict) and bool(c.get("event_date") or (intervals and c.get("valid_from")))

    dated = [c for c in candidates if _dated(c)]
    stable = [c for c in candidates if not _dated(c)]
    event_limit = getattr(settings, "candidate_facts_event_limit", 30)
    broadened = getattr(settings, "extraction_coverage_broadened", False)
    stable_limit = getattr(settings, "candidate_facts_stable_limit", 15) if broadened else 5
    return dated[:event_limit] + stable[:stable_limit]


OUTSIDE_CONTENT_SHADOW_EVENT = "outside_content_shadow"


async def log_outside_content_shadow(
    settings: Any, bus: EventBus | None, event: Event, *, extractor: str, facts: int, episode_id: str | None = None
) -> None:
    """Outside-content shadow: for a triggering ``event`` whose session read outside content (a
    non-empty ``outside_tools`` in its data), log one INFO line and emit one ``outside_content_shadow``
    event with ``facts``, the count that would be tagged. Only with NOUS_OUTSIDE_CONTENT_TAGGING_MODE
    shadow or on (a membership test, so a mock setting reads as off). Changes nothing stored. Never
    raises: a failed emit is logged."""
    tools = event.data.get("outside_tools")
    if not tools or getattr(settings, "outside_content_tagging_mode", "off") not in ("shadow", "on"):
        return
    logger.info(
        "outside-content shadow: %d facts would be tagged (%s, session %s, episode %s, tools %s)",
        facts, extractor, event.session_id or "?", episode_id or "-", ",".join(map(str, tools)),
    )
    if bus is None:
        return
    try:
        await bus.emit(Event(
            type=OUTSIDE_CONTENT_SHADOW_EVENT,
            agent_id=event.agent_id,
            session_id=event.session_id,
            data={"extractor": extractor, "episode_id": episode_id, "outside_tools": list(tools), "facts": facts},
            trace_id=event.trace_id,
            caused_by=event.event_id,
        ))
    except Exception:  # noqa: BLE001 -- a shadow record must not fail extraction
        logger.warning("outside-content shadow: event not emitted for session %s", event.session_id or "?")


def parse_llm_json(text: str) -> Any:
    """Parse JSON from LLM response, handling markdown fences and preamble.

    Tries direct parse first, then strips markdown fences (including
    unclosed fences), then extracts the first JSON object/array from
    surrounding text using string-aware brace matching.

    Always prefers dict ({}) over array ([]) results when both are possible.

    Raises json.JSONDecodeError if no valid JSON found.
    """
    # Try direct parse first
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        logger.debug("Direct JSON parse failed, attempting extraction from: %s",
                      text[:200])

    # Try direct parse with repairs
    repaired = _repair_json(text)
    if repaired != text:
        try:
            result = json.loads(repaired)
            logger.info("Direct JSON parse succeeded after repair")
            return result
        except json.JSONDecodeError:
            pass

    # Strip markdown fences: ```json ... ``` or ``` ... ```
    # Also handles unclosed fences (LLM stopped without closing ```)
    _, fence, rest = text.partition("```")
    if fence:
        extracted = rest.partition(fence)[0].removeprefix("json").strip()
        result = _try_parse_json(extracted, "fence-stripped")
        if result is not None:
            logger.info("JSON extraction succeeded via markdown fence stripping")
            return result

        # The fence body may have trailing text; try brace extraction on it
        # Always try {} first, then [] — prefer dict over array
        dict_candidate = _extract_braces(extracted, "{", "}")
        if dict_candidate:
            result = _try_parse_json(dict_candidate, "fence+brace {}")
            if result is not None:
                logger.info("JSON extraction succeeded via fence + brace-matching ({...})")
                return result
            logger.warning(
                "fence+brace {} extraction found candidate (%d chars) but "
                "json.loads failed even after repair. Candidate: %s",
                len(dict_candidate), dict_candidate[:500],
            )

        list_candidate = _extract_braces(extracted, "[", "]")
        if list_candidate:
            result = _try_parse_json(list_candidate, "fence+brace []")
            if result is not None:
                if dict_candidate:
                    # We had a dict candidate but it failed — log diagnostic
                    logger.warning(
                        "JSON extraction fell back to array ([...]) because dict "
                        "extraction failed. This may indicate malformed JSON in "
                        "the LLM response. Full fence content (%d chars): %s",
                        len(extracted), extracted[:1000],
                    )
                logger.info("JSON extraction succeeded via fence + brace-matching ([...])")
                return result

    # Extract first JSON object or array from surrounding text
    # Always try {} first to prefer dict results
    dict_candidate = _extract_braces(text, "{", "}")
    if dict_candidate:
        result = _try_parse_json(dict_candidate, "raw-brace {}")
        if result is not None:
            logger.info("JSON extraction succeeded via brace-matching ({...})")
            return result
        logger.warning(
            "raw-brace {} extraction found candidate (%d chars) but json.loads "
            "failed even after repair. Candidate: %s",
            len(dict_candidate), dict_candidate[:500],
        )

    list_candidate = _extract_braces(text, "[", "]")
    if list_candidate:
        result = _try_parse_json(list_candidate, "raw-brace []")
        if result is not None:
            if dict_candidate:
                logger.warning(
                    "JSON extraction fell back to array ([...]) because dict "
                    "extraction failed. Full text (%d chars): %s",
                    len(text), text[:1000],
                )
            logger.info("JSON extraction succeeded via brace-matching ([...])")
            return result

    logger.warning("No valid JSON found in LLM response (%d chars): %s", len(text), text[:1000])
    raise json.JSONDecodeError("No JSON object found in response", text, 0)


