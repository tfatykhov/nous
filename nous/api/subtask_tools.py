"""F061: submit_final_report tool — terminal contract for hardened subtasks.

The hardened subtask executor injects this tool into the toolset for one
run only (NEVER via ``ToolDispatcher.register`` — that would leak it into
chat sessions on a worker crash). The runner detects a successful
``tool_use(name="submit_final_report")`` block and short-circuits the loop.

Lock-on-first semantics
-----------------------
A model that calls ``submit_final_report`` twice in one turn (e.g., trying
to "correct" itself) MUST NOT overwrite the first valid payload. The first
call wins; the executor returns an error string for any subsequent call so
the model sees the lockout and won't try a third time.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from nous.api.strict_schema import report_format

logger = logging.getLogger(__name__)


SUBMIT_FINAL_REPORT_SCHEMA: dict[str, Any] = {
    "name": "submit_final_report",
    "description": (
        "Submit your final, complete report for this subtask. You MUST call "
        "this tool exactly once when you are done. Do not produce a final "
        "text-only response — the parent agent receives ONLY this tool's "
        "payload."
    ),
    "input_schema": {
        "type": "object",
        "required": ["summary"],
        "properties": {
            "summary": {
                "type": "string",
                "minLength": 50,
                "description": (
                    "1-3 paragraph synthesis of what you did and what the "
                    "answer is. Must be self-contained — the parent will "
                    "read this without seeing your tool calls."
                ),
            },
            "findings": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Key facts, numbers, or sub-conclusions discovered.",
                "default": [],
            },
            "next_actions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Recommended next actions, if any.",
                "default": [],
            },
            "confidence": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "description": (
                    "Your confidence (0.0-1.0) that the summary is correct "
                    "and addresses the task. Strongly preferred — please "
                    "always supply a real estimate. Optional only so that "
                    "omitting it cannot discard an otherwise complete "
                    "report; when omitted it defaults to 0.5 and the report "
                    "is flagged as having no self-reported confidence."
                ),
                "default": 0.5,
            },
            "evidence_refs": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Lightweight references — fact UUIDs, decision IDs, or "
                    "external sources. DO NOT dump full content here."
                ),
                "default": [],
            },
            "incomplete": {
                "type": "boolean",
                "description": (
                    "Set true ONLY if you genuinely cannot complete the task "
                    "(missing tools, missing info, blocked by external system). "
                    "Otherwise false."
                ),
                "default": False,
            },
            "blocked_tool": {
                "type": "string",
                "description": "Only for incomplete work needing permission. Name the unavailable tool. "
                "Describe remaining work in next_actions. This does not grant permission.",
            },
            "blocked_reason": {
                "type": "string",
                "description": (
                    "If incomplete=true, the specific reason. Required when "
                    "incomplete=true; ignored otherwise."
                ),
                "default": "",
            },
        },
        "additionalProperties": False,
    },
}


class SubtaskReportCollector:
    """Captures the FIRST submit_final_report payload of one subtask run.

    Lock-on-first protects against double-submission overwriting a valid
    payload (per F061 spec review P1 finding). Resettable across attempts
    in the retry loop.
    """

    __slots__ = ("_payload", "_submission_count")

    def __init__(self) -> None:
        self._payload: dict[str, Any] | None = None
        self._submission_count: int = 0

    def reset(self) -> None:
        """Clear state for a new attempt in the retry loop."""
        self._payload = None
        self._submission_count = 0

    def set(self, payload: dict[str, Any]) -> bool:
        """Lock-on-first. Returns True if accepted; False if rejected."""
        self._submission_count += 1
        if self._payload is not None:
            logger.warning(
                "submit_final_report called %d times; ignoring duplicate "
                "(first payload locked).",
                self._submission_count,
            )
            return False
        self._payload = payload
        return True

    def get(self) -> dict[str, Any] | None:
        return self._payload

    def is_set(self) -> bool:
        return self._payload is not None

    @property
    def submission_count(self) -> int:
        return self._submission_count


def build_typed_report_schema(field: str, typed: dict[str, Any]) -> dict[str, Any]:
    """The report tool of a run that answers in a typed field (a team review role's ``review``, a job check's
    ``payload``): strict, so the API holds its input to the schema, with a summary and ``field``, of the schema
    ``typed``, and no other field: a finding put in the report's own lists would be lost. Strict takes no lengths:
    ``validate_report`` still checks the summary's."""
    least = SUBMIT_FINAL_REPORT_SCHEMA["input_schema"]["properties"]["summary"]["minLength"]
    said = (
        f"Two or three plain sentences, at least {least} characters, on what `{field}` says. Only `{field}` counts: "
        "nothing that is said here alone is acted on."
    )
    properties = {"summary": {"type": "string", "description": said}, field: typed}
    shape = report_format({"type": "object", "properties": properties, "required": list(properties)})
    if shape is None:
        raise ValueError(f"the {field} schema cannot be a strict tool's")
    return {**SUBMIT_FINAL_REPORT_SCHEMA, "strict": True, "input_schema": shape["schema"]}


def build_submit_final_report_schema(payload_property_enabled: bool) -> dict[str, Any]:
    """Return a copy of SUBMIT_FINAL_REPORT_SCHEMA with the optional F062
    ``payload`` property conditionally injected.

    When ``payload_property_enabled`` is False (default — pre-F062-flag-flip,
    or any subtask whose row has ``payload_schema=NULL``), the schema is
    returned byte-identical to the legacy F061 schema; ``additionalProperties:
    False`` then rejects any stray ``payload`` key the model might emit (a
    deliberately fail-closed contract — see implementation plan §3 Commit B).

    When True, an optional ``payload`` property is added with a permissive
    type list matching JSON Schema's draft-2020-12 ``type`` semantics
    (object/array/string/number/boolean/null). The post-execution
    ``jsonschema.validate`` step in execute_hardened enforces the caller's
    actual schema; this property only opens the gate so the field can be
    transported through the tool-use round trip.
    """
    import copy
    schema = copy.deepcopy(SUBMIT_FINAL_REPORT_SCHEMA)
    if payload_property_enabled:
        schema["input_schema"]["properties"]["payload"] = {
            "type": ["object", "array", "string", "number", "boolean", "null"],
            "description": (
                "F062: schema-typed result payload. Required when the spawning "
                "tool supplied a payload_schema (in which case the payload "
                "MUST validate against that schema); ignored otherwise."
            ),
        }
    return schema


def make_submit_final_report_executor(
    collector: SubtaskReportCollector,
    check: Callable[[dict[str, Any]], Awaitable[str | None]] | None = None,
) -> Callable[..., Awaitable[tuple[str, bool]]]:
    """Build an async executor matching ToolDispatcher's contract.

    Returns ``(result_text: str, is_error: bool)`` where ``is_error`` is True
    on duplicate-submission, or when ``check`` (a review role's run:
    ``review_runs.report_problem``) refuses the report before it is locked.
    The runner sees the successful first call as ``tool_use`` content and
    short-circuits the loop.
    """

    async def _executor(**kwargs: Any) -> tuple[str, bool]:
        if check is not None and not collector.is_set() and (problem := await check(kwargs)) is not None:
            return (f"ERROR: the report was not taken: {problem}. Send it again once that is done.", True)
        accepted = collector.set(kwargs)
        if accepted:
            return ("Report received. Subtask will terminate.", False)
        return (
            "ERROR: submit_final_report has already been called for this "
            "subtask. Do not call it again. The first payload is locked.",
            True,
        )

    return _executor
