"""Agent runner -- executes conversational turns via Anthropic API.

Wires CognitiveLayer.pre_turn() and post_turn() around
Anthropic API calls (via pluggable backend: SDK or httpx).
Manages the tool use loop internally.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import itertools
import json
import logging
import time
import unicodedata
import weakref
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple
from uuid import UUID, uuid4

from nous import team_task, worker_options
from nous.api import attachment_store, thinking_prefix, tool_loading, tool_policy
from nous.api.anthropic_client import (
    AnthropicClient,
    StreamEvent,
    _parse_sse_event,  # noqa: F401 — re-exported for backward compat (tests)
    create_client,
)
from nous.api.attachments import (
    MAX_TOTAL_TEXT_FILE_SIZE,
    build_content_blocks,
    compact_message_for_history,
    sanitize_blocks_for_storage,
    validate_attachment,
)
from nous.api.builtin_tools import ABSENT, bash_waits, drop_write_fence, register_write_fence
from nous.api.cache_optimizer import CacheBreakDetector
from nous.api.cache_optimizer import _hash as cache_hash
from nous.api.call_outcome import ArtifactAccess, CallOutcome, ReceivedCall, TelegramDelivery
from nous.api.chat_steps import failure_code
from nous.api.compaction import SUMMARY_MESSAGE_PREFIX, ConversationCompactor
from nous.api.compensation import release_write_path_lock_after, write_path_lock, write_path_lock_is
from nous.api.execution_context import (
    FOREGROUND_KINDS,
    ChatDelivery,
    DeliveryRefused,
    ExecutionContext,
    MailTurn,
    OutsideMark,
    TurnModel,
    is_background_session,
    resolve_context,
)
from nous.api.idempotency import idempotency_key
from nous.api.model_caps import checks_thinking_prefix, is_legacy_haiku, runner_effort
from nous.api.models import (  # noqa: F401 — re-exported for backward compat
    ApiResponse,
    Attachment,
    Conversation,
    Message,
)
from nous.api.next_steps import NextSteps
from nous.api.preamble import CLAUDE_CODE_PREAMBLE
from nous.api.session_referent import ChannelLastReply
from nous.api.smart_compress import add_cache_key, smart_compress
from nous.api.status_line import STATUS_LINE_KINDS, render_status_line, with_tail_note
from nous.api.strict_schema import report_format
from nous.api.tool_classes import BOX_TOOLS, MEMBER_ONLY_TOOLS, SANDBOX_SERVICE_PREFIX, google_tool, refuse_denylist
from nous.api.tool_data import as_tool_data
from nous.api.tool_record import recorded
from nous.autonomy import tool_guard
from nous.brain.brain import Brain
from nous.brain.continuation import INTENT_SESSION_PREFIX
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.brain.intentions import enabled as intentions_enabled
from nous.cognitive.action_gate import ActionGate
from nous.cognitive.claim_verifier import (
    ClaimVerifier,
    Evidence,
    IntentTracker,
    VerificationResult,
    ledger_evidence,
)
from nous.cognitive.execution_ledger import (
    ExecutionLedger,
    bash_exit_code,
    classify_side_effect,
    evidence_args,
    is_shell_call,
    redact_error_text,
)
from nous.cognitive.layer import CognitiveLayer
from nous.cognitive.ledger_store import (
    DuplicateSend,
    HeldKey,
    LedgerStore,
    LedgerWriteError,
    redact_output,
    redact_structure,
)
from nous.cognitive.promise_gate import PromiseGate
from nous.cognitive.schemas import ToolResult, TurnContext, TurnResult
from nous.config import Settings, owner_sends_on
from nous.handlers import KNOWN_TO_REJECT_FORCED_TOOL_CHOICE
from nous.heart.chat_transcript import (
    FAILED_REPLY,
    MAIL_REPLY,
    PRESSED_STEP_END,
    PRESSED_STEP_GATE,
    ChatTurn,
    owner_words,
    pressed_step,
    whole_reply,
)
from nous.heart.entity_profile import use_mode as entity_profile_use_mode
from nous.heart.heart import Heart
from nous.heart.schemas import FactInput
from nous.llm.capabilities import portable
from nous.observability.context_logger import HEARTBEAT_CALL_TYPE
from nous.observability.model_calls import (
    CallContext,
    ContextStats,
    analyze_sections,
    context_kwargs,
    current_fallback,
    goal_scope,
    model_call_context,
    payload_preamble,
    system_sections,
)
from nous.observability.tool_calls import (
    ToolCallRecord,
    ToolCallRecorder,
    TurnRecord,
    add_reason_field,
    own_reason_tools,
    split_reason,
    work_kind_for,
)
from nous.resource_link_privacy import diagnostic_copy, resource_link_scope
from nous.runtime_config import RuntimeConfig
from nous.storage.models import OwnerUpdate
from nous.tool_names import CHANGED_TOOLS, canonical_tool_names
from nous.worker_options import FINAL_REPORT

logger = logging.getLogger(__name__)
# A strict tool call or JSON output that never matched its schema (models later than Claude 5.5).
SCHEMA_ENFORCEMENT_FAILED = "schema_enforcement_failed"


def _summed_usage(first: dict[str, Any] | None, second: dict[str, Any] | None) -> dict[str, Any]:
    """The usage of two replies: counts added, anything else (``cache_creation``, ``service_tier``) the second's."""
    first, second = first or {}, second or {}
    counts = {k: v + (second.get(k) or 0) for k, v in first.items() if isinstance(v, int)}
    return {**first, **second, **counts}


# F120: a fault in the tool-loading record is logged once per process; the call goes on as it is.
_tool_loading_fault_logged = False
# F120 On: each kind of fallback of a turn's tool window ("refused", "fault") is logged once per process.
_tool_window_logged: set[str] = set()


def _http_status(exc: BaseException) -> int | None:
    """The HTTP status the API answered a failed call with: the SDK's error carries it, and the client raises its own
    error from that one. None when there was no answer."""
    for error in (exc, exc.__cause__):
        status = getattr(error, "status_code", None)
        if isinstance(status, int):
            return status
    return None


# F113 Phase A (shadow): the regex check of a validated subtask report (``log_report_claim_check``). The task
# scorer does not read this type; ``f026_claim_verification`` is the per-turn check it counts.
REPORT_CLAIM_CHECK_EVENT = "subtask_report_claim_check"


@dataclass(frozen=True)
class Refusal:
    """A call the harness would not execute: the tool error the model sees
    and the durable-ledger code (a ``ledger_store.REFUSAL_CODES`` entry)."""

    text: str
    code: str


def _no_cancelled_roots(_root_id: UUID) -> bool:
    """The default view of cancelled roots: none. Installed until ``set_cancelled_roots`` (F099 2e) replaces it,
    so a deployment with continuation off pays one attribute read and one call per lineage tool call."""
    return False


def _no_goal_lift(_ctx: ExecutionContext, _tool_name: str) -> bool:
    """The default per-goal tool grant: none (F115). Installed until ``set_goal_lift`` replaces it."""
    return False


def _no_goal_note_use(_ctx: ExecutionContext, _tool_name: str) -> None:
    """The default first-use hook of a per-goal tool grant: nothing to note."""
    return None


def _no_goal_commands(_ctx: ExecutionContext) -> None:
    """The default commands hook: no turn's goal may run any command. Installed until ``set_goal_commands``
    replaces it."""
    return None


_COMMAND_HEAD_CHARS = 300


def _command_head(command: object) -> str:
    """A refused lineage bash command as its policy-violation event keeps it: redacted as the ledger redacts an
    error text, THEN clipped to _COMMAND_HEAD_CHARS (a secret cut first could be too short for the pattern that
    recognizes it). Not a string: empty."""
    return redact_error_text(command)[:_COMMAND_HEAD_CHARS] if isinstance(command, str) else ""


# 012.2: a subtask may not delegate (no-nesting rule). F062: spawn_sync has identical
# inline-blocking semantics to spawn_task(await_result=True) and competes for the same
# worker pool; without exclusion a hardened subtask could call it recursively and
# starve the pool or create a circular wait between subtask sessions.
_SUBTASK_EXCLUDED_TOOLS = frozenset({"spawn_task", "schedule_task", "spawn_sync"})

# F111: the promise gate's whole run (detection, the ledger rows, the gate log row) is bounded by this; a slower
# database fails it open rather than hold the stream's "done" event.
PROMISE_GATE_TIMEOUT_SECONDS = 2.0
# F111: at most this many gate writes at once, across the runner and its forks (the pool has 15 connections).
PROMISE_GATE_MAX_CONCURRENT = 4

# F099: only these extra_tools end the loop on success. submit_final_report (F061) and
# resolve_intention (a continuation's decision) mean "I am done"; every other extra tool
# (propose_action) returns its result to the model like a registered tool.
TERMINAL_EXTRA_TOOLS: frozenset[str] = frozenset({"submit_final_report", "resolve_intention"})

# The closing call of a team's run (_tool_loop): what it is told, and what its other calls are refused by.
CLOSING_REPORT_NOTE = (
    "This is the last call of this task. Send your final report now with submit_final_report: what you found, each "
    "claim with its source, and what is left. Any other call does not run."
)
CAP_WARNING_NOTE = (
    "80% of this task's tokens are used. Write your state to a file (STATUS.md) and keep it "
    "with box_keep if you work in the sandbox. Record work done, files and what is open. Report partial if needed."
)
# What a team's run is told, once, when it ends its turn with words and no report (_tool_loop): only the tool delivers.
TEXT_END_NOTE = (
    "Your report was not sent: text alone is not delivered. Send it with submit_final_report now, or read on first if "
    "you need to."
)
# What it is told when it ends with words a second time: its last request asks for the report as JSON, no tool runs.
REPORT_AS_JSON_NOTE = "Your report was still not sent. Give it now as JSON; nothing else runs."
TASK_CAP = "task_cap"


def _close_status(is_error: bool, uncertain: bool) -> str:
    """The durable status of a dispatched call (harness Phase 2b): an error
    whose effect may still have happened -- a tool timeout, a connection lost
    mid-send, a partial recipient refusal -- is 'unknown', which holds an
    idempotency key; only a definite failure is 'error', which frees it."""
    if is_error and uncertain:
        return "unknown"
    return "error" if is_error else "success"


# Images one turn may carry in its tool results. Each is sent again with every later model call of the turn, so
# the count bounds a request's size and cost; a result's images past it stay words.
IMAGES_PER_TURN = 12


def billed_input(usage: dict[str, Any]) -> int:
    """The input tokens of one reply as a run counts them: uncached input plus what was written to the prompt cache
    (billed above input). What is read from the cache is not counted: it is in the model-call log."""
    return (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0)


def _utf8_size(value: Any) -> int:
    """The UTF-8 bytes of ``value`` as JSON: no fewer than the tokens it takes (a token is at least a byte)."""
    return len(json.dumps(value, ensure_ascii=False, default=str).encode())


def _show_tool_facts(
    model: TurnModel, results: list[dict], candidates: dict[int, list[tuple[str, str]]]
) -> None:
    """Publish only delivered facts, after the entire batch (including compression)."""
    for i, rows in candidates.items():
        result = results[i]
        if result.get("is_error"):
            continue
        content = result["content"]
        if isinstance(content, list):
            content = "\n".join(block.get("text", "") for block in content)
        model.shown_facts.extend((key, body, True) for key, body in rows if body and body in content)


def _result_content(text: str, images: list[dict] | None, sent: int) -> tuple[str | list[dict], int]:
    """A tool result's ``content`` and how many images it carries: ``text`` alone (a string, as ever), or the text
    and the images the turn still has room for (``sent`` are already in it), with a line for those left out."""
    if not images:
        return text, 0
    room = max(IMAGES_PER_TURN - sent, 0)
    if len(images) > room:
        left = len(images) - room
        text = f"{text}\n[{left} image{'s' if left != 1 else ''} left out: a turn carries at most {IMAGES_PER_TURN}]"
        images = images[:room]
    if not images:
        return text, 0
    return [{"type": "text", "text": text}, *images], len(images)


def _carries_image(content: Any) -> bool:
    """Whether a message's content holds an image block, at the top or inside a tool result."""
    if isinstance(content, list):
        return any(_carries_image(item) for item in content)
    if isinstance(content, dict):
        return content.get("type") == "image" or _carries_image(content.get("content"))
    return False


def _ledger_output(ctx, name, text):
    return "" if ctx.mail.private_call(name) else diagnostic_copy(text)


def _step_input(ctx, name, args):
    if name == "read_email":
        # Steps uses only this marker to exclude the reply from extraction after a restart.
        return {"action": "read"} if args.get("action") == "read" else {}
    return {} if ctx.mail.private_call(name) else args


def _record_action(ctx, ledger, name, args, text, status):
    if name == "read_email":
        args = {}  # the ledger extracts the safe header preview from the response
    elif ctx.mail.private_call(name):
        args, text = {}, ""
    ledger.record(name, args, text, status)


def _with_alias_note(note: str | None, text: str) -> str:
    """A tool result whose first line is the alias note, when the model called a tool by an old name
    (``AgentRunner._resolve_alias``). Added ahead of any ``[input repaired]`` or harness prefix."""
    return f"{note}\n{text}" if note else text


@dataclass(frozen=True)
class Suppressed:
    """A keyed send the harness did not dispatch (harness Phase 2b): a repeat
    of a send whose key is held, or a send refused because the ledger could
    not rule a duplicate out. ``is_error`` False means "already sent"."""

    text: str
    is_error: bool


class Dispatched(NamedTuple):
    """What ``AgentRunner._dispatch_with_ledger`` came to: the call's text and whether it is an error, the
    suppression that stood in for a keyed send the ledger already held (None when the call ran), the
    idempotency key it ran under (None for an unkeyed tool), and the durable ledger row of the call (None when
    none was opened)."""

    text: str
    is_error: bool
    suppressed: Suppressed | None
    send_key: str | None
    ledger_entry_id: UUID | None
    images: list[dict] | None = None  # the image blocks of the call's result (``CallOutcome.images``)
    usage: dict[str, int] | None = None  # a model call the tool made itself (``CallOutcome.usage``)
    watch: Any = None
    facts: list[tuple[str, str]] | None = None


class SingleCall(NamedTuple):
    """The result of ``AgentRunner.execute_single_call`` (F099 2d)."""

    text: str
    is_error: bool
    send_key: str | None


MAX_CONVERSATIONS = 100
MAX_HISTORY_MESSAGES = 20

# Harness Phase 2.8: how long a write_file waits for its path's lock before
# the call is refused. A legitimate holder (a snapshot insert, one file write,
# a ledger close) is done in well under a second; a lock held this long is
# pinned by a write whose thread never returned.
_WRITE_LOCK_WAIT_SECONDS = 30.0

# F036: the most sessions whose cache break detectors a runner keeps; the least recently used goes first.
_CACHE_BREAK_SESSIONS = 256

# Re-export StreamEvent for backward compatibility
__all__ = ["AgentRunner", "StreamEvent", "FRAME_TOOLS"]

# Frame types where record_decision is expected
_REQUIRED_DECISION_FRAMES = frozenset({"decision"})
_OPTIONAL_DECISION_FRAMES = frozenset({"task", "debug"})


# F071: per-turn exclusion set for cross-context dedup. Set by AgentRunner
# before the tool loop, read by the recall_deep tool closure, reset in
# `finally`. ContextVar guarantees per-asyncio-Task isolation so concurrent
# turns never share state.
CURRENT_TURN_EXCLUDE_IDS: ContextVar[dict[str, set[str]] | None] = ContextVar(
    "CURRENT_TURN_EXCLUDE_IDS",
    default=None,
)

# F091 NOTE: turn correlation is threaded EXPLICITLY through
# ToolDispatcher.dispatch(turn_number=...), deliberately NOT via a ContextVar.
# A contextvar was tried and was inert on the streaming path: stream_chat is an
# async generator whose every resume runs in a fresh copied context (see the
# KNOWN LIMITATION comment further down), so a value set inside it is invisible
# to any tool dispatched after the first yielded event — and a tool call always
# yields tool_start before dispatch. Explicit threading works on both paths.

# F108: what a turn's model calls are for, by the kind of turn (ExecutionContext.kind). The model-call rows are
# labelled with it, so the same rule as F091 applies: the runner passes it with each call (``_call_context``).
_PURPOSE_BY_KIND: dict[str, str] = {
    "interactive": "chat",
    "agent_action": "chat",
    "mcp": "mcp",
    "subtask": "subtask",
    "dag_node": "subtask",
    "scheduled": "subtask",
    "heartbeat_triage": "heartbeat",
    "heartbeat_check": "background_check",
    "heartbeat_callback": "background_check",
    "background": "background_check",
    "dag_summary": "dag_summary",
    "continuation": "continuation",
}

# F108: how long closing a stream the runner abandoned may take (``_stream_with_keepalive``), so a client stream
# whose close hangs cannot hold up the turn or shutdown.
_STREAM_CLOSE_TIMEOUT_SECONDS = 2.0


def purpose_for_context(ctx_kind: str, forked: bool) -> str:
    """F108: the purpose of a model call made in a turn of ``ctx_kind`` (``model_calls.PURPOSES``).

    A kind with no mapping (an ExecutionContext kind added later, or ``approved_action``, which calls no model) is
    ``unlabelled``, so it shows on the dashboard instead of passing for another kind. ``forked``: the runner is a
    fork, which serves the heartbeat and has nobody in the loop, so a chat kind there is ``unlabelled`` too."""
    purpose = _PURPOSE_BY_KIND.get(ctx_kind, "unlabelled")
    if forked and purpose == "chat":
        return "unlabelled"
    return purpose


def _trace_id_of(turn_context: Any) -> str | None:
    """F108: the turn's trace id (``TurnContext.trace_id``), or None. Only a string reaches a row, so a mock turn
    context's attribute never does (post_turn reads it the same way)."""
    trace_id = getattr(turn_context, "trace_id", None)
    return trace_id if isinstance(trace_id, str) else None


async def _close_stream(stream: Any) -> None:
    """F108: close a stream generator the runner stops reading, now: an ``async for`` that is left early does not
    close its iterator, and the client records the call when its stream's body exits. Bounded, and a fault in the
    close is not the turn's: logged, never raised. A cancellation still propagates."""
    aclose = getattr(stream, "aclose", None)
    if aclose is None:
        return
    try:
        await asyncio.wait_for(aclose(), _STREAM_CLOSE_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("F108: closing the model stream failed (%s)", type(exc).__name__)


def _build_exclude_ids(
    settings: Settings,
    turn_context: TurnContext | None,
) -> dict[str, set[str]] | None:
    """F071: pack TurnContext recalled IDs into a type-keyed dict for
    recall_deep dedup.

    Returns None when the feature flag is off or no turn_context is
    available, so the pipeline's `if exclude_ids:` short-circuit fires
    and run_recall_pipeline output stays byte-identical with pre-F071
    behavior. ``getattr(..., False)`` keeps tests that mock Settings
    from having to populate the new field.
    """
    if not getattr(settings, "recall_exclude_context_ids", False):
        return None
    if turn_context is None:
        return None
    return {
        "fact": set(turn_context.recalled_fact_ids or []),
        "decision": set(turn_context.recalled_decision_ids or []),
        "episode": set(turn_context.recalled_episode_ids or []),
        "procedure": set(turn_context.recalled_procedure_ids or []),
    }


# Frame-gated tool access (D5)
FRAME_TOOLS: dict[str, list[str]] = {
    "conversation": [
        "record_decision",
        "commit",  # F111: every frame may record an obligation
        "commitment_close",  # F111: and close one
        "resolve_decisions",
        "list_decisions",
        "learn_fact",
        "learn_skill",
        "recall_deep",
        "get_procedure",
        "create_censor",
        "bash",
        "read_file",
        "write_file",
        "web_search",
        "web_fetch",
        "browser_task",  # F100; registered only when NOUS_BROWSER_TASK_ENABLED
        "cache_retrieve",
        "read_email",
        "db_query",  # registered only with NOUS_READER_DB_PASSWORD
        "spawn_task",
        "spawn_sync",
        "schedule_task",
        "list_tasks",
        "cancel_task",
        "run_python",
        "send_file",
        "send_email",
        "heartbeat_check_create",
        "heartbeat_check_manage",
        "dag_create",
        "dag_manage",
        "ingest_document",
        "push_surface",
        "compose_surface",
        "publish_page",
    ],
    "question": [
        "recall_deep",
        "get_procedure",
        "bash",
        "read_file",
        "write_file",
        "record_decision",
        "commit",  # F111: every frame may record an obligation
        "commitment_close",  # F111: and close one
        "resolve_decisions",
        "list_decisions",
        "learn_fact",
        "learn_skill",
        "create_censor",
        "web_search",
        "web_fetch",
        "cache_retrieve",
        "read_email",
        "db_query",  # registered only with NOUS_READER_DB_PASSWORD
        "list_tasks",
        "cancel_task",
        "run_python",
        "dag_manage",
        "ingest_document",
    ],
    "decision": [
        "record_decision",
        "commit",  # F111: every frame may record an obligation
        "commitment_close",  # F111: and close one
        "resolve_decisions",
        "list_decisions",
        "recall_deep",
        "get_procedure",
        "create_censor",
        "bash",
        "read_file",
        "web_search",
        "web_fetch",
        "cache_retrieve",
        "read_email",
        "db_query",  # registered only with NOUS_READER_DB_PASSWORD
        "list_tasks",
        "cancel_task",
        "dag_manage",
        "push_surface",
        "compose_surface",
        "publish_page",
    ],
    "creative": [
        "learn_fact",
        "commit",  # F111
        "commitment_close",  # F111: and close one
        "recall_deep",
        "get_procedure",
        "write_file",
        "web_search",
        "cache_retrieve",
    ],
    "task": ["*"],  # All tools
    "debug": [
        "record_decision",
        "commit",  # F111: every frame may record an obligation
        "commitment_close",  # F111: and close one
        "recall_deep",
        "get_procedure",
        "bash",
        "read_file",
        "learn_fact",
        "web_search",
        "web_fetch",
        "cache_retrieve",
        "read_email",
        "db_query",  # registered only with NOUS_READER_DB_PASSWORD
        "spawn_task",
        "spawn_sync",
        "schedule_task",
        "list_tasks",
        "cancel_task",
        "run_python",
        "send_file",
        "send_email",
        "heartbeat_check_create",
        "heartbeat_check_manage",
        "dag_create",
        "dag_manage",
        "ingest_document",
        "push_surface",
        "compose_surface",
        "publish_page",
    ],
    "initiation": ["store_identity", "complete_initiation"],
}


class DispatchOutcome(NamedTuple):
    """Final item yielded by AgentRunner._dispatch_with_keepalive."""

    result_text: str
    is_error: bool
    timed_out: bool


class AgentRunner:
    """Runs conversational turns with cognitive layer hooks.

    Uses direct httpx calls to the Anthropic Messages API with
    an internal tool dispatch loop.
    """

    REFLECTION_PROMPT = (
        "Review this conversation. Summarize briefly:\n"
        "1. What was the main task?\n"
        "2. What went well?\n"
        "3. What should be done differently?\n"
        '4. List any new facts learned as "learned: <fact>" lines (one per line).'
    )

    def __init__(
        self,
        cognitive: CognitiveLayer,
        brain: Brain,
        heart: Heart,
        settings: Settings,
    ) -> None:
        self._cognitive = cognitive
        self._brain = brain
        self._heart = heart
        self._settings = settings
        self._conversations: OrderedDict[str, Conversation] = OrderedDict()
        # F110: each channel's last interactive reply, read on a new session's first turn (in process only).
        self._channel_last_reply = ChannelLastReply(
            max_age_s=settings.session_referent_max_age_hours * 3600,
            max_chars=settings.session_referent_max_chars,
        )
        self._api: AnthropicClient | None = None
        self._api_shared: bool = False  # True if client was externally provided
        self._dispatcher: Any | None = None  # ToolDispatcher, set via set_dispatcher()
        # F064.1: DAGStore reference for fire-and-forget activity pings.
        # Late-bound via set_dag_store() because DAGStore is built later in
        # main.py wiring and not every consumer (chat session, tests) needs
        # it. None disables pings — _ping_dag_node_activity short-circuits.
        self._dag_store: Any | None = None

        # Compaction (Spec 008.1)
        self._compactor: ConversationCompactor | None = None
        if settings.tool_pruning_enabled or settings.compaction_enabled:
            self._compactor = ConversationCompactor(
                settings=settings,
                # F059 guard verdicts persist to nous_system.events so
                # log rotation doesn't lose data we need to TP/FP-audit
                # before flipping the destructive fallback flag. Mirrors
                # F026 fire-and-forget pattern.
                event_logger=self._log_compaction_guard,
            )
        self._compaction_locks: dict[str, asyncio.Lock] = {}

        # Per-session lock serializing run_turn / stream_chat against
        # end_conversation. Prevents the race where the idle-close path
        # mutates session state (cognitive.end_session pops _active_episodes
        # at layer.py:1519-1520, runner pops _conversations) while a fresh
        # run_turn coroutine has interleaved during one of cognitive's
        # internal awaits. abort_if was only a point-in-time check; the
        # lock makes the mutation block ACTUALLY exclusive.
        # Weak: a lock lives as long as a turn or a close holds it or waits for it, so a turn that waits while its
        # session ends and one that arrives after it still share one lock.
        self._session_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

        # F035.4: Context visibility
        self._context_logger: Any | None = None
        self._current_session_id: str = "unknown"
        self._current_turn_number: int = 0
        self._current_frame_id: str = "unknown"
        self._current_call_type: str = "chat"
        self._fork_call_type: str | None = None  # set by fork(): every call of a fork logs under it
        self._is_fork = False  # F108: set by fork() (purpose_for_context)
        self._last_context_entry_id: str | None = None
        # F108: one record per tool call the model asked for (set_tool_call_recorder); None records nothing.
        self._tool_call_recorder: ToolCallRecorder | None = None
        # F111: the turn-close promise gate (set_promise_gate); None: no gate, no rows.
        self._promise_gate: PromiseGate | None = None
        self._promise_gate_tasks: set[asyncio.Task] = set()  # F111: gate work in flight (drained by close)
        # F111 PR B1: the stage-2 scheduler (drained by the root runner's close) and the overdue watcher (its
        # dead-man line on live chat replies). None: not enabled.
        self._promise_classifier: Any = None
        self._commitment_watcher: Any = None
        # F111: the gate's concurrent database writes, shared with the forks (each write holds a pooled connection).
        self._promise_gate_slots = asyncio.Semaphore(PROMISE_GATE_MAX_CONCURRENT)

        # F026: Execution Integrity
        self._ledgers: dict[str, ExecutionLedger] = {}
        # Harness Phase 1b: durable ledger for side-effecting calls, and a
        # strong-ref set for shielded closes (asyncio holds only weak refs
        # to tasks - the F091 _pending_tasks lesson).
        self._ledger_store: LedgerStore | None = None
        self._ledger_pending_tasks: set[asyncio.Task] = set()
        # stream_chat turns between their start and the moment their post_turn is a task in the set above: a stop
        # waits for these too, so a turn cut by it still gets its post_turn.
        self._turns_pending: weakref.WeakSet[asyncio.Future] = weakref.WeakSet()
        # F099 2e: the owner's cancel, as an in-process view (``set_cancelled_roots``); nothing is cancelled until
        # the continuation runner installs one.
        self._root_cancelled: Callable[[UUID], bool] = _no_cancelled_roots
        # F115 per-goal tools: whether a turn may use a tool the owner allowed its goal (``set_goal_lift``), and the
        # hook told when such a call was authorized; nothing is lifted until main.py installs them.
        self._team_delivery_check: Callable[[ExecutionContext, dict], Awaitable[TelegramDelivery | None]] | None = None
        self._team_outward_check: Callable[[UUID, str], Awaitable[str | None]] | None = None
        self._goal_lift: Callable[[ExecutionContext, str], bool] = _no_goal_lift
        self._goal_note_use: Callable[[ExecutionContext, str], None] = _no_goal_note_use
        # A goal that may run any command: the hook that returns the entry that lets a turn run any command with bash
        # (``set_goal_commands``), or None; every reader tests ``is not None``. None until main.py installs it.
        self._goal_commands: Callable[[ExecutionContext], Any] = _no_goal_commands
        # Phase 2.8: compensation snapshot store (wired when compensation_enabled).
        self._snap_store: Any | None = None
        self._workspace_dir: str = settings.workspace_dir
        self._action_review_pusher: Any | None = None
        # Live forks, so compensation wiring set AFTER a fork (the heartbeat
        # runner forks in HeartbeatRunner.start, before main.py wires it)
        # still reaches them.
        self._forks: weakref.WeakSet[AgentRunner] = weakref.WeakSet()
        self._pending_corrections: dict[str, list[str]] = {}
        self._claim_verifier: ClaimVerifier | None = ClaimVerifier() if settings.claim_verification_enabled else None
        self._intent_tracker: IntentTracker | None = IntentTracker() if settings.claim_verification_enabled else None
        self._action_gate: ActionGate | None = (
            ActionGate(settings, call_gate_model=self._call_gate_model) if settings.action_gating_enabled else None
        )

        # F036: Prompt cache optimization. One detector per session: a runner serves concurrent sessions (a goal's
        # coordinator and its members), and comparing one session's request with another's reported false breaks.
        self._cache_break_detectors: OrderedDict[str, CacheBreakDetector] | None = (
            OrderedDict() if settings.cache_break_detection_enabled else None
        )

        # SessionTimeoutMonitor back-reference for synchronous activity
        # refresh at run_turn start. Late-bound in main.py because monitor
        # is created earlier than runner. None disables the touch (e.g.,
        # in unit tests that don't wire the monitor).
        self._session_monitor: Any | None = None

    def _log_f026_decision(self, event_type: str, data: dict, session_id: str) -> None:
        """Fire-and-forget persistence of an F026 verdict to nous_system.events.

        Enables retrospective accuracy eval against real prod data
        (otherwise F026 verdicts are session-scoped only). asyncio.create_task
        is used so the gate hot path never blocks on DB I/O.
        """
        if not self._settings.f026_persistence_enabled:
            return
        try:
            asyncio.create_task(self._brain.emit_event(event_type, data, session_id=session_id))
        except Exception:  # noqa: BLE001
            # Persistence is best-effort — never let it break a turn.
            logger.debug("F026 persistence failed (suppressed)", exc_info=True)

    def log_tool_alias_used(
        self, ctx: ExecutionContext, alias: str, target: str | None, session_id: str | None
    ) -> None:
        """One ``tool_alias_used`` event (the F026 event path): the model named a tool by an old name. The
        aliases are to be removed once these stop (docs/reference/agent-tools.md, "Old tool names")."""
        self._log_f026_decision(
            "tool_alias_used",
            {"alias": alias, "target": target, "context_kind": ctx.kind},
            session_id=session_id,
        )

    def log_report_claim_check(
        self, session_id: str, result: VerificationResult, *, subtask_id: str | None
    ) -> None:
        """One ``subtask_report_claim_check`` event (the F026 event path, so ``NOUS_F026_PERSISTENCE_ENABLED`` off
        writes none) for F113 Phase A: a validated subtask report checked against its session's calls.

        Emitted whenever the check ran, a report with no claim too, so the share of flagged reports has its
        denominator. Labels and counts only: ``claims_by_kind`` is ``{kind: {evidence level: count}}`` with the
        verifier's kind and level labels. No claim or report text and no tool arguments, because
        ``nous_system.events`` is readable by the agent's own reader. The task scorer does not read this type, so
        it changes no score.
        """
        claims_by_kind: dict[str, dict[str, int]] = {}
        for check in result.claims:
            levels = claims_by_kind.setdefault(check.kind, {})
            levels[check.evidence] = levels.get(check.evidence, 0) + 1
        self._log_f026_decision(
            REPORT_CLAIM_CHECK_EVENT,
            {
                "subtask_id": subtask_id,
                "mode": self._settings.claim_verification_mode,
                "verified": result.verified,
                "claim_count": len(result.claims),
                "unverified_count": len(result.violations),
                "claims_by_kind": claims_by_kind,
            },
            session_id=session_id,
        )

    def _resolve_alias(
        self, ctx: ExecutionContext, tool_name: str, tool_input: dict, session_id: str | None
    ) -> tuple[str, dict, str | None, str | None]:
        """``(name, input, note, retired_error)`` for a call the model made: an old tool name becomes the call
        to its target (new name, translated input, and the note that is the first line of its result); a
        retired name returns its message as ``retired_error`` and must not run. Any other call is returned
        unchanged. Runs before every check: the ledger, the offered set and the policies know only the target.
        Never mutates ``tool_input``: the assistant message keeps what the model emitted."""
        # Only a name in nous/tool_names.py can be old; the dispatcher says what it became in this process.
        if tool_name not in CHANGED_TOOLS or self._dispatcher is None:
            return tool_name, tool_input, None, None
        alias = self._dispatcher.alias_for(tool_name)
        if alias is None:
            return tool_name, tool_input, None, None
        self.log_tool_alias_used(ctx, tool_name, alias.target, session_id)
        if alias.target is None:
            return tool_name, tool_input, None, alias.note
        return alias.target, alias.translate(tool_input), alias.note, None

    def _alias_target(self, tool_name: str) -> str:
        """The tool a call to ``tool_name`` becomes: an old name's target, else the name itself (a retired name
        too). Only the name: no event, no translated input (``_resolve_alias`` does both, once, afterwards). F108:
        ``split_reason`` judges under this name whether ``reason`` is the tool's own argument."""
        if tool_name not in CHANGED_TOOLS or self._dispatcher is None:
            return tool_name
        alias = self._dispatcher.alias_for(tool_name)
        return alias.target if alias is not None and alias.target is not None else tool_name

    def _note_tool_call(
        self,
        ctx: ExecutionContext,
        *,
        turn_id: UUID | None,
        turn_number: int | None,
        call_index: int,
        name_called: str,
        name: str,
        tool_input: Any,
        reason: str | None,
        outcome: str,
        result_text: str | None,
        is_error: bool,
        refused_by: str | None,
        duration_ms: int | None,
        ledger_entry_id: UUID | None,
        session_id: str | None,
        started_at: datetime | None,
        watch: Any = None,
    ) -> None:
        """F108: hand one tool call to the recorder. ``result_text`` is the call's text as its ``ToolResult``
        keeps it: the result preview of a call that worked, the error text of one that did not. Never raises:
        recording must not change a turn. The caller checks ``self._tool_call_recorder`` first."""
        try:
            if name == "read_email":
                reason = None
            elif ctx.mail.private_call(name):
                reason, tool_input, result_text = None, {}, ""
            tool_input, result_text = recorded(name, diagnostic_copy(tool_input), diagnostic_copy(result_text))
            self._tool_call_recorder.record(
                ToolCallRecord(
                    call_index=call_index,
                    work_kind=work_kind_for(ctx.kind),
                    tool_name=name,
                    tool_name_called=name_called,
                    outcome=outcome,
                    session_id=session_id,
                    parent_session_id=ctx.parent_session_id,
                    turn_id=turn_id,
                    turn_number=turn_number,
                    context_kind=ctx.kind,
                    subtask_id=ctx.subtask_id,
                    dag_id=ctx.dag_id,
                    dag_node_id=ctx.dag_node_id,
                    reason=diagnostic_copy(reason),
                    # The input's strings are redacted before it is serialised (redact_structure says why); the
                    # recorder redacts and clips the JSON text as well.
                    input_text=json.dumps(
                        redact_structure(tool_input, self._settings.tool_input_max_chars),
                        ensure_ascii=False,
                        default=str,
                    ),
                    result_preview="" if is_error else (result_text or ""),
                    is_error=is_error,
                    error_text=(result_text or "") if is_error else None,
                    refused_by=refused_by,
                    duration_ms=duration_ms,
                    started_at=started_at,
                    ledger_entry_id=ledger_entry_id,
                ),
                **({"watch": watch} if watch and watch.note else {}),
            )
        except Exception as exc:  # noqa: BLE001 -- recording must not change a turn
            # The type only: an exception message can echo the call's arguments.
            logger.warning("F108: tool-call record for %s not written (%s)", name, type(exc).__name__)

    @staticmethod
    def _owner_links(ctx: ExecutionContext, conversation: Conversation, user_message: str) -> None:
        if not ctx.mail_lookups:
            return
        ctx.mail.remember_links(user_message)
        for message in conversation.messages:
            if message.role != "user":
                continue
            text = message.text_content
            if isinstance(message.content, str):
                # Compaction and pressed steps have the user role even after a restart.
                if message.content.startswith(SUMMARY_MESSAGE_PREFIX) or message.content.endswith(PRESSED_STEP_END):
                    continue
                text = text or message.content
            if "://" in text:
                ctx.mail.remember_links(owner_words(text))

    def _note_turn(
        self,
        ctx: ExecutionContext,
        *,
        turn_id: UUID,
        session_id: str,
        turn_number: int | None,
        turn_context: TurnContext,
        trigger: str,
        reply: str,
        error: str | None,
        claim_check: dict | None,
        call_indexes: Iterator[int],
        started_at: datetime | None,
    ) -> None:
        """F108: hand the turn's record to the recorder where the turn ends. ``call_indexes`` is the turn's call
        counter; its next value is the number of tool calls the turn recorded. ``trigger`` is what the turn was
        given (the user's message, or a background turn's trigger). Never raises: recording must not change a turn.
        The caller checks ``self._tool_call_recorder`` first."""
        try:
            if ctx.mail.opened:
                reply = MAIL_REPLY
                claim_check = None
            if ctx.mail.allowed is not None:
                trigger = reply = "Mailbox check"
                error = "Mailbox check failed" if error else None
                claim_check = None
            self._tool_call_recorder.record_turn(
                TurnRecord(
                    id=turn_id,
                    work_kind=work_kind_for(ctx.kind),
                    session_id=session_id,
                    parent_session_id=ctx.parent_session_id,
                    turn_number=turn_number,
                    context_kind=ctx.kind,
                    frame_id=turn_context.frame.frame_id,
                    frame_reason=turn_context.frame.match_method,
                    critic_frame=turn_context.critic_frame,
                    had_error=error is not None,
                    trigger_text=diagnostic_copy(trigger),
                    memory_context={
                        "decision": turn_context.recalled_decision_ids,
                        "fact": turn_context.recalled_fact_ids,
                        "procedure": turn_context.recalled_procedure_ids,
                        "episode": turn_context.recalled_episode_ids,
                        # F119 PR 3: what the Entity Profiles leg matched and showed (trace: would have shown).
                        **(
                            {"entity_profiles": turn_context.entity_profiles}
                            if turn_context.entity_profiles is not None
                            else {}
                        ),
                    },
                    critic=turn_context.critic_verdict,
                    claim_check=diagnostic_copy(claim_check),
                    reply_text=diagnostic_copy(reply),
                    error=diagnostic_copy(error),
                    tool_call_count=next(call_indexes),
                    started_at=started_at,
                    ended_at=datetime.now(UTC),
                )
            )
        except Exception as exc:  # noqa: BLE001 -- recording must not change a turn
            # The type only: an exception message can echo the turn's text.
            logger.warning("F108: turn record not written (%s)", type(exc).__name__)

    def _offered_tools(
        self,
        ctx: ExecutionContext,
        frame_id: str,
        *,
        is_subtask: bool,
        tool_filter: list[str] | None,
        refuse_active: bool,
        extra_tools: dict[str, tuple[dict, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Exactly the tool definitions a turn is offered, in this order: frame tools (D5),
        the subtask exclusion (012.2), the heartbeat_triage spawn and resolve exclusion, ``tool_filter`` (F034.5),
        the F078 refuse denylist, F099's ``internal_only`` narrowing, the F112 MCP client floor
        (``tool_policy.mcp_client_violation``), the F115 tool guard (a tool switched off for background work,
        ``nous.autonomy.tool_guard``), the tools a worker's row names (F123, ``ctx.worker_tools``; while worker options
        are on, the spawn tools' copies also say what they take, ``worker_options.offered_copy``), then the per-call
        ``extra_tools`` schemas (F061);
        last, with ``tool_reason_enabled``, F108's required ``reason`` on every schema that does not declare its own.

        Both loops call this, so there is one definition of the offered set. The
        narrowing keeps only tools for which ``tool_policy.internal_only_allowed``
        is true, for every kind whose ``ctx.authority`` is ``internal_only`` (a lineage
        check's ``tool_filter`` included: a tool must pass both), with ``lifted`` from the per-goal
        tool grant hook (``set_goal_lift``); the MCP floor and the guard still drop a lifted tool after it. The owner's
        switch for sends to the owner (``config.owner_sends_on``, read at each call) offers the two send tools.
        For bash alone, ``commands`` comes from the commands hook (``set_goal_commands``): when it answers, bash is
        offered whatever the lineage shell says, and its offered copy's description says it runs any command
        (``tool_policy.commands_bash_description``). Extra tools are the caller's and are not filtered. A coordinator
        (``ctx.coordinator``) is offered only what ``tool_policy.coordinator_allows`` passes as well, and a grant of
        its goal lifts the two sends for it and no other tool (``_lifted``).
        """
        tools = self._dispatcher.available_tools(frame_id, **({"owner_chat": True} if ctx.chat_delivery else {}))
        if ctx.kind != "interactive" or not tool_policy.mail_available(ctx):
            tools = [t for t in tools if not google_tool(t["name"])]
        if not tool_policy.mail_available(ctx):
            tools = [t for t in tools if t["name"] != "read_email"]
        if ctx.mail.allowed is not None:
            tools = [t for t in tools if t["name"] in tool_policy.MAIL_TOOLS]
        if ctx.box is None:  # F125: for no other turn do the tools of the separate box exist
            tools = [
                t for t in tools if t["name"] not in BOX_TOOLS and not t["name"].startswith(SANDBOX_SERVICE_PREFIX)
            ]
        if ctx.team_task is None:  # F124: a team task's run alone reads the folders of its goal's tasks and skills
            tools = [t for t in tools if t["name"] not in MEMBER_ONLY_TOOLS]
        if is_subtask:
            tools = [t for t in tools if t["name"] not in _SUBTASK_EXCLUDED_TOOLS]
        if ctx.kind == "heartbeat_triage":
            # Codex P1 on PR #773: a triage turn is local-only; _authorize_tool_call refuses the spawn tools too.
            # It may not resolve decisions either (the same floor refuses those).
            tools = [
                t
                for t in tools
                if not tool_policy.is_spawn_tool(t["name"]) and not tool_policy.heartbeat_resolve_violation(t["name"])
            ]
        if tool_filter is not None:
            tools = [t for t in tools if t["name"] in tool_filter]
        from nous.integrations.command_keys import CommandKeys

        if isinstance(keys := getattr(self._dispatcher, "command_keys", None), CommandKeys):
            tools = keys.describe(tools, ctx)
        if refuse_active and tools:
            # F078 (R6): a `refuse`-tier censor matched. The LLM still runs, but its
            # state-modifying tools are stripped so it can only decline gracefully
            # (or answer read-only). A DENYLIST removal from the tool-class table
            # (harness 2a), distinct from the whitelist tool_filter above.
            denylist = refuse_denylist()
            before = len(tools)
            tools = [t for t in tools if t["name"] not in denylist]
            logger.info("F078 refuse: stripped %d state-modifying tool(s)", before - len(tools))
        commands = False
        if ctx.authority == AUTHORITY_INTERNAL:
            lineage_shell = self._settings.f099_lineage_shell
            commands = any(t["name"] == tool_policy.COMMANDS_TOOL for t in tools) and (
                self._goal_commands(ctx) is not None
            )
            tools = [
                t
                for t in tools
                if tool_policy.internal_only_allowed(
                    t["name"],
                    ctx=ctx,
                    lineage_shell=lineage_shell,
                    lifted=self._lifted(ctx, t["name"]),
                    commands=commands and t["name"] == tool_policy.COMMANDS_TOOL,
                    owner_sends=owner_sends_on(self._settings),
                )
            ]
        if ctx.coordinator:
            tools = [t for t in tools if tool_policy.coordinator_allows(t["name"])]
        # F112: the MCP client floor drops a tool of an external MCP server where _authorize_tool_call refuses it on
        # that floor. An earlier floor may still refuse one that stays (a heartbeat_triage turn may not act outward).
        tools = [t for t in tools if tool_policy.mcp_client_violation(ctx.kind, t["name"]) is None]
        # F115: a tool the guard holds from this turn (the owner's setting, a host lock, or every tool while the saved
        # settings could not be read) is not offered; the snapshot is process-wide, so a fork reads the same one.
        # _authorize_tool_call refuses a call to it in every mode.
        guard = tool_guard.current()
        if guard is not None:
            tools = [t for t in tools if not guard.denies(ctx.kind, ctx.session_id, t["name"])]
        # F123: a worker whose row names its tools is offered those; _authorize_tool_call refuses the rest.
        if ctx.worker_tools is not None:
            tools = [t for t in tools if worker_options.may_call(ctx.worker_tools, t["name"])]
        # While worker options are on, the spawn tools' offered copies say what they take.
        if worker_options.usable(self._settings):
            tools = [worker_options.offered_copy(t) for t in tools]
        if commands:
            # An offered copy, as add_reason_field makes: the dispatcher's schema and its per-frame cache keep theirs.
            # The waits it states are the ones dispatch runs this turn's bash calls with (``_long_timeout``).
            build_commands = self._settings.f099_lineage_build_commands
            most, default = bash_waits(long_timeout=not ctx.is_short_turn)
            tools = [
                {
                    **t,
                    "description": tool_policy.commands_bash_description(
                        t.get("description", ""), build_commands=build_commands, most=most, default=default
                    ),
                }
                if t["name"] == tool_policy.COMMANDS_TOOL
                else t
                for t in tools
            ]
        if extra_tools:
            tools = [*tools, *(schema for schema, _executor in extra_tools.values()
                               if not (refuse_active and schema["name"] == "propose_action"))]
        if self._settings.tool_reason_enabled:
            # F108: the model says why it calls each tool. Added to these offered copies only, after the extra
            # tools so they get it too; the dispatcher's schemas and its per-frame cache never see it.
            tools = add_reason_field(tools)
        return tools

    def _lineage_refusal_reason(
        self, ctx: ExecutionContext, tool_input: Mapping[str, Any]
    ) -> tool_policy.LineageReason | None:
        """Why the lineage shell refused this bash call, for the refusal text and the event. A failed lookup is the
        ``other`` reason: the call is refused whatever this says, and it must never raise."""
        command = tool_input.get("command")
        try:
            return tool_policy.lineage_bash_refusal(
                ctx,
                command if isinstance(command, str) else "",
                workspace_dir=self._settings.workspace_dir,
                build_commands=self._settings.f099_lineage_build_commands,
                extra_write_dirs=self._settings.f099_lineage_write_dirs,
            )
        except Exception as exc:  # the class only: an OSError's message carries path text from the command
            logger.warning("F099: the lineage shell refusal reason failed (%s)", type(exc).__name__)
            return tool_policy.LineageReason("other")

    def _script_publisher(self, ctx: ExecutionContext, offered: frozenset[str], session_id: str | None):
        """Check the actual declaration at call time, including turn restrictions on stored actions and sources."""

        async def publish(app: dict) -> dict:
            publisher = self._dispatcher.publish_app
            if publisher is None or not self._dispatcher.is_registered("compose_surface"):
                return {"published": False, "error": "compose_surface is disabled"}
            if self._authorize_tool_call(ctx, "compose_surface", offered, session_id, app):
                return {"published": False, "error": "compose_surface is not allowed in this turn"}
            return await publisher(
                app, session_id=session_id or ctx.session_id, origin="agent" if ctx.is_background else "chat"
            )

        return publish

    def _authorize_tool_call(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        offered_names: frozenset[str],
        session_id: str | None,
        tool_input: dict,
    ) -> Refusal | None:
        """Return a refusal for a call the harness must not execute, else None (``_authorize_checks``).

        F115 per-goal tools: the per-goal tool grant hook (``set_goal_lift``) is asked once per call, and for bash the
        commands hook (``set_goal_commands``); their answers reach only the per-call rules of the internal_only floor
        and the context policy. ``_tool_loop`` calls ``_authorize_lifted`` instead, which also returns the two
        answers the call was authorized under."""
        lifted, commands = self._lifted(ctx, tool_name), self._commands_lift(ctx, tool_name)
        return self._authorize_checks(
            ctx, tool_name, offered_names, session_id, tool_input, lifted=lifted, commands=commands
        )

    def _authorize_lifted(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        offered_names: frozenset[str],
        session_id: str | None,
        tool_input: dict,
    ) -> tuple[Refusal | None, bool, bool]:
        """``_authorize_tool_call``, and the two answers the call was authorized under: whether a goal's grant lifted
        it and whether its goal could run any command (each False for a refused call). ``_dispatch_with_ledger`` is
        handed both and asks the hooks again right before the dispatch (``_lift_at_dispatch``)."""
        lifted, commands = self._lifted(ctx, tool_name), self._commands_lift(ctx, tool_name)
        refusal = self._authorize_checks(
            ctx, tool_name, offered_names, session_id, tool_input, lifted=lifted, commands=commands
        )
        return refusal, refusal is None and lifted, refusal is None and commands

    def _commands_lift(self, ctx: ExecutionContext, tool_name: str) -> bool:
        """Whether the commands hook lets this bash call run any command now (never for another tool)."""
        return not ctx.coordinator and tool_name == tool_policy.COMMANDS_TOOL and self._goal_commands(ctx) is not None

    def _lifted(self, ctx: ExecutionContext, tool_name: str) -> bool:
        """Whether a goal's grant lifts this tool for the turn (the per-goal tool grant hook); for a coordinator's the
        two sends only."""
        return (not ctx.coordinator or tool_name in tool_policy.OWNER_SEND_TOOLS) and self._goal_lift(ctx, tool_name)

    def missing_worker_tools(self, ctx: ExecutionContext, frame: str) -> set[str]:
        offered = self._offered_tools(ctx, frame, is_subtask=True, tool_filter=None, refuse_active=False)
        return set(ctx.worker_tools or ()) - {tool["name"] for tool in offered}

    def proposal_problem(self, ctx: ExecutionContext, name: str, args: dict) -> str | None:
        """Preview an already validated proposal. Only dispatch may authorize or record a call."""
        if ctx.root_intention_id is None or self._root_cancelled(ctx.root_intention_id):
            return "This work is no longer active."
        guard = tool_guard.current()
        held = guard.reason(ctx.kind, ctx.session_id, name) if guard else None
        if held and held != tool_guard.OWNER:
            return guard.refusal(name, held)
        if tool_policy.mcp_client_violation("approved_action", name, frozenset({name})):
            return "This connected tool is unavailable."
        if name.startswith(SANDBOX_SERVICE_PREFIX):
            return "Sandbox services require an assigned worker."
        if name == "cancel_task":
            return "Cancel only your own work directly using the full task ID."
        if name == "write_file":
            from nous import undo_journal
            from nous.api.builtin_tools import _validate_path

            try:
                path = _validate_path(args["path"], self._settings.workspace_dir)
                journal = undo_journal.get_journal()
                if path.is_dir() or (journal and journal.contains(path)):
                    return "This destination cannot be written. Choose a workspace file."
            except (KeyError, TypeError, ValueError, OSError, RuntimeError):
                return "Choose a valid file inside the workspace."
        if held or (ctx.coordinator and not tool_policy.coordinator_allows(name)):
            return None
        lifted = self._lifted(ctx, name)
        commands = self._commands_lift(ctx, name)
        if tool_policy.internal_only_allowed(
            name, ctx=ctx, lineage_shell=self._settings.f099_lineage_shell,
            lifted=lifted, commands=commands, owner_sends=owner_sends_on(self._settings),
        ) and not tool_policy.mcp_client_violation(ctx.kind, name):
            violation = self._internal_call_violation(ctx, name, args, lifted=lifted, commands=commands)
            if violation is None:
                return f"You may call {name} yourself. Use the tool directly."
            if violation.startswith("grant_"):
                return tool_policy.granted_call_hint(ctx, name, self._settings.workspace_dir, violation)
        return None

    def _internal_call_violation(
        self, ctx: ExecutionContext, tool_name: str, tool_input: dict, *, lifted: bool, commands: bool
    ) -> str | None:
        """The per-call rules of an internal_only call (``tool_policy.internal_only_call_violation``), and for a bash
        call of a task or a workflow step with the lineage shell off and no goal running any command, ``not_allowed``:
        bash reached that turn's offered set only while its goal could run any command."""
        owner_sends = owner_sends_on(self._settings)
        strict = tool_policy.internal_only_call_violation(
            ctx,
            tool_name,
            tool_input,
            workspace_dir=self._settings.workspace_dir,
            lineage_shell=self._settings.f099_lineage_shell,
            build_commands=self._settings.f099_lineage_build_commands,
            extra_write_dirs=self._settings.f099_lineage_write_dirs,
            lifted=lifted,
            commands=commands,
            owner_sends=owner_sends,
            owner_addresses=self._settings.owner_addresses if owner_sends else (),
        )
        if (
            strict is None
            and tool_name == tool_policy.COMMANDS_TOOL
            and ctx.kind in tool_policy.COMMANDS_KINDS
            and not self._settings.f099_lineage_shell
            and not commands
        ):
            strict = "not_allowed"
        return strict

    def _owner_send(self, ctx: ExecutionContext, tool_name: str, tool_input: dict) -> bool:
        """Whether this call is a send to the owner alone that the owner's switch lets an internal_only turn make."""
        return (
            ctx.authority == AUTHORITY_INTERNAL
            and tool_name in tool_policy.OWNER_SEND_TOOLS
            and owner_sends_on(self._settings)
            and tool_policy.owner_send_violation(
                tool_name,
                tool_input,
                workspace_dir=self._settings.workspace_dir,
                owner_addresses=self._settings.owner_addresses,
            )
            is None
        )

    def sends_to_owner(self, ctx: ExecutionContext, tool_name: str, tool_input: dict) -> bool:
        """Whether a turn of ``ctx`` may make this send itself now (``_owner_send`` of the call as the tool would
        receive it, and the tool guard does not hold the tool from it): then it is not a proposal."""
        guard = tool_guard.current()
        held = guard is not None and guard.denies(ctx.kind, ctx.session_id, tool_name)
        return not held and self._owner_send(ctx, tool_name, self._receive(tool_name, tool_input).args)

    def _lift_at_dispatch(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        tool_input: dict,
        *,
        lifted: bool,
        commands: bool,
        owner_send: bool = False,
    ) -> tuple[str | None, bool, bool]:
        """The two lifts a call was authorized under, asked again right before its dispatch (after the action gate,
        the ledger row, the write lock and the snapshot, with no await between this and the dispatch): (a refusal,
        the grant lift, the commands lift). When one has ended since, the call is held to the per-call rules without
        it (``_internal_call_violation``): one they refuse is refused with ``tool_policy.COMMANDS_ENDED_REFUSAL`` or
        ``tool_policy.GRANT_ENDED_REFUSAL``; one they accept runs as a call with no lift. ``owner_send`` (the call was
        authorized as a send to the owner, ``_owner_send``) is asked again the same way: one that is no longer such a
        send is refused with ``tool_policy.OWNER_SEND_ENDED_REFUSAL`` unless the goal's grant still allows it."""
        still_lifted = lifted and self._lifted(ctx, tool_name)
        still_commands = commands and self._commands_lift(ctx, tool_name)
        still_owner_send = owner_send and self._owner_send(ctx, tool_name, tool_input)
        if (still_lifted, still_commands, still_owner_send) == (lifted, commands, owner_send):
            return None, lifted, commands
        violation = self._internal_call_violation(
            ctx, tool_name, tool_input, lifted=still_lifted, commands=still_commands
        )
        if violation is None:
            return None, still_lifted, still_commands
        if owner_send and not still_owner_send:
            logger.warning(
                "F115: refused %r at dispatch: it is no longer a send to the owner (%s, session=%s)",
                tool_name,
                violation,
                ctx.session_id,
            )
            return tool_policy.OWNER_SEND_ENDED_REFUSAL.format(tool=tool_name), still_lifted, still_commands
        logger.warning(
            "F115: refused %r at dispatch: its goal's %s ended after the call was authorized (%s, session=%s)",
            tool_name,
            "time to run any command" if commands and not still_commands else "grant",
            violation,
            ctx.session_id,
        )
        if commands and not still_commands:
            return tool_policy.COMMANDS_ENDED_REFUSAL, still_lifted, still_commands
        return tool_policy.GRANT_ENDED_REFUSAL.format(tool=tool_name), still_lifted, still_commands

    def _authorize_checks(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        offered_names: frozenset[str],
        session_id: str | None,
        tool_input: dict,
        *,
        lifted: bool,
        commands: bool,
    ) -> Refusal | None:
        """Return a refusal for a call the harness must not execute, else None.

        The single choke point both loops call before gating and dispatch:
        the strict F099 rule first, then the offered-set rule (Phase 1a), then
        the per-context policy (2a). The last two run for every call the strict
        rule lets through; each returns early only when IT refuses, so a
        warn-mode deviation is recorded by both.

        F099 2e: before all of them, a call on behalf of a CANCELLED root is refused, whatever the authority, the
        kind of turn and the two mode settings say: the owner stopped this work, and a subtask that was already
        running, a DAG node or a lineage check must not do one more thing. The view is a set lookup, read only
        when the context names a root (a chat turn names none).

        F115: next, a call from a turn the tool guard holds to a tool switched off for background work (by the owner,
        or locked by the host) is refused, whatever the two mode settings say. The turn's session is read from
        ``ctx``, as ``_offered_tools`` reads it. Neither of these two reads ``lifted``: it goes only to
        ``tool_policy.internal_only_call_violation`` and ``tool_policy.evaluate``.

        F123: then a call outside the tools a worker's row names (``ctx.worker_tools``) is refused, whatever the
        two mode settings, ``lifted`` and ``commands`` say. Every check below still runs for a call inside it.

        F125: next, a call to a tool of the separate box from a turn that has none (``ctx.box``) is refused.

        Then a coordinator's call (``ctx.coordinator``) that ``tool_policy.coordinator_allows`` does not pass is
        refused, whatever the two mode settings say.

        ``commands`` (the commands hook's answer for a bash call, asked by the caller at every call) goes to the same
        two functions. A bash call of a task or a workflow step without it while the lineage shell is off is refused
        (``not_allowed``): bash reached that turn's offered set only while its goal could run any command.
        """
        if (
            tool_name == "publish_page" and not ctx.suggested_step
            and (tool_input.get("data_sources") or tool_input.get("queries"))
        ):
            # The trial runs before approval, with exactly the composing turn's read rights.
            reads = {"data_sources": tool_input.get("data_sources") or tool_input["queries"]}
            if not self._dispatcher.is_registered("compose_surface") or self._authorize_tool_call(
                ctx, "compose_surface", offered_names, session_id, reads
            ):
                return Refusal("Tool error: this turn cannot use compose_surface data sources.", "context_policy")
        if ctx.root_intention_id is not None and self._root_cancelled(ctx.root_intention_id):
            logger.warning(
                "F099: refused %r in a %s turn (the root %s was cancelled, session=%s)",
                tool_name,
                ctx.kind,
                ctx.root_intention_id,
                session_id,
            )
            self._log_f026_decision(
                "harness_context_policy_violation",
                {
                    "tool_name": tool_name,
                    "context_kind": ctx.kind,
                    "violation": "root_cancelled",
                    "mode": "enforce",
                },
                session_id=session_id,
            )
            return Refusal("Tool error: this work was cancelled by the owner; stop.", "root_cancelled")
        guard = tool_guard.current()
        held_by = guard.reason(ctx.kind, ctx.session_id, tool_name) if guard is not None else None
        if held_by is not None:
            logger.warning(
                "F115: refused %r in a %s turn (held: %s, session=%s)",
                tool_name,
                ctx.kind,
                held_by,
                session_id,
            )
            self._log_f026_decision(
                tool_guard.REFUSAL_EVENT,
                {"tool_name": tool_name, "context_kind": ctx.kind, "held_by": held_by},
                session_id=session_id,
            )
            return Refusal(tool_guard.ToolGuard.refusal(tool_name, held_by), "tool_guard")
        if ctx.worker_tools is not None and not worker_options.may_call(ctx.worker_tools, tool_name):
            logger.warning(
                "F123: refused %r in a %s turn (not in the task's tool list, session=%s)",
                tool_name,
                ctx.kind,
                session_id,
            )
            self._log_f026_decision(
                "harness_context_policy_violation",
                {
                    "tool_name": tool_name,
                    "context_kind": ctx.kind,
                    "violation": "worker_tools",
                    "mode": "enforce",
                },
                session_id=session_id,
            )
            return Refusal(worker_options.refusal_text(tool_name, ctx.worker_tools), "worker_tools")
        if why := tool_policy.mail_refusal(ctx, tool_name, tool_input, self._settings):
            return Refusal("Tool error: " + why, "context_policy")
        if (
            (tool_name in BOX_TOOLS or tool_name.startswith(SANDBOX_SERVICE_PREFIX)) and ctx.box is None
        ) or (tool_name in MEMBER_ONLY_TOOLS and ctx.team_task is None):
            logger.warning("F125: refused %r in a %s turn (session=%s)", tool_name, ctx.kind, session_id)
            self._log_f026_decision(
                "harness_context_policy_violation",
                {"tool_name": tool_name, "context_kind": ctx.kind, "violation": "box", "mode": "enforce"},
                session_id=session_id,
            )
            return Refusal(f"Tool error: '{tool_name}' is not available in this turn.", "worker_tools")
        if ctx.coordinator and not tool_policy.coordinator_allows(tool_name):
            logger.warning(
                "Harness: refused %r in a coordinator's turn (root %s, session=%s)",
                tool_name,
                ctx.root_intention_id,
                session_id,
            )
            self._log_f026_decision(
                "harness_context_policy_violation",
                {
                    "tool_name": tool_name,
                    "context_kind": ctx.kind,
                    "violation": "coordinator",
                    "mode": "enforce",
                },
                session_id=session_id,
            )
            text = tool_policy.COORDINATOR_REFUSAL.format(tool=tool_name, path=tool_policy.server_path(self._settings))
            return Refusal(text, "internal_only")
        # F099 section 4.4: an internal_only turn, and an approved_action call, are
        # enforced here FIRST, whatever the two mode settings say. The modes are for
        # tuning the ordinary rules; this is a security floor. For both, a call to a
        # tool that was not offered is refused (not_offered). An approved_action call
        # is also refused any tool but its one declared tool (undeclared). An
        # internal_only call is also refused when the per-call rules reject it.
        # With intentions off, Phase 1 writes no internal_only row: only a damaged
        # lineage stamp reaches this, and it loses tools, never gains one.
        if ctx.authority == AUTHORITY_INTERNAL or ctx.kind == "approved_action":
            strict: str | None = None
            if tool_name not in offered_names:
                strict = "not_offered"
            elif ctx.kind == "approved_action" and tool_name not in (ctx.declared_tools or ()):
                strict = "undeclared"
            elif ctx.authority == AUTHORITY_INTERNAL:
                strict = self._internal_call_violation(ctx, tool_name, tool_input, lifted=lifted, commands=commands)
            if strict is not None:
                scope = "internal_only" if ctx.authority == AUTHORITY_INTERNAL else ctx.kind
                logger.warning(
                    "F099: refused %r in a %s turn (%s:%s, session=%s)", tool_name, ctx.kind, scope, strict, session_id
                )
                # mode "enforce": it was refused, which is what the dashboard counts under it. A refused lineage
                # bash call also keeps the head of its command, to check the shell's allowlist against.
                shell = scope == "internal_only" and strict == "external" and tool_name == "bash"
                reason = self._lineage_refusal_reason(ctx, tool_input) if shell else None
                self._log_f026_decision(
                    "harness_context_policy_violation",
                    {
                        "tool_name": tool_name,
                        "context_kind": ctx.kind,
                        "violation": f"{scope}:{strict}",
                        "mode": "enforce",
                        **({"command_head": _command_head(tool_input.get("command"))} if shell else {}),
                        **({"reason_code": reason.code} if reason is not None else {}),
                    },
                    session_id=session_id,
                )
                text = f"Tool error: '{tool_name}' is not allowed in this turn ({strict})."
                if strict == "write_path":
                    text += " " + tool_policy.write_path_refusal_hint(
                        ctx,
                        self._settings.workspace_dir,
                        lineage_shell=self._settings.f099_lineage_shell,
                        extra_write_dirs=self._settings.f099_lineage_write_dirs,
                    )
                elif strict == "external" and tool_name == "bash" and ctx.authority == AUTHORITY_INTERNAL:
                    if reason is not None:
                        text += f" Refused: {reason}."
                    text += " " + tool_policy.lineage_bash_refusal_hint(
                        build_commands=self._settings.f099_lineage_build_commands,
                        extra_write_dirs=self._settings.f099_lineage_write_dirs,
                        workspace_dir=self._settings.workspace_dir,
                    )
                elif strict == "foreign_cancel":
                    text += " " + tool_policy.FOREIGN_CANCEL_HINT
                elif strict in ("grant_file", "grant_cleanup"):
                    text += " " + tool_policy.granted_call_hint(ctx, tool_name, self._settings.workspace_dir, strict)
                elif strict in tool_policy.OWNER_SEND_CODES:
                    text += " " + tool_policy.owner_send_hint(
                        ctx, tool_name, self._settings.workspace_dir, strict, self._settings.owner_addresses
                    )
                return Refusal(text, "internal_only")

        # Gate criterion 1: a heartbeat triage turn may not act outward (the PR #721 merge), whatever the modes
        # say; its policy row is local-only, and `warn` let the merge run. Reads still run.
        if ctx.kind == "heartbeat_triage" and tool_policy.heartbeat_outward_violation(tool_name, tool_input):
            logger.warning("Harness: refused outward %r in a heartbeat_triage turn (session=%s)", tool_name, session_id)
            self._log_f026_decision(
                "harness_context_policy_violation",
                {
                    "tool_name": tool_name,
                    "context_kind": ctx.kind,
                    "violation": "heartbeat_outward",
                    "mode": "enforce",
                },
                session_id=session_id,
            )
            return Refusal(tool_policy.HEARTBEAT_OUTWARD_TEXT, "context_policy")
        # Codex P1 on PR #773: nor may it start or re-arm work (dag_create, spawn_task, a dag_manage retry_node...):
        # a DAG's nodes run at work levels, so a spawn from a local-only turn reaches out by proxy.
        if ctx.kind == "heartbeat_triage" and tool_policy.heartbeat_spawn_violation(tool_name, tool_input):
            logger.warning("Harness: refused spawn %r in a heartbeat_triage turn (session=%s)", tool_name, session_id)
            self._log_f026_decision(
                "harness_context_policy_violation",
                {
                    "tool_name": tool_name,
                    "context_kind": ctx.kind,
                    "violation": "heartbeat_spawn",
                    "mode": "enforce",
                },
                session_id=session_id,
            )
            return Refusal(tool_policy.HEARTBEAT_SPAWN_TEXT, "context_policy")
        # Nor may it resolve decisions: stripping the tools from its offered set alone refuses nothing under `warn`.
        if ctx.kind == "heartbeat_triage" and tool_policy.heartbeat_resolve_violation(tool_name):
            logger.warning("Harness: refused %r in a heartbeat_triage turn (session=%s)", tool_name, session_id)
            self._log_f026_decision(
                "harness_context_policy_violation",
                {
                    "tool_name": tool_name,
                    "context_kind": ctx.kind,
                    "violation": "heartbeat_resolve",
                    "mode": "enforce",
                },
                session_id=session_id,
            )
            return Refusal(tool_policy.HEARTBEAT_RESOLVE_TEXT, "context_policy")
        # A step that Nous suggested and the owner pressed approves nothing that goes out, whatever the modes say.
        if ctx.suggested_step:
            why = tool_policy.suggested_step_violation(
                ctx,
                tool_name,
                tool_input,
                stamps=intentions_enabled(self._settings),
                workspace_dir=self._settings.workspace_dir,
                lineage_shell=self._settings.f099_lineage_shell,
                build_commands=self._settings.f099_lineage_build_commands,
                extra_write_dirs=self._settings.f099_lineage_write_dirs,
            )
            if why is not None:
                logger.warning("Harness: refused %r in a pressed step (session=%s)", tool_name, session_id)
                self._log_f026_decision(
                    "harness_context_policy_violation",
                    {
                        "tool_name": tool_name,
                        "context_kind": ctx.kind,
                        "violation": "suggested_step",
                        "mode": "enforce",
                    },
                    session_id=session_id,
                )
                return Refusal(tool_policy.SUGGESTED_STEP_TEXT.format(why=why), "context_policy")
        # F112: a tool of an external MCP server, whatever the modes say: refused in a kind of turn the table refuses
        # (tool_policy.mcp_client_tool_allowed: background work only for a server marked available to it, never for an
        # inbound MCP caller), refused when the MCP client has no such tool registered, and refused when this turn
        # was not offered it (unlike the offered-set rule below, which `warn` lets through). An approved action's
        # offered names are its one declared tool (execute_single_call), so it passes.
        mcp_violation = tool_policy.mcp_client_violation(ctx.kind, tool_name, offered_names)
        if mcp_violation is not None:
            logger.warning(
                "Harness: refused MCP tool %r in a %s turn (%s, session=%s)",
                tool_name,
                ctx.kind,
                mcp_violation,
                session_id,
            )
            self._log_f026_decision(
                "harness_context_policy_violation",
                {
                    "tool_name": tool_name,
                    "context_kind": ctx.kind,
                    "violation": mcp_violation,
                    "mode": "enforce",
                },
                session_id=session_id,
            )
            text = {
                "mcp_unregistered": tool_policy.MCP_CLIENT_UNREGISTERED_TEXT,
                "mcp_not_offered": tool_policy.MCP_CLIENT_NOT_OFFERED_TEXT,
            }.get(mcp_violation, tool_policy.MCP_CLIENT_CONTEXT_TEXT)
            return Refusal(text.format(tool=tool_name), "context_policy")

        offered_mode = self._settings.tool_offered_set_enforcement_mode
        if offered_mode != "off" and tool_name not in offered_names:
            logger.warning(
                "Harness: %s unoffered tool call %r (context=%s, session=%s)",
                "refused" if offered_mode == "enforce" else "allowed (warn mode)",
                tool_name,
                ctx.kind,
                session_id,
            )
            self._log_f026_decision(
                "harness_unoffered_tool_call",
                {
                    "tool_name": tool_name,
                    "context_kind": ctx.kind,
                    "mode": offered_mode,
                    "offered_count": len(offered_names),
                },
                session_id=session_id,
            )
            if offered_mode == "enforce":
                return Refusal(
                    f"Tool error: '{tool_name}' is not available in this turn. Use only the tools offered to you.",
                    "offered_set",
                )

        policy_mode = self._settings.tool_context_policy_mode
        # Undoability is checked BEFORE the policy kill switch: an undoable
        # node's non-compensable call is refused in every mode, off included.
        violation = tool_policy.undoable_violation(ctx, tool_name, tool_input)
        if violation is None:
            if policy_mode == "off":
                return None
            violation = tool_policy.evaluate(
                ctx,
                tool_name,
                tool_input,
                workspace_dir=self._settings.workspace_dir,
                extra_write_dirs=self._settings.f099_lineage_write_dirs,
                lifted=lifted,
                commands=commands,
                owner_send=self._owner_send(ctx, tool_name, tool_input),
            )
        if violation is None:
            return None
        # not_compensable is a safety invariant, not a policy preference: block
        # unconditionally regardless of mode (undoability claim requires undo).
        force_block = violation == "not_compensable"
        logger.warning(
            "Harness: %s %r in a %s turn breaks the context policy (%s)",
            "refused" if (policy_mode == "enforce" or force_block) else "allowed (warn mode)",
            tool_name,
            ctx.kind,
            violation,
        )
        self._log_f026_decision(
            "harness_context_policy_violation",
            {
                "tool_name": tool_name,
                "context_kind": ctx.kind,
                "violation": violation,
                "mode": policy_mode,
            },
            session_id=session_id,
        )
        if policy_mode != "enforce" and not force_block:
            return None
        return Refusal(
            f"Tool error: '{tool_name}' is not allowed in a {ctx.kind} turn ({violation}).",
            "context_policy",
        )

    def set_ledger_store(self, store: LedgerStore | None) -> None:
        """Harness Phase 1b: durable ledger for side-effecting tool calls."""
        self._ledger_store = store

    def set_promise_gate(self, gate: PromiseGate | None) -> None:
        """F111: the turn-close promise gate, shared with the forks (the heartbeat's turns run on one)."""
        self._promise_gate = gate
        for fork in self._forks:
            fork.set_promise_gate(gate)

    def set_promise_classifier(self, scheduler: Any) -> None:
        """F111 PR B1: the stage-2 ``ClassifierScheduler``; this (root) runner's ``close`` drains it."""
        self._promise_classifier = scheduler

    def set_commitment_watcher(self, watcher: Any) -> None:
        """F111 PR B1: the overdue watcher whose dead-man line live chat replies carry; shared with the forks."""
        self._commitment_watcher = watcher
        for fork in self._forks:
            fork.set_commitment_watcher(watcher)

    def set_cancelled_roots(self, view: Callable[[UUID], bool]) -> None:
        """F099 2e: install the in-process view of cancelled roots (``ContinuationRunner.root_is_cancelled``).
        ``_authorize_tool_call`` refuses every call whose context names a root the view says is cancelled. Propagated
        to the forks, as the snapshot store is: the heartbeat's checks run on one."""
        self._root_cancelled = view
        for fork in self._forks:
            fork.set_cancelled_roots(view)

    def set_team_delivery_check(
        self, check: Callable[[ExecutionContext, dict], Awaitable[TelegramDelivery | None]] | None,
    ) -> None:
        self._team_delivery_check = check
        for fork in self._forks:
            fork.set_team_delivery_check(check)

    def set_team_outward_check(self, check: Callable[[UUID, str], Awaitable[str | None]] | None) -> None:
        """Bind the goal session's live plan check to team sends, including in worker forks."""
        self._team_outward_check = check
        for fork in self._forks:
            fork.set_team_outward_check(check)

    def set_goal_lift(
        self,
        lift: Callable[[ExecutionContext, str], bool] | None,
        note_use: Callable[[ExecutionContext, str], None] | None = None,
    ) -> None:
        """F115 per-goal tools: install the hook that says whether a turn may use a tool the owner allowed its goal
        (``nous.goals.grants.GoalToolGrants.lifts``) and the one told when such a call is authorized
        (``note_used``). None puts the defaults back (nothing lifted). Propagated to the forks, as the view of
        cancelled roots is."""
        self._goal_lift = lift if lift is not None else _no_goal_lift
        self._goal_note_use = note_use if note_use is not None else _no_goal_note_use
        for fork in self._forks:
            fork.set_goal_lift(lift, note_use)

    def set_goal_commands(self, commands: Callable[[ExecutionContext], Any] | None) -> None:
        """Install the hook that returns the entry letting a turn run any command with bash
        (``nous.goals.grants.GoalToolGrants.commands_for``), or None; None puts the default back (no turn may).
        Propagated to the forks, as the per-goal tool grant hook is."""
        self._goal_commands = commands if commands is not None else _no_goal_commands
        for fork in self._forks:
            fork.set_goal_commands(commands)

    def root_cancelled(self, root_id: UUID) -> bool:
        """F099 2e: whether the view of cancelled roots says ``root_id`` was cancelled, as ``_authorize_tool_call``
        reads it. For work that starts a side effect outside a tool call (a schedule's guard command)."""
        return self._root_cancelled(root_id)

    def set_snapshot_store(self, store: Any, workspace_dir: str) -> None:
        """Phase 2.8: compensation snapshots for compensable calls in background contexts."""
        self._snap_store = store
        self._workspace_dir = workspace_dir
        for fork in self._forks:
            fork.set_snapshot_store(store, workspace_dir)

    def set_action_review_pusher(self, pusher: Any) -> None:
        """Phase 2.8: ``async pusher(tool_name, ledger_entry_id, session_id)``
        publishing an ``action_review`` card for a compensable background
        mutation (NOUS_COMPENSATION_AUTO_REVIEW_ENABLED)."""
        self._action_review_pusher = pusher
        for fork in self._forks:
            fork.set_action_review_pusher(pusher)

    async def sweep_pending_cards(self, limit: int = 5) -> int:
        """Publish review cards whose write-ahead intent is still pending.

        The intent is stored with the pre-dispatch snapshot, so every call
        that may have changed state has one -- including a call whose process
        died mid-dispatch. The ledger outcome decides what to do with it:
        ``success``/``unknown`` (or no ledger row at all) publish the card
        and clear the intent; ``error``/``blocked`` changed nothing and just
        clear it. Rows still ``pending`` are never returned. Called at
        startup and from the execution-ledger maintenance loop. Returns the
        number of cards published. (codex P1 on #652: durable card publication)
        """
        if self._snap_store is None or self._action_review_pusher is None:
            return 0
        if not getattr(self._settings, "compensation_auto_review_enabled", False):
            return 0
        from nous.cognitive.ledger_store import effective_orphan_threshold

        try:
            pending = await self._snap_store.get_pending_cards(
                limit=limit,
                absent_ledger_after_seconds=effective_orphan_threshold(self._settings),
            )
        except Exception:
            logger.warning("Harness Phase 2.8: get_pending_cards failed", exc_info=True)
            return 0
        published = 0
        for ledger_entry_id, tool_name, status in pending:
            try:
                if status in ("error", "blocked"):
                    await self._snap_store.mark_card_published(ledger_entry_id)
                    continue
                await self._action_review_pusher(tool_name, ledger_entry_id, None)
                await self._snap_store.mark_card_published(ledger_entry_id)
                published += 1
            except Exception:
                logger.warning(
                    "Harness Phase 2.8: pending card for %s (entry %s) not published",
                    tool_name,
                    ledger_entry_id,
                    exc_info=True,
                )
        return published

    async def _acquire_write_lock(self, tool_name: str, tool_input: dict) -> asyncio.Lock | None:
        """Phase 2.8: hold the target path's lock across a write_file's
        snapshot capture AND its write, in every context. Two writes to one
        path otherwise both snapshot the same prior content, and reverting
        the later one would erase the earlier write while passing the stale
        check. Keyed on the path the handler will write.

        None when there is nothing to serialize: compensation is not wired
        (no snapshot store, so no snapshot and no revert), or no key can be
        computed for the path (a NUL byte, an unencodable name -- write_file
        refuses such a path itself). The wait is bounded: a lock still held
        after ``_WRITE_LOCK_WAIT_SECONDS`` refuses the call, and that
        SnapshotBlocksDispatch is the only thing raised here. Any other
        failure is logged and means no lock, so the snapshot capture that
        follows still runs -- and refuses an undoable write it has no lock for."""
        if tool_name != "write_file" or self._snap_store is None:
            return None
        path = None
        try:
            path = tool_input.get("path")
            if not isinstance(path, str) or not path:
                return None
            lock = write_path_lock(path, self._workspace_dir)
            await asyncio.wait_for(lock.acquire(), timeout=_WRITE_LOCK_WAIT_SECONDS)
        except TimeoutError:
            from nous.api.compensation import SnapshotBlocksDispatch

            raise SnapshotBlocksDispatch(
                f"write_file refused: another write to {path!r} still held its lock after "
                f"{_WRITE_LOCK_WAIT_SECONDS:g}s; nothing was written"
            ) from None
        except Exception as exc:
            logger.warning("Harness Phase 2.8: no path lock for write_file %r (%s: %s)", path, type(exc).__name__, exc)
            return None
        return lock

    def _written_state_persister(self, tool_name: str, entry_id: Any) -> Any:
        """``async persist(session, capture)`` the mutation awaits on its own
        session before committing (``capture["persist"]``): the written state
        lands in the compensation snapshot in the SAME transaction as the
        change, so a crash or cancellation after the commit cannot leave a
        change without a revertible record, and a rolled-back change leaves
        none (codex P1 on #652). A missing snapshot row raises, rolling the
        change back rather than committing it unrevertibly."""
        store = self._snap_store

        async def persist(session: Any, capture: dict) -> None:
            if tool_name == "resolve_decisions":
                # One item, inside its own SAVEPOINT: it merges into the snapshot's items[index].
                await store.record_written_state_in(
                    session, entry_id, capture["written"], prior=capture["prior"], item=capture["index"]
                )
            else:
                await store.record_written_state_in(
                    session, entry_id, capture["written"], extra={"prior_enabled": capture["prior_enabled"]}
                )
            capture["persisted"] = True

        return persist

    async def _after_compensable_call(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        entry_id: Any,
        session_id: str | None,
        *,
        snapshotted: bool,
        status: str,
        tool_input: dict,
        outcome: CallOutcome | None = None,
    ) -> str | None:
        """After a snapshotted call returned (any status): resolve the
        review-card intent (publish, or clear for ``error``/``blocked``). The
        DB tools' written state is NOT written here: the mutation recorded it
        in its own transaction (``_written_state_persister``), so this only
        confirms it did. The call already happened, so this never fails it;
        but a call that may have written (``success``/``unknown``) without
        that record cannot be reverted, so the card offers no Revert and the
        returned note (prefixed to the tool result) tells the caller the
        change is applied and NOT revertible."""
        recorded = True
        # ``unknown`` too: a call cancelled mid-commit may have written; its
        # written state commits with it or not at all.
        landed = status in ("success", "unknown")
        if snapshotted and landed and tool_name == "resolve_decisions":
            # Every item that wrote recorded what it wrote (the tool drops ``written`` from an item that failed).
            captures = outcome.review_capture if outcome is not None else None
            recorded = isinstance(captures, list) and all(
                capture.get("persisted") is True for capture in captures if "written" in capture
            )
        elif snapshotted and landed and tool_name == "heartbeat_check_manage":
            capture = outcome.check_capture if outcome is not None else None
            # Advisory: set inside the transaction, so a commit cancelled in
            # flight may still have rolled it back. The DB snapshot stays
            # authoritative (the card derives Revert from it).
            recorded = isinstance(capture, dict) and capture.get("persisted") is True
        # The card is published either way: when the written state is
        # missing it says the change is NOT revertible (its revert would be
        # refused), rather than leaving the user without any record of it.
        await self._maybe_push_action_review(
            ctx, tool_name, entry_id, session_id, snapshotted=snapshotted, status=status
        )
        if not recorded:
            logger.error(
                "Harness Phase 2.8: written state not recorded for %s (ledger entry %s); it cannot be reverted",
                tool_name,
                entry_id,
            )
            return (
                f"[harness] {tool_name} was applied but could NOT be made revertible (its written state "
                "was not recorded); no revert is available for this change."
            )
        return None

    def _review_card_possible(self, ctx: ExecutionContext) -> bool:
        """Whether the harness can publish its own action_review card -- the
        surface it offers Revert on -- for a call from ``ctx``: a background
        turn, with the pusher wired and auto-review on. The one definition
        the snapshot capture, its write-ahead card intent and the post-call
        publish all read."""
        return bool(
            ctx.is_background
            and self._action_review_pusher is not None
            and self._settings.compensation_auto_review_enabled
        )

    async def _maybe_push_action_review(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        entry_id: Any,
        session_id: str | None,
        *,
        snapshotted: bool,
        status: str,
    ) -> None:
        """Resolve a snapshotted background call's write-ahead card intent.

        ``success`` or ``unknown`` (a cancelled call may still have written):
        publish the action_review card -- the surface from which the user can
        invoke review.revert -- then clear the intent. ``error``/``blocked``:
        nothing changed, clear it. Fail-open: the call already happened; a
        failed publish or clear leaves the intent (stored before dispatch)
        for the pending-card sweep, never an error for the call.
        """
        if not (snapshotted and self._review_card_possible(ctx)):
            return
        try:
            if status in ("success", "unknown"):
                await self._action_review_pusher(tool_name, entry_id, session_id)
            if self._snap_store is not None:
                await self._snap_store.mark_card_published(entry_id)
        except Exception:
            logger.warning(
                "Harness Phase 2.8: action_review card for %s left to the pending-card sweep",
                tool_name,
                exc_info=True,
            )

    async def _capture_compensation_snapshot(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        tool_input: dict,
        entry_id: Any,
        outcome: CallOutcome | None = None,
    ) -> bool:
        """Capture a pre-dispatch snapshot for compensable calls in background contexts.

        Fires when something can revert from the snapshot -- an undoable
        context, or a background one whose review card can be published
        (``_review_card_possible``) -- and the call is compensable
        (``is_compensable_call``) and the snapshot store is wired. A snapshot
        nothing could revert from is never stored.
        ``undoable`` only decides whether a missing snapshot BLOCKS the call
        (compensation not wired, no durable ledger row, an oversized file,
        unreadable prior state, a failed write); elsewhere capture is
        fail-open. Called between
        _open_for_call and actual dispatch so the ledger entry_id is available
        to link the snapshot. Returns True when a snapshot was stored.

        ``tool_input`` is the call as the handler receives it (``_receive``): the
        snapshot is of the path and payload that are actually written.
        """
        from nous.api.compensation import SnapshotBlocksDispatch, snapshot_for_write_file
        from nous.api.tool_classes import is_compensable_call, tool_class

        undoable = getattr(ctx, "undoable", False)
        card = self._review_card_possible(ctx)
        if not (undoable or card):
            return False
        cls = tool_class(tool_name)
        if cls is None or not cls.compensable:
            return False
        if not is_compensable_call(tool_name, tool_input):
            return False

        def _unrevertible(reason: str) -> bool:
            # An undoable context promised this call can be undone: without a
            # snapshot it cannot, so the call is refused. Elsewhere capture is
            # fail-open -- the call runs, it just cannot be reverted.
            if undoable:
                raise SnapshotBlocksDispatch(
                    f"{tool_name} refused: this node is declared undoable but {reason}, so the call "
                    "could not be reverted"
                )
            logger.warning("Harness Phase 2.8: %s not revertible (ledger entry %s): %s", tool_name, entry_id, reason)
            return False

        if self._snap_store is None:
            return _unrevertible("compensation is not wired")
        if entry_id is None:
            return _unrevertible("no durable ledger row was written for it")
        try:
            snap_data: dict = {}
            if tool_name == "write_file":
                import hashlib

                path = tool_input.get("path", "")
                snap_data = await snapshot_for_write_file(path, self._workspace_dir)
                if snap_data.get("invalid_path"):
                    # write_file refuses this path itself, so the call cannot
                    # change anything: there is nothing to snapshot or revert.
                    return False
                if snap_data.get("oversized"):
                    return _unrevertible(f"{path!r} is too large to snapshot (exceeds 1MiB limit)")
                if snap_data.get("capture_error"):
                    return _unrevertible(f"the prior content of {path!r} could not be read")
                # The per-path lock was keyed on the path as it resolved
                # BEFORE this call waited for it; the snapshot resolved it
                # again. A symlink retargeted in between would leave this
                # write under another path's lock, where a concurrent write
                # to the real target could snapshot the same prior content.
                held = outcome.write_lock if outcome is not None else None
                if held is None:
                    # No lock at all: _acquire_write_lock could not take one.
                    return _unrevertible(f"the path lock for {path!r} could not be taken")
                if not write_path_lock_is(snap_data["full_path"], held):
                    return _unrevertible(f"{path!r} resolved to a different file while waiting for its lock")
                # Record what's about to be written so compensate_write_file can
                # detect if the file was modified between the write and the revert.
                content = (tool_input.get("content", "") or "").encode("utf-8")
                snap_data["written_content_hash"] = hashlib.sha256(content).hexdigest()
                snap_data["written_size"] = len(content)
            elif tool_name == "heartbeat_check_manage":
                # is_compensable_call admitted only action="disable". Record
                # whether the check was enabled BEFORE the call: disabling an
                # already-disabled check succeeds, and its revert must leave
                # it disabled rather than start it.
                check_name = tool_input.get("name", "")
                # A compensable call is one no other component acts on before
                # a revert. A DAG node's check is not: the DAG loop reads its
                # disable as the node's completion. Refused on an undoable
                # node; anywhere else it runs with no snapshot, so no Revert.
                # (`is True`: a stand-in store's mock answer is not a yes.)
                # Nor is a lookup that failed a no: the call counts as unrevertible.
                try:
                    dag_managed = await self._snap_store.is_dag_managed_check(check_name)
                except Exception:
                    logger.warning("Harness Phase 2.8: DAG lookup failed for check %r", check_name, exc_info=True)
                    return _unrevertible(f"whether check {check_name!r} belongs to a DAG node could not be read")
                if dag_managed is True:
                    if undoable:
                        return _unrevertible(f"check {check_name!r} belongs to a DAG node, which its disable completes")
                    return False
                try:
                    prior_enabled = await self._snap_store.check_enabled(check_name)
                except Exception:
                    logger.warning(
                        "Harness Phase 2.8: prior state lookup failed for check %r", check_name, exc_info=True
                    )
                    prior_enabled = None
                if not isinstance(prior_enabled, bool):
                    prior_enabled = None
                    if undoable:
                        return _unrevertible(f"the prior state of check {check_name!r} could not be read")
                snap_data = {
                    "check_name": check_name,
                    "action": "disable",
                    "prior_enabled": prior_enabled,
                }
                if undoable and outcome is not None:
                    # A disable that cancels an active run is not undoable:
                    # manage_check refuses it, under its mutation lock.
                    outcome.check_refuse_if_running = True
            elif tool_name == "resolve_decisions":
                # Per item, the prior review state the revert restores. The
                # state each item writes is recorded in its own SAVEPOINT
                # (_written_state_persister); the revert applies only while
                # every decision still carries all of it. An id that is not a
                # UUID or not found records prior None: that item can change
                # nothing, so the revert skips it and the call stays revertible.
                resolutions = tool_input.get("resolutions")
                if not isinstance(resolutions, list) or not resolutions:
                    return False  # nothing to resolve (dispatch refuses a non-list), nothing to revert
                items: list[dict] = []
                for resolution in resolutions:
                    decision_id = str(resolution.get("decision_id") or "") if isinstance(resolution, dict) else ""
                    try:
                        prior = await self._snap_store.decision_state(decision_id)
                    except ValueError:
                        prior = None
                    items.append({"decision_id": decision_id, "prior": prior})
                snap_data = {"items": items}
            else:
                return False
            await self._snap_store.capture(
                ledger_entry_id=entry_id,
                tool_name=tool_name,
                snapshot_data=snap_data,
                # Write-ahead card intent (codex P1 on #652): stored before
                # the side effect, so no crash after it can lose the card.
                card_pending=card,
            )
            if tool_name in ("resolve_decisions", "heartbeat_check_manage") and outcome is not None:
                # The written state is recorded by the mutation itself, in
                # its own transaction (see _written_state_persister).
                outcome.persist_written = self._written_state_persister(tool_name, entry_id)
            if tool_name == "write_file" and outcome is not None:
                # Bind the write to the file just snapshotted -- write_file
                # re-resolves the path and refuses if it now names another --
                # and to the state recorded there, which it verifies right
                # before its rename. The fence lets a revert stop this write
                # if the call is cancelled and its worker thread outlives it.
                outcome.write_target = snap_data["full_path"]
                outcome.write_expected = snap_data["prior_sha256"] if snap_data["existed"] else ABSENT
                outcome.write_fence = register_write_fence(str(entry_id))
            return True
        except SnapshotBlocksDispatch:
            raise
        except Exception as exc:
            logger.warning("Harness Phase 2.8: snapshot capture failed for %s", tool_name, exc_info=True)
            return _unrevertible(f"its snapshot could not be stored ({type(exc).__name__})")

    def _registered_for_turn(self, ctx: ExecutionContext, name: str) -> bool:
        if name == "send_file" and ctx.chat_delivery is not None:
            return self._dispatcher.is_registered(name, owner_chat=True)
        return self._dispatcher.is_registered(name)

    async def _ledger_open(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        tool_input: dict,
        turn: int | None,
    ) -> Any:
        """Open a durable row before dispatch. Phase 1b policy: FAIL OPEN.

        Returns the row id — or, when the write failed or timed out, the
        client-generated id of a write that may still have committed (a later
        close on a missing row is a harmless no-op). None when the call is not
        side-effecting or no store is wired.
        """
        if self._ledger_store is None:
            return None
        if not self._registered_for_turn(ctx, tool_name):
            # A name nothing registered cannot have run, and it is model-chosen
            # text: no durable row, so it never reaches the tool_name column.
            return None
        try:
            return await self._ledger_store.open_entry(
                context=ctx,
                tool_name=tool_name,
                tool_input=tool_input,
                turn=turn,
            )
        except LedgerWriteError as exc:
            logger.warning(
                "Harness: execution ledger open failed for %s (%s) — call proceeds: %s",
                tool_name,
                ctx.kind,
                exc,
            )
            return exc.entry_id

    async def _ledger_close(
        self,
        entry_id: Any,
        status: str,
        result_summary: str | None,
        output_of: str | None = None,
        *,
        external_ref: str | None = None,
        keyed: bool = False,
    ) -> None:
        """Close a durable row, shielded: a cancellation arriving now must not
        leave the row 'pending'. The task is strongly referenced until done.
        ``output_of`` names the tool when ``result_summary`` is its raw output;
        ``external_ref`` is the provider's id (Phase 2b), on every close path."""
        if self._ledger_store is None or entry_id is None:
            return
        task = asyncio.ensure_future(
            self._ledger_close_now(entry_id, status, result_summary, output_of, external_ref, keyed)
        )
        self._ledger_pending_tasks.add(task)
        task.add_done_callback(self._ledger_pending_tasks.discard)
        await asyncio.shield(task)

    async def _ledger_close_now(
        self,
        entry_id: Any,
        status: str,
        result_summary: str | None,
        output_of: str | None,
        external_ref: str | None = None,
        keyed: bool = False,
    ) -> None:
        try:
            await self._ledger_store.close_entry(
                entry_id,
                status=status,
                result_summary=result_summary,
                output_of=output_of,
                external_ref=external_ref,
                keyed=keyed,
            )
        except LedgerWriteError as exc:
            logger.warning(
                "Harness: execution ledger close failed (row stays pending until the sweep): %s",
                exc,
            )

    async def _ledger_blocked(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        tool_input: dict,
        turn: int | None,
        refused_by: str,
        *,
        idempotency_key: str | None = None,
    ) -> None:
        """A side-effecting call the harness refused. ``refused_by`` is a code
        (``offered_set`` / ``action_gate`` / ``context_policy`` / ``duplicate`` /
        ``internal_only`` -- see ``ledger_store.REFUSAL_CODES``), never the refusal's prose."""
        if self._ledger_store is None or not self._registered_for_turn(ctx, tool_name):
            return  # an unregistered name could not have run (see _ledger_open)
        try:
            await self._ledger_store.record_blocked(
                context=ctx,
                tool_name=tool_name,
                tool_input=tool_input,
                turn=turn,
                refused_by=refused_by,
                idempotency_key=idempotency_key,
            )
        except LedgerWriteError as exc:
            logger.warning("Harness: execution ledger blocked-row write failed: %s", exc)

    async def _open_for_call(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        tool_input: dict,
        turn: int | None,
        keys_this_turn: set[str],
    ) -> tuple[Any, str | None, Suppressed | None]:
        """Open the durable row: ``(entry id, idempotency key, suppression)``.

        Harness Phase 2b. An unkeyed call keeps Phase 1b exactly (fail open).
        A keyed send is dispatched only after its row exists AND its dispatch
        is claimed; a held key suppresses it; any ledger failure refuses it --
        fail closed, since a duplicate could not be ruled out.
        ``keys_this_turn`` holds the keys this loop invocation dispatched.
        """
        if self._ledger_store is None or not self._registered_for_turn(ctx, tool_name):
            return None, None, None
        key = idempotency_key(
            ctx,
            tool_name,
            tool_input,
            default_chat_id=self._settings.telegram_chat_id,
        )
        if key is None:
            return await self._ledger_open(ctx, tool_name, tool_input, turn), None, None
        try:
            entry_id = await self._ledger_store.open_entry(
                context=ctx,
                tool_name=tool_name,
                tool_input=tool_input,
                turn=turn,
                idempotency_key=key,
            )
            if not await self._ledger_store.claim_dispatch(entry_id):
                raise LedgerWriteError(entry_id, RuntimeError("dispatch claim lost"))
        except DuplicateSend as dup:
            await self._ledger_blocked(ctx, tool_name, tool_input, turn, "duplicate", idempotency_key=key)
            return None, key, self._suppression(dup.held, same_turn=key in keys_this_turn)
        except LedgerWriteError as exc:
            logger.error("Harness: keyed %s refused, execution ledger could not record it: %s", tool_name, exc)
            await self._ledger_close(exc.entry_id, "error", "ledger write failed; send refused", keyed=True)
            return (
                None,
                key,
                Suppressed(
                    "Send refused: the execution ledger could not record this send, so a duplicate "
                    "cannot be ruled out. Retry later.",
                    True,
                ),
            )
        keys_this_turn.add(key)
        return entry_id, key, None

    def _receive(self, tool_name: str, tool_input: Any) -> ReceivedCall:
        """The call as its tool receives it (``ToolDispatcher.receive``). Every path that dispatches asks this once,
        after the old names are resolved and before anything judges or records the call, and everything after it, the
        dispatch included, sees these arguments. The assistant message keeps what the model emitted. A dispatcher
        without it -- a test double -- receives the input as it is."""
        receive = getattr(self._dispatcher, "receive", None)
        received = receive(tool_name, tool_input) if callable(receive) else None
        return received if isinstance(received, ReceivedCall) else ReceivedCall(tool_input)

    @staticmethod
    def _suppression(held: HeldKey, *, same_turn: bool) -> Suppressed:
        """Decided by ATTEMPT, never by wording: a retry rewrites the subject,
        so a key held from an earlier turn (a relaunch, an F061 attempt, a
        delivery retry) is simply "already sent" -- a reply that mentioned
        labels there would teach the retry how to send a duplicate. Only a
        second send of the same key within one turn is asked for a label."""
        when = held.created_at.isoformat(timespec="seconds") if held.created_at else "an earlier time"
        ref = f" (ref {held.external_ref})" if held.external_ref else ""
        if held.status != "success":
            return Suppressed(
                f"A send to the same recipients from this task is {held.status} since {when}{ref}; "
                "not sending again, to avoid a duplicate.",
                True,
            )
        if not same_turn:
            return Suppressed(f"Already sent at {when}{ref}; not sending it again.", False)
        return Suppressed(
            f"This turn already sent to the same recipients at {when}{ref}. If this is "
            "intentionally a second message, call again with a distinct send_label.",
            True,
        )

    def _log_compaction_guard(self, event_type: str, data: dict, session_id: str) -> None:
        """Fire-and-forget persistence of an F059 guard verdict.

        Same fire-and-forget shape as `_log_f026_decision` — never
        blocks the compaction path on DB I/O.
        """
        try:
            asyncio.create_task(self._brain.emit_event(event_type, data, session_id=session_id))
        except Exception:  # noqa: BLE001
            logger.debug("F059 guard persistence failed (suppressed)", exc_info=True)

    async def _call_gate_model(self, prompt: str) -> str:
        """F026: Call a Haiku-class model for Tier 3 action gating."""
        if not self._api:
            return '{"approved": true, "reason": "api-not-initialized"}'
        # F108: ActionGate passes only the prompt, so the loop that asked for the check sets the turn's context
        # around it (``_gate_call_context``); the call is labelled action_gate whatever that context's purpose.
        turn = current_fallback()
        resp = await self._call_api(
            system_prompt="You are a safety gate. Respond only with JSON.",
            messages=[{"role": "user", "content": prompt}],
            tools=None,
            skip_thinking=True,
            model_override=self._settings.action_gating_model,
            call_context=CallContext(purpose="action_gate")
            if turn is None
            else dataclasses.replace(turn, purpose="action_gate", stats=None, cache_ttl=None),
        )
        return self._extract_text(resp.content)

    def _pin_effort(self, ctx: ExecutionContext, turn: TurnModel) -> None:
        """Snapshot before any await, even when the first profile save is still to come."""
        directory = getattr(self._settings, "_model_providers", None)
        if directory is not None and turn.effort is None:
            call = self._call_context(
                ctx,
                purpose=purpose_for_context(ctx.kind, self._is_fork),
                session_id=ctx.session_id,
                turn_id=None,
                turn_number=None,
                frame_id=None,
            )
            turn.effort = directory.profile.effort_for(call.job)

    @staticmethod
    def _call_context(
        ctx: ExecutionContext,
        *,
        purpose: str,
        session_id: str | None,
        turn_id: UUID | None,
        turn_number: int | None,
        frame_id: str | None,
        trace_id: str | None = None,
    ) -> CallContext:
        """F108: the context a turn's model calls carry, built from the turn's own locals and its ExecutionContext,
        never from the runner's instance fields, which a concurrent session overwrites (bug 6)."""
        return CallContext(
            purpose=purpose,
            session_id=session_id,
            parent_session_id=ctx.parent_session_id,
            turn_id=turn_id,
            turn_number=turn_number,
            frame_id=frame_id,
            subtask_id=ctx.subtask_id,
            dag_id=ctx.dag_id,
            goal_root=ctx.root_intention_id,
            trace_id=trace_id,
            cache_ttl="1h" if ctx.box is not None else None,
            turn_model=ctx.turn_model if purpose != "compaction" else None,
            private_mail=ctx.mail.opened or ctx.mail.allowed is not None,
            review=ctx.review,
            required_tools=ctx.worker_tools or frozenset(),
            plan_origin="chat" if ctx.chat_delivery else "team" if ctx.one_folder else ctx.kind,
        )

    @staticmethod
    def _gate_call_context(call_context: CallContext) -> AbstractContextManager[CallContext]:
        """F108: around an F026 gate check, the turn's context for the gate's model call (``_call_gate_model``).
        ActionGate takes no context, so it rides in the ``model_call_context`` fallback, which the gate's call reads
        in the same context. Wrap only the awaited check, never a ``yield``."""
        fields = {f.name: getattr(call_context, f.name) for f in dataclasses.fields(call_context)}
        return model_call_context(**{**fields, "purpose": "action_gate", "turn_model": None})

    def _get_session_lock(self, session_id: str) -> asyncio.Lock:
        """Per-session lock for serializing run_turn / stream_chat against
        end_conversation. Created on first use; gone once nobody holds it or waits for it.
        """
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def set_dispatcher(self, dispatcher: Any) -> None:
        """Set the tool dispatcher for tool loop execution."""
        self._dispatcher = dispatcher

    def set_dag_store(self, dag_store: Any) -> None:
        """F064.1: late-bind the DAGStore for activity-ping writes.

        Wired in main.py after DAGStore is constructed. None-safe — the
        ping helper short-circuits when this isn't set, so chat sessions
        and tests without DAG infra continue to work unchanged.
        """
        self._dag_store = dag_store

    def set_api_client(self, client: AnthropicClient) -> None:
        """Set a pre-initialized API client (shared with handlers)."""
        self._api = client
        self._api_shared = True

    def set_context_logger(self, ctx_logger: Any) -> None:
        """F035.4: Set context logger. Propagated to the forks, so the heartbeat's model calls are logged too."""
        self._context_logger = ctx_logger
        if self._settings.context_log_forks_enabled:
            for fork in self._forks:
                fork.set_context_logger(ctx_logger)

    def set_tool_call_recorder(self, rec: ToolCallRecorder | None) -> None:
        """F108: the recorder every tool call is handed to (None records nothing). Propagated to the forks, as
        the snapshot store is: the heartbeat's checks run on one, and a fork made later copies it."""
        self._tool_call_recorder = rec
        for fork in self._forks:
            fork.set_tool_call_recorder(rec)

    def _get_context_window_size(self, model: str | None = None) -> int:
        """Get configured or auto-detected context window size."""
        return self._settings._get_context_window(model or self._settings.model)

    async def start(self) -> None:
        """Initialize the API client based on configured backend."""
        if self._api is None:
            self._api = create_client(self._settings)
            await self._api.start()

    def fork(self, api_client: AnthropicClient) -> AgentRunner:
        """Create a sibling runner sharing cognitive layer and dispatcher.

        The forked runner uses its own API client (isolated connection pool)
        but shares the cognitive layer and tool dispatcher with the parent.
        Useful for background tasks like heartbeat that shouldn't contend
        with the main runner's httpx pool.

        The caller owns the api_client lifecycle — fork() does not close it.
        """
        forked = AgentRunner(self._cognitive, self._brain, self._heart, self._settings)
        forked._api = api_client
        forked._api_shared = True  # caller owns lifecycle
        if self._dispatcher is not None:
            forked._dispatcher = self._dispatcher
        # Share execution ledgers so heartbeat/subtask sessions appear in dashboard
        forked._ledgers = self._ledgers
        forked._ledger_store = self._ledger_store  # harness Phase 1b
        forked._ledger_pending_tasks = self._ledger_pending_tasks
        forked._turns_pending = self._turns_pending
        # Phase 2.8: compensation wiring -- copied now, and propagated by the
        # setters if it is wired after this fork exists.
        forked._snap_store = self._snap_store
        forked._workspace_dir = self._workspace_dir
        forked._action_review_pusher = self._action_review_pusher
        forked._root_cancelled = self._root_cancelled  # F099 2e: and set_cancelled_roots propagates a later view
        forked._team_delivery_check = self._team_delivery_check
        forked._team_outward_check = self._team_outward_check
        forked._goal_lift = self._goal_lift  # F115: and set_goal_lift propagates later hooks
        forked._goal_note_use = self._goal_note_use
        forked._goal_commands = self._goal_commands  # and set_goal_commands propagates a later one
        forked._tool_call_recorder = self._tool_call_recorder  # F108: and set_tool_call_recorder propagates a later one
        forked._promise_gate = self._promise_gate  # F111: and set_promise_gate propagates a later one
        forked._promise_gate_slots = self._promise_gate_slots  # F111: one cap for the process's gate writes
        forked._promise_gate_tasks = self._promise_gate_tasks  # F111: and one set, so close() drains the forks' too
        forked._commitment_watcher = self._commitment_watcher  # F111 PR B1: and set_commitment_watcher propagates
        # F035.4: the heartbeat's checks, triage and callbacks run on a fork; sharing
        # the logger gives their model calls context_log rows. It was withheld after the
        # April 2026 triage hang (0d1d45e3), when the logger's fire-and-forget writes held
        # no strong ref and had no bound; they now have both (ContextLogger._bounded).
        # NOUS_CONTEXT_LOG_FORKS_ENABLED=false restores the withholding.
        if self._settings.context_log_forks_enabled:
            forked._context_logger = self._context_logger
        # The heartbeat is the only caller of fork(); its calls log as "heartbeat",
        # so they stay out of the chat views of the shared ring.
        forked._fork_call_type = HEARTBEAT_CALL_TYPE
        # F108: the model-call rows take their purpose from each turn's kind instead (a dynamic check is a
        # background_check, not heartbeat); the fork only rules out chat.
        forked._is_fork = True
        self._forks.add(forked)
        return forked

    async def close(self) -> None:
        """Clean up API client (skip if shared — caller manages lifecycle), after the promise gate's work in flight:
        a run and then its error row are each bounded by ``PROMISE_GATE_TIMEOUT_SECONDS``, so wait up to twice that
        (an error row started during the wait included), then cancel what is left."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2 * PROMISE_GATE_TIMEOUT_SECONDS
        while self._promise_gate_tasks:
            pending = set(self._promise_gate_tasks)
            remaining = deadline - loop.time()
            if remaining <= 0:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                break
            await asyncio.wait(pending, timeout=remaining)
        if self._promise_classifier is not None:
            # F111 PR B1: after the gate (which submits to it). Only the root holds the scheduler (fork() does not
            # copy it), so a fork's close never cancels the process's stage-2 calls. Bounded (5 s, then cancelled; a
            # cancelled call stores nothing).
            await self._promise_classifier.close()
        if self._api and not self._api_shared:
            await self._api.close()
        self._api = None

    @resource_link_scope(reuse=True)
    async def run_turn(
        self,
        session_id: str,
        user_message: str,
        attachments: list[Attachment] | None = None,
        agent_id: str | None = None,
        user_id: str | None = None,
        user_display_name: str | None = None,
        platform: str | None = None,
        system_prompt_prefix: str | None = None,
        skip_episode: bool = False,
        is_subtask: bool = False,
        max_tool_calls: int | None = None,
        model_override: str | None = None,
        tool_filter: list[str] | None = None,  # F034.5: restrict available tools
        is_background: bool = False,
        # F061: per-call tool injection + forced terminal tool. Used only by
        # the hardened subtask executor; chat sessions leave both at default.
        # Routed straight through to _tool_loop without affecting the global
        # ToolDispatcher (so no leak risk on crash).
        extra_tools: dict[str, tuple[dict, Any]] | None = None,
        force_tool_on_penultimate: str | None = None,
        # F064.1: when the caller is the DAG-managed subtask worker, this
        # carries the DAGNode.id so _tool_loop can fire activity pings to
        # `dag_nodes.last_activity_at`. None on chat / non-DAG paths — ping
        # site short-circuits.
        dag_node_id: UUID | None = None,
        # Harness Phase 1a: which harness path runs this turn. Callers that
        # start a background turn name it; chat/MCP pass interactive/mcp.
        context: ExecutionContext | None = None,
        # F099 2e: when given, the dict the tool loop accumulates its usage into, call by call, so the caller
        # can read what the calls that returned cost when the turn raises, times out or is cancelled. Callers
        # pass {"input_tokens": 0, "output_tokens": 0, "tool_calls": 0}. Only the continuation runner does.
        usage_out: dict[str, int] | None = None,
        # Team runs share cap evidence with the executor for the partial report. See _tool_loop.
        token_cap: int | None = None,
        stop_check: Callable[[], Awaitable[bool]] | None = None,
        extend_cap: Callable[[int, team_task.CapEvidence], Awaitable[int | None]] | None = None,
        cap_evidence: team_task.CapEvidence | None = None,
        max_rounds: int | None = None,  # F125: the rounds of this turn; None: NOUS_MAX_TURNS
        # A team task's images (``team_task.image_block``): before the user message's text, counted in IMAGES_PER_TURN.
        # Not attachments: nothing of them is kept, ingested or remembered.
        first_images: list[dict] | None = None,
        about: OwnerUpdate | None = None,
        turn_model_out: TurnModel | None = None,
    ) -> tuple[str, TurnContext, dict[str, int]]:
        """Execute a single conversational turn.

        Steps:
        1. Get or create Conversation for session_id
        2. Call cognitive.pre_turn() -> TurnContext
        3. Append user message to conversation history
        4. Build system prompt (cognitive context + frame instructions)
        5. Run tool loop: call API, dispatch tools, repeat until done
        6. Extract response text from final API response
        7. Append assistant message to conversation history
        8. Call cognitive.post_turn() with TurnResult
        9. Safety net: check if decision frame but no record_decision called
        10. Return (response_text, turn_context)
        """
        _agent_id = agent_id or self._settings.agent_id
        _ctx = resolve_context(context, is_background=is_background, session_id=session_id)
        turn_model = turn_model_out or TurnModel()
        self._pin_effort(_ctx, turn_model)
        if model_override is None and _ctx.kind in ("mcp", "dag_summary", "background"):
            from nous.llm.jobs import override

            model_override = override(self._settings, purpose_for_context(_ctx.kind, self._is_fork), None)
        if _ctx.kind == "interactive":
            _ctx = dataclasses.replace(_ctx, outside=OutsideMark(bool(_ctx.outside)), mail=MailTurn())
            _ctx.read_update(about)
        is_background = _ctx.is_background

        # Refresh session activity synchronously BEFORE any long-running
        # work. The event-bus path (turn_completed) only fires after the
        # entire LLM+tool loop completes — a multi-minute turn for a
        # session whose _last_activity was already past threshold would
        # otherwise be closed mid-stream by a monitor tick. The bus is
        # async-queued so emitting message_received here would leave a
        # residual race; the synchronous touch eliminates it.
        #
        # #462: a background turn (heartbeat/subtask) still touches its own
        # session entry — so the monitor won't close it mid-turn and will
        # later reclaim its runner state — but touch(is_background=True) does
        # not reset the global sleep timer and flags the session for exclusion
        # from the sleep gate. Foreground turns still close the race and re-arm
        # the timer.
        if self._session_monitor is not None:
            try:
                self._session_monitor.touch(session_id, _agent_id, is_background=is_background)
            except Exception:
                logger.debug("session_monitor.touch failed (suppressed)", exc_info=True)

        # Per-session lock: serializes the entire turn body against
        # end_conversation. Without this, end_conversation could pop
        # _conversations[sid] during one of cognitive.end_session's
        # internal awaits while a fresh run_turn coroutine has interleaved
        # and is mid-turn — the new turn would be orphaned. The lock is
        # released automatically on every exit path (return, raise).
        async with self._get_session_lock(session_id), goal_scope(_ctx.root_intention_id):
            _turn_started = datetime.now(UTC) if self._tool_call_recorder else None  # F108: the turn row's start
            conversation = await self._get_or_create_conversation(session_id)
            self._owner_links(_ctx, conversation, user_message)

            # 2. Pre-turn (F4: plumb conversation_messages for dedup)
            # Filter to user messages first, then take last 8 (D7: window = user turns)
            # F024 F6: content may be a multimodal list — use text_content (or the
            # str content) so dedup/cognitive layer never sees block dicts.
            recent_messages = [
                (m.text_content or (m.content if isinstance(m.content, str) else ""))
                for m in conversation.messages
                if m.role == "user"
            ][-8:]
            # F110: the message the user is replying to (in-session, or the channel's last reply on a new session).
            _referent = self._referent_kwargs(conversation, session_id, _ctx)
            turn_context = await self._cognitive.pre_turn(
                _agent_id,
                session_id,
                user_message,
                conversation_messages=recent_messages or None,
                user_id=user_id,
                user_display_name=user_display_name,
                skip_episode=skip_episode,
                is_subtask=is_subtask,
                **(
                    {"turn_model": model_override or self._settings.model}
                    if model_override or "/" in self._settings.model else {}
                ),
                **({"about": about} if about is not None else {}),
                # F110: only passed when set, so test doubles of pre_turn see the call unchanged.
                **_referent,
                # F098: only passed when known, so callers without a channel
                # (and test doubles of pre_turn) see the call unchanged.
                **({"channel": _ctx.channel} if _ctx.channel else {}),
                # A legacy call without a context does not establish who wrote the prompt.
                context_kind=context.kind if context is not None else None,
                **self._entity_profile_kwargs(_ctx, session_id),  # F119 PR 3
                # F123: a task whose tool list holds a tool that sends things out; passed only then.
                **(
                    {"without_memory": True}
                    if worker_options.sends_out(_ctx.worker_tools) or _ctx.review
                    else {}
                ),
                # F124: such a run of a team's member is not shown the list of rules either; passed only then.
                **(
                    {"without_rules": True}
                    if _ctx.solo_box is not None or _ctx.review or (
                        _ctx.team_task is not None and worker_options.sends_out(_ctx.worker_tools)
                    )
                    else {}
                ),
                # A turn of a team: nothing is stored from it by itself; passed only then.
                **({"writes_no_memory": True} if _ctx.writes_no_memory else {}),
                # F091: same conversation-derived number context_log records,
                # computed here BEFORE the user message is appended below —
                # matching how _current_turn_number is derived after the
                # append, so both name the same turn.
                turn_number=(len(conversation.messages) + 2) // 2,
            )
            if getattr(turn_context, "reads_mail_report", False) is True:  # test doubles of pre_turn may lack it
                _ctx.read_mail_report()
            if turn_context.decision_id:
                # F099 Phase 0a: the Plan decision reaches dispatch(), so a spawn
                # tool can record why the work was started.
                _ctx = dataclasses.replace(_ctx, decision_id=turn_context.decision_id)

            # 3. Append user message (text-only; upgraded to multimodal after censor check)
            conversation.messages.append(Message(role="user", content=user_message, text_content=user_message))
            usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
            # F108: the turn's own id, a local like the number (numbers repeat after compaction, ids never do),
            # minted before the censor check so a blocked turn has its row too.
            _turn_id = uuid4()
            # F108: the turn's call counter, here so the turn row can count the calls of a turn that raised.
            _call_indexes = itertools.count()

            # 3b. Censor block check — skip LLM if input was blocked
            if turn_context.censor_blocked:
                response_text = turn_context.censor_block_reason or "I can't process that request."
                if self._tool_call_recorder:
                    self._note_turn(
                        _ctx,
                        turn_id=_turn_id,
                        session_id=session_id,
                        # The number the main path takes below, at the same point (after the user message).
                        turn_number=(len(conversation.messages) + 1) // 2,
                        turn_context=turn_context,
                        trigger=user_message,
                        reply=response_text,
                        error=None,
                        claim_check=None,
                        call_indexes=_call_indexes,
                        started_at=_turn_started,
                    )
                self._remember_reply(_ctx, session_id, response_text, error=None)  # F110: beside the row's gate
                conversation.messages.append(Message(role="assistant", content=response_text))
                turn_result = TurnResult(response_text=response_text)
                await self._cognitive.post_turn(
                    _agent_id,
                    session_id,
                    turn_result,
                    turn_context,
                    is_background=is_background,
                )
                return response_text, turn_context, usage

            # 3c. F024: upgrade the just-appended user message to multimodal
            # (only reached when NOT censor-blocked, so base64 never lands on the
            # censor early-return path). valid_attachments is referenced later in
            # the compaction finally + memory-record success branch, so it must be
            # defined on every path — including when the feature is off.
            valid_attachments: list[Attachment] = []
            if attachments and self._settings.attachments_enabled:
                _ctx.private_reads.add("attachment")
                warnings: list[str] = []
                _total_text_bytes = 0  # aggregate text-file size guard
                for att in attachments[: self._settings.attachments_max_per_message]:
                    err = await asyncio.to_thread(validate_attachment, att)
                    if err:
                        warnings.append(err)
                        continue
                    if att.content_type == "text_file":
                        if _total_text_bytes + att.size_bytes > MAX_TOTAL_TEXT_FILE_SIZE:
                            warnings.append(
                                f"\U0001f4ce {att.filename} skipped — total text-file size "
                                f"exceeds {MAX_TOTAL_TEXT_FILE_SIZE // (1024 * 1024)} MB."
                            )
                            continue
                        _total_text_bytes += att.size_bytes
                    valid_attachments.append(att)
                # F024 Fix A: resolve the active episode once so attachment memory
                # links into the graph. pre_turn already created the episode.
                episode_id = self._cognitive.get_active_episode_id(session_id)
                for att in valid_attachments:
                    await attachment_store.persist_attachment(att, session_id=session_id, settings=self._settings)
                    # F024: ingest text/code file bodies here, while data_base64 is
                    # still populated — the compaction finally clears it before the
                    # success branch runs, so this must precede the tool loop.
                    await attachment_store.maybe_ingest_text_file(
                        self._heart, self._settings, att, session_id=session_id, episode_id=episode_id
                    )
                    await attachment_store.maybe_ingest_pdf(
                        self._heart,
                        self._settings,
                        att,
                        session_id=session_id,
                        episode_id=episode_id,
                        llm_client=self._api,
                    )
                msg_text = (
                    ("\n".join(warnings) + ("\n\n" + user_message if user_message else "")).strip()
                    if warnings
                    else user_message
                )
                if valid_attachments:
                    conversation.messages[-1] = Message(
                        role="user",
                        content=await asyncio.to_thread(build_content_blocks, msg_text, valid_attachments),
                        attachments=valid_attachments,
                        text_content=user_message,
                    )
                elif warnings:
                    conversation.messages[-1] = Message(role="user", content=msg_text, text_content=msg_text)
            if first_images:
                conversation.messages[-1] = Message(
                    role="user",
                    content=[*first_images, {"type": "text", "text": user_message}],
                    text_content=user_message,
                )

            # F026: Get/create execution ledger and set turn
            ledger = self._get_or_create_ledger(session_id)
            ledger.set_turn((len(conversation.messages) + 1) // 2)

            # F035.4: Store current context for context logger
            self._current_session_id = session_id
            self._current_turn_number = (len(conversation.messages) + 1) // 2
            # F091: snapshot HERE, in the same synchronous stretch as the write.
            # Capturing at the _tool_loop call site was still too late — history
            # compaction awaits pre_compaction/compact/_save_conversation in
            # between, and a concurrent session can overwrite the shared field
            # across any of them.
            _turn_number_local = self._current_turn_number
            self._current_frame_id = turn_context.frame.frame_id if turn_context.frame else "unknown"
            self._current_call_type = "subtask" if is_subtask else "chat"
            # F108: a history summary made for this turn is recorded with the turn, as compaction.
            _compaction_call_context = self._call_context(
                _ctx,
                purpose="compaction",
                session_id=session_id,
                turn_id=_turn_id,
                turn_number=_turn_number_local,
                frame_id=turn_context.frame.frame_id if turn_context.frame else None,
                trace_id=_trace_id_of(turn_context),
            )

            # 4-6. Build system prompt and run tool loop
            response_text = ""
            tool_results: list[ToolResult] = []
            error = None
            try:
                corrections = self._pending_corrections.pop(session_id, None)
                system_prompt = self._build_system_prompt(
                    turn_context,
                    platform=platform,
                    ledger=ledger,
                    corrections=corrections,
                )
                turn_model.plan_rules = getattr(turn_context, "fixed_rules", ())
                turn_model.shown_facts = list(getattr(turn_context, "shown_facts", ()))
                # F036: Handle system_prompt_prefix for both str and dict paths
                if system_prompt_prefix:
                    if isinstance(system_prompt, dict):
                        # Prefix is stable across session — prepend to static tier
                        existing = system_prompt.get("static", "")
                        system_prompt["static"] = (
                            system_prompt_prefix + "\n\n" + existing if existing else system_prompt_prefix
                        )
                    elif _ctx.coordinator:
                        # Keep the skill cacheable even when the rest of the prompt is flat and includes the clock.
                        system_prompt = {"static": system_prompt_prefix, "dynamic": system_prompt}
                    else:
                        system_prompt = system_prompt_prefix + "\n\n" + system_prompt

                # Layer 2: History compaction (Spec 008.1)
                messages = self._format_messages(conversation)
                # F036: Compactor needs flat string for token estimation
                _flat_prompt = (
                    "\n\n".join(v for v in system_prompt.values() if v)
                    if isinstance(system_prompt, dict)
                    else system_prompt
                )
                if self._compactor and self._settings.compaction_enabled:
                    system_tokens = self._compactor.estimator.estimate(_flat_prompt)
                    model = model_override or self._settings.model
                    if portable(model):
                        definitions = self._offered_tools(
                            _ctx, turn_context.frame.frame_id, is_subtask=is_subtask, tool_filter=tool_filter,
                            refuse_active=getattr(turn_context, "refuse_active", False), extra_tools=extra_tools,
                        )
                        preview = self._tool_loading_context(
                            CallContext(), _ctx, turn_context.frame.frame_id, tool_filter
                        )
                        preview = self._open_tool_window(preview, definitions, model)
                        if preview.tool_window:
                            definitions = preview.tool_window.portable_tools(preview.tool_window.tools)
                        system_tokens += tool_loading.tokens_est(definitions)
                    history_tokens = self._compactor.estimator.estimate_messages(messages)
                    if self._compactor.should_compact(system_tokens, history_tokens, model):
                        lock = self._compaction_locks.setdefault(session_id, asyncio.Lock())
                        async with lock:
                            messages = self._format_messages(conversation)
                            history_tokens = self._compactor.estimator.estimate_messages(messages)
                            if self._compactor.should_compact(system_tokens, history_tokens, model):
                                cut_point = self._compactor.find_cut_point(
                                    messages, self._compactor.keep_recent(model)
                                )
                                if cut_point > 0:
                                    self._isolate_mail(conversation, messages, cut_point)
                                    snapshot = messages[:cut_point]
                                    await self._cognitive.pre_compaction(
                                        agent_id=_agent_id,
                                        session_id=session_id,
                                        message_snapshot=snapshot,
                                        **({"writes_no_memory": True} if _ctx.writes_no_memory else {}),
                                    )
                                    await self._compactor.compact(
                                        conversation,
                                        messages,
                                        call_api=functools.partial(
                                            self._call_api, call_context=_compaction_call_context
                                        ),
                                        cut_point=cut_point,
                                    )
                                    await self._save_conversation(_agent_id, session_id, conversation)
                else:
                    system_tokens = len(_flat_prompt) // 4
                    history_tokens = sum(len(m.get("content", "")) // 4 for m in messages)

                logger.info(
                    "Context health: messages=%d, system_tokens~=%d, history_tokens~=%d, frame=%s",
                    len(messages),
                    system_tokens,
                    history_tokens,
                    turn_context.frame.frame_id if turn_context else "unknown",
                )

                # F071: scope the per-turn exclusion set to the tool loop —
                # the only call site that invokes recall_deep. set just before
                # entry, reset in `finally` so the contextvar restores even on
                # raise. Concurrent turns each get an isolated copy (ContextVar
                # is per-asyncio-Task).
                _f071_token = CURRENT_TURN_EXCLUDE_IDS.set(_build_exclude_ids(self._settings, turn_context))
                # F024 F2/F3: compact the live user message (strip base64) on BOTH
                # success and exception. Outer try wraps the F071 try/finally so
                # this runs after the contextvar reset on every path.
                try:
                    try:
                        response_text, tool_results, usage, thinking_blocks = await self._tool_loop(
                            system_prompt=system_prompt,
                            conversation=conversation,
                            frame_id=turn_context.frame.frame_id,
                            session_id=session_id,
                            turn_number=_turn_number_local,  # F091, see capture above
                            turn_id=_turn_id,  # F108
                            call_indexes=_call_indexes,  # F108
                            trace_id=_trace_id_of(turn_context),  # F108: on the turn's model-call rows
                            is_subtask=is_subtask,
                            max_tool_calls=max_tool_calls,
                            model_override=model_override,
                            user_message=user_message,
                            ledger=ledger,
                            tool_filter=tool_filter,
                            is_background=is_background,
                            extra_tools=extra_tools,
                            force_tool_on_penultimate=force_tool_on_penultimate,
                            dag_node_id=dag_node_id,
                            refuse_active=getattr(turn_context, "refuse_active", False),  # F078 R6
                            context=_ctx,  # harness Phase 1a
                            turn_model=turn_model,
                            usage_out=usage_out,
                            **({"images_sent": len(first_images)} if first_images else {}),
                            # Passed only for a team's run, so every other call is as before.
                            **({"token_cap": token_cap} if token_cap is not None else {}),
                            **({"extend_cap": extend_cap} if extend_cap else {}),
                            **({"cap_evidence": cap_evidence} if cap_evidence is not None or extend_cap else {}),
                            **({"stop_check": stop_check} if stop_check is not None else {}),
                            **({"max_rounds": max_rounds} if max_rounds is not None else {}),
                        )
                    finally:
                        CURRENT_TURN_EXCLUDE_IDS.reset(_f071_token)
                finally:
                    if valid_attachments or first_images:
                        for i in range(len(conversation.messages) - 1, -1, -1):
                            if conversation.messages[i].role == "user":
                                conversation.messages[i] = compact_message_for_history(conversation.messages[i])
                                break
                if note := _ctx.mail.draft_note(response_text):
                    response_text = f"{response_text}\n\n{note}"
                conversation.messages.append(Message(role="assistant", content=response_text, mail=_ctx.mail.opened))
            except Exception as e:
                logger.error("API call error: %s", e)
                error = str(e)
                thinking_blocks = []
                response_text = "I encountered an error processing your request. Please try again."
                conversation.messages.append(Message(role="assistant", content=response_text))
                _caught_exc = e
            except asyncio.CancelledError:
                # F108: a cancelled turn skips post_turn (the cancel propagates at once), but still ends in a row.
                if self._tool_call_recorder:
                    self._note_turn(
                        _ctx,
                        turn_id=_turn_id,
                        session_id=session_id,
                        turn_number=_turn_number_local,
                        turn_context=turn_context,
                        trigger=user_message,
                        reply=response_text,
                        error="cancelled",
                        claim_check=None,
                        call_indexes=_call_indexes,
                        started_at=_turn_started,
                    )
                raise
            else:
                _caught_exc = None
                # F024 F4/F5: record memory on the SUCCESS path only (needs
                # response_text). Fix A: link the fact to the active episode so
                # it joins the graph (value is stable within the turn).
                # (maybe_ingest_text_file runs earlier, at persist time, before
                # base64 is cleared by the compaction finally.)
                if valid_attachments:
                    _episode_id = self._cognitive.get_active_episode_id(session_id)
                    for att in valid_attachments:
                        await attachment_store.record_attachment_fact(
                            self._heart, att, agent_id=_agent_id, source_episode_id=_episode_id, analysis=response_text
                        )

            # F026: Post-response claim verification + ghost planning detection
            _claim_check: dict | None = None  # F108: the claim check's result, for the turn row
            _gate_footer: str | None = None  # F111: shown to a foreground caller, never stored
            if _caught_exc is None:
                _claim_check = self._verify_claims(session_id, response_text, tool_results, ledger)
                try:
                    _gate_footer = await self._promise_gate_step(
                        _ctx, response_text, tool_results, path="run_turn", session_id=session_id, turn_id=str(_turn_id)
                    )
                except asyncio.CancelledError:
                    # F108: a cancel in the gate skips the turn row below, as one in the model call would.
                    if self._tool_call_recorder:
                        self._note_turn(
                            _ctx,
                            turn_id=_turn_id,
                            session_id=session_id,
                            turn_number=_turn_number_local,
                            turn_context=turn_context,
                            trigger=user_message,
                            reply=response_text,
                            error="cancelled",
                            claim_check=_claim_check,
                            call_indexes=_call_indexes,
                            started_at=_turn_started,
                        )
                    raise

            # F108: the turn row, before post_turn so a post_turn that raises cannot skip it.
            if self._tool_call_recorder:
                self._note_turn(
                    _ctx,
                    turn_id=_turn_id,
                    session_id=session_id,
                    turn_number=_turn_number_local,
                    turn_context=turn_context,
                    trigger=user_message,
                    reply=response_text,
                    error=error,
                    claim_check=_claim_check,
                    call_indexes=_call_indexes,
                    started_at=_turn_started,
                )
            self._remember_reply(_ctx, session_id, response_text, error=error)  # F110: see the censor path

            # 7. Post-turn (always called, even on error)
            turn_result = TurnResult(
                response_text=response_text,
                tool_results=tool_results,
                error=error,
                thinking_blocks=thinking_blocks,
                model=turn_model.name,
            )
            if _ctx.mail.opened:
                await self._mail_memory(_ctx, turn_result)
            await self._cognitive.post_turn(
                _agent_id,
                session_id,
                turn_result,
                turn_context,
                is_background=is_background,
            )

            # 8. Safety net: warn if decision frame but record_decision not called
            self._check_safety_net(turn_context, tool_results)

            # Store context
            conversation.turn_contexts.append(turn_context)

            # Re-raise after cleanup so callers (e.g. subtask worker) see the real error
            if _caught_exc is not None:
                raise _caught_exc

            # F111: appended to what the caller is handed only; the conversation, the turn row, post_turn and the
            # channel's last reply above all got response_text without them.
            shown = [_gate_footer] if _gate_footer and not _ctx.is_background else []
            if not error and (dead_man := self._dead_man_line(_ctx, session_id)):
                shown.append(dead_man)  # F111 PR B1: the watcher has stalled
            if shown:
                return "\n\n".join([response_text, *shown]), turn_context, usage
            return response_text, turn_context, usage

    def discard_conversation(self, session_id: str) -> None:
        """Forget everything this runner keeps in memory for ``session_id``: its messages, its execution ledger,
        its pending corrections and its compaction lock. No database and no await (F099 2e, carry-over 3).

        A continuation turn calls it first. ``end_conversation`` can time out, raise, or be cancelled from outside
        (a cancel of the root, a stop), and then the thread of the root would carry the previous arrival's messages
        and its ``executed_tools`` (a ``learn_fact`` of the last arrival would verify this one's ``progress``).

        A ``heart.conversation_state`` row (written only after a compaction) survives this on purpose, and it is
        harmless because ``_restore_conversation`` never reads one for an ``intent-`` thread: do not "fix" the discard
        by adding a database write to the top of every turn."""
        self._conversations.pop(session_id, None)
        self._compaction_locks.pop(session_id, None)
        self._ledgers.pop(session_id, None)
        self._pending_corrections.pop(session_id, None)
        if self._cache_break_detectors is not None:  # F036: the fresh arrival's first request is compared with none
            self._cache_break_detectors.pop(session_id, None)

    async def end_conversation(
        self,
        session_id: str,
        agent_id: str | None = None,
        *,
        abort_if: Callable[[], bool] | None = None,
    ) -> bool:
        """End a conversation with reflection.

        1. If conversation has >= 3 turns, generate reflection via LLM
        2. (Optional) Recheck ``abort_if`` — bail if activity resumed
        3. Call cognitive.end_session(agent_id, session_id, reflection=...)
        4. Remove from self._conversations

        ``abort_if`` is a no-arg callable that returns True if the close
        should be aborted (e.g., the user resumed activity while reflection
        was running). Checked AFTER reflection (read-only, safe to discard)
        but BEFORE any state mutation. Used by SessionTimeoutMonitor to
        prevent orphaning an in-flight turn that landed mid-close.

        Returns True if the conversation was closed, False if aborted.
        Manual /new path passes ``abort_if=None`` and always returns True.
        """
        _agent_id = agent_id or self._settings.agent_id
        conversation = self._conversations.get(session_id)
        if conversation is None and await self._chat_turns(session_id):
            # F127: a session of the owner's chat with no turn in this process. The transcript and the episode come
            # back with it; a turn that arrives meanwhile finds them and builds its own conversation.
            conversation = await self._restore_conversation(session_id)

        reflection: str | None = None
        # F099: an intent-<root> session is a continuation's thread, rebuilt from rows every arrival: no reflection.
        # Nor for a team's session, from which nothing is stored by itself.
        no_memory = getattr(self._cognitive, "session_writes_no_memory", None)
        if (
            conversation
            and len(conversation.messages) >= 6
            and not session_id.startswith(INTENT_SESSION_PREFIX)
            and not (no_memory is not None and no_memory(session_id) is True)
        ):
            try:
                from nous.llm.router import job_model

                # Build a reflection prompt with conversation history
                history_text = self._format_history_text(conversation)
                reflection_prompt = f"Here is a conversation to review:\n\n{history_text}\n\n{self.REFLECTION_PROMPT}"
                # P1-9: Call _call_api directly, no tool loop needed for reflection.
                # skip_thinking=True: reflection is a simple summary, no need for
                # extended thinking budget.
                api_response = await self._call_api(
                    system_prompt="You are reviewing a conversation to extract lessons learned.",
                    messages=[{"role": "user", "content": reflection_prompt}],
                    tools=None,
                    skip_thinking=True,
                    model_override=job_model(self._api, "reflection", self._settings.model),
                    # F108: the session's end-of-conversation lessons; no turn runs it
                    call_context=CallContext(purpose="reflection", session_id=session_id),
                )
                # Extract text from response
                reflection = self._extract_text(api_response.content)
            except Exception as e:
                logger.warning("Failed to generate reflection: %s", e)

        # Acquire the per-session lock BEFORE the abort_if recheck and the
        # state-mutating cognitive.end_session call. Holding the lock here
        # makes the entire mutation block exclusive with run_turn/stream_chat:
        # any in-flight turn must release the lock before we can enter, and
        # any new turn arriving during our cognitive.end_session awaits will
        # block at the lock rather than racing through and orphaning state.
        # Reflection above runs WITHOUT the lock because it's read-only
        # (just generates a summary string) and slow — holding the lock
        # during a 15-30s LLM call would needlessly block users.
        async with self._get_session_lock(session_id):
            # Pre-mutation recheck: if abort_if fires here (activity resumed
            # during reflection or while we waited for the lock), bail
            # before touching any state. Reflection is best-effort and
            # discarding it is harmless.
            if abort_if is not None:
                try:
                    if abort_if():
                        logger.info(
                            "Aborting end_conversation for %s — activity resumed during close",
                            session_id,
                        )
                        return False
                except Exception:
                    logger.debug("abort_if check raised (suppressed)", exc_info=True)

            await self._cognitive.end_session(_agent_id, session_id, reflection=reflection)

            # Remove conversation + persisted state (008.1 Phase 3)
            self._conversations.pop(session_id, None)
            self._compaction_locks.pop(session_id, None)
            ledger = self._ledgers.pop(session_id, None)  # F026
            if ledger and ledger.actions:
                blocked = sum(1 for a in ledger.actions if a.status == "blocked")
                logger.info(
                    "F026: Session %s ended — %d actions recorded, %d blocked",
                    session_id,
                    len(ledger.actions),
                    blocked,
                )
            self._pending_corrections.pop(session_id, None)  # F026
            if self._cache_break_detectors is not None:  # F036
                self._cache_break_detectors.pop(session_id, None)
            await self._delete_conversation_state(session_id)

        return True

    # ------------------------------------------------------------------
    # API call
    # ------------------------------------------------------------------

    def _cache_break_detector_for(self, session_id: str | None) -> CacheBreakDetector | None:
        """F036: this session's cache break detector (calls without a session share one); None when detection is off."""
        if self._cache_break_detectors is None:
            return None
        key = session_id or ""
        detector = self._cache_break_detectors.pop(key, None) or CacheBreakDetector()
        self._cache_break_detectors[key] = detector
        while len(self._cache_break_detectors) > _CACHE_BREAK_SESSIONS:  # sessions that never closed
            self._cache_break_detectors.popitem(last=False)
        return detector

    def _build_api_payload(
        self,
        system_prompt: str | dict[str, str],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
        skip_thinking: bool = False,
        model_override: str | None = None,
        tool_choice: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build Anthropic Messages API request payload (``_build_api_payload_and_context`` without a context)."""
        payload, _ctx = self._build_api_payload_and_context(
            system_prompt,
            messages,
            tools,
            stream=stream,
            skip_thinking=skip_thinking,
            model_override=model_override,
            tool_choice=tool_choice,
        )
        return payload

    def _build_api_payload_and_context(
        self,
        system_prompt: str | dict[str, str],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
        skip_thinking: bool = False,
        model_override: str | None = None,
        tool_choice: dict[str, Any] | None = None,
        call_context: CallContext | None = None,
        tail_notes: Sequence[tuple[int, str]] | None = None,
        output_format: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], CallContext | None]:
        """Build Anthropic Messages API request payload, and ``call_context`` with this call's context estimate.

        F108: the estimate (``ContextStats``, with the F036 cache break computed here) is attached to the context
        passed down to a client that records its calls (``records_calls``), so the call's own row gets it; None stays
        None. It is computed once, and only when the row or the F035.4 ring takes it.
        Shared by _call_api and _call_api_stream to avoid divergence.
        skip_thinking=True omits thinking params (for utility calls like reflection).
        model_override replaces the default model (used by compaction summarization).

        F036: system_prompt may be a dict[str, str] (tier -> text) when
        cache_split_system_prompt is enabled. Builds 3 system blocks with
        optimized cache_control placement.

        Status line (``nous.api.status_line``): ``tail_notes`` is (index in ``messages``, text) of every line this run
        has sent, each added after the content of its user message in this payload only, with no ``cache_control``.
        The newest follows the last marked block. With thinking, only team cap and closing instructions are sent.
        ``messages`` itself is never changed.

        F120 On: a tool result that loaded a tool this request does not send (a request with no tools) carries words
        instead of its references (``tool_loading.references_outside``); the estimate and the cache-break check count
        only the tools sent in full, as deferred definitions are not in the cached prefix
        (``tool_loading.sent_in_full``).
        """
        if isinstance(call_context, CallContext) and call_context.turn_model and call_context.turn_model.backup:
            model_override = call_context.turn_model.backup
        messages = tool_loading.references_outside(messages, tools)
        full_tools = tool_loading.sent_in_full(tools)
        # One time to live for every breakpoint: the API refuses a 1h breakpoint after a 5m one.
        ttl = call_context.cache_ttl if call_context is not None else None
        cache: dict[str, str] = {"type": "ephemeral", "ttl": ttl} if ttl else {"type": "ephemeral"}
        # Add cache_control to last user message for prompt caching
        cached_messages = list(messages)
        for i in range(len(cached_messages) - 1, -1, -1):
            if cached_messages[i].get("role") == "user":
                msg = cached_messages[i]
                content = msg.get("content")
                if isinstance(content, str):
                    cached_messages[i] = {
                        **msg,
                        "content": [
                            {
                                "type": "text",
                                "text": content,
                                "cache_control": cache,
                            }
                        ],
                    }
                elif isinstance(content, list) and content:
                    last_block = {**content[-1], "cache_control": cache}
                    cached_messages[i] = {
                        **msg,
                        "content": content[:-1] + [last_block],
                    }
                break

        # F036: Build system blocks based on tier split or legacy
        if isinstance(system_prompt, dict):
            # 3-tier split: static, semi_stable, dynamic
            detector = self._cache_break_detector_for(call_context.session_id if call_context is not None else None)
            static_text = system_prompt.get("static", "")
            semi_stable_text = system_prompt.get("semi_stable", "")
            dynamic_text = system_prompt.get("dynamic", "")
            flat_system_prompt = "\n\n".join(t for t in [static_text, semi_stable_text, dynamic_text] if t)

            system_blocks: list[dict[str, Any]] = []

            # Block 0: Claude Code preamble — required for claude-code beta rate limits
            system_blocks.append(
                {
                    "type": "text",
                    "text": CLAUDE_CODE_PREAMBLE,
                    "cache_control": cache,
                }
            )

            # Block 1: Static identity — always cached
            if static_text:
                system_blocks.append(
                    {
                        "type": "text",
                        "text": static_text,
                        "cache_control": cache,
                    }
                )

            # Block 1: Semi-stable context — cached with single breakpoint strategy
            if semi_stable_text:
                block1: dict[str, Any] = {"type": "text", "text": semi_stable_text}
                if self._settings.cache_single_breakpoint:
                    # Only add cache_control if semi-stable hasn't changed
                    # (cache break detector will report if it did)
                    prev_hash = detector.last_semi_stable_hash() if detector else None
                    if prev_hash is not None:
                        if cache_hash(semi_stable_text) == prev_hash:
                            block1["cache_control"] = cache
                    else:
                        # First call or no detector — cache it
                        block1["cache_control"] = cache
                else:
                    block1["cache_control"] = cache
                system_blocks.append(block1)

            # Block 2: Dynamic context — never cached (changes every turn)
            if dynamic_text:
                system_blocks.append({"type": "text", "text": dynamic_text})

            # F036: Run cache break detection
            if detector:
                tools_json = json.dumps(full_tools) if full_tools else ""
                model_str = model_override or self._settings.model
                cache_break = detector.check(
                    static_text=static_text,
                    semi_stable_text=semi_stable_text,
                    dynamic_text=dynamic_text,
                    tools_json=tools_json,
                    model=model_str,
                )
            else:
                cache_break = None
        else:
            # Legacy 2-block path (no tier split)
            flat_system_prompt = system_prompt
            system_blocks = [
                {
                    "type": "text",
                    "text": CLAUDE_CODE_PREAMBLE,
                    "cache_control": cache,
                },
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": cache,
                },
            ]
            cache_break = None

        payload: dict[str, Any] = {
            "model": model_override or self._settings.model,
            "max_tokens": self._settings.max_tokens,
            "system": system_blocks,
            "messages": cached_messages,
        }
        if tools:
            payload["tools"] = tools
        if tool_choice is not None:
            # F061: forced tool_choice on penultimate subtask turn. Anthropic
            # docs require tool_choice in {"auto","none"} when extended thinking
            # is on; the caller (_tool_loop) is responsible for not setting
            # this when thinking is enabled for the effective model.
            payload["tool_choice"] = tool_choice
        if stream:
            payload["stream"] = True

        # Resolve effective model once for capability guards below
        effective_model = payload["model"]

        # Extended thinking (skip for utility calls like reflection)
        # Legacy Haiku (below 5, e.g. Haiku 4.5) does NOT support thinking; Haiku 5+,
        # Sonnet 4.6+ and Opus 4.6+ do.
        if not skip_thinking and not is_legacy_haiku(effective_model):
            if self._settings.thinking_mode == "adaptive":
                payload["thinking"] = {"type": "adaptive"}
            elif self._settings.thinking_mode == "manual":
                payload["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": self._settings.thinking_budget,
                }

        # Status line: each line at its own user message, after the cache breakpoint of the newest. payload["messages"]
        # is cached_messages, a copy: a replaced entry is a new dict, so the caller's messages stay as they were.
        if tail_notes:
            for index, note in tail_notes:
                if "thinking" in payload and not note.startswith(
                    (CAP_WARNING_NOTE, CLOSING_REPORT_NOTE, "Correction from the team lead:", "Correction from Nous:")
                ):
                    continue
                if 0 <= index < len(cached_messages) and cached_messages[index].get("role") == "user":
                    if cached_messages[index].get("content"):  # an empty content was not marked: nothing to follow
                        cached_messages[index] = with_tail_note(cached_messages[index], note)

        # The router applies a saved choice separately for each model it tries.
        if level := runner_effort(effective_model, self._settings.effort):
            payload["output_config"] = {"effort": level}
        if output_format is not None:  # a team run's report as JSON (_tool_loop): beside the effort, never instead
            payload["output_config"] = {**payload.get("output_config", {}), "format": output_format}

        # F108: system block 0 (the Claude Code preamble) is sent too, so the estimate counts it. Any other block 0
        # would be in flat_system_prompt already (payload_preamble gives ""), so it is never counted twice.
        preamble = payload_preamble(system_blocks)

        # F108: the context estimate runs once per call, and only when something consumes it: the F035.4 ring below,
        # or the call's own row (a client that records its calls). Both get this one parse.
        records = call_context is not None and getattr(self._api, "records_calls", False) is True
        sections: dict[str, str] | None = None
        stats: ContextStats | None = None
        if self._context_logger or records:
            try:
                sections = system_sections(flat_system_prompt, preamble)
                stats = analyze_sections(sections, messages, full_tools, self._get_context_window_size(effective_model))
                if full_tools is not tools:  # F120 On: every tool is named in the request, deferred or not
                    stats = dataclasses.replace(
                        stats, tools_count=len(tools), tool_names=[t.get("name", "") for t in tools]
                    )
            except Exception as exc:
                logger.warning("F108: context estimate failed (%s); this call has no estimate", type(exc).__name__)

        # F108: one id for this call's row and its ring entry, so the model-call table's view finds the ring's payload
        # and section text by the row's id. Only a call that is recorded gets one: otherwise the ring keeps its own ids.
        call_id = uuid4() if records and call_context is not None and stats is not None else None

        # F035.4: Log context metadata (entry_id stored locally, NOT in payload). A failed estimate is not tried again
        # here: the call gets no ring entry, as when the entry itself failed.
        private_mail = (isinstance(call_context, CallContext) and call_context.private_mail) or any(
            block.get("type") == "tool_use" and (block.get("name") == "read_email" or google_tool(block.get("name")))
            for msg in messages if isinstance(msg.get("content"), list)
            for block in msg["content"] if isinstance(block, dict)
        )
        if private_mail:
            call_context = dataclasses.replace(call_context or CallContext(), private_mail=True)
        if self._context_logger and stats is not None and not private_mail:
            try:
                # The call's own session, turn and frame when it carries them: the shared fields belong to whichever
                # concurrent turn set them last, so they fill a gap only for a call of that same session (or none).
                own = call_context if isinstance(call_context, CallContext) else CallContext()
                borrow = own.session_id is None or own.session_id == self._current_session_id
                _entry = self._context_logger.log(
                    session_id=own.session_id or self._current_session_id,
                    turn_number=(
                        own.turn_number if own.turn_number is not None else (self._current_turn_number if borrow else 0)
                    ),
                    call_type=self._fork_call_type or (self._current_call_type if borrow else "unknown"),
                    model=payload.get("model", ""),
                    system_prompt=flat_system_prompt,
                    messages=messages,
                    tools=tools,
                    frame_id=own.frame_id or (self._current_frame_id if borrow else "unknown"),
                    context_window=self._get_context_window_size(effective_model),
                    payload=payload if self._settings.context_log_full_payload else None,
                    preamble=preamble,
                    sections=sections,
                    stats=stats,
                    entry_id=None if call_id is None else str(call_id),
                )
                self._last_context_entry_id = _entry.id
                # F036: Attach cache break info to context log entry
                if cache_break:
                    _entry.cache_break = True
                    _entry.cache_break_components = cache_break.components_changed
                    _entry.cache_break_tokens_lost = cache_break.estimated_tokens_lost
            except Exception:
                logger.debug("F035.4: context log failed", exc_info=True)

        # F108: the same estimate for the call's own row, on the context passed down (never the shared fields).
        if records and call_context is not None and stats is not None:
            if cache_break:
                stats = dataclasses.replace(
                    stats,
                    cache_break=True,
                    cache_break_components=list(cache_break.components_changed),
                    cache_break_tokens_lost=cache_break.estimated_tokens_lost,
                )
            record = self._tool_loading_record(call_context, tools, effective_model)
            if record is not None:
                stats = dataclasses.replace(stats, tool_loading=record)
            call_context = dataclasses.replace(call_context, stats=stats, call_id=call_id)
        elif isinstance(call_context, CallContext) and call_context.call_id is not None:
            # No id minted (no estimate, or nothing records): one the input carried names another call's row.
            call_context = dataclasses.replace(call_context, call_id=None)

        # Opus 5.6 and Sonnet 5.6 may refuse thinking sent back after a changed prefix (pruning, a system warning).
        # Older models keep theirs: some need the thinking of the turn they continue.
        if checks_thinking_prefix(str(payload.get("model", ""))):
            payload = thinking_prefix.bind(payload)
        return payload, call_context

    def _tool_loading_record(
        self, call_context: CallContext, tools: list[dict[str, Any]] | None, model: str | None = None
    ) -> dict | None:
        """F120: the record of this call, for its ``model_call_log`` row, or None. A turn that defers tools (its
        ``ToolWindow`` on the context) records what the call sent; any other call reads the owner's setting
        (``RuntimeConfig``) as it is now: in Watch only what it would leave out, in On that it was sent in full and why
        (``tool_loading.why_not`` for ``model``, the call's model). Only a tool loop's own calls carry a kind
        (``tool_loading_kind``). Reads ``tools`` and never changes it or the payload; a fault gives None and is logged
        once."""
        global _tool_loading_fault_logged
        if not tools or getattr(self._settings, "tool_loading_enabled", False) is not True:
            return None
        try:
            kind = getattr(call_context, "tool_loading_kind", None)
            if kind is None:
                return None
            window = getattr(call_context, "tool_window", None)
            if isinstance(window, tool_loading.ToolWindow):
                return window.record(tools)
            config = RuntimeConfig.get().get_tool_loading(self._settings.agent_id)
            why = None
            if config.mode == tool_loading.MODE_ON:
                why = getattr(call_context, "tool_loading_why", None) or tool_loading.why_not(
                    config, tools, deferring_client=self._defers_tools(), model=model
                )
            return tool_loading.call_record(config, kind, tools, why)
        except Exception as exc:  # noqa: BLE001 -- watching must never change a call
            if not _tool_loading_fault_logged:
                _tool_loading_fault_logged = True
                logger.warning("F120: tool-loading record not made (%s); calls go on as before", type(exc).__name__)
            return None

    def _tool_loading_context(
        self, call_context: CallContext, ctx: ExecutionContext, frame_id: str | None, tool_filter: list[str] | None
    ) -> CallContext:
        """F120: the context a tool loop passes to its own model calls: ``call_context`` with the turn's kind of call
        when tool loading is on and the turn may be watched, else ``call_context`` itself. The compaction, gate and
        closing calls keep ``call_context``. A fault gives ``call_context`` and is logged once."""
        global _tool_loading_fault_logged
        if getattr(self._settings, "tool_loading_enabled", False) is not True:
            return call_context
        try:
            kind = tool_loading.kind_of_turn(ctx, frame_id, tool_filter)
            return call_context if kind is None else dataclasses.replace(call_context, tool_loading_kind=kind)
        except Exception as exc:  # noqa: BLE001 -- watching must never change a turn
            if not _tool_loading_fault_logged:
                _tool_loading_fault_logged = True
                logger.warning("F120: tool-loading kind not set (%s); calls go on as before", type(exc).__name__)
            return call_context

    def _defers_tools(self) -> bool:
        """F120 On: whether the model client in use was tested with deferred tools (only the SDK client)."""
        return getattr(self._api, "supports_deferred_tools", False) is True

    def _open_tool_window(self, call_context: CallContext, tools: list[dict[str, Any]], model: str) -> CallContext:
        """F120 On: ``call_context`` (a tool loop's, with the turn's kind of call) with the turn's ``ToolWindow`` when
        its calls defer tools: the mode is On, the turn's kind is switched on, and ``tool_loading.why_not`` finds
        nothing against ``tools`` (every tool the turn may use) on ``model``. Else ``call_context`` itself, and the
        turn is as today. Decided once, at the turn's start: the turn's array is fixed from then on. A fault gives
        ``call_context`` with ``tool_loading.WHY_FAULT`` as the reason its calls record, and is logged once."""
        kind = getattr(call_context, "tool_loading_kind", None)
        if kind is None or not tools:
            return call_context
        try:
            config = RuntimeConfig.get().get_tool_loading(self._settings.agent_id)
            if config.mode != tool_loading.MODE_ON or kind not in config.kinds:
                return call_context
            if tool_loading.why_not(config, tools, deferring_client=self._defers_tools(), model=model) is not None:
                return call_context
            return dataclasses.replace(call_context, tool_window=tool_loading.open_window(config, kind, tools))
        except Exception as exc:  # noqa: BLE001 -- the turn goes on as today
            self._tool_window_fallback(None, tool_loading.FALLBACK_FAULT, exc)
            return dataclasses.replace(call_context, tool_loading_why=tool_loading.WHY_FAULT)

    @staticmethod
    def _tool_window_fallback(window: tool_loading.ToolWindow | None, why: str, exc: BaseException | None) -> None:
        """F120 On: the turn's window fell back to sending every tool in full (``why``: the API refused a request, or
        the window's own code failed). Breaks the window for the rest of the turn; logged once per kind of fallback."""
        if window is not None and why == tool_loading.FALLBACK_FAULT:
            window.fail()
        if why not in _tool_window_logged:
            _tool_window_logged.add(why)
            logger.warning(
                "F120: tool loading fell back (%s%s); this turn sends every tool in full",
                why,
                "" if exc is None else f", {type(exc).__name__}",
            )

    def _tool_window_step(
        self,
        window: tool_loading.ToolWindow,
        ctx: ExecutionContext,
        *,
        name_called: str,
        name: str,
        tool_input: Any,
        reason: str | None,
        turn_id: UUID | None,
        turn_number: int | None,
        call_index: int,
        session_id: str | None,
        started_at: datetime | None,
        unreadable: bool = False,
    ) -> tool_loading.LoaderAnswer | None:
        """F120 On, both tool loops: the answer to a call the turn's window takes (the loader, or a deferred tool not
        loaded when the request was built, which never runs), or None for a call that goes on as today. Runs after
        the alias step and before every check; a loader call whose input could not be read (``unreadable``) is taken
        before the malformed-input answer. The answer opens no ledger row and is no tool failure: it is recorded in
        ``tool_call_log`` with its own outcome and ``is_error`` false, and nowhere else."""
        try:
            answer = window.unreadable() if unreadable else window.answer(name, tool_input, self._alias_target)
        except Exception as exc:  # noqa: BLE001 -- the turn goes on with every tool in full
            self._tool_window_fallback(window, tool_loading.FALLBACK_FAULT, exc)
            answer = window.fault_answer(name)
        if answer is not None and self._tool_call_recorder:
            self._note_tool_call(
                ctx,
                turn_id=turn_id,
                turn_number=turn_number,
                call_index=call_index,
                name_called=name_called,
                name=name,
                tool_input=tool_input,
                reason=reason,
                outcome=answer.outcome,
                result_text=answer.text,
                is_error=False,
                refused_by=None,
                duration_ms=0,
                ledger_entry_id=None,
                session_id=session_id,
                started_at=started_at,
            )
        return answer

    async def _call_tool_api(
        self, window: tool_loading.ToolWindow, call_kwargs: dict[str, Any], call_context: CallContext
    ) -> ApiResponse:
        """F120 On: one request of ``_tool_loop`` with the turn's window's tools. When the API refuses it with a 400 it
        is sent once more with every tool in full and no reference, as is every later request of the turn
        (``ToolWindow.refused``, ``ToolWindow.request_messages``)."""

        def request() -> dict[str, Any]:
            tools = window.request_tools()
            return {**call_kwargs, "tools": tools, "messages": window.request_messages(call_kwargs["messages"])}

        try:
            return await self._call_api(**request(), call_context=call_context)
        except Exception as exc:
            # a team run's report as JSON (_tool_loop): its 400 is the format's, not the window's
            if call_kwargs.get("output_format") is not None or not window.refused(_http_status(exc)):
                raise
            self._tool_window_fallback(window, tool_loading.FALLBACK_REFUSED, None)
        return await self._call_api(**request(), call_context=call_context)

    async def _stream_tool_segment(
        self,
        window: tool_loading.ToolWindow,
        system_prompt: str | dict[str, str],
        messages: list[dict[str, Any]],
        call_context: CallContext,
    ) -> AsyncGenerator[StreamEvent, None]:
        """F120 On: one segment of ``stream_chat`` with the turn's window's tools (``_stream_with_keepalive``). When the
        API refuses the request with a 400 before any event but a keepalive, it is sent once more with every tool in
        full and no reference, as is every later request of the turn (``ToolWindow.refused``,
        ``ToolWindow.request_messages``)."""
        for _attempt in range(2):
            refused = started = False
            tools = window.request_tools()
            stream = self._stream_with_keepalive(
                system_prompt=system_prompt,
                messages=window.request_messages(messages),
                tools=tools,
                call_context=call_context,
            )
            try:
                async for event in stream:
                    if event.type == "error" and not started and window.refused(event.status):
                        refused = True
                        continue
                    started = started or event.type != "keepalive"
                    yield event
            finally:
                await _close_stream(stream)
            if not refused:
                return
            self._tool_window_fallback(window, tool_loading.FALLBACK_REFUSED, None)

    async def _call_api(
        self,
        system_prompt: str | dict[str, str],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        skip_thinking: bool = False,
        model_override: str | None = None,
        is_background: bool = False,
        tool_choice: dict[str, Any] | None = None,
        call_context: CallContext | None = None,
        tail_notes: Sequence[tuple[int, str]] | None = None,
        output_format: dict[str, Any] | None = None,
    ) -> ApiResponse:
        """Call Anthropic Messages API via configured backend.

        Delegates to self._api.call() which handles retries and error mapping.
        Returns parsed ApiResponse with content blocks and stop_reason.
        F036: system_prompt may be str or dict[str, str] (tier split).
        F048: when is_background=True and feature flag enabled, routes through
        call_streaming_aggregated() to avoid idle-connection drops on long runs.
        F061: tool_choice (None default) lets the subtask executor force a
        terminal tool call on the penultimate turn.
        F108: call_context says who makes the call (``_call_context``); it reaches a client that takes one, with
        this call's context estimate.
        Status line: ``tail_notes`` (``_build_api_payload_and_context``), passed by ``_tool_loop`` only when it has
        a line to send.
        """
        if not self._api:
            raise RuntimeError("API client not initialized -- call start() first")

        payload, call_context = self._build_api_payload_and_context(
            system_prompt,
            messages,
            tools,
            skip_thinking=skip_thinking,
            model_override=model_override,
            tool_choice=tool_choice,
            call_context=call_context,
            tail_notes=tail_notes,
            output_format=output_format,
        )
        if is_background and not self._settings.api_background_streaming_enabled:
            logger.warning(
                "F048: is_background=True but NOUS_API_BACKGROUND_STREAMING_ENABLED=false; "
                "falling back to non-streaming call() — idle-connection drops may recur"
            )

        if isinstance(call_context, CallContext) and call_context.turn_model is not None:
            call_context.turn_model.name = payload["model"]
        failed: ApiResponse | None = None
        while True:
            if is_background and self._settings.api_background_streaming_enabled:
                response = await self._api.call_streaming_aggregated(payload, **context_kwargs(self._api, call_context))
            else:
                response = await self._api.call(payload, **context_kwargs(self._api, call_context))
            if failed is not None:  # both replies are billed
                response = dataclasses.replace(response, usage=_summed_usage(failed.usage, response.usage))
            if response.stop_reason != SCHEMA_ENFORCEMENT_FAILED:
                return response
            # Models later than Claude 5.5: the output never matched a strict schema. The reply is discarded (nothing of
            # it runs or is said) and the same request sent once more, as the API advises.
            if failed is not None:
                return dataclasses.replace(response, content=[])
            logger.warning("strict output did not match its schema (model %s); sent again", payload.get("model"))
            failed = response
            if isinstance(call_context, CallContext):  # the id names the first request's row: the second gets its own
                call_context = dataclasses.replace(call_context, call_id=None)

    async def _call_api_stream(
        self,
        system_prompt: str | dict[str, str],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        call_context: CallContext | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Call Anthropic API with streaming via configured backend.

        Yields StreamEvent objects from the underlying client. F108: call_context as in ``_call_api``.
        """
        if not self._api:
            raise RuntimeError("API client not initialized -- call start() first")

        payload, call_context = self._build_api_payload_and_context(
            system_prompt, messages, tools, stream=True, call_context=call_context
        )
        if isinstance(call_context, CallContext) and call_context.turn_model is not None:
            call_context.turn_model.name = payload["model"]
        stream = self._api.stream(payload, **context_kwargs(self._api, call_context))
        try:
            async for event in stream:
                yield event
        finally:
            await _close_stream(stream)  # F108: leaving the loop early does not close the client's stream

    # ------------------------------------------------------------------
    # Streaming chat
    # ------------------------------------------------------------------

    async def stream_chat(
        self,
        session_id: str,
        user_message: str,
        attachments: list[Attachment] | None = None,
        agent_id: str | None = None,
        user_id: str | None = None,
        user_display_name: str | None = None,
        platform: str | None = None,
        system_prompt_prefix: str | None = None,
        channel: str | None = None,  # F098: where the conversation lives
        extra_tools: dict[str, tuple[dict, Any]] | None = None,
        chat_delivery: ChatDelivery | None = None,
        about: OwnerUpdate | None = None,
        suggested_step: bool = False,
        page_title: str | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Full chat turn with streaming, including tool loops.

        Mirrors run_turn() flow but yields StreamEvents as they arrive.
        Tool calls execute between stream segments. ``suggested_step``: the message is a next step of the last reply
        that the owner pressed.
        """
        if not self._dispatcher:
            raise RuntimeError("No tool dispatcher set -- call set_dispatcher() first")

        _agent_id = agent_id or self._settings.agent_id
        if extra_tools and self._settings.tool_allowlist:
            extra_tools = self._dispatcher.filter_extras(extra_tools)
        # stream_chat serves REST /chat/stream only — a person is in the loop.
        _ctx = ExecutionContext(
            kind="interactive",
            session_id=session_id,
            channel=channel,
            chat_delivery=chat_delivery,
            outside=OutsideMark(),
            suggested_step=suggested_step,
        )
        _ctx.read_update(about)
        self._pin_effort(_ctx, _ctx.turn_model)
        asked = pressed_step(user_message, page_title=page_title) if suggested_step else user_message
        gate_message = (
            pressed_step(user_message, PRESSED_STEP_GATE, page_title=page_title) if suggested_step else user_message
        )

        # Sync activity refresh before any long-running work. See run_turn
        # for rationale — the bus is queued, so message_received emission
        # would leave a residual race against the monitor tick.
        if self._session_monitor is not None:
            try:
                self._session_monitor.touch(session_id, _agent_id)
            except Exception:
                logger.debug("session_monitor.touch failed (suppressed)", exc_info=True)

        # Per-session lock: serializes the entire streaming turn against
        # end_conversation. Held across all yields so end_conversation cannot
        # pop _conversations[sid] mid-stream while a tool result is being
        # awaited. The async generator keeps the lock until exhausted, so
        # the consumer driving the for-loop also extends the protection.
        async with self._get_session_lock(session_id):
            if self._settings.companion_chat_enabled:
                yield StreamEvent(type="work_start")  # after the queue, before pre-turn and the first model byte
            _turn_started = datetime.now(UTC) if self._tool_call_recorder else None  # F108: see run_turn
            conversation = await self._get_or_create_conversation(session_id)
            self._owner_links(_ctx, conversation, user_message)

            # Pre-turn with conversation dedup (F4)
            # F024 F6: content may be a multimodal list — use text_content.
            recent_messages = [
                (m.text_content or (m.content if isinstance(m.content, str) else ""))
                for m in conversation.messages
                if m.role == "user"
            ][-8:]
            _referent = self._referent_kwargs(conversation, session_id, _ctx)  # F110: see run_turn
            turn_context = await self._cognitive.pre_turn(
                _agent_id,
                session_id,
                user_message,
                **({"turn_model": self._settings.model} if "/" in self._settings.model else {}),
                conversation_messages=recent_messages or None,
                user_id=user_id,
                user_display_name=user_display_name,
                context_kind=_ctx.kind,
                turn_number=(len(conversation.messages) + 2) // 2,  # F091, see run_turn
                **({"channel": _ctx.channel} if _ctx.channel else {}),  # F098
                **({"about": about} if about is not None else {}),
                **_referent,  # F110, see run_turn
                **self._entity_profile_kwargs(_ctx, session_id),  # F119 PR 3, see run_turn
            )
            if getattr(turn_context, "reads_mail_report", False) is True:  # test doubles of pre_turn may lack it
                _ctx.read_mail_report()
            if turn_context.decision_id:
                # F099 Phase 0a: the Plan decision reaches dispatch(), so a spawn
                # tool can record why the work was started.
                _ctx = dataclasses.replace(_ctx, decision_id=turn_context.decision_id)

            # Append user message (text-only; upgraded to multimodal after censor check)
            conversation.messages.append(Message(role="user", content=asked, text_content=user_message))
            _stream_turn_id = uuid4()  # F108: see run_turn
            call_indexes = itertools.count()  # F108: the place of each call in the turn, across every segment

            # Censor block check — yield block message and return
            if turn_context.censor_blocked:
                block_msg = turn_context.censor_block_reason or "I can't process that request."
                if self._tool_call_recorder:
                    self._note_turn(
                        _ctx,
                        turn_id=_stream_turn_id,
                        session_id=session_id,
                        turn_number=(len(conversation.messages) + 1) // 2,  # F108: see run_turn
                        turn_context=turn_context,
                        trigger=user_message,
                        reply=block_msg,
                        error=None,
                        claim_check=None,
                        call_indexes=call_indexes,
                        started_at=_turn_started,
                    )
                self._remember_reply(_ctx, session_id, block_msg, error=None)  # F110: see run_turn
                conversation.messages.append(Message(role="assistant", content=block_msg))
                turn_result = TurnResult(response_text=block_msg)
                await self._cognitive.post_turn(_agent_id, session_id, turn_result, turn_context)
                yield StreamEvent(type="text", text=block_msg)
                yield StreamEvent(type="done")
                return

            # F024: upgrade the just-appended user message to multimodal (only
            # reached when NOT censor-blocked). valid_attachments must exist on
            # every path — it's read in the compaction finally + success branch.
            valid_attachments: list[Attachment] = []
            if attachments and self._settings.attachments_enabled:
                _ctx.private_reads.add("attachment")
                warnings: list[str] = []
                _total_text_bytes = 0  # aggregate text-file size guard
                for att in attachments[: self._settings.attachments_max_per_message]:
                    err = await asyncio.to_thread(validate_attachment, att)
                    if err:
                        warnings.append(err)
                        continue
                    if att.content_type == "text_file":
                        if _total_text_bytes + att.size_bytes > MAX_TOTAL_TEXT_FILE_SIZE:
                            warnings.append(
                                f"\U0001f4ce {att.filename} skipped — total text-file size "
                                f"exceeds {MAX_TOTAL_TEXT_FILE_SIZE // (1024 * 1024)} MB."
                            )
                            continue
                        _total_text_bytes += att.size_bytes
                    valid_attachments.append(att)
                # F024 Fix A: resolve the active episode once so attachment memory
                # links into the graph. pre_turn already created the episode.
                episode_id = self._cognitive.get_active_episode_id(session_id)
                for att in valid_attachments:
                    await attachment_store.persist_attachment(att, session_id=session_id, settings=self._settings)
                    # F024: ingest text/code file bodies here, while data_base64 is
                    # still populated — the compaction finally clears it before the
                    # success branch runs, so this must precede the tool loop.
                    await attachment_store.maybe_ingest_text_file(
                        self._heart, self._settings, att, session_id=session_id, episode_id=episode_id
                    )
                    await attachment_store.maybe_ingest_pdf(
                        self._heart,
                        self._settings,
                        att,
                        session_id=session_id,
                        episode_id=episode_id,
                        llm_client=self._api,
                    )
                msg_text = (
                    ("\n".join(warnings) + ("\n\n" + user_message if user_message else "")).strip()
                    if warnings
                    else user_message
                )
                if valid_attachments:
                    conversation.messages[-1] = Message(
                        role="user",
                        content=await asyncio.to_thread(build_content_blocks, msg_text, valid_attachments),
                        attachments=valid_attachments,
                        text_content=user_message,
                    )
                elif warnings:
                    conversation.messages[-1] = Message(role="user", content=msg_text, text_content=msg_text)

            # F026: Get/create execution ledger and set turn
            ledger = self._get_or_create_ledger(session_id)
            ledger.set_turn((len(conversation.messages) + 1) // 2)

            # F035.4: Store current context for context logger
            self._current_session_id = session_id
            self._current_turn_number = (len(conversation.messages) + 1) // 2
            # F091: snapshot into a generator-LOCAL immediately. The shared
            # field is overwritten by any concurrent session, and this
            # generator awaits the model many times before dispatching a tool.
            _stream_turn_number = self._current_turn_number
            self._current_frame_id = turn_context.frame.frame_id if turn_context.frame else "unknown"
            self._current_call_type = "chat"
            # F108: this turn's model calls carry their context explicitly, from these locals: a ContextVar set here
            # is gone after the first yield (see F091 NOTE), and the shared fields above are for the ring only.
            _stream_call_context = self._call_context(
                _ctx,
                purpose=purpose_for_context(_ctx.kind, self._is_fork),
                session_id=session_id,
                turn_id=_stream_turn_id,
                turn_number=_stream_turn_number,
                frame_id=turn_context.frame.frame_id if turn_context.frame else None,
                trace_id=_trace_id_of(turn_context),
            )
            # F120: the loop's own model calls carry the turn's kind of call (tool loading, watch only).
            _stream_loop_context = self._tool_loading_context(
                _stream_call_context, _ctx, turn_context.frame.frame_id if turn_context.frame else None, None
            )

            corrections = self._pending_corrections.pop(session_id, None)
            system_prompt = self._build_system_prompt(
                turn_context,
                platform=platform,
                ledger=ledger,
                corrections=corrections,
            )
            _ctx.turn_model.plan_rules = getattr(turn_context, "fixed_rules", ())
            _ctx.turn_model.shown_facts = list(getattr(turn_context, "shown_facts", ()))
            # F036: Handle system_prompt_prefix for both str and dict paths
            if system_prompt_prefix:
                if isinstance(system_prompt, dict):
                    existing = system_prompt.get("static", "")
                    system_prompt["static"] = (
                        system_prompt_prefix + "\n\n" + existing if existing else system_prompt_prefix
                    )
                else:
                    system_prompt = system_prompt_prefix + "\n\n" + system_prompt
            # F078 (codex P1): a refuse-tier censor must strip state-modifying tools on the
            # STREAMING path too (_offered_tools does it for both loops). refuse_active
            # already accounts for refuse_keep_tools (set in cognitive/layer.py).
            tools = self._offered_tools(
                _ctx,
                turn_context.frame.frame_id,
                is_subtask=False,
                tool_filter=None,
                refuse_active=getattr(turn_context, "refuse_active", False),
                extra_tools=extra_tools,
            )
            # Harness Phase 1a: exactly what the model is offered this turn.
            offered_names = frozenset(t["name"] for t in tools)
            if _ctx.chat_delivery is not None and _ctx.chat_delivery.screens is not None and self._action_gate is None:
                # The picture the server asks for by itself keeps to what this turn may call. With the action gate on
                # there is none: that check belongs to a call the model made.
                _ctx.chat_delivery.screens.may_ask = lambda tool: (
                    tool_policy.mcp_client_violation(_ctx.kind, tool, offered_names) is None
                )
            # F108: the offered tools whose own schema declares reason keep it in their input.
            own_reasons = own_reason_tools(tools) if self._settings.tool_reason_enabled else frozenset()
            # F120 On: the turn's window, when its calls defer tools (offered_names above stays every tool it may use).
            if extra_tools:
                _stream_loop_context = dataclasses.replace(_stream_loop_context, required_tools=frozenset(extra_tools))
            _stream_loop_context = self._open_tool_window(_stream_loop_context, tools, self._settings.model)
            window = getattr(_stream_loop_context, "tool_window", None)
            messages = self._format_messages(conversation)

            # F036: Compactor needs flat string for token estimation
            _flat_prompt = (
                "\n\n".join(v for v in system_prompt.values() if v)
                if isinstance(system_prompt, dict)
                else system_prompt
            )

            # Layer 2: History compaction (Spec 008.1)
            if self._compactor and self._settings.compaction_enabled:
                system_tokens = self._compactor.estimator.estimate(_flat_prompt)
                model = self._settings.model
                if portable(model):
                    definitions = window.portable_tools(window.tools) if window else tools
                    system_tokens += tool_loading.tokens_est(definitions)
                history_tokens = self._compactor.estimator.estimate_messages(messages)
                if self._compactor.should_compact(system_tokens, history_tokens, model):
                    lock = self._compaction_locks.setdefault(session_id, asyncio.Lock())
                    async with lock:
                        # Re-check under lock (double-check pattern)
                        messages = self._format_messages(conversation)
                        history_tokens = self._compactor.estimator.estimate_messages(messages)
                        if self._compactor.should_compact(system_tokens, history_tokens, model):
                            cut_point = self._compactor.find_cut_point(messages, self._compactor.keep_recent(model))
                            if cut_point > 0:
                                # 008.1 Phase 3: Snapshot for event handlers (decoupled from mutation)
                                self._isolate_mail(conversation, messages, cut_point)
                                snapshot = messages[:cut_point]
                                await self._cognitive.pre_compaction(
                                    agent_id=_agent_id,
                                    session_id=session_id,
                                    message_snapshot=snapshot,
                                )
                                await self._compactor.compact(
                                    conversation,
                                    messages,
                                    # F108: the summary call is recorded with this turn, as compaction
                                    call_api=functools.partial(
                                        self._call_api,
                                        call_context=dataclasses.replace(
                                            _stream_call_context, purpose="compaction", turn_model=None
                                        ),
                                    ),
                                    cut_point=cut_point,
                                )
                                # 008.1 Phase 3: Persist state after compaction
                                await self._save_conversation(_agent_id, session_id, conversation)
                                messages = self._format_messages(conversation)
            else:
                system_tokens = len(_flat_prompt) // 4
                history_tokens = sum(len(m.get("content", "")) // 4 for m in messages)

            logger.info(
                "Context health: messages=%d, system_tokens~=%d, history_tokens~=%d, frame=%s",
                len(messages),
                system_tokens,
                history_tokens,
                turn_context.frame.frame_id if turn_context else "unknown",
            )

            all_tool_results: list[ToolResult] = []
            keys_this_turn: set[str] = set()  # harness 2b: keys this invocation dispatched
            _images_this_turn = 0  # the images this turn's tool results carry so far (IMAGES_PER_TURN)
            all_thinking_blocks: list[str] = []  # Accumulated across all tool loop iterations
            total_usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
            response_text = ""
            error = None
            _claim_check: dict | None = None  # F108: the claim check's result, for the turn row
            _consumer_closed = False  # F108: the consumer closed this generator mid-turn, for the turn row
            _gate_due = False  # F111: the loop reached its terminal point (not the max_turns fallback)
            _gate_footer: str | None = None  # F111: yielded just before "done", never stored
            shown: list[str] = []  # the text the reader saw, a paragraph per tool in between, as Turn.write joins it
            after_tool = True
            # Whoever is told to write the marks, and Telegram in the same chat, never shows one.
            next_steps = NextSteps() if chat_delivery is not None or platform == "companion" else None
            offered: list[str] = []
            full_reply: str | None = None  # `shown` as it went into the conversation; response_text is its last part

            def show(text: str) -> None:
                nonlocal after_tool
                if after_tool:
                    shown.append("")
                    after_tool = False
                shown[-1] += text

            def keep_reply(status: str) -> None:
                nonlocal full_reply
                if full_reply is None:
                    full_reply = whole_reply("\n\n".join(shown), status)
                    conversation.messages.append(Message(role="assistant", content=full_reply, mail=_ctx.mail.opened))

            # F071: scope the per-turn exclusion set to the streaming tool
            # loop — recall_deep can be dispatched inside the for-turn
            # iteration. Reset lives in the existing `finally:` below so
            # we don't add new nesting (single source of cleanup).
            #
            # stream_chat is an async GENERATOR. rest.py pumps it via
            # asyncio.ensure_future(gen.__anext__()) once per SSE chunk (the
            # keepalive race), so each resume runs in a FRESH copied context.
            # A Token from set() in one __anext__ cannot be reset() in a later
            # one — CPython raises "Token was created in a different Context".
            # So: only engage the contextvar when the feature is actually on
            # (None = flag off, the prod default → no churn, no crash), and
            # restore by value (set) rather than by token (reset) so the
            # finally can never raise across the generator's context boundaries.
            #
            # KNOWN LIMITATION (deferred): for the same fresh-context-per-chunk
            # reason, a value set here is only visible within THIS __anext__.
            # Once stream_chat yields, the next __anext__ runs in the parent
            # context, so a recall_deep dispatched after the first yielded event
            # reads None — i.e. F071 exclusions do NOT apply on the streaming
            # path. recall_exclude_context_ids is off-by-default/dark and was
            # only ever validated on the non-streaming run_turn path; making it
            # work under SSE needs the contextvar set in rest.py's parent
            # context (or exclude-ids threaded explicitly), tracked separately.
            # This block's job is solely to not CRASH the streaming turn.
            _f071_exclude = _build_exclude_ids(self._settings, turn_context)
            if _f071_exclude is not None:
                CURRENT_TURN_EXCLUDE_IDS.set(_f071_exclude)
            _turn_open = asyncio.get_running_loop().create_future()
            self._turns_pending.add(_turn_open)
            _turn_open.add_done_callback(self._turns_pending.discard)
            try:
                for turn in range(self._settings.max_turns):
                    # Unified block accumulator: keyed by block_index, preserves
                    # original order for thinking block preservation (007 Phase D).
                    all_blocks: dict[int, dict[str, Any]] = {}
                    text_parts: list[str] = []
                    tool_calls: list[dict[str, Any]] = []
                    stop_reason = ""
                    _segment_usage: dict[str, Any] = {}  # F036.1: per-segment usage

                    # Emit keepalives while waiting for Anthropic's first byte —
                    # large contexts + thinking can cause long waits (008.1)
                    segment = (
                        self._stream_with_keepalive(
                            system_prompt=system_prompt,
                            messages=messages,
                            tools=tools if tools else None,
                            call_context=_stream_loop_context,
                        )
                        if window is None
                        else self._stream_tool_segment(window, system_prompt, messages, _stream_loop_context)
                    )
                    async for event in segment:
                        # Steps before a tool are not at the end of the reply.
                        if next_steps is not None and event.type in ("tool_start", "error"):
                            if rest := next_steps.finish()[0]:
                                text_parts.append(rest)
                                show(rest)
                                yield StreamEvent(type="text_delta", text=rest)
                        if event.type == "error":
                            error = event.text
                            keep_reply("failed")
                            yield event
                            return

                        elif event.type == "message_start":
                            if event.usage:
                                total_usage["input_tokens"] += event.usage.get("input_tokens", 0)
                            # F036.1: Capture per-segment usage for context logger
                            _segment_usage = dict(event.usage) if event.usage else {}

                        # -- Thinking blocks (yielded to client for thinking indicators) --
                        elif event.type == "thinking_start":
                            all_blocks[event.block_index] = {
                                "type": "thinking",
                                "thinking_parts": [],
                                "signature": "",
                            }
                            yield event

                        elif event.type == "redacted_thinking":
                            # Complete block — data arrives in start event
                            all_blocks[event.block_index] = {
                                "type": "redacted_thinking",
                                "data": event.text,
                            }
                            yield event

                        elif event.type == "thinking_delta":
                            block = all_blocks.get(event.block_index)
                            if block and block["type"] == "thinking":
                                block["thinking_parts"].append(event.text)
                            yield event

                        elif event.type == "signature_delta":
                            block = all_blocks.get(event.block_index)
                            if block and block["type"] == "thinking":
                                block["signature"] = event.text

                        # -- Text blocks --
                        elif event.type == "text_block_start":
                            all_blocks[event.block_index] = {
                                "type": "text",
                                "text_parts": [],
                            }

                        elif event.type == "text_delta":
                            # Also track in block for content reconstruction
                            for idx in sorted(all_blocks, reverse=True):
                                if all_blocks[idx]["type"] == "text":
                                    all_blocks[idx]["text_parts"].append(event.text)
                                    break
                            if next_steps is not None:  # the model's own block above keeps every word it wrote
                                event = dataclasses.replace(event, text=next_steps.feed(event.text))
                            if event.text:
                                text_parts.append(event.text)
                                show(event.text)
                                yield event

                        # -- Tool blocks --
                        elif event.type == "tool_start":
                            all_blocks[event.block_index] = {
                                "type": "tool_use",
                                "id": event.tool_id,
                                "name": event.tool_name,
                                "input_parts": [],
                            }
                            after_tool = True
                            yield event

                        elif event.type == "tool_input_delta":
                            block = all_blocks.get(event.block_index)
                            if block and block["type"] == "tool_use":
                                block["input_parts"].append(event.text)

                        elif event.type == "block_stop":
                            block = all_blocks.get(event.block_index)
                            if block and block["type"] == "tool_use":
                                input_json = "".join(block["input_parts"])
                                try:
                                    block["input"] = json.loads(input_json) if input_json else {}
                                except json.JSONDecodeError as e:
                                    # Deliberately structural only -- never log the payload
                                    # itself. Tool inputs carry bash commands, file bodies
                                    # and message text, and this WARNING fires at the prod
                                    # default level, so echoing them would make every
                                    # malformed call a secret/PII disclosure. The truncation
                                    # hypothesis is answered without them: a stream cut short
                                    # gives an unterminated-token error with `offset` at or
                                    # near `bytes`, while corruption errors land mid-payload.
                                    logger.warning(
                                        "Tool input JSON decode failed for %s: "
                                        "%d bytes across %d streamed parts, error=%s at offset %d",
                                        block["name"],
                                        len(input_json),
                                        len(block["input_parts"]),
                                        e.msg,
                                        e.pos,
                                    )
                                    block["input"] = {}
                                    block["input_error"] = (
                                        f"Tool input JSON was malformed and could not be parsed "
                                        f"({len(input_json)} bytes, error at offset {e.pos}). "
                                        f"The tool was not executed. Re-emit the call with valid JSON."
                                    )
                                tool_calls.append(block)

                        elif event.type == "done":
                            stop_reason = event.stop_reason
                            if event.usage:
                                total_usage["input_tokens"] += event.usage.get("input_tokens", 0)
                                total_usage["output_tokens"] += event.usage.get("output_tokens", 0)
                                # F036.1: Merge output_tokens into segment usage
                                _segment_usage["output_tokens"] = event.usage.get("output_tokens", 0)

                    # F036.1: Update context log with per-segment usage (not cumulative)
                    if self._context_logger and self._last_context_entry_id:
                        try:
                            self._context_logger.update_response(
                                entry_id=self._last_context_entry_id,
                                input_tokens=_segment_usage.get("input_tokens"),
                                output_tokens=_segment_usage.get("output_tokens"),
                                cache_creation=_segment_usage.get("cache_creation_input_tokens"),
                                cache_read=_segment_usage.get("cache_read_input_tokens"),
                                stop_reason=stop_reason or None,
                            )
                        except Exception:
                            logger.warning("F035.4: context log response update failed", exc_info=True)
                        self._last_context_entry_id = None  # Consumed

                    # Stream segment ended -- collect thinking blocks from this iteration
                    for idx in sorted(all_blocks):
                        block = all_blocks[idx]
                        if block["type"] == "thinking":
                            thinking_text = "".join(block["thinking_parts"]).strip()
                            if thinking_text:
                                all_thinking_blocks.append(thinking_text)

                    # Dispatch whenever there are tool calls, even with stop_reason='end_turn'
                    # (opus-4.8 interleaved thinking can end the message with a thinking block
                    # after the tool_use, flipping the stop_reason). Terminal only when there
                    # are no tool calls to dispatch.
                    if not tool_calls:
                        if next_steps is not None:
                            rest, offered = next_steps.finish()
                            if rest.strip():
                                text_parts.append(rest)
                                show(rest)
                                yield StreamEvent(type="text_delta", text=rest)
                        response_text = "".join(text_parts)
                        _gate_due = True  # F111: the gate runs below, once the reply is stored and checked
                        break

                    # Build assistant message preserving ALL blocks in index order
                    # (critical for thinking block preservation with interleaved thinking)
                    content_blocks: list[dict[str, Any]] = []
                    for idx in sorted(all_blocks):
                        block = all_blocks[idx]
                        if block["type"] == "thinking":
                            content_blocks.append(
                                {
                                    "type": "thinking",
                                    "thinking": "".join(block["thinking_parts"]),
                                    "signature": block["signature"],
                                }
                            )
                        elif block["type"] == "redacted_thinking":
                            content_blocks.append(
                                {
                                    "type": "redacted_thinking",
                                    "data": block["data"],
                                }
                            )
                        elif block["type"] == "text":
                            content_blocks.append(
                                {
                                    "type": "text",
                                    "text": "".join(block["text_parts"]),
                                }
                            )
                        elif block["type"] == "tool_use":
                            content_blocks.append(
                                {
                                    "type": "tool_use",
                                    "id": block["id"],
                                    "name": block["name"],
                                    "input": block.get("input", {}),
                                }
                            )
                    messages.append({"role": "assistant", "content": content_blocks})

                    # Execute tools (P1-2: all results in single user message)
                    tool_results_for_message: list[dict[str, Any]] = []
                    fact_candidates: dict[int, list[tuple[str, str]]] = {}
                    window_notes: list[str] = []  # F120 On: what the step's loads did not load, after its results
                    for tc in tool_calls:
                        _call_images: list[dict] | None = None  # set when this call's dispatch returns
                        # F108: the call's place in the turn and its start, and its reason split out of the input
                        # before anything below reads it (the assistant message above keeps what the model emitted).
                        call_index = next(call_indexes)
                        call_started = datetime.now(UTC) if self._tool_call_recorder else None
                        target = self._alias_target(tc["name"])
                        call_input, reason = tc.get("input", {}), None
                        if self._settings.tool_reason_enabled:
                            call_input, reason = split_reason(
                                target,
                                call_input,
                                own_reasons,
                                self._settings.tool_reason_max_chars,
                            )
                        if target == "read_email" or _ctx.mail.private_call(target):
                            reason = None
                        yield StreamEvent(type="tool_run", tool_name=target, reason=reason)

                        # F120 On: a loader call whose input could not be read is the window's to answer.
                        if tc.get("input_error") and window is not None and tc["name"] == tool_loading.LOADER_NAME:
                            answer = self._tool_window_step(
                                window,
                                _ctx,
                                name_called=tc["name"],
                                name=tc["name"],
                                tool_input=call_input,
                                reason=reason,
                                turn_id=_stream_turn_id,
                                turn_number=_stream_turn_number,
                                call_index=call_index,
                                session_id=session_id,
                                started_at=call_started,
                                unreadable=True,
                            )
                            tool_results_for_message.append(answer.result(tc["id"]))
                            yield StreamEvent(type="tool_end", tool_name=tc["name"], is_error=True)
                            continue

                        # Malformed tool-input JSON: never dispatch a blanked-args
                        # call (it can only fail downstream with a misleading
                        # TypeError). Still emit a tool_result so this tool_use
                        # block is paired -- required or the next API call 400s.
                        if tc.get("input_error"):
                            tool_results_for_message.append(
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tc["id"],
                                    "content": tc["input_error"],
                                    "is_error": True,
                                }
                            )
                            all_tool_results.append(
                                ToolResult(
                                    tool_name=tc["name"],
                                    arguments=tc.get("input", {}),
                                    result=None,
                                    error=tc["input_error"],
                                    duration_ms=0,
                                )
                            )
                            if self._tool_call_recorder:
                                self._note_tool_call(
                                    _ctx,
                                    turn_id=_stream_turn_id,
                                    turn_number=_stream_turn_number,
                                    call_index=call_index,
                                    name_called=tc["name"],
                                    name=self._alias_target(tc["name"]),
                                    tool_input=call_input,
                                    reason=reason,
                                    outcome="bad_input",
                                    result_text=tc["input_error"],
                                    is_error=True,
                                    refused_by=None,
                                    duration_ms=0,
                                    ledger_entry_id=None,
                                    session_id=session_id,
                                    started_at=call_started,
                                )
                            yield StreamEvent(type="tool_end", tool_name=tc["name"], is_error=True, failure="mistake")
                            continue

                        # An old tool name becomes the call to its target before any check (tc is left as
                        # the model emitted it); a retired name runs nothing and reaches no ledger.
                        tool_name, tool_input, alias_note, retired = self._resolve_alias(
                            _ctx, tc["name"], call_input, session_id
                        )
                        if retired is not None:
                            tool_results_for_message.append(
                                {"type": "tool_result", "tool_use_id": tc["id"], "content": retired, "is_error": True}
                            )
                            all_tool_results.append(
                                ToolResult(
                                    tool_name=tool_name, arguments=tool_input, result=None, error=retired, duration_ms=0
                                )
                            )
                            if self._tool_call_recorder:
                                self._note_tool_call(
                                    _ctx,
                                    turn_id=_stream_turn_id,
                                    turn_number=_stream_turn_number,
                                    call_index=call_index,
                                    name_called=tc["name"],
                                    name=tool_name,
                                    tool_input=tool_input,
                                    reason=reason,
                                    outcome="retired",
                                    result_text=retired,
                                    is_error=True,
                                    refused_by=None,
                                    duration_ms=0,
                                    ledger_entry_id=None,
                                    session_id=session_id,
                                    started_at=call_started,
                                )
                            yield StreamEvent(type="tool_end", tool_name=tool_name, is_error=True, failure="mistake")
                            continue

                        received = self._receive(tool_name, tool_input)
                        tool_input = received.args

                        # F120 On: the loader, or a deferred tool not loaded yet (never run), answered by the window.
                        if window is not None:
                            answer = self._tool_window_step(
                                window,
                                _ctx,
                                name_called=tc["name"],
                                name=tool_name,
                                tool_input=tool_input,
                                reason=reason,
                                turn_id=_stream_turn_id,
                                turn_number=_stream_turn_number,
                                call_index=call_index,
                                session_id=session_id,
                                started_at=call_started,
                            )
                            if answer is not None:
                                tool_results_for_message.append(answer.result(tc["id"]))
                                window_notes += [answer.note] if answer.note else []
                                yield StreamEvent(type="tool_end", tool_name=tool_name, is_error=answer.is_error)
                                continue

                        if received.refusal is not None:
                            # What the model sent cannot be made into one call: told so, as unreadable input is.
                            refused_text = _with_alias_note(alias_note, received.refusal)
                            tool_results_for_message.append(
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tc["id"],
                                    "content": refused_text,
                                    "is_error": True,
                                }
                            )
                            all_tool_results.append(
                                ToolResult(
                                    tool_name=tool_name,
                                    arguments=tool_input if isinstance(tool_input, dict) else {},
                                    result=None,
                                    error=refused_text,
                                    duration_ms=0,
                                )
                            )
                            if self._tool_call_recorder:
                                self._note_tool_call(
                                    _ctx,
                                    turn_id=_stream_turn_id,
                                    turn_number=_stream_turn_number,
                                    call_index=call_index,
                                    name_called=tc["name"],
                                    name=tool_name,
                                    tool_input=tool_input,
                                    reason=reason,
                                    outcome="bad_input",
                                    result_text=refused_text,
                                    is_error=True,
                                    refused_by=None,
                                    duration_ms=0,
                                    ledger_entry_id=None,
                                    session_id=session_id,
                                    started_at=call_started,
                                )
                            yield StreamEvent(type="tool_end", tool_name=tool_name, is_error=True, failure="mistake")
                            continue

                        # Harness: was this tool offered this turn, and may this context use it?
                        refusal = self._authorize_tool_call(
                            _ctx,
                            tool_name,
                            offered_names,
                            session_id,
                            tool_input,
                        )
                        if refusal is not None:
                            refusal_text = _with_alias_note(alias_note, refusal.text)
                            tool_results_for_message.append(
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tc["id"],
                                    "content": refusal_text,
                                    "is_error": True,
                                }
                            )
                            all_tool_results.append(
                                ToolResult(
                                    tool_name=tool_name,
                                    arguments=tool_input,
                                    result=None,
                                    error=refusal_text,
                                    duration_ms=0,
                                )
                            )
                            if self._tool_call_recorder:
                                self._note_tool_call(
                                    _ctx,
                                    turn_id=_stream_turn_id,
                                    turn_number=_stream_turn_number,
                                    call_index=call_index,
                                    name_called=tc["name"],
                                    name=tool_name,
                                    tool_input=tool_input,
                                    reason=reason,
                                    outcome="refused",
                                    result_text=refusal_text,
                                    is_error=True,
                                    refused_by=refusal.code,
                                    duration_ms=0,
                                    ledger_entry_id=None,
                                    session_id=session_id,
                                    started_at=call_started,
                                )
                            if ledger:
                                _record_action(_ctx, ledger, tool_name, tool_input, refusal.text, "blocked")
                            await self._ledger_blocked(
                                _ctx,
                                tool_name,
                                tool_input,
                                ledger.current_turn if ledger else None,
                                refusal.code,
                            )
                            yield StreamEvent(
                                type="tool_end", tool_name=tool_name, is_error=True, failure="not_allowed"
                            )
                            continue

                        # F022: Auto-inject source_episode_id into learn_fact.
                        # Use a local variable (not tc["input"]) to avoid mutating the
                        # shared block dict that content_blocks already references.
                        dispatch_input = self._maybe_inject_episode_id(tool_name, tool_input, session_id)

                        # F026: Action gating (pre-dispatch)
                        gated = False
                        if self._action_gate and ledger:
                            # F108: this `with` must hold no yield. It sets a ContextVar (the gate call's fallback)
                            # and resets it, and a generator resumed after a yield runs in a fresh context.
                            with self._gate_call_context(_stream_call_context):
                                gate_result = await self._action_gate.check(
                                    tool_name,
                                    dispatch_input,
                                    ledger,
                                    user_message=gate_message,
                                )
                            self._log_f026_decision(
                                "f026_action_gate",
                                {
                                    "tool_name": tool_name,
                                    "approved": gate_result.approved,
                                    "reason": gate_result.reason,
                                    "mode": self._settings.action_gating_mode,
                                    "turn": ledger.current_turn,
                                },
                                session_id=session_id,
                            )
                            if gate_result.approved:
                                logger.info("F026 gate: %s approved (%s)", tool_name, gate_result.reason)
                            else:
                                if self._settings.action_gating_mode == "enforce":
                                    result_text = f"[BLOCKED by ActionGate] {gate_result.reason}"
                                    if gate_result.suggestion:
                                        result_text += f"\n{gate_result.suggestion}"
                                    is_error = True
                                    gated = True
                                    _record_action(_ctx, ledger, tool_name, dispatch_input, result_text, "blocked")
                                    await self._ledger_blocked(
                                        _ctx,
                                        tool_name,
                                        dispatch_input,
                                        ledger.current_turn,
                                        "action_gate",
                                    )
                                    logger.info("F026 gate: %s BLOCKED (%s)", tool_name, gate_result.reason)
                                elif self._settings.action_gating_mode == "warn":
                                    logger.warning("F026 gate: %s would block (%s)", tool_name, gate_result.reason)
                                else:
                                    logger.debug("F026 gate: %s would block (%s)", tool_name, gate_result.reason)

                        if not gated:
                            start_time = time.monotonic()
                            result_text, is_error = "", False
                            # Harness Phase 1b: durable row before the side effect;
                            # Phase 2b: a keyed send is claimed first, or suppressed.
                            entry_id, send_key, suppressed = await self._open_for_call(
                                _ctx,
                                tool_name,
                                dispatch_input,
                                ledger.current_turn if ledger else None,
                                keys_this_turn,
                            )
                            # Phase 2.8: a write_file's snapshot and its write share one
                            # per-path critical section (see compensation.write_path_lock).
                            # Taken inside the try: a lock that cannot be had in time
                            # refuses the call as a snapshot that cannot be captured
                            # does, and nothing before dispatch can raise out of the loop.
                            _write_lock = None
                            try:
                                # Phase 2.8: capture pre-dispatch snapshot for compensable
                                # calls in background contexts. Fail-open except in undoable
                                # contexts, which refuse rather than proceed without a snapshot.
                                _snap_blocked: str | None = None
                                _snapshotted = False
                                outcome = CallOutcome()
                                if tool_name == "run_python":
                                    outcome.publish_app = self._script_publisher(_ctx, offered_names, session_id)
                                try:
                                    _write_lock = outcome.write_lock = await self._acquire_write_lock(
                                        tool_name, dispatch_input
                                    )
                                    _snapshotted = await self._capture_compensation_snapshot(
                                        _ctx,
                                        tool_name,
                                        dispatch_input,
                                        entry_id,
                                        outcome=outcome,
                                    )
                                except Exception as _sbd:
                                    from nous.api.compensation import SnapshotBlocksDispatch

                                    if isinstance(_sbd, SnapshotBlocksDispatch):
                                        _snap_blocked = str(_sbd)
                                        await self._ledger_close(
                                            entry_id,
                                            "blocked",
                                            _snap_blocked,
                                            keyed=send_key is not None,
                                        )
                                        if ledger:
                                            _record_action(
                                                _ctx, ledger,
                                                tool_name,
                                                dispatch_input,
                                                _snap_blocked,
                                                "blocked",
                                            )
                                if tool_name == "message_helper" and not _ctx.helper_turn:
                                    _snap_blocked = "Send helper messages from a fresh owner chat turn."
                                if _snap_blocked is not None:
                                    result_text, is_error = _snap_blocked, True
                                    duration_ms = int((time.monotonic() - start_time) * 1000)
                                elif suppressed is not None:
                                    result_text, is_error = suppressed.text, suppressed.is_error
                                    if ledger:
                                        _record_action(
                                            _ctx, ledger,
                                            tool_name,
                                            dispatch_input,
                                            result_text,
                                            "blocked" if is_error else "success",
                                        )
                                else:
                                    timed_out = False
                                    try:
                                        async for item in self._dispatch_with_keepalive(
                                            tool_name,
                                            dispatch_input,
                                            session_id=session_id,
                                            turn_number=_stream_turn_number,  # F091
                                            context=_ctx,  # harness Phase 1a
                                            outcome=outcome,  # harness Phase 2b
                                            turn_id=_stream_turn_id,  # F111
                                            # Passed only when it differs, so every other call is as before.
                                            **({"received": received} if received.changed else {}),
                                            **(
                                                {"executor": extra_tools[tool_name][1]}
                                                if extra_tools and tool_name in extra_tools
                                                else {}
                                            ),
                                        ):
                                            if isinstance(item, StreamEvent):
                                                yield item
                                            else:
                                                result_text, is_error, timed_out = item
                                                _call_images = outcome.images
                                                if outcome.facts:
                                                    fact_candidates[len(tool_results_for_message)] = outcome.facts
                                                if outcome.usage:  # read_file's question: its model call counts
                                                    total_usage["input_tokens"] += billed_input(outcome.usage)
                                                    total_usage["output_tokens"] += outcome.usage.get(
                                                        "output_tokens", 0
                                                    )
                                    except (asyncio.CancelledError, GeneratorExit):
                                        # Client disconnect / stream closed mid-call: the
                                        # side effect may or may not have happened.
                                        await self._ledger_close(
                                            entry_id,
                                            "unknown",
                                            "stream closed mid-call — outcome unknown",
                                            external_ref=outcome.external_ref,
                                            keyed=send_key is not None,
                                        )
                                        await self._after_compensable_call(
                                            _ctx,
                                            tool_name,
                                            entry_id,
                                            session_id,
                                            snapshotted=_snapshotted,
                                            status="unknown",
                                            tool_input=dispatch_input,
                                            outcome=outcome,
                                        )
                                        raise
                                    _status = _close_status(is_error, timed_out or outcome.uncertain)
                                    await self._ledger_close(
                                        entry_id,
                                        _status,
                                        _ledger_output(_ctx, tool_name, result_text),
                                        output_of=tool_name,
                                        external_ref=outcome.external_ref,
                                        keyed=send_key is not None,
                                    )
                                    _unrevertible_note = await self._after_compensable_call(
                                        _ctx,
                                        tool_name,
                                        entry_id,
                                        session_id,
                                        snapshotted=_snapshotted,
                                        status=_status,
                                        tool_input=dispatch_input,
                                        outcome=outcome,
                                    )
                                    if _unrevertible_note:
                                        result_text = f"{_unrevertible_note}\n{result_text}"
                                    # F026: Record in execution ledger (post-dispatch)
                                    if ledger:
                                        _record_action(
                                            _ctx, ledger,
                                            tool_name,
                                            dispatch_input,
                                            result_text,
                                            "error" if is_error else "success",
                                        )
                            finally:
                                if outcome.write_fence is not None and not outcome.write_fence.started:
                                    # The handler never handed the write to its
                                    # worker thread: nothing can land any more.
                                    drop_write_fence(outcome.write_fence)
                                if _write_lock is not None:
                                    # Held until an orphaned worker thread finishes.
                                    release_write_path_lock_after(_write_lock, outcome.write_worker)
                            duration_ms = int((time.monotonic() - start_time) * 1000)
                        else:
                            duration_ms = 0
                        failure = None
                        if is_error:
                            failure = (
                                "not_allowed" if gated else failure_code(tool_name, result_text, outcome.uncertain)
                            )
                        # After the in-memory ledger, which keeps the head of the tool's own output.
                        result_text = _with_alias_note(alias_note, result_text)

                        # The call's images go with its text (none with an error: the API takes only text there).
                        _content, _carried = _result_content(
                            result_text, None if is_error else _call_images, _images_this_turn
                        )
                        _images_this_turn += _carried
                        tool_results_for_message.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": tc["id"],
                                "content": _content,
                                "is_error": is_error,
                            }
                        )

                        all_tool_results.append(
                            ToolResult(
                                tool_name=tool_name,
                                arguments=tool_input,
                                result=result_text if not is_error else None,
                                error=result_text if is_error else None,
                                duration_ms=duration_ms,
                            )
                        )
                        if self._tool_call_recorder:
                            # A gated call opened no ledger row and was never suppressed: test gated first, since
                            # entry_id and suppressed are bound only on the dispatch branch.
                            self._note_tool_call(
                                _ctx,
                                turn_id=_stream_turn_id,
                                turn_number=_stream_turn_number,
                                call_index=call_index,
                                name_called=tc["name"],
                                name=tool_name,
                                tool_input=dispatch_input,
                                reason=reason,
                                outcome=(
                                    "gated"
                                    if gated
                                    else "suppressed"
                                    if suppressed is not None
                                    else "error"
                                    if is_error
                                    else "ran"
                                ),
                                result_text=result_text,
                                is_error=is_error,
                                refused_by="action_gate" if gated else None,
                                duration_ms=duration_ms,
                                ledger_entry_id=None if gated else entry_id,
                                watch=None if gated else outcome.watch,
                                session_id=session_id,
                                started_at=call_started,
                            )

                        if (
                            tool_name == "show_web_media"
                            and not is_error
                            and dispatch_input.get("kind") == "picture"
                            and _ctx.chat_delivery is not None
                            and _ctx.chat_delivery.picture is not None
                        ):
                            await self._picture_fetch(
                                _ctx,
                                dispatch_input["url"],
                                offered_names,
                                ledger,
                                _stream_call_context,
                                gate_message,
                                _stream_turn_id,
                                _stream_turn_number,
                                next(call_indexes),
                            )

                        # Its input only when it worked: the owner's chat names the file of a send_file.
                        yield StreamEvent(
                            type="tool_end",
                            tool_name=tool_name,
                            tool_input={} if is_error else _step_input(_ctx, tool_name, dispatch_input),
                            is_error=is_error,
                            failure=failure,
                        )

                    _show_tool_facts(_ctx.turn_model, tool_results_for_message, fact_candidates)
                    # F120 On: the loads' words after the results, in a block of their own
                    messages.append(
                        {"role": "user", "content": tool_results_for_message + tool_loading.note_block(window_notes)}
                    )

                    # Prune old tool results before next API call (Spec 008.1 Layer 1); a review role's run keeps all
                    if self._compactor and not _ctx.review:
                        extracted_facts = self._compactor.prune_tool_results(messages)
                        if extracted_facts and not _ctx.mail.opened:
                            for fact_text in extracted_facts:
                                try:
                                    await self._heart.learn(
                                        FactInput(
                                            content=fact_text,
                                            category="technical",
                                            confidence=0.3,
                                            source="pre_prune_extraction",
                                            mentioned_at=datetime.now(UTC),
                                        )
                                    )
                                except Exception:
                                    logger.debug("Failed to store pre-prune fact: %s", fact_text[:50])
                else:
                    # Max turns reached -- final call without tools
                    logger.warning("Streaming tool loop reached max_turns=%d", self._settings.max_turns)
                    try:
                        final = await self._call_api(
                            system_prompt=system_prompt,
                            messages=messages,
                            tools=None,
                            call_context=_stream_call_context,
                        )
                        response_text = self._extract_text(final.content)
                    except Exception:
                        response_text = "I reached the maximum number of tool iterations."
                    if next_steps is not None:
                        response_text, offered = next_steps.take(response_text)
                    if response_text:
                        shown.append(response_text)
                        yield StreamEvent(type="text_delta", text=response_text)  # it did not come from the stream

                if note := _ctx.mail.draft_note(response_text):
                    addition = "\n\n" + note
                    response_text += addition
                    show(addition)
                    yield StreamEvent(type="text_delta", text=addition)
                keep_reply("done")

            except Exception as e:
                logger.error("Streaming error: %s", e)
                error = str(e)
                response_text = FAILED_REPLY
                keep_reply("failed")
                _caught_exc = e
            except asyncio.CancelledError:
                # Client disconnect — treat as clean exit, still run cleanup
                logger.info("Stream cancelled (client disconnect) for session %s", session_id)
                error = "cancelled"
                keep_reply("stopped")
                _caught_exc = None
            except GeneratorExit:
                # F108: the consumer closed the generator mid-turn (aclose()). The turn row says "cancelled", as for a
                # client disconnect. Only the row: post_turn gets no error. GeneratorExit must propagate.
                _consumer_closed = True
                keep_reply("stopped")
                raise
            else:
                _caught_exc = None

                # F026: Post-response claim verification (streaming: warn+inject only)
                _claim_check = self._verify_claims(session_id, response_text, all_tool_results, ledger)
                # F111: the promise gate, after the reply is stored and claim-checked, so a consumer that goes away
                # here or at the footer below loses nothing. The footer never joins response_text.
                if _gate_due:
                    try:
                        _gate_footer = await self._promise_gate_step(
                            _ctx,
                            response_text,
                            all_tool_results,
                            path="stream",
                            session_id=session_id,
                            turn_id=str(_stream_turn_id),
                        )
                    except asyncio.CancelledError:
                        # The except clauses above do not see a cancel raised in this else: without this the
                        # finally's turn row would say the turn succeeded. Handled as GeneratorExit is: the row
                        # says "cancelled", post_turn gets what it got before, and the cancel propagates.
                        _consumer_closed = True
                        raise

                # F024 F4/F5: record memory on the SUCCESS path only (needs
                # response_text). Fix A: link the fact to the active episode so
                # it joins the graph (value is stable within the turn).
                # (maybe_ingest_text_file runs earlier, at persist time, before
                # base64 is cleared by the compaction finally.)
                if valid_attachments:
                    _episode_id = self._cognitive.get_active_episode_id(session_id)
                    for att in valid_attachments:
                        await attachment_store.record_attachment_fact(
                            self._heart, att, agent_id=_agent_id, source_episode_id=_episode_id, analysis=response_text
                        )
            finally:
                # F071: clear the per-turn exclusion set first — restoring the
                # contextvar must not depend on post_turn's success. Value-based
                # (set(None), not reset(token)) so it can't raise across the
                # async-generator's per-chunk context boundaries (see set above).
                if _f071_exclude is not None:
                    CURRENT_TURN_EXCLUDE_IDS.set(None)
                # F024 F2/F3: compact the live user message (strip base64) on
                # every exit path — success, exception, and client-disconnect.
                if valid_attachments:
                    for i in range(len(conversation.messages) - 1, -1, -1):
                        if conversation.messages[i].role == "user":
                            conversation.messages[i] = compact_message_for_history(conversation.messages[i])
                            break
                # F108: the turn row on every exit, before post_turn (see run_turn).
                if self._tool_call_recorder:
                    self._note_turn(
                        _ctx,
                        turn_id=_stream_turn_id,
                        session_id=session_id,
                        turn_number=_stream_turn_number,
                        turn_context=turn_context,
                        trigger=user_message,
                        reply=response_text,
                        error="cancelled" if _consumer_closed else error,
                        claim_check=_claim_check,
                        call_indexes=call_indexes,
                        started_at=_turn_started,
                    )
                self._remember_reply(  # F110: see run_turn
                    _ctx, session_id, response_text, error="cancelled" if _consumer_closed else error
                )
                # ALWAYS call post_turn (review P1: guaranteed cleanup).
                # Shield from cancellation to prevent DB connection pool leaks —
                # CancelledError during post_turn's DB ops leaves sessions checked
                # out but never returned to the pool.
                turn_result = TurnResult(
                    response_text=response_text,
                    full_reply=full_reply,
                    tool_results=all_tool_results,
                    error=error,
                    thinking_blocks=all_thinking_blocks,
                    model=_ctx.turn_model.name,
                )
                if _ctx.mail.opened:
                    await self._mail_memory(_ctx, turn_result)
                _post = asyncio.ensure_future(
                    self._cognitive.post_turn(_agent_id, session_id, turn_result, turn_context)
                )
                self._ledger_pending_tasks.add(_post)  # a strong reference, and what a stop waits for
                _post.add_done_callback(self._ledger_pending_tasks.discard)
                _turn_open.set_result(None)
                try:
                    await asyncio.shield(_post)
                except (asyncio.CancelledError, Exception):
                    logger.warning("post_turn cleanup interrupted for session %s", session_id)
                self._check_safety_net(turn_context, all_tool_results)
                conversation.turn_contexts.append(turn_context)

            # Re-raise after cleanup so callers see the real error
            if _caught_exc is not None:
                raise _caught_exc

            # Note: streaming calibration skipped — accumulated total_usage across
            # multiple tool iterations would bias the per-char ratio. The _tool_loop
            # path calibrates per-call which is more accurate. Streaming-only turns
            # (no tools) are typically short Telegram messages where chars/4 is fine.

            if _gate_footer:
                # F111: the text is already on the wire; the footer follows as one more delta.
                yield StreamEvent(type="text_delta", text=f"\n\n{_gate_footer}")
            if _gate_due and not error and (dead_man := self._dead_man_line(_ctx, session_id)):
                # F111 PR B1: as the footer, after the reply is stored; never part of the conversation.
                yield StreamEvent(type="text_delta", text=f"\n\n{dead_man}")
            if offered and chat_delivery is not None and chat_delivery.app:
                yield StreamEvent(type="next_steps", text="\n".join(offered))
            yield StreamEvent(type="done", stop_reason="end_turn", usage=total_usage)

    # ------------------------------------------------------------------
    # Tool loop
    # ------------------------------------------------------------------

    async def _picture_fetch(
        self,
        ctx: ExecutionContext,
        url: str,
        offered_names: frozenset[str],
        ledger: ExecutionLedger | None,
        call_context: CallContext,
        user_message: str,
        turn_id: UUID,
        turn_number: int | None,
        call_index: int,
    ) -> None:
        """The optional download is a web_fetch in this turn. Its result never enters the model transcript."""
        args = {"url": url}
        started = datetime.now(UTC)
        start = time.monotonic()
        entry_id = refused_by = None
        status, text = "error", "No picture preview."
        try:
            refusal = self._authorize_tool_call(ctx, "web_fetch", offered_names, ctx.session_id, args)
            if not refusal and ("web_fetch" not in offered_names or not self._registered_for_turn(ctx, "web_fetch")):
                refusal = Refusal("Web fetch is unavailable this turn.", "offered_set")
            if not refusal and self._action_gate and ledger:
                with self._gate_call_context(call_context):
                    gate = await self._action_gate.check("web_fetch", args, ledger, user_message=user_message)
                if not gate.approved and self._settings.action_gating_mode == "enforce":
                    refusal = Refusal("Picture fetch blocked by ActionGate.", "action_gate")
            if refusal:
                refused_by, text = refusal.code, refusal.text
                status = "gated" if refused_by == "action_gate" else "refused"
                await self._ledger_blocked(ctx, "web_fetch", args, ledger.current_turn if ledger else None, refused_by)
            else:
                result = await self._dispatch_with_ledger(
                    ctx,
                    "web_fetch",
                    args,
                    session_id=ctx.session_id,
                    ledger=ledger,
                    keys_this_turn=set(),
                    dag_node_id=None,
                    turn_number=turn_number,
                    is_background=ctx.is_background,
                    turn_id=turn_id,
                    picture=True,
                )
                entry_id, text = result.ledger_entry_id, result.text
                status = "error" if result.is_error else "ran"
        except Exception:
            # A failed check or dispatch leaves the original link usable.
            pass
        if ledger:
            record_status = "blocked" if refused_by else "success" if status == "ran" else "error"
            _record_action(ctx, ledger, "web_fetch", args, text, record_status)
        if self._tool_call_recorder:
            self._note_tool_call(
                ctx,
                turn_id=turn_id,
                turn_number=turn_number,
                call_index=call_index,
                name_called="web_fetch",
                name="web_fetch",
                tool_input=args,
                reason="Picture preview",
                outcome=status,
                result_text=text,
                is_error=status != "ran",
                refused_by=refused_by,
                duration_ms=int((time.monotonic() - start) * 1000),
                ledger_entry_id=entry_id,
                session_id=ctx.session_id,
                started_at=started,
            )

    async def _dispatch_with_ledger(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        tool_input: dict,
        *,
        session_id: str | None,
        ledger: ExecutionLedger | None,
        keys_this_turn: set[str],
        dag_node_id: UUID | None,
        turn_number: int | None,
        is_background: bool,
        turn_id: UUID | None = None,
        goal_lifted: bool = False,
        goal_commands: bool = False,
        owner_send: bool = False,
        received: ReceivedCall | None = None,
        picture: bool = False,
        offered_names: frozenset[str] = frozenset(),
    ) -> Dispatched:
        """Everything between "this call may run" and "its text": the F064.1 ping and activity heartbeat, the
        durable ledger row (a keyed send claimed first, or suppressed), the write-path lock and compensation
        snapshot, the dispatch, the close of the row (a cancellation closes it ``unknown`` and re-raises, any
        other exception closes it and re-raises) and the review-card hand-off. ``goal_lifted`` and ``goal_commands``
        (whether a goal's grant lifted the call and whether its goal could run any command, as ``_authorize_lifted``
        authorized it) are asked again right before the dispatch (``_lift_at_dispatch``): a call one of them no longer
        lifts is refused there, its row closed ``blocked``, or runs without it; so is ``owner_send`` (it was
        authorized as a send to the owner). The first-use hook is told right before the dispatch, and the dispatcher
        is handed whether the bash call runs any command, and ``received`` when the call differs from what the model
        sent (``_receive``; ``tool_input`` is then the received one).

        Lifted UNCHANGED out of ``_tool_loop`` (F099 2d) so that the approved-action path
        (``execute_single_call``) runs the very same code: one definition of the ledger invariants. The
        streaming loop keeps its own copy."""
        # F064.1 ping site 2 — immediately before tool dispatch. Pins last_activity_at to NOW so a long-running
        # tool (e.g. 45-min bash build) does not trip the stall scan mid-execution.
        if dag_node_id is not None:
            self._ping_dag_node_activity(dag_node_id)
        # Harness Phase 1b: the durable row exists BEFORE the side effect. Opened before the activity
        # heartbeat starts, so a cancellation during the insert cannot leave the heartbeat running.
        # Phase 2b: a keyed send is claimed first, or suppressed.
        turn = ledger.current_turn if ledger else None
        delivery = None
        delivery_problem = None
        if tool_name == "send_file" and ctx.root_intention_id is not None and self._team_delivery_check:
            try:
                delivery = await self._team_delivery_check(ctx, tool_input)
            except DeliveryRefused as exc:
                delivery_problem = str(exc)
            except Exception:
                delivery_problem = "The designated delivery could not be verified; nothing was sent."
        if tool_name == "send_file" and tool_input.get("step_id") is not None and delivery is None and not delivery_problem:
            delivery_problem = "This delivery step has no owner-authorized binding in the current team goal."
        if delivery is not None or delivery_problem:
            # The durable goal receipt owns replay for this slot, including across sessions.
            entry_id = await self._ledger_open(ctx, tool_name, tool_input, turn)
            send_key, suppressed = None, None
        else:
            entry_id, send_key, suppressed = await self._open_for_call(ctx, tool_name, tool_input, turn, keys_this_turn)
        # Phase 2.8: a write_file's snapshot and its write share one
        # per-path critical section (see compensation.write_path_lock).
        # Taken inside the try: a lock that cannot be had in time
        # refuses the call as a snapshot that cannot be captured
        # does, and nothing before dispatch can raise out of the loop.
        _write_lock2 = None
        try:
            # Phase 2.8: capture pre-dispatch snapshot for compensable
            # calls in background contexts. Fail-open except in undoable
            # contexts, which refuse rather than proceed without a snapshot.
            _snap_blocked2: str | None = None
            _snapshotted2 = False
            outcome = CallOutcome(telegram_delivery=delivery)
            if tool_name == "run_python" and offered_names:
                outcome.publish_app = self._script_publisher(ctx, offered_names, session_id)
            if picture and ctx.chat_delivery:
                outcome.picture = ctx.chat_delivery.picture
            try:
                _write_lock2 = outcome.write_lock = await self._acquire_write_lock(tool_name, tool_input)
                _snapshotted2 = await self._capture_compensation_snapshot(
                    ctx,
                    tool_name,
                    tool_input,
                    entry_id,
                    outcome=outcome,
                )
            except Exception as _sbd2:
                from nous.api.compensation import SnapshotBlocksDispatch

                if isinstance(_sbd2, SnapshotBlocksDispatch):
                    _snap_blocked2 = str(_sbd2)
                    await self._ledger_close(
                        entry_id,
                        "blocked",
                        _snap_blocked2,
                        keyed=send_key is not None,
                    )
                    if ledger:
                        _record_action(
                            ctx, ledger,
                            tool_name,
                            tool_input,
                            _snap_blocked2,
                            "blocked",
                        )
            lapsed = delivery_problem
            if (
                delivery is None and lapsed is None
                and _snap_blocked2 is None
                and suppressed is None
                and self._team_outward_check is not None
                and ctx.root_intention_id is not None
                and (ctx.coordinator or ctx.team_task is not None or ctx.kind == "approved_action")
                and (tool_name in tool_policy.OWNER_SEND_TOOLS or tool_name.startswith("mcp__"))
            ):
                try:
                    lapsed = await self._team_outward_check(ctx.root_intention_id, tool_name)
                except Exception:
                    lapsed = "The session plan could not be checked; nothing was sent."
            if (
                _snap_blocked2 is None
                and suppressed is None
                and lapsed is None
                and (goal_lifted or goal_commands or owner_send)
            ):
                # F115: no await from here to the dispatch below.
                lapsed, goal_lifted, goal_commands = self._lift_at_dispatch(
                    ctx, tool_name, tool_input, lifted=goal_lifted, commands=goal_commands, owner_send=owner_send
                )
            if _snap_blocked2 is not None:
                result_text, is_error = _snap_blocked2, True
            elif suppressed is not None:
                result_text, is_error = suppressed.text, suppressed.is_error
            elif lapsed is not None:
                await self._ledger_close(entry_id, "blocked", lapsed, keyed=send_key is not None)
                if ledger:
                    _record_action(ctx, ledger, tool_name, tool_input, lapsed, "blocked")
                result_text, is_error = lapsed, True
            else:
                keyed = send_key is not None
                if goal_lifted:  # F115: past every check that could still refuse it
                    outcome.goal_granted = True
                    self._goal_note_use(ctx, tool_name)
                    if ctx.team_task is not None and tool_name in (ctx.worker_tools or ()):
                        outcome.resource_link_tool = tool_name
                        if ctx.subtask_id is not None and tool_name.startswith("mcp__"):
                            from nous.team_task import read_artifacts

                            async def read_files(paths: Sequence[str], limit: int) -> dict[str, bytes]:
                                return await read_artifacts(
                                    ctx.team_task, ctx.subtask_id, tool_name, paths, self._settings.workspace_dir, limit
                                )

                            outcome.artifact_access = ArtifactAccess(
                                read_files, functools.partial(self._lifted, ctx, tool_name)
                            )
                self._note_ingress(session_id, tool_name, tool_input)
                # @codex P1 on e8841b2: in-flight heartbeat
                # for tool calls that may exceed stall_timeout.
                # Cancels in the finally regardless of success.
                _hb = self._start_activity_heartbeat(dag_node_id) if dag_node_id is not None else None
                try:
                    if ctx.team_task is not None and worker_options.reach(tool_name) == (True, False):
                        await self._heart.subtasks.mark_team_private_read(ctx.subtask_id)
                    result_text, is_error = await self._dispatcher.dispatch(
                        tool_name,
                        tool_input,
                        session_id=session_id,
                        is_background=is_background,
                        turn_number=turn_number,  # F091 (caller-captured)
                        context=ctx,  # harness Phase 1a
                        outcome=outcome,  # harness Phase 2b
                        turn_id=turn_id,  # F111: commit's idempotency key
                        # F115: as asked again right above; passed only when true, so every other call is as before.
                        **({"goal_commands": True} if goal_commands else {}),
                        **({"received": received} if received is not None else {}),
                    )
                    if tool_name == "read_email" and ctx.mail.unknown and tool_policy.scheduled_run(ctx):
                        # The run's report and error may now hold a stranger's words: its row keeps that
                        # (MAIL_KEY) before the model sees them, so a chat turn that shows them is held too.
                        try:
                            await self._heart.subtasks.mark_read_mail(ctx.subtask_id)
                        except Exception as exc:  # noqa: BLE001 -- no mark, no mail
                            logger.warning(
                                "Could not mark subtask %s as reading mail (%s)", ctx.subtask_id, type(exc).__name__
                            )
                            result_text, is_error = "Could not record that this task read mail. Try again later.", True
                except asyncio.CancelledError:
                    # Subtask timeout / shutdown: the side effect may
                    # or may not have happened (an orphaned SMTP
                    # thread can still deliver) — record exactly
                    # that, then re-raise.
                    await self._ledger_close(
                        entry_id,
                        "unknown",
                        "cancelled mid-call — outcome unknown",
                        external_ref=outcome.external_ref,
                        keyed=keyed,
                    )
                    await self._after_compensable_call(
                        ctx,
                        tool_name,
                        entry_id,
                        session_id,
                        snapshotted=_snapshotted2,
                        status="unknown",
                        tool_input=tool_input,
                        outcome=outcome,
                    )
                    raise
                except Exception as exc:
                    # The type only: an exception message can echo arguments.
                    _exc_status = _close_status(True, outcome.uncertain)
                    await self._ledger_close(
                        entry_id,
                        _exc_status,
                        f"{type(exc).__name__} raised during dispatch",
                        external_ref=outcome.external_ref,
                        keyed=keyed,
                    )
                    await self._after_compensable_call(
                        ctx,
                        tool_name,
                        entry_id,
                        session_id,
                        snapshotted=_snapshotted2,
                        status=_exc_status,
                        tool_input=tool_input,
                        outcome=outcome,
                    )
                    raise
                finally:
                    await self._stop_activity_heartbeat(_hb)
                _status2 = _close_status(is_error, outcome.uncertain)
                await self._ledger_close(
                    entry_id,
                    _status2,
                    _ledger_output(ctx, tool_name, result_text),
                    output_of=tool_name,
                    external_ref=outcome.external_ref,
                    keyed=keyed,
                )
                _unrevertible_note = await self._after_compensable_call(
                    ctx,
                    tool_name,
                    entry_id,
                    session_id,
                    snapshotted=_snapshotted2,
                    status=_status2,
                    tool_input=tool_input,
                    outcome=outcome,
                )
                if _unrevertible_note:
                    result_text = f"{_unrevertible_note}\n{result_text}"
        finally:
            if outcome.write_fence is not None and not outcome.write_fence.started:
                # The handler never handed the write to its
                # worker thread: nothing can land any more.
                drop_write_fence(outcome.write_fence)
            if _write_lock2 is not None:
                # Held until an orphaned worker thread finishes.
                release_write_path_lock_after(_write_lock2, outcome.write_worker)
        return Dispatched(
            result_text, is_error, suppressed, send_key, entry_id, None if is_error else outcome.images, outcome.usage,
            outcome.watch, outcome.facts,
        )

    async def execute_single_call(self, ctx: ExecutionContext, tool_name: str, tool_input: dict) -> SingleCall:
        """Run ONE call the owner approved (F099 2d), with no model in between.

        ``ctx`` must be an ``approved_action`` context (one declared tool, owner authority). The strict
        ``approved_action`` rule of ``_authorize_tool_call`` runs first with ``offered_names = {tool_name}``: a
        call to any other tool than the one the context declares is refused (and recorded as a blocked ledger
        row). Then the call goes through the same ledger bracket as every loop call
        (``_dispatch_with_ledger``): the row is opened before the side effect, a keyed send is claimed under the
        ``proposal:{id}`` scope and suppressed if the key is held, and the row is closed after, ``unknown`` for a
        cancellation. No F026 gating (the owner decided), no compression, no per-turn key set. Raises what the
        dispatch raises; the caller (``ContinuationRunner.execute_approved_proposal``) owns the proposal's state."""
        if ctx.kind != "approved_action":
            raise ValueError(f"execute_single_call runs an approved_action context, not {ctx.kind!r}")
        if not self._dispatcher:
            raise RuntimeError("No tool dispatcher set -- call set_dispatcher() first")
        # F108: an approved call may run in another turn, or none: its record gets an id of its own, no turn number.
        # No model wrote this call here, so there is no reason to split out.
        name_called, turn_id = tool_name, uuid4()
        call_started = datetime.now(UTC) if self._tool_call_recorder else None
        tool_name, tool_input, alias_note, retired = self._resolve_alias(ctx, tool_name, tool_input, ctx.session_id)
        if retired is not None:
            if self._tool_call_recorder:
                self._note_tool_call(
                    ctx,
                    turn_id=turn_id,
                    turn_number=None,
                    call_index=0,
                    name_called=name_called,
                    name=tool_name,
                    tool_input=tool_input,
                    reason=None,
                    outcome="retired",
                    result_text=retired,
                    is_error=True,
                    refused_by=None,
                    duration_ms=0,
                    ledger_entry_id=None,
                    session_id=ctx.session_id,
                    started_at=call_started,
                )
            return SingleCall(retired, True, None)
        if alias_note is not None:
            # A proposal stored under the old name declares the old name: the call it becomes is the one approved.
            ctx = dataclasses.replace(ctx, declared_tools=tuple(canonical_tool_names(ctx.declared_tools or ())))
        received = self._receive(tool_name, tool_input)
        tool_input = received.args
        if received.refusal is not None:
            refused_text = _with_alias_note(alias_note, received.refusal)
            if self._tool_call_recorder:
                self._note_tool_call(
                    ctx,
                    turn_id=turn_id,
                    turn_number=None,
                    call_index=0,
                    name_called=name_called,
                    name=tool_name,
                    tool_input=tool_input,
                    reason=None,
                    outcome="bad_input",
                    result_text=refused_text,
                    is_error=True,
                    refused_by=None,
                    duration_ms=0,
                    ledger_entry_id=None,
                    session_id=ctx.session_id,
                    started_at=call_started,
                )
            return SingleCall(refused_text, True, None)
        refusal = self._authorize_tool_call(ctx, tool_name, frozenset({tool_name}), ctx.session_id, tool_input)
        if refusal is not None:
            if self._tool_call_recorder:
                self._note_tool_call(
                    ctx,
                    turn_id=turn_id,
                    turn_number=None,
                    call_index=0,
                    name_called=name_called,
                    name=tool_name,
                    tool_input=tool_input,
                    reason=None,
                    outcome="refused",
                    result_text=_with_alias_note(alias_note, refusal.text),
                    is_error=True,
                    refused_by=refusal.code,
                    duration_ms=0,
                    ledger_entry_id=None,
                    session_id=ctx.session_id,
                    started_at=call_started,
                )
            await self._ledger_blocked(ctx, tool_name, tool_input, None, refusal.code)
            return SingleCall(_with_alias_note(alias_note, refusal.text), True, None)
        start_time = time.monotonic()
        dispatched = await self._dispatch_with_ledger(
            ctx,
            tool_name,
            tool_input,
            session_id=ctx.session_id,
            ledger=None,
            keys_this_turn=set(),
            dag_node_id=None,
            turn_number=None,
            is_background=ctx.is_background,
            **({"received": received} if received.changed else {}),
        )
        if self._tool_call_recorder:
            self._note_tool_call(
                ctx,
                turn_id=turn_id,
                turn_number=None,
                call_index=0,
                name_called=name_called,
                name=tool_name,
                tool_input=tool_input,
                reason=None,
                outcome=(
                    "suppressed" if dispatched.suppressed is not None else "error" if dispatched.is_error else "ran"
                ),
                result_text=_with_alias_note(alias_note, dispatched.text),
                is_error=dispatched.is_error,
                refused_by=None,
                duration_ms=int((time.monotonic() - start_time) * 1000),
                ledger_entry_id=dispatched.ledger_entry_id,
                watch=dispatched.watch,
                session_id=ctx.session_id,
                started_at=call_started,
            )
        return SingleCall(_with_alias_note(alias_note, dispatched.text), dispatched.is_error, dispatched.send_key)

    async def _review_credit(self, ctx: ExecutionContext, messages: list[dict[str, Any]]) -> None:
        """A review role's run, after a model request succeeded: the pages of the frozen work read_goal_file staged
        that the request carried intact count as shown to the role (``review_runs.credit``). A fault is logged: the
        pages stay staged, and a later request may count them."""
        if not ctx.review or ctx.team_task is None or not hasattr(ctx.team_task, "task_id"):
            return
        if (hooks := team_task.review_hooks()) is None:
            return
        texts = [  # the tool results the request carried, an error's left out
            text
            for message in messages
            if isinstance(message.get("content"), list)
            for block in message["content"]
            if isinstance(block, dict) and block.get("type") == "tool_result" and not block.get("is_error")
            for text in (
                [block.get("content")]
                if isinstance(block.get("content"), str)
                else [b.get("text") for b in block.get("content") or () if isinstance(b, dict)]
            )
            if isinstance(text, str)
        ]
        try:
            await hooks[0](ctx.team_task.task_id, texts)
        except Exception as e:
            logger.warning("A review's pages read were not counted (%s)", type(e).__name__)

    def _status_note(
        self,
        ctx: ExecutionContext,
        turns: int,
        max_turns: int,
        tool_calls: int,
        max_tool_calls: int | None,
        ledger: ExecutionLedger | None,
        *,
        thinking_off: bool,
        forced: bool = False,
    ) -> str | None:
        """This round's status line (``nous.api.status_line``), or None: the setting is off, the turn's kind is not
        one that gets it (``STATUS_LINE_KINDS``), or the request asks for thinking (``thinking_off`` is the loop's,
        the same test the request builder applies). ``forced``: this call is forced to submit the final report.
        A line that cannot be written is left out of this round only (a WARNING with the exception's class); the
        lines sent before it are still sent."""
        if not self._settings.status_line_enabled or ctx.kind not in STATUS_LINE_KINDS or not thinking_off:
            return None
        try:
            return render_status_line(
                round_number=turns + 1,
                max_rounds=max_turns,
                tool_calls=tool_calls,
                max_tool_calls=max_tool_calls,
                ledger=ledger,
                forced=forced,
            )
        except Exception as exc:  # the class only: the text may carry a model-written path
            logger.warning("Status line: not written this round (%s)", type(exc).__name__)
            return None

    @resource_link_scope(reuse=True)
    async def _tool_loop(
        self,
        system_prompt: str | dict[str, str],
        conversation: Conversation,
        frame_id: str,
        session_id: str | None = None,
        is_subtask: bool = False,
        max_tool_calls: int | None = None,
        model_override: str | None = None,
        user_message: str = "",
        ledger: ExecutionLedger | None = None,
        tool_filter: list[str] | None = None,  # F034.5: restrict to named tools
        is_background: bool = False,
        # F061: per-call tool injection + forced terminal tool gating.
        extra_tools: dict[str, tuple[dict, Any]] | None = None,
        force_tool_on_penultimate: str | None = None,
        dag_node_id: UUID | None = None,  # F064.1: activity-ping target
        refuse_active: bool = False,  # F078: strip state-modifying tools for the turn
        # F091: captured by the CALLER, not read from self at dispatch time.
        # `self._current_turn_number` is shared mutable runner state: with two
        # sessions on one AgentRunner, either can overwrite it while the other
        # awaits the model, so a later recall_deep would be stamped with the
        # other session's turn — a row whose session_id and turn_number point
        # at different turns, which is worse than a NULL.
        turn_number: int | None = None,
        context: ExecutionContext | None = None,  # harness Phase 1a
        usage_out: dict[str, int] | None = None,  # F099 2e: see run_turn
        turn_id: UUID | None = None,  # F108: minted by run_turn; a caller that passes none gets a fresh one
        call_indexes: Iterator[int] | None = None,  # F108: run_turn's counter (it counts a turn that raised)
        trace_id: str | None = None,  # F108: the turn's trace (TurnContext.trace_id), on its model-call rows
        token_cap: int | None = None,  # a team's run: see below
        stop_check: Callable[[], Awaitable[bool]] | None = None,
        extend_cap: Callable[[int, team_task.CapEvidence], Awaitable[int | None]] | None = None,
        cap_evidence: team_task.CapEvidence | None = None,
        max_rounds: int | None = None,
        images_sent: int = 0,  # the images the turn's first message carries (run_turn's first_images)
        turn_model: TurnModel | None = None,
    ) -> tuple[str, list[ToolResult], dict[str, int], list[str]]:
        """Run the tool use loop until completion or max_turns.

        Returns (response_text, tool_results, usage, thinking_blocks).

        ``token_cap`` (a team's run): once the turn has spent that many tokens, and where it would otherwise end for its
        rounds or its tool calls, it makes one closing call with the same tools, in which only its final report is
        executed, and ends. Its first end with words and no tool call is answered with TEXT_END_NOTE as a further round,
        its second with REPORT_AS_JSON_NOTE and one more round that asks for its report as JSON with no tool to call;
        that JSON runs as its report's call would, and anything else ends the turn as before. ``stop_check`` is asked
        before each model call; a True ends the turn there. With neither the loop's requests and its ends are as before.

        The loop:
        1. Build messages array from conversation
        2. Call API with system prompt, messages, and available tools
        3. If stop_reason is not "tool_use", extract text and return
        4. Otherwise: append assistant response, dispatch tools, append results
        5. Repeat until done or max_turns
        """
        if not self._dispatcher:
            raise RuntimeError("No tool dispatcher set -- call set_dispatcher() first")

        ctx = resolve_context(context, is_background=is_background, session_id=session_id)
        if extra_tools and self._settings.tool_allowlist:
            extra_tools = self._dispatcher.filter_extras(extra_tools)
        # A scheduled context may be reused. Each loop owns its model selection and web read history.
        ctx = dataclasses.replace(ctx, turn_model=turn_model or TurnModel(), web_reads=set())
        is_background = ctx.is_background

        # F099: one helper builds the offered set for both loops (frame tools, the 012.2
        # subtask exclusion, F034.5 tool_filter, the F078 refuse denylist, the internal_only
        # narrowing, then the F061 per-call extra tools). ctx is frozen, so once per turn is exact.
        offered_tools = self._offered_tools(
            ctx,
            frame_id,
            is_subtask=is_subtask,
            tool_filter=tool_filter,
            refuse_active=refuse_active,
            extra_tools=extra_tools,
        )
        # F108: the offered tools whose own schema declares reason keep it in their input.
        own_reasons = own_reason_tools(offered_tools) if self._settings.tool_reason_enabled else frozenset()
        turn_id = turn_id if turn_id is not None else uuid4()
        # F108: what every model call of this turn carries (the shared _current_* fields are for the ring only).
        call_context = self._call_context(
            ctx,
            purpose=purpose_for_context(ctx.kind, self._is_fork),
            session_id=session_id,
            turn_id=turn_id,
            turn_number=turn_number,
            frame_id=frame_id,
            trace_id=trace_id,
        )
        # F120: the loop's own model calls carry the turn's kind of call (tool loading), and in On the turn's window.
        loop_call_context = self._tool_loading_context(call_context, ctx, frame_id, tool_filter)
        required = set(extra_tools or ()) | set(tool_filter or ()) | set(ctx.worker_tools or ())
        if force_tool_on_penultimate:
            required.add(force_tool_on_penultimate)
        if required:
            loop_call_context = dataclasses.replace(loop_call_context, required_tools=frozenset(required))
        loop_call_context = self._open_tool_window(
            loop_call_context, offered_tools, model_override or self._settings.model
        )
        window = getattr(loop_call_context, "tool_window", None)

        # Build initial messages from conversation history
        # The latest user message is already in conversation.messages
        messages = self._format_messages(conversation)

        all_tool_results: list[ToolResult] = []
        keys_this_turn: set[str] = set()  # harness 2b: keys this invocation dispatched
        images_this_turn = images_sent  # the images this turn carries so far (IMAGES_PER_TURN)
        # F108: the place of each call in the turn, across every iteration.
        call_indexes = call_indexes if call_indexes is not None else itertools.count()
        all_thinking_blocks: list[str] = []  # Accumulated across iterations
        # F061: include tool_calls counter so the hardened executor's per-attempt
        # accumulator can populate heart.subtasks.tool_calls_made (was missing).
        total_usage: dict[str, int] = (
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "tool_calls": 0,
            }
            if usage_out is None
            else usage_out
        )
        turns = 0
        total_tool_calls = 0
        max_turns = self._settings.max_turns if max_rounds is None else max_rounds
        # Status line: every line sent this run, as (index in messages, text). Each is sent again, unchanged and at
        # its place, on every later call of the run: the history the model saw is never edited. Never in messages.
        sent_notes: list[tuple[int, str]] = []
        box_warn_at = ctx.box_warn_at
        cap_warned = False
        evidence = cap_evidence or team_task.CapEvidence()
        # A review role's run: the prompt of its last call in tokens, how many messages it held (review_room), and the
        # results of the last batch that did not fit the model's context (review_fit).
        review_prompt, review_seen, review_full = 0, 0, 0
        # A team's run that ends its turn with words: told TEXT_END_NOTE the first time (1), asked for its report as
        # JSON the second (2), when its report's schema can be expressed (report_shape).
        team_report = token_cap is not None and FINAL_REPORT in (extra_tools or {})
        report_tool = extra_tools[FINAL_REPORT][0] if team_report and extra_tools else {}
        report_shape = report_format(report_tool.get("input_schema")) if team_report else None
        text_ends, ended_with = 0, ""

        # F061: detect whether forced tool_choice is safe for this call. Forced
        # tool_choice is incompatible with extended thinking — Anthropic only
        # allows {"type":"auto"|"none"} when thinking is enabled. thinking_off
        # means the runner sends no thinking param: global thinking_mode off, OR
        # a legacy Haiku, which _build_api_payload never sends thinking to. Haiku 5+
        # under adaptive/manual thinking gets thinking, so it is not forced.
        effective_model_for_force = (model_override or self._settings.model).lower()
        thinking_off = (
            "/" in effective_model_for_force
            or self._settings.thinking_mode == "off"
            or is_legacy_haiku(effective_model_for_force)
        )
        force_enabled = (
            bool(force_tool_on_penultimate)
            and thinking_off
            and effective_model_for_force not in KNOWN_TO_REJECT_FORCED_TOOL_CHOICE
        )
        terminate_after_tool_results = False  # set when a terminal extra tool fires
        # F061 round 4 P2-I: cap the number of force_tool_on_penultimate
        # fires within a single run_turn. Without this cap, the >= math
        # could fire force on multiple consecutive turns when the model
        # keeps producing schema-invalid payloads — 3× token cost on the
        # worst-case validator-fail path. Cap at 2 (penultimate + ultimate)
        # which preserves the recovery benefit without unbounded retries.
        _force_fires_remaining = 2

        def review_weigh(kwargs: dict[str, Any]) -> tuple[int, int, int]:
            """A review role's request of ``kwargs``: the tokens the model counted of the last request (0 with no
            count), the UTF-8 bytes of what was added since (the whole prompt with no count), and the model's window
            (NOUS_CONTEXT_WINDOW at most)."""
            model = kwargs.get("model_override") or self._settings.model
            own = self._settings._get_context_window(model) if portable(model) else self._settings._model_window(model)
            limit = min(own, self._settings.context_window) if self._settings.context_window > 0 else own
            notes = kwargs.get("tail_notes") or []
            sent = (
                [kwargs.get("messages", [])[review_seen:], notes]
                if review_seen
                else [kwargs.get("system_prompt"), kwargs.get("tools"), kwargs.get("messages"), notes]
            )
            return review_prompt if review_seen else 0, _utf8_size(sent), limit

        def review_preflight(kwargs: dict[str, Any]) -> None:
            """Before every request of a review role's run, whose history is never pruned: ReviewRunEnded unless it
            leaves room for the reply (team_task.review_room)."""
            if ctx.review:
                prompt, size, limit = review_weigh(kwargs)
                team_task.review_room(prompt, size, limit, self._settings.max_tokens)

        def review_fit(results: list[dict[str, Any]], tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
            """A review role's batch of tool results, in order, each that would not leave the next request room for
            its reply sent as REVIEW_NOT_SENT instead: what fits is delivered, and counts as read."""
            nonlocal review_full
            prompt, size, limit = review_weigh(
                {"system_prompt": system_prompt, "tools": tools, "messages": messages, "tail_notes": sent_notes}
            )
            spare = limit - prompt - size - self._settings.max_tokens
            spare -= team_task.REVIEW_CONTEXT_MARGIN + team_task.REVIEW_FIT_SLACK
            fitted = []
            for block in results:
                if _utf8_size(block) > spare:
                    review_full += 1
                    block = {**block, "content": team_task.REVIEW_NOT_SENT, "is_error": True}
                spare -= _utf8_size(block)
                fitted.append(block)
            return fitted

        async def request(kwargs: dict[str, Any], context: Any, tool_window: Any) -> Any:
            """One model request of the loop. In a review role's run, the preflight first, and the model refusing it
            as too long is ReviewRunEnded, not a failure."""
            if ctx.review and tool_window and portable(kwargs.get("model_override") or self._settings.model):
                review_preflight({**kwargs, "tools": tool_window.portable_tools(tool_window.tools)})
            else:
                review_preflight(kwargs)
            try:
                if tool_window is None:
                    return await self._call_api(**kwargs, call_context=context)
                return await self._call_tool_api(tool_window, kwargs, context)
            except RuntimeError as e:
                if ctx.review and team_task.TOO_LONG in str(e).lower():
                    raise team_task.ReviewRunEnded(f"the model refused the request as too long: {e}") from e
                raise

        def keep_member_text(text: str, reason: str) -> None:
            # A prose answer after the report prompts (or a cut answer). Never promote a
            # refusal, broken structured result, review or cap exit to completed work.
            if (team_report and not ctx.review and reason in ("end_turn", "max_tokens")
                    and text.strip() and not text.lstrip().startswith(("{", "["))
                    and total_usage["input_tokens"] + total_usage["output_tokens"] < token_cap):
                evidence.plain_answer = text.replace("\x00", "")

        def add_corrections() -> None:
            if evidence.corrections and not ctx.review:
                text = "\n".join(evidence.corrections)
                label = "Correction from the team lead:" if ctx.team_task else "Correction from Nous:"
                sent_notes.append((len(messages) - 1, label + "\n" + text))
                evidence.corrections.clear()

        async def closing_report(limit: str) -> str:
            """The closing call of a team's run: the same tools, the words to send the report now, and of its calls
            only the first accepted final report is executed. The text the turn ends with. Not made once the row was
            ended."""
            if stop_check is not None and await stop_check():
                logger.info("A team's run was stopped before its closing call (session=%s)", session_id)
                return "Stopped."
            evidence.stopped_by = limit
            add_corrections()
            kwargs: dict[str, Any] = {
                "system_prompt": system_prompt,
                "messages": messages,
                "tools": list(offered_tools) or None,
                "model_override": model_override,
                "is_background": is_background,
                "tail_notes": [*sent_notes, (len(messages) - 1, CLOSING_REPORT_NOTE)],
            }
            if token_cap is not None and total_usage["input_tokens"] + total_usage["output_tokens"] >= token_cap:
                evidence.stopped_by = "tokens"
                evidence.stopped_at = token_cap
                evidence.collect(all_tool_results)
            response = await request(kwargs, loop_call_context, window)
            if text := self._extract_text(response.content).strip():
                evidence.text = text[:2000].replace("\x00", "")
            if response.usage:
                total_usage["input_tokens"] += billed_input(response.usage)
                total_usage["output_tokens"] += response.usage.get("output_tokens", 0)
            await self._review_credit(ctx, messages)  # before its report is checked
            errors = response.input_errors or {}
            for block in response.content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name, call_index, started_at = block["name"], next(call_indexes), datetime.now(UTC)
                tool_input, reason = block.get("input", {}), None
                if self._settings.tool_reason_enabled:
                    tool_input, reason = split_reason(
                        name, tool_input, own_reasons, self._settings.tool_reason_max_chars
                    )
                received = self._receive(name, tool_input)
                runs = (
                    name == FINAL_REPORT
                    and bool(extra_tools)
                    and name in extra_tools
                    and block["id"] not in errors
                    and received.refusal is None
                )
                if runs:
                    result_text, is_error = await extra_tools[name][1](**received.args)
                    total_usage["tool_calls"] += 1
                    if ledger:
                        _record_action(
                            ctx, ledger, name, received.args, result_text, "error" if is_error else "success"
                        )
                else:
                    result_text, is_error = f"Tool error: '{name}' did not run: only the final report did.", True
                all_tool_results.append(
                    ToolResult(
                        tool_name=name,
                        arguments=received.args if isinstance(received.args, dict) else {},
                        result=None if is_error else result_text,
                        error=result_text if is_error else None,
                        duration_ms=0,
                    )
                )
                if self._tool_call_recorder:
                    self._note_tool_call(
                        ctx,
                        turn_id=turn_id,
                        turn_number=turn_number,
                        call_index=call_index,
                        name_called=name,
                        name=name,
                        tool_input=received.args,
                        reason=reason,
                        outcome=("error" if is_error else "ran") if runs else "refused",
                        result_text=result_text,
                        is_error=is_error,
                        refused_by=None if runs else TASK_CAP,
                        duration_ms=0,
                        ledger_entry_id=None,
                        session_id=session_id,
                        started_at=started_at,
                    )
                if runs and not is_error:
                    return "Report submitted."
            evidence.collect(all_tool_results)
            return self._extract_text(response.content)

        while turns < max_turns:
            if box_warn_at is not None and time.time() >= box_warn_at:
                warning = (
                    "Fifteen minutes or less remain. Save your work and send your report."
                    if evidence.report_at is not None else
                    "Ten minutes or less remain in this sandbox task. Finish your outputs and send your report."
                )
                if isinstance(system_prompt, dict):
                    system_prompt = {**system_prompt, "dynamic": system_prompt.get("dynamic", "") + "\n\n" + warning}
                else:
                    system_prompt += "\n\n" + warning
                box_warn_at = None
            if stop_check is not None and await stop_check():
                logger.info("A team's run was stopped before its next model call (session=%s)", session_id)
                return "Stopped.", all_tool_results, total_usage, all_thinking_blocks
            add_corrections()
            spent = total_usage["input_tokens"] + total_usage["output_tokens"]
            if token_cap is not None and not ctx.review and not cap_warned and spent * 5 >= token_cap * 4:
                remaining = max(0, token_cap - spent)
                sent_notes.append((len(messages) - 1, f"{CAP_WARNING_NOTE} {remaining:,} tokens left."))
                cap_warned = True
            if token_cap is not None and spent >= token_cap:
                logger.info("A team's run reached its token cap (session=%s)", session_id)
                if ctx.review:  # no closing call: a role not done reading goes on in a fresh run
                    raise team_task.ReviewRunEnded("the run reached its token cap")
                evidence.collect(all_tool_results)
                new_cap = await extend_cap(token_cap, evidence) if extend_cap else None
                if new_cap is not None and new_cap > token_cap:
                    token_cap = new_cap
                    continue
                return await closing_report("tokens"), all_tool_results, total_usage, all_thinking_blocks
            if evidence.report_at is not None and time.time() >= evidence.report_at:
                return await closing_report("time"), all_tool_results, total_usage, all_thinking_blocks
            # F064.1 ping site 1 — top of every iteration. Fires for both
            # tool-using and text-only turns. asyncio.shield prevents a
            # wait_for cancellation from killing an in-flight ping write.
            if dag_node_id is not None:
                self._ping_dag_node_activity(dag_node_id)

            # F020: copy the tool list each iteration (the F061 per-call extra tool
            # schemas, NOT registered globally, are already in it).
            tools = list(offered_tools)
            # Harness Phase 1a: exactly what the model was offered this iteration.
            offered_names = frozenset(t["name"] for t in tools)

            # F061: force the terminal tool on the LAST TWO allowed turns
            # (penultimate + ultimate) when force_tool_on_penultimate is set
            # and thinking is off. Forcing on only the ultimate turn (the
            # earlier ``turns - 1`` math) left no recovery if the model
            # still failed to call submit_final_report — recoverable cases
            # became ``incomplete_no_terminal``. Forcing on the penultimate
            # turn AND the ultimate turn gives the model two pushed
            # opportunities to terminate before the existing tool-call-limit
            # fallback kicks in.
            #
            # Math (max_turns=4, max_tool_calls=20):
            #   turns=0: skipped by ``turns > 0`` (never force first turn)
            #   turns=1: not yet penultimate (1 < 2)
            #   turns=2: penultimate — force fires; if model terminates,
            #            short-circuit returns.
            #   turns=3: ultimate — force still fires as last push.
            #   ↳ If model still misses, the existing ``max_turns`` branch
            #     makes a final no-tools summary call.
            #
            # ``>=`` (not ``==``) handles the case where the model dispatched
            # multiple tools in one response and jumped past the boundary.
            tool_choice_arg: dict[str, Any] | None = None
            # F061 round 4 P2-G: clamp the (limit - 2) thresholds to 1.
            # Without the clamp, ``max_turns=2`` or ``max_tool_calls=2``
            # produces a threshold of 0 — the ``>=`` test then matches on
            # turn 1 / first tool call, forcing the model to terminate
            # before any work has run. Clamping to 1 means force fires no
            # earlier than the 2nd turn / 2nd tool call.
            _turn_threshold = max(1, max_turns - 2)
            _tool_threshold = max(1, max_tool_calls - 2) if max_tool_calls is not None else None
            is_penultimate = (
                force_enabled
                and force_tool_on_penultimate is not None
                and turns > 0
                and _force_fires_remaining > 0
                and (turns >= _turn_threshold or (_tool_threshold is not None and total_tool_calls >= _tool_threshold))
            )
            if is_penultimate:
                tool_choice_arg = {
                    "type": "tool",
                    "name": force_tool_on_penultimate,
                }
                _force_fires_remaining -= 1

            # Only pass tool_choice when non-None so existing mocks of
            # _call_api (which don't accept the new kwarg) continue to work.
            _call_kwargs: dict[str, Any] = {
                "system_prompt": system_prompt,
                "messages": messages,
                "tools": tools if tools else None,
                "model_override": model_override,
                "is_background": is_background,
            }
            if tool_choice_arg is not None:
                _call_kwargs["tool_choice"] = tool_choice_arg
            if text_ends == 2:  # its report as JSON: no tool runs (a forced tool choice is a 400 on newer models)
                _call_kwargs["tool_choice"] = {"type": "none"}
                _call_kwargs["output_format"] = report_shape
            # Status line: this round's line goes after the last message (the newest user message), the earlier
            # ones stay where they were sent. Passed only when there is one, as tool_choice above.
            note = self._status_note(
                ctx,
                turns,
                max_turns,
                total_tool_calls,
                max_tool_calls,
                ledger,
                thinking_off=thinking_off,
                forced=tool_choice_arg is not None,
            )
            if note is not None:
                sent_notes.append((len(messages) - 1, note))
            if sent_notes:
                _call_kwargs["tail_notes"] = list(sent_notes)
            try:
                api_response = await request(_call_kwargs, loop_call_context, window)
            except RuntimeError as exc:
                if text_ends != 2 or _http_status(exc) != 400:  # only a refused format ends as before
                    raise
                logger.warning("A team's run: its report as JSON was refused (session=%s)", session_id, exc_info=True)
                return ended_with, all_tool_results, total_usage, all_thinking_blocks

            # F035.4: Update context log with response metadata
            if self._context_logger and self._last_context_entry_id and api_response.usage:
                try:
                    self._context_logger.update_response(
                        entry_id=self._last_context_entry_id,
                        input_tokens=api_response.usage.get("input_tokens"),
                        output_tokens=api_response.usage.get("output_tokens"),
                        cache_creation=api_response.usage.get("cache_creation_input_tokens"),
                        cache_read=api_response.usage.get("cache_read_input_tokens"),
                        stop_reason=api_response.stop_reason,
                    )
                except Exception:
                    logger.warning("F035.4: context log response update failed", exc_info=True)
                self._last_context_entry_id = None  # Consumed

            if ctx.review and api_response.usage:  # the whole prompt of this call, cached or not
                counted = sum(
                    api_response.usage.get(key) or 0
                    for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                )
                if counted > 0:  # a count with no prompt in it (output only, zeros) keeps the estimate as it was
                    review_seen, review_prompt = len(messages), counted

            # Accumulate usage + calibrate token estimator
            if api_response.usage:
                total_usage["input_tokens"] += billed_input(api_response.usage)
                total_usage["output_tokens"] += api_response.usage.get("output_tokens", 0)
                # The estimator learns characters of text per token. A request that carries an image teaches it
                # nothing true: an image's base64 is not text, and its tokens are not those of the text beside it.
                # Nor does one that holds a load (F120 On): the API counts each loaded definition with the messages.
                if (
                    self._compactor
                    and not any(_carries_image(m.get("content")) for m in messages)
                    and not tool_loading.carries_reference(messages)
                ):
                    input_chars = sum(len(str(m.get("content", ""))) for m in messages)
                    self._compactor.estimator.calibrate(input_chars, api_response.usage.get("input_tokens", 0))

            await self._review_credit(ctx, messages)  # its usage counted, before any call of this response runs
            if review_full and not any(
                isinstance(b, dict) and b.get("name") == FINAL_REPORT for b in api_response.content
            ):  # the results that fit were delivered; the rest are for a fresh run
                raise team_task.ReviewRunEnded(f"the model's context is full: {review_full} results were not sent")

            # Extract thinking blocks from this iteration
            for block in api_response.content:
                if isinstance(block, dict) and block.get("type") == "thinking":
                    thinking_text = block.get("thinking", "").strip()
                    if thinking_text:
                        all_thinking_blocks.append(thinking_text)

            # Terminate only when there are genuinely no tool_use blocks to dispatch.
            # opus-4.8 with adaptive/interleaved thinking can return tool_use blocks while
            # reporting stop_reason='end_turn' (the message ends with a thinking block AFTER
            # the tool_use). Gating on stop_reason=='tool_use' silently dropped those tool
            # calls -> turns=0, empty answer. Dispatch whenever tool_use blocks are present.
            if team_report and (text := self._extract_text(api_response.content).strip()):
                evidence.text = text[:2000].replace("\x00", "")
            if text_ends == 2:  # the report as JSON runs as the call it stands for, by the same path; else as before
                ended_with = self._extract_text(api_response.content)
                try:
                    report = json.loads(ended_with)
                except ValueError:
                    report = None
                if not isinstance(report, dict) or api_response.stop_reason != "end_turn":  # a refusal is no report
                    keep_member_text(ended_with, api_response.stop_reason)
                    return ended_with, all_tool_results, total_usage, all_thinking_blocks
                call = {"type": "tool_use", "id": f"toolu_json_{uuid4().hex[:12]}", "name": FINAL_REPORT}
                kept = [b for b in api_response.content if b.get("type") not in ("text", "tool_use")]
                api_response = dataclasses.replace(api_response, content=[*kept, {**call, "input": report}])
            has_tool_use = any(b.get("type") == "tool_use" for b in api_response.content)
            if not has_tool_use:
                said = self._extract_text(api_response.content)
                # Words are asked for only after a reply that ended of itself (not a refusal, not cut off at
                # max_tokens) and while a request may still follow (none at the last round or the token cap).
                room = (
                    api_response.stop_reason == "end_turn"
                    and turns + 1 < max_turns
                    and (token_cap is None or total_usage["input_tokens"] + total_usage["output_tokens"] < token_cap)
                )
                if team_report and said.strip() and room and (text_ends == 0 or (text_ends == 1 and report_shape)):
                    # a team's run delivers only through its report tool: told so, it goes on as any round does
                    text_ends += 1
                    ended_with = said
                    messages.append({"role": "assistant", "content": api_response.content})
                    told = TEXT_END_NOTE if text_ends == 1 else REPORT_AS_JSON_NOTE
                    messages.append({"role": "user", "content": told})
                    turns += 1
                    continue
                if (team_report and not ctx.review
                        and total_usage["input_tokens"] + total_usage["output_tokens"] >= token_cap):
                    messages.append({"role": "assistant", "content": api_response.content})
                    messages.append({"role": "user", "content": TEXT_END_NOTE})
                    turns += 1
                    continue
                keep_member_text(said, api_response.stop_reason)
                response_text = said
                logger.debug(
                    "tool-loop terminal: stop=%s blocks=%s text_len=%d thinking=%d turns=%d toolcalls=%d",
                    api_response.stop_reason,
                    [b.get("type") for b in api_response.content],
                    len(response_text),
                    len(all_thinking_blocks),
                    turns,
                    total_tool_calls,
                )
                return response_text, all_tool_results, total_usage, all_thinking_blocks

            # P0-3: Append FULL assistant response (all content blocks)
            messages.append(
                {
                    "role": "assistant",
                    "content": api_response.content,
                }
            )

            # P1-2: Dispatch ALL tool_use blocks, collect results in SINGLE user message
            tool_results_for_message: list[dict[str, Any]] = []
            fact_candidates: dict[int, list[tuple[str, str]]] = {}
            window_notes: list[str] = []  # F120 On: what the step's loads did not load, after its results
            free_answers = 0  # F120 On: the step's loader and not-loaded answers that are not tool calls
            for block in api_response.content:
                if block.get("type") == "tool_use":
                    tool_name = block["name"]
                    tool_input = block.get("input", {})
                    tool_use_id = block["id"]
                    call_images: list[dict] | None = None  # set when this call's dispatch returns
                    # F108: the call's place in the turn and its start, and its reason split out of the input
                    # before anything below reads it (the block itself, in the assistant message, is left as is).
                    call_index = next(call_indexes)
                    call_started = datetime.now(UTC) if self._tool_call_recorder else None
                    reason: str | None = None
                    if self._settings.tool_reason_enabled:
                        tool_input, reason = split_reason(
                            self._alias_target(tool_name),
                            tool_input,
                            own_reasons,
                            self._settings.tool_reason_max_chars,
                        )

                    # Malformed tool-input JSON (#598): the aggregator could not
                    # parse this call's streamed input and blanked it to {}.
                    # Dispatching that can only fail, with a TypeError naming
                    # whichever parameter comes first in the tool's signature --
                    # which reads as a missing argument and hides the real
                    # cause. Emit a paired tool_result instead so the block
                    # stays matched (an unpaired tool_use 400s the next call)
                    # and the model is told what to fix. Skips gating, dispatch
                    # and the ledger: nothing ran, so nothing is recorded.
                    input_error = (api_response.input_errors or {}).get(tool_use_id)
                    # F120 On: a loader call whose input could not be read is the window's to answer.
                    if input_error and window is not None and tool_name == tool_loading.LOADER_NAME:
                        answer = self._tool_window_step(
                            window,
                            ctx,
                            name_called=block["name"],
                            name=tool_name,
                            tool_input=tool_input,
                            reason=reason,
                            turn_id=turn_id,
                            turn_number=turn_number,
                            call_index=call_index,
                            session_id=session_id,
                            started_at=call_started,
                            unreadable=True,
                        )
                        tool_results_for_message.append(answer.result(tool_use_id))
                        free_answers += 0 if answer.counted else 1
                        continue
                    if input_error:
                        tool_results_for_message.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_use_id,
                                "content": input_error,
                                "is_error": True,
                            }
                        )
                        all_tool_results.append(
                            ToolResult(
                                tool_name=tool_name,
                                arguments=tool_input,
                                result=None,
                                error=input_error,
                                duration_ms=0,
                            )
                        )
                        if self._tool_call_recorder:
                            self._note_tool_call(
                                ctx,
                                turn_id=turn_id,
                                turn_number=turn_number,
                                call_index=call_index,
                                name_called=block["name"],
                                name=self._alias_target(tool_name),
                                tool_input=tool_input,
                                reason=reason,
                                outcome="bad_input",
                                result_text=input_error,
                                is_error=True,
                                refused_by=None,
                                duration_ms=0,
                                ledger_entry_id=None,
                                session_id=session_id,
                                started_at=call_started,
                            )
                        continue

                    # An old tool name becomes the call to its target before any check (the block is left as
                    # the model emitted it); a retired name runs nothing and reaches no ledger.
                    tool_name, tool_input, alias_note, retired = self._resolve_alias(
                        ctx, tool_name, tool_input, session_id
                    )
                    if retired is not None:
                        tool_results_for_message.append(
                            {"type": "tool_result", "tool_use_id": tool_use_id, "content": retired, "is_error": True}
                        )
                        all_tool_results.append(
                            ToolResult(
                                tool_name=tool_name, arguments=tool_input, result=None, error=retired, duration_ms=0
                            )
                        )
                        if self._tool_call_recorder:
                            self._note_tool_call(
                                ctx,
                                turn_id=turn_id,
                                turn_number=turn_number,
                                call_index=call_index,
                                name_called=block["name"],
                                name=tool_name,
                                tool_input=tool_input,
                                reason=reason,
                                outcome="retired",
                                result_text=retired,
                                is_error=True,
                                refused_by=None,
                                duration_ms=0,
                                ledger_entry_id=None,
                                session_id=session_id,
                                started_at=call_started,
                            )
                        continue

                    received = self._receive(tool_name, tool_input)
                    tool_input = received.args

                    # F120 On: the loader, or a deferred tool not loaded yet (never run), answered by the turn's window.
                    if window is not None:
                        answer = self._tool_window_step(
                            window,
                            ctx,
                            name_called=block["name"],
                            name=tool_name,
                            tool_input=tool_input,
                            reason=reason,
                            turn_id=turn_id,
                            turn_number=turn_number,
                            call_index=call_index,
                            session_id=session_id,
                            started_at=call_started,
                        )
                        if answer is not None:
                            tool_results_for_message.append(answer.result(tool_use_id))
                            window_notes += [answer.note] if answer.note else []
                            free_answers += 0 if answer.counted else 1
                            continue

                    if received.refusal is not None:
                        # What the model sent cannot be made into one call: told so, as unreadable input is.
                        refused_text = _with_alias_note(alias_note, received.refusal)
                        tool_results_for_message.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_use_id,
                                "content": refused_text,
                                "is_error": True,
                            }
                        )
                        all_tool_results.append(
                            ToolResult(
                                tool_name=tool_name,
                                arguments=tool_input if isinstance(tool_input, dict) else {},
                                result=None,
                                error=refused_text,
                                duration_ms=0,
                            )
                        )
                        if self._tool_call_recorder:
                            self._note_tool_call(
                                ctx,
                                turn_id=turn_id,
                                turn_number=turn_number,
                                call_index=call_index,
                                name_called=block["name"],
                                name=tool_name,
                                tool_input=tool_input,
                                reason=reason,
                                outcome="bad_input",
                                result_text=refused_text,
                                is_error=True,
                                refused_by=None,
                                duration_ms=0,
                                ledger_entry_id=None,
                                session_id=session_id,
                                started_at=call_started,
                            )
                        continue

                    # Harness: was this tool offered this iteration, and may this context use it?
                    # F115: the lifts the call is authorized under go to the dispatch, which asks them again.
                    refusal, goal_lifted, goal_commands = self._authorize_lifted(
                        ctx, tool_name, offered_names, session_id, tool_input
                    )
                    if refusal is not None:
                        refusal_text = _with_alias_note(alias_note, refusal.text)
                        tool_results_for_message.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_use_id,
                                "content": refusal_text,
                                "is_error": True,
                            }
                        )
                        all_tool_results.append(
                            ToolResult(
                                tool_name=tool_name,
                                arguments=tool_input,
                                result=None,
                                error=refusal_text,
                                duration_ms=0,
                            )
                        )
                        if self._tool_call_recorder:
                            self._note_tool_call(
                                ctx,
                                turn_id=turn_id,
                                turn_number=turn_number,
                                call_index=call_index,
                                name_called=block["name"],
                                name=tool_name,
                                tool_input=tool_input,
                                reason=reason,
                                outcome="refused",
                                result_text=refusal_text,
                                is_error=True,
                                refused_by=refusal.code,
                                duration_ms=0,
                                ledger_entry_id=None,
                                session_id=session_id,
                                started_at=call_started,
                            )
                        if ledger:
                            _record_action(ctx, ledger, tool_name, tool_input, refusal.text, "blocked")
                        await self._ledger_blocked(
                            ctx,
                            tool_name,
                            tool_input,
                            ledger.current_turn if ledger else None,
                            refusal.code,
                        )
                        continue

                    owner_send = self._owner_send(ctx, tool_name, tool_input)  # asked again right before the dispatch

                    # F022: Auto-inject source_episode_id into learn_fact.
                    tool_input = self._maybe_inject_episode_id(tool_name, tool_input, session_id)

                    # F026: Action gating (pre-dispatch)
                    gated = False
                    if self._action_gate and ledger:
                        with self._gate_call_context(call_context):  # F108: the gate's call carries the turn
                            gate_result = await self._action_gate.check(
                                tool_name,
                                tool_input,
                                ledger,
                                user_message=user_message,
                            )
                        self._log_f026_decision(
                            "f026_action_gate",
                            {
                                "tool_name": tool_name,
                                "approved": gate_result.approved,
                                "reason": gate_result.reason,
                                "mode": self._settings.action_gating_mode,
                                "turn": ledger.current_turn,
                            },
                            session_id=session_id,
                        )
                        if gate_result.approved:
                            logger.info("F026 gate: %s approved (%s)", tool_name, gate_result.reason)
                        else:
                            if self._settings.action_gating_mode == "enforce":
                                result_text = f"[BLOCKED by ActionGate] {gate_result.reason}"
                                if gate_result.suggestion:
                                    result_text += f"\n{gate_result.suggestion}"
                                is_error = True
                                gated = True
                                _record_action(ctx, ledger, tool_name, tool_input, result_text, "blocked")
                                await self._ledger_blocked(
                                    ctx,
                                    tool_name,
                                    tool_input,
                                    ledger.current_turn,
                                    "action_gate",
                                )
                                logger.info("F026 gate: %s BLOCKED (%s)", tool_name, gate_result.reason)
                            elif self._settings.action_gating_mode == "warn":
                                logger.warning("F026 gate: %s would block (%s)", tool_name, gate_result.reason)
                            else:
                                logger.debug("F026 gate: %s would block (%s)", tool_name, gate_result.reason)

                    watch = None
                    if not gated:
                        start_time = time.monotonic()
                        suppressed: Suppressed | None = None  # harness 2b: set by _open_for_call
                        ledger_entry_id: UUID | None = None  # F108: an extra tool opens no ledger row
                        # F061: per-call dispatch override for extra_tools.
                        # Routes submit_final_report (and any other per-run
                        # tool) to the executor passed by the subtask harness
                        # WITHOUT registering globally — no leak risk on crash.
                        if extra_tools and tool_name in extra_tools:
                            _schema, executor = extra_tools[tool_name]
                            if tool_name == "message_helper" and (
                                is_background or not ctx.helper_turn
                            ):
                                result_text, is_error = "Send helper messages from a fresh owner chat turn.", True
                            else:
                                result_text, is_error = await executor(**tool_input)
                            # Short-circuit: a successful TERMINAL extra tool ends the
                            # loop. F061's submit_final_report means "I am done" — even
                            # when the model voluntarily called it (force_tool was None
                            # on this turn), we still want to exit rather than make
                            # wasted follow-up API calls. F099: any other extra tool
                            # returns to the model.
                            if not is_error and tool_name in TERMINAL_EXTRA_TOOLS:
                                terminate_after_tool_results = True
                        else:
                            dispatched = await self._dispatch_with_ledger(
                                ctx,
                                tool_name,
                                tool_input,
                                session_id=session_id,
                                ledger=ledger,
                                keys_this_turn=keys_this_turn,
                                dag_node_id=dag_node_id,
                                turn_number=turn_number,
                                is_background=is_background,
                                turn_id=turn_id,
                                goal_lifted=goal_lifted,
                                goal_commands=goal_commands,
                                **({"offered_names": offered_names} if tool_name == "run_python" else {}),
                                # Passed only when true, so every other call is as before.
                                **({"owner_send": True} if owner_send else {}),
                                **({"received": received} if received.changed else {}),
                            )
                            result_text, is_error = dispatched.text, dispatched.is_error
                            watch = dispatched.watch
                            call_images = dispatched.images
                            if dispatched.facts:
                                fact_candidates[len(tool_results_for_message)] = dispatched.facts
                            if dispatched.usage:  # read_file's question: its model call counts toward the run
                                total_usage["input_tokens"] += billed_input(dispatched.usage)
                                total_usage["output_tokens"] += dispatched.usage.get("output_tokens", 0)
                            suppressed = dispatched.suppressed
                            ledger_entry_id = dispatched.ledger_entry_id
                        duration_ms = int((time.monotonic() - start_time) * 1000)

                        # F026: Record in execution ledger (post-dispatch). A
                        # suppressed repeat that was ALREADY SENT records success
                        # (a 2c claim about the first send stays grounded); a
                        # refused one records blocked.
                        if ledger:
                            _record_action(
                                ctx, ledger,
                                tool_name,
                                tool_input,
                                result_text,
                                ("blocked" if suppressed is not None else "error") if is_error else "success",
                            )
                    else:
                        duration_ms = 0
                    # After the in-memory ledger, which keeps the head of the tool's own output; before SmartCompress.
                    result_text = _with_alias_note(alias_note, result_text)

                    # F020: SmartCompress — ingestion-time compression. Never in a review role's run: it judges the
                    # lines it is served, and a page compressed loses some of them.
                    compress_result = (
                        None
                        if ctx.review or tool_name == "read_email" or ctx.mail.private_call(tool_name)
                        else await smart_compress(
                            tool_name,
                            tool_input,
                            result_text,
                            self._settings,
                            is_error=is_error,
                        )
                    )

                    # F020: Cache original if non-re-fetchable and compressed.
                    # The marker names the cache_retrieve key only once the
                    # write succeeded: a key that was never stored would send
                    # the model to a miss.
                    tool_text = result_text if compress_result is None else compress_result.text
                    if compress_result is not None and compress_result.original_text and session_id:
                        try:
                            from nous.api.tool_cache import cache_compressed_result

                            async with self._heart.db.session() as db_sess:
                                hash_key = await cache_compressed_result(
                                    db_sess,
                                    agent_id=self._settings.agent_id,
                                    session_id=session_id,
                                    tool_name=tool_name,
                                    tool_input=tool_input,
                                    original_content=compress_result.original_text,
                                    item_count=compress_result.item_count,
                                )
                            tool_text = add_cache_key(compress_result.text, hash_key)
                        except Exception:
                            logger.warning("Failed to cache %s result", tool_name, exc_info=True)
                    if ctx.coordinator and not (extra_tools and tool_name in extra_tools):
                        tool_text = as_tool_data(tool_text)

                    # The call's images go with its text (none with an error: the API takes only text there).
                    result_content, carried = _result_content(
                        tool_text, None if is_error else call_images, images_this_turn
                    )
                    images_this_turn += carried
                    tool_results_for_message.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": result_content,
                            "is_error": is_error,
                        }
                    )

                    # Track for post_turn
                    all_tool_results.append(
                        ToolResult(
                            tool_name=tool_name,
                            arguments=tool_input,
                            result=result_text if not is_error else None,
                            error=result_text if is_error else None,
                            duration_ms=duration_ms,
                        )
                    )
                    if self._tool_call_recorder:
                        # A gated call opened no ledger row and was never suppressed: test gated first, since
                        # ledger_entry_id and suppressed are bound only on the dispatch branch.
                        self._note_tool_call(
                            ctx,
                            turn_id=turn_id,
                            turn_number=turn_number,
                            call_index=call_index,
                            name_called=block["name"],
                            name=tool_name,
                            tool_input=tool_input,
                            reason=reason,
                            outcome=(
                                "gated"
                                if gated
                                else "suppressed"
                                if suppressed is not None
                                else "error"
                                if is_error
                                else "ran"
                            ),
                            result_text=result_text,
                            is_error=is_error,
                            refused_by="action_gate" if gated else None,
                            duration_ms=duration_ms,
                            ledger_entry_id=None if gated else ledger_entry_id,
                            watch=watch,
                            session_id=session_id,
                            started_at=call_started,
                        )

                    # F061 PR-3 Codex review P2: stop dispatching remaining
                    # tool_use blocks once a successful terminal extra tool
                    # (TERMINAL_EXTRA_TOOLS) accepted its payload. Subsequent
                    # tools in the same assistant message would otherwise run
                    # with side effects after termination has been declared.
                    if terminate_after_tool_results:
                        break

            if ctx.review:
                tool_results_for_message = review_fit(tool_results_for_message, tools)
            _show_tool_facts(ctx.turn_model, tool_results_for_message, fact_candidates)
            # Append all tool results as single user message (F120 On: the loads' words after them, in a block of
            # their own: a result that loads a tool holds only its references)
            messages.append(
                {
                    "role": "user",
                    "content": tool_results_for_message + tool_loading.note_block(window_notes),
                }
            )

            # F120 On: up to FREE_LOADS_PER_TURN loader and not-loaded answers a turn are not tool calls.
            total_tool_calls += len(tool_results_for_message) - free_answers
            total_usage["tool_calls"] += len(tool_results_for_message) - free_answers

            # F061: short-circuit on a successful terminal extra tool
            # (TERMINAL_EXTRA_TOOLS). Caller reads the validated payload from
            # its collector — response_text is intentionally a thin marker
            # since the contract is the tool input, not free-form prose.
            if terminate_after_tool_results:
                return (
                    "Report submitted.",
                    all_tool_results,
                    total_usage,
                    all_thinking_blocks,
                )
            if text_ends == 2:  # its report as JSON was refused: the run ends as before, with the refusal on record
                if ctx.review and max_tool_calls and total_tool_calls >= max_tool_calls:  # as a refused call would
                    raise team_task.ReviewRunEnded(f"the run reached its {max_tool_calls} tool calls")
                return ended_with, all_tool_results, total_usage, all_thinking_blocks

            # 012.2: Enforce subtask tool call limit
            if max_tool_calls and total_tool_calls >= max_tool_calls:
                logger.info("Subtask tool call limit reached (%d/%d)", total_tool_calls, max_tool_calls)
                if ctx.review:  # no closing call: a role not done reading goes on in a fresh run
                    raise team_task.ReviewRunEnded(f"the run reached its {max_tool_calls} tool calls")
                if token_cap is not None:
                    return await closing_report("calls"), all_tool_results, total_usage, all_thinking_blocks
                final = await request(
                    {
                        "system_prompt": system_prompt,
                        "messages": messages,
                        "tools": None,
                        "model_override": model_override,
                        "is_background": is_background,
                        **({"tail_notes": list(sent_notes)} if sent_notes else {}),  # the lines sent, no new one
                    },
                    call_context,
                    None,
                )
                if final.usage:
                    total_usage["input_tokens"] += billed_input(final.usage)
                    total_usage["output_tokens"] += final.usage.get("output_tokens", 0)
                return self._extract_text(final.content), all_tool_results, total_usage, all_thinking_blocks

            # Prune old tool results before next API call (Spec 008.1 Layer 1). A review role's run keeps every result
            # whole: it judges what it read, and its token cap bounds it.
            if self._compactor and not ctx.review:
                extracted_facts = self._compactor.prune_tool_results(messages)
                if extracted_facts and not ctx.writes_no_memory and not ctx.mail.opened:
                    for fact_text in extracted_facts:
                        try:
                            await self._heart.learn(
                                FactInput(
                                    content=fact_text,
                                    category="technical",
                                    confidence=0.3,
                                    source="pre_prune_extraction",
                                    mentioned_at=datetime.now(UTC),
                                )
                            )
                        except Exception:
                            logger.debug("Failed to store pre-prune fact: %s", fact_text[:50])

            turns += 1

        # Max turns reached -- extract text from last response if any
        logger.warning("Tool loop reached max_turns=%d", max_turns)
        if ctx.review:  # no closing call: a role not done reading goes on in a fresh run
            raise team_task.ReviewRunEnded(f"the run reached its {max_turns} rounds")
        if token_cap is not None:
            return await closing_report("rounds"), all_tool_results, total_usage, all_thinking_blocks
        # Make one final call without tools to get a text response
        try:
            final_response = await request(
                {
                    "system_prompt": system_prompt,
                    "messages": messages,
                    "tools": None,
                    "model_override": model_override,
                    "is_background": is_background,
                    **({"tail_notes": list(sent_notes)} if sent_notes else {}),  # the lines sent, no new one
                },
                call_context,
                None,
            )
            if final_response.usage:
                total_usage["input_tokens"] += billed_input(final_response.usage)
                total_usage["output_tokens"] += final_response.usage.get("output_tokens", 0)
            _rt = self._extract_text(final_response.content)
            logger.debug(
                "tool-loop max_turns: stop=%s blocks=%s text_len=%d thinking=%d",
                final_response.stop_reason,
                [b.get("type") for b in final_response.content],
                len(_rt),
                len(all_thinking_blocks),
            )
            return _rt, all_tool_results, total_usage, all_thinking_blocks
        except team_task.ReviewRunEnded:
            raise  # a review role's run goes on in a fresh run
        except Exception:
            return (
                "I reached the maximum number of tool iterations. Please try again.",
                all_tool_results,
                total_usage,
                all_thinking_blocks,
            )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    # Platform-specific formatting instructions
    _COMPANION_FORMAT_INSTRUCTIONS = """## Output Formatting (companion app)
You are answering in the chat of the companion app. Format accordingly:

- Shown: headings, **bold**, *italic*, `code`, code blocks, bullet and numbered lists, quotes, tables and links as [text](https://...).
- Not shown: lists inside lists, rules, strikethrough, Markdown images and HTML.
- Answer a yes or no question in one sentence. Use a table for three or more items with two or more properties each.
  Keep cells short and use at most four columns. Do not repeat in words what the table shows.
- Use show_web_media for pictures and videos found on the web in this conversation.
- Use ask_with_card only when you cannot go on without the owner's decision. Otherwise ask in words.
  Keep it to a small choice or form, never an approval. End there without repeating the options.
- Use show_chart for numbers over time, a comparison of up to 12 values, or up to four key figures.
  State the result in one sentence without repeating the numbers in the text.
- Give each draft to send or paste its own ```text block without Markdown and use quotes only for someone else's words.
- Use send_file for pictures, videos or files in this reply (no card or app needed, a path is not a link).
- An app or card you make in this turn is shown inside your reply. Do not paste a link to it.
- Only the text after your last tool call is sure to reach the owner; longer text between tool calls can be lost.
  Make all tool calls first, then write the complete answer once.
  Only ask_with_card comes last: put everything the owner needs for the decision into the card.
- When a next step would clearly help, end the reply with one or two lines like
  [[next: Set a monitor for new updates]]
  The owner sees them as buttons, and a press sends you these words. Write them in the language of the reply, as the
  owner would say them, in at most 40 characters, without an address. Offer only what your own tools can do now:
  never sending, buying, deleting or approving, and nothing that needs a connected service. Most replies need none.
- Report background work as started or scheduled only when a successful tool result or goal receipt confirms it.
  Use prepare_goal when offered for a request needing more than one sitting. A draft waits for Start.
  Suggest it at most once in a conversation and never after a refusal. After Change, revise using the next message.
"""

    _TELEGRAM_FORMAT_INSTRUCTIONS = """## Output Formatting (Telegram)
You are responding in Telegram. Format accordingly:

Report background work as started or scheduled only when a successful tool result or goal receipt confirms it.
Use prepare_goal when offered for a request needing more than one sitting. A draft waits for Start.
Suggest it at most once and never after a refusal. After Change, revise using the next message.
The owner can also send /goal followed by the objective in their private chat when goal intake is enabled.

For structured information, use this style:

🧠 Section Name
• Item one — description
• Item two — description

📊 Another Section
• Key: value
• Key: value

Rules:
- When available, show_chart and show_web_media return the lines to send.
- When available, ask_with_card returns the lines to send.
- Only the text after your last tool call is sure to reach the owner; longer text between tool calls can be lost.
  Make all tool calls first, then write the complete answer once.
- Give each draft to send or paste its own ```text block without Markdown and use quotes only for someone else's words.
- NEVER use markdown tables (| col | col |). Use bullet lists instead.
- NEVER use ## headers in your response. Use emoji + **bold** for section headers.
- Use bullet points (• or -) for all lists.
- Use em dashes (—) to separate item from description.
- Keep formatting simple: **bold**, _italic_, `code`, code blocks only.
- No horizontal rules (---).
"""

    def _build_system_prompt(
        self,
        turn_context: TurnContext,
        platform: str | None = None,
        *,
        ledger: ExecutionLedger | None = None,
        corrections: list[str] | None = None,
    ) -> str | dict[str, str]:
        """Build the system prompt: cognitive context + frame instructions.

        P0-2 fix: Does NOT inject conversation history. History flows
        through messages[] array via _format_messages().

        F036: When cache_split_system_prompt is enabled AND sections_by_tier
        is available, returns dict[str, str] mapping tier names to prompt text.
        Runner-appended sections (frame instructions, ledger, corrections)
        go into the dynamic tier. Otherwise returns a flat string (legacy).
        """
        platform_instructions = {
            "telegram": self._TELEGRAM_FORMAT_INSTRUCTIONS,
            "companion": self._COMPANION_FORMAT_INSTRUCTIONS,
        }.get(platform if isinstance(platform, str) else "")  # a caller's body can hold anything

        # F036: 3-tier split path
        if self._settings.cache_split_system_prompt and turn_context.sections_by_tier:
            tiers = dict(turn_context.sections_by_tier)  # copy to avoid mutation

            # Collect runner-appended dynamic content
            dynamic_extras: list[str] = []
            frame_instructions = self._get_frame_instructions(turn_context)
            if frame_instructions:
                dynamic_extras.append(frame_instructions)
            if turn_context.diagnostic_nudges:
                dynamic_extras.append(turn_context.diagnostic_nudges)
            if ledger and self._settings.execution_ledger_enabled:
                ledger_section = ledger.system_prompt_section(self._settings.execution_ledger_max_tokens)
                if ledger_section:
                    dynamic_extras.append(ledger_section)
            if corrections:
                dynamic_extras.append("[Previous Turn Corrections]\n" + "\n".join(corrections))
            if platform_instructions:
                dynamic_extras.append(platform_instructions)

            # Append runner extras to dynamic tier
            if dynamic_extras:
                existing_dynamic = tiers.get("dynamic", "")
                extras_text = "\n\n".join(dynamic_extras)
                tiers["dynamic"] = existing_dynamic + "\n\n" + extras_text if existing_dynamic else extras_text

            return tiers

        # Legacy flat string path
        parts = [turn_context.system_prompt]

        frame_instructions = self._get_frame_instructions(turn_context)
        if frame_instructions:
            parts.append(frame_instructions)
        if turn_context.diagnostic_nudges:
            parts.append(turn_context.diagnostic_nudges)
        if ledger and self._settings.execution_ledger_enabled:
            ledger_section = ledger.system_prompt_section(self._settings.execution_ledger_max_tokens)
            if ledger_section:
                parts.append(ledger_section)
        if corrections:
            parts.append("[Previous Turn Corrections]\n" + "\n".join(corrections))
        if platform_instructions:
            parts.append(platform_instructions)

        return "\n\n".join(parts)

    def _get_frame_instructions(self, turn_context: TurnContext) -> str:
        """Return frame-specific tool use instructions.

        Nudges Claude to use appropriate tools based on the active cognitive frame.
        Only mentions tools available for the frame (synced with FRAME_TOOLS).
        """
        frame_id = turn_context.frame.frame_id

        if frame_id == "decision":
            return (
                "## Tool Instructions\n\n"
                "You are in a DECISION frame. You MUST call `record_decision` "
                "to record your decision before responding. Include your reasoning, "
                "confidence level, and category.\n\n"
                "**What IS a decision:** A choice between alternatives — architecture "
                "choices, tool selections, process changes, trade-offs with pros/cons.\n\n"
                "**What is NOT a decision:** Status reports, routine completions, "
                "simple observations, task acknowledgments, greetings. "
                "Do NOT record these.\n\n"
                "Use `recall_deep` to search for relevant past decisions. "
                "Use `web_search` and `web_fetch` to research options before deciding."
            )
        elif frame_id == "task":
            return (
                "## Tool Instructions\n\n"
                "You are in a TASK frame. If you make a meaningful choice between "
                "alternatives during this task, call `record_decision` to record it. "
                "Do NOT record routine task completions, status updates, or simple "
                "observations as decisions — a decision requires choosing between "
                "alternatives with trade-offs.\n\n"
                "Use `recall_deep` to search for relevant past decisions and knowledge. "
                "Use `learn_fact` to store any new facts discovered. You can also use "
                "`bash`, `read_file`, and `write_file` for system operations. "
                "Use `web_search` and `web_fetch` for research.\n\n"
                "**Efficiency:** For multi-file investigation or batch operations, "
                "prefer `run_python` over sequential `bash` calls. Combine related "
                "commands into a single `bash` call using `&&` when possible."
            )
        elif frame_id == "debug":
            return (
                "## Tool Instructions\n\n"
                "You are in a DEBUG frame. Use `recall_deep` to search for relevant "
                "past decisions and procedures. Record meaningful debugging decisions "
                "(e.g., root cause identified, fix approach chosen) with "
                "`record_decision`. Do NOT record routine debug steps or status "
                "observations. Store root cause findings with `learn_fact`. "
                "Use `bash` and `read_file` for investigation. Use `web_search` and "
                "`web_fetch` to look up documentation or error messages.\n\n"
                "**Efficiency:** For multi-file investigation, prefer `run_python` "
                "with file reads over sequential `bash` calls. Combine related "
                "commands into a single `bash` call using `&&`."
            )
        elif frame_id == "question":
            return (
                "## Tool Instructions\n\n"
                "You are in a QUESTION frame. Use `recall_deep` to search memory "
                "for relevant knowledge before answering. Use `web_search` and "
                "`web_fetch` for questions about current events or topics not in memory."
            )
        elif frame_id == "creative":
            return (
                "## Tool Instructions\n\n"
                "You are in a CREATIVE frame. Use `recall_deep` to find relevant "
                "knowledge. Use `learn_fact` to store creative insights. "
                "Use `write_file` to save creative output. Use `web_search` "
                "for inspiration and reference material."
            )
        elif frame_id == "conversation":
            return (
                "## Tool Instructions\n\n"
                "You are in a CONVERSATION frame. Use `recall_deep` for anything from "
                "earlier sessions. When the user states a durable fact (about them, "
                "their preferences or a standing rule), store it with `learn_fact`. "
                "Use `web_search` and `web_fetch` to find current information when needed."
            )

        return ""

    def _extract_text(self, content_blocks: list[dict[str, Any]]) -> str:
        """Extract text from API response content blocks."""
        text_parts = []
        for block in content_blocks:
            if block.get("type") == "text":
                text_parts.append(block["text"])
        return "\n".join(text_parts) if text_parts else ""

    def _last_assistant_text(self, conversation: Conversation) -> str | None:
        """F110: the text of the conversation's last assistant message, or None when there is none.

        Fail-open: content it cannot read (a malformed restored block list) returns None.
        """
        try:
            message = next((m for m in reversed(conversation.messages) if m.role == "assistant"), None)
            if message is None:
                return None
            if isinstance(message.content, list):
                return self._extract_text(message.content)
            if isinstance(message.content, str):
                return message.text_content or message.content
            return None  # neither a list nor a str: nothing readable, nothing to log
        except Exception:
            logger.warning("F110: could not read the last assistant message; frame context skipped", exc_info=True)
            return None

    def _referent_kwargs(self, conversation: Conversation, session_id: str, ctx: ExecutionContext) -> dict[str, Any]:
        """F110: the ``pre_turn`` keyword arguments naming the message the user is replying to; empty when none.

        A conversation with messages gives its last assistant text (with ``frame_context_enabled``). An empty one,
        a new session's first turn, gives the channel's last reply from another session within the window and its
        age (with ``session_referent_enabled``). Never both: in-session wins. A store error gives none.
        """
        if conversation.messages:
            text = self._last_assistant_text(conversation) if self._settings.frame_context_enabled else None
            return {"last_assistant_text": text} if text else {}
        channel = self._referent_channel(ctx)
        if channel is None:
            return {}
        try:
            found = self._channel_last_reply.lookup(channel, session_id, time.monotonic())
        except Exception as exc:  # noqa: BLE001 -- the referent must not change a turn
            logger.warning("F110: session referent not read (%s)", type(exc).__name__)
            return {}
        if found is None:
            return {}
        text, age = found
        return {"last_assistant_text": text, "last_assistant_age_s": age}

    def _entity_profile_kwargs(self, ctx: ExecutionContext, session_id: str) -> dict[str, bool]:
        """F119 PR 3: the ``pre_turn`` keyword that lets the turn's context read entity profiles, or none.

        Only a turn someone waits on in a conversation asks: an interactive turn with the owner or an MCP call from
        another agent (``FOREGROUND_KINDS``), not in a background path's session, with ``NOUS_ENTITY_PROFILE_USE`` not
        off. Subtasks, DAG nodes, scheduled runs, heartbeats, continuations (a goal's turns among them) and every
        other kind never do. Empty otherwise, so pre_turn is called exactly as before.
        """
        if (
            ctx.kind in FOREGROUND_KINDS
            and not is_background_session(session_id)
            and entity_profile_use_mode(self._settings) != "off"
        ):
            return {"entity_profiles": True}
        return {}

    def _referent_channel(self, ctx: ExecutionContext) -> str | None:
        """F110: the channel whose last reply an interactive turn reads and writes; None with the flag off."""
        if self._settings.session_referent_enabled and ctx.kind == "interactive" and ctx.channel:
            return ctx.channel
        return None

    def _remember_reply(self, ctx: ExecutionContext, session_id: str, reply: str, *, error: str | None) -> None:
        """F110: keep ``reply`` as its channel's last reply when the turn ended without an error (``error`` is the
        turn row's), so an error reply never replaces an earlier offer. Never raises: the referent must not change
        a turn."""
        channel = self._referent_channel(ctx)
        if channel is None or error is not None or ctx.mail.google or ctx.mail.from_update:
            return
        try:
            # Strip, then redact, the WHOLE reply before the store cuts it: a secret straddling the cut would
            # otherwise be left as a fragment no pattern matches (the layer and the critic repeat both passes).
            prepared = redact_output(
                "".join(c for c in reply if c in "\n\t" or not unicodedata.category(c).startswith("C"))
            )
            self._channel_last_reply.record(channel, session_id, prepared, time.monotonic())
        except Exception as exc:  # noqa: BLE001 -- the referent must not change a turn
            # The type only: an exception message can echo the reply.
            logger.warning("F110: session referent not recorded (%s)", type(exc).__name__)

    async def _activity_heartbeat_loop(self, dag_node_id: UUID, interval_seconds: float) -> None:
        """F064.1: background heartbeat ping while a tool dispatch is in flight.

        @codex P1 on e8841b2: the single pre-dispatch ping isn't enough for
        tool calls that exceed stall_timeout — a 30-min bash with a 10-min
        stall_timeout would still trip stall detection mid-execution because
        no ping fires for 30 minutes. This loop emits a ping every
        `interval_seconds` until cancelled by the caller's try/finally.

        Failure mode handling:
        - asyncio.CancelledError on cancel → re-raise (caller awaits to drain)
        - other exceptions → DEBUG log + continue loop (best-effort telemetry)
        """
        store = getattr(self, "_dag_store", None)
        if store is None:
            return
        try:
            while True:
                await asyncio.sleep(interval_seconds)
                try:
                    await asyncio.shield(store.touch_node_activity(dag_node_id))
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    logger.debug("F064.1 heartbeat ping failed (suppressed)", exc_info=True)
        except asyncio.CancelledError:
            raise

    async def _resolve_node_stall_timeout(self, dag_node_id: UUID) -> int:
        """@codex P1 on 93b8570: heartbeat cadence must respect the per-node
        stall_timeout, not the global default. Otherwise a node with
        stall_timeout=60 and global default=600 would get heartbeats every
        200s and trip stall mid-dispatch every time.

        @codex P2 on d5e64ca: clamp per-node values to
        NOUS_DAG_NODE_MAX_STALL_TIMEOUT to mirror what the orchestrator's
        _effective_stall_timeout does. Without this, a legacy/manual row
        with stall_timeout exceeding the current max ceiling would get
        heartbeats based on the raw value, but the orchestrator scan uses
        the clamped value — cadence would be too slow for the actual
        enforced window.

        Reads the node's persisted stall_timeout_seconds; falls back to the
        global default (or to settings ceiling if the per-node is 0/None).
        On any error, returns the global default as a safe fallback.
        """
        global_default = self._settings.dag_node_default_stall_timeout
        max_cap = self._settings.dag_node_max_stall_timeout
        store = getattr(self, "_dag_store", None)
        if store is None:
            return min(global_default, max_cap)
        try:
            from nous.storage.models import DAGNode

            async with store._db.session() as session:
                row = await session.get(DAGNode, dag_node_id)
                if row is None:
                    return min(global_default, max_cap)
                per_node = row.stall_timeout_seconds
                if per_node is None:
                    if global_default <= 0:
                        return 0
                    return min(global_default, max_cap)
                # Per-node 0 = explicitly disabled → return 0; caller skips.
                if per_node == 0:
                    return 0
                # Apply the same clamp the orchestrator uses.
                return min(per_node, max_cap)
        except Exception:
            logger.debug(
                "F064.1 stall-timeout lookup failed; using global default",
                exc_info=True,
            )
            return min(global_default, max_cap)

    def _start_activity_heartbeat(self, dag_node_id: UUID) -> asyncio.Task | None:
        """Start the background heartbeat for a tool dispatch. Returns the
        task so the caller's try/finally can cancel it. Returns None when
        stall detection is disabled or no store wired."""
        if not self._settings.dag_stall_detection_enabled:
            return None
        store = getattr(self, "_dag_store", None)
        if store is None:
            return None
        # Heartbeat at 1/3 of the effective stall_timeout, min 30s. This
        # keeps write amplification bounded (≤3 pings per stall window)
        # while ensuring at least one ping lands within the window for
        # ANY node — including short per-node overrides.
        # @codex P1 on 93b8570: previous version used the global default
        # which under-pinged per-node stall_timeout overrides shorter
        # than that default. Now: resolve the effective per-node value
        # at heartbeat start via async DB lookup, with safe fallback.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        async def _bootstrap() -> None:
            stall = await self._resolve_node_stall_timeout(dag_node_id)
            if stall <= 0:
                return  # disabled for this node
            # @codex P1 on f967cb3: floor at 1.0s instead of 30s — the
            # previous 30s floor made intervals too sparse for short
            # per-node overrides (e.g. stall_timeout=10s → heartbeat
            # every 30s never lands inside the 10s window). Now the
            # cadence is always stall/3, with a 1s sanity floor to
            # avoid pathological 0-interval loops. Write amplification
            # is still bounded at ≤3 pings per stall window regardless
            # of stall size.
            interval = max(stall / 3.0, 1.0)
            await self._activity_heartbeat_loop(dag_node_id, interval)

        return loop.create_task(_bootstrap())

    @staticmethod
    async def _stop_activity_heartbeat(task: asyncio.Task | None) -> None:
        """Cancel + drain a heartbeat task. Idempotent on None."""
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def _ping_dag_node_activity(self, dag_node_id: UUID) -> None:
        """F064.1: fire-and-forget activity ping for stall detection.

        Wrapped in an async helper that internally awaits asyncio.shield so a
        wait_for cancellation in the outer subtask path can't cancel the
        in-flight UPDATE. A write failure is absorbed by
        DAGStore.touch_node_activity (DEBUG log, swallowed) so the tool loop
        never blocks or raises because of telemetry.

        No-op when _dag_store hasn't been wired (chat path, tests without
        DAG infra) OR when NOUS_DAG_STALL_DETECTION_ENABLED=false (the
        write would be wasted — the stall scan never reads it). Called
        from _tool_loop's two ping sites; the third baseline ping fires
        from orchestrator._launch_subtask_node.

        Fix per @codex review: asyncio.create_task requires a coroutine, but
        asyncio.shield returns a Future — passing shield() directly to
        create_task() raises TypeError. The async wrapper here is a
        coroutine factory, satisfying create_task while still letting the
        body await shield(...) so the write survives wait_for cancellation.

        @codex P2 on d281ac6: gate behind the master flag so the per-tool
        boundary doesn't generate unread DB writes when stall detection
        is disabled (default state).
        """
        if not self._settings.dag_stall_detection_enabled:
            return
        store = getattr(self, "_dag_store", None)
        if store is None:
            return

        async def _ping() -> None:
            try:
                await asyncio.shield(store.touch_node_activity(dag_node_id))
            except asyncio.CancelledError:
                # Cancellation is expected during shutdown / wait_for timeout.
                # Re-raising would bubble into the task and log; we want silent.
                raise
            except Exception:  # noqa: BLE001 — best-effort telemetry
                logger.debug("F064.1 ping failed (suppressed)", exc_info=True)

        try:
            asyncio.create_task(_ping())
        except RuntimeError:
            # No running event loop — happens in some test paths. Silent
            # by design; the stall scan's NULL-fallback policy covers us.
            pass

    def _dead_man_line(self, ctx: ExecutionContext, session_id: str | None) -> str | None:
        """F111 PR B1: the watcher's stall warning for a live chat reply (an ``interactive`` turn in a session a
        person converses in: never a subtask, DAG node, continuation, heartbeat turn, MCP call or a job's session),
        whatever the gate's mode. None otherwise, or when there is no stall to report. Never raises."""
        watcher = self._commitment_watcher
        if watcher is None or ctx.kind != "interactive" or is_background_session(session_id):
            return None
        try:
            return watcher.dead_man_line()
        except Exception:
            logger.warning("F111: the promise watcher's dead-man line failed", exc_info=True)
            return None

    async def _promise_gate_step(
        self,
        ctx: ExecutionContext,
        response_text: str,
        tool_results: list[ToolResult],
        *,
        path: Literal["stream", "run_turn"],
        session_id: str | None,
        turn_id: str,
    ) -> str | None:
        """F111: run the promise gate on a turn's final text. Returns the footer to show (warn), else None.

        The gate runs as a task of its own, bounded like the F108 recorder's writes (``_bounded_gate_write``). In
        ``shadow`` there is no footer to wait for, so this returns at once: no added latency and no new cancellation
        point after the reply is complete. In ``warn``/``enforce`` it awaits the footer through a shield, so a
        cancel of the turn never lands inside the gate's transaction (the task's own bound still applies).

        Fails open: any exception, and a gate that takes longer than ``PROMISE_GATE_TIMEOUT_SECONDS``, is logged at
        WARNING (with a best-effort ``outcome='error'`` row) and the reply goes out unchanged. Never raises, never
        sends, never creates a schedule, DAG or spawn. A cancellation of the turn still propagates."""
        gate = self._promise_gate
        if gate is None or ctx.mail.unknown or ctx.mail.allowed is not None:
            return None
        mode = gate.mode
        if mode == "off":
            return None
        task = self._track_promise_gate_task(
            self._run_promise_gate(gate, response_text, tool_results, path, session_id, turn_id, ctx.kind)
        )
        if mode == "shadow":
            return None
        return await asyncio.shield(task)

    async def _run_promise_gate(
        self,
        gate: PromiseGate,
        response_text: str,
        tool_results: list[ToolResult],
        path: Literal["stream", "run_turn"],
        session_id: str | None,
        turn_id: str,
        context_kind: str | None,
    ) -> str | None:
        """One bounded gate run: the footer, or None. Never raises (cancellation still propagates)."""
        try:
            outcome = await self._bounded_gate_write(
                lambda: gate.run(
                    response_text,
                    tool_results,
                    path=path,
                    session_id=session_id,
                    turn_id=turn_id,
                    context_kind=context_kind,
                )
            )
        except TimeoutError:
            logger.warning(
                "F111 promise gate took longer than %.1f s on a %s turn and was stopped; the reply is unchanged",
                PROMISE_GATE_TIMEOUT_SECONDS,
                path,
            )
        except Exception:
            logger.warning("F111 promise gate failed on a %s turn; the reply is unchanged", path, exc_info=True)
        else:
            return outcome.footer
        # The turn still counts in the gate's log: its rows and log row were rolled back with the failed run.
        self._track_promise_gate_task(self._log_promise_gate_error(gate, path, session_id, turn_id, context_kind))
        return None

    async def _log_promise_gate_error(
        self,
        gate: PromiseGate,
        path: Literal["stream", "run_turn"],
        session_id: str | None,
        turn_id: str,
        context_kind: str | None,
    ) -> None:
        """The gate's ``outcome='error'`` row, bounded like the run. Never raises (``log_error`` logs its own
        failure)."""
        try:
            await self._bounded_gate_write(
                lambda: gate.log_error(path=path, session_id=session_id, turn_id=turn_id, context_kind=context_kind)
            )
        except TimeoutError:
            logger.warning("F111 promise gate error row took longer than %.1f s", PROMISE_GATE_TIMEOUT_SECONDS)

    async def _bounded_gate_write(self, make_write: Callable[[], Awaitable[Any]]) -> Any:
        """``make_write()`` within one of the shared slots, the wait for the slot and the write under ONE timeout
        (``PROMISE_GATE_TIMEOUT_SECONDS``): the F108 recorder's pattern (``nous/observability/recording.py``),
        so a hung statement holds a pooled connection for the bound at most. Raises ``TimeoutError`` past it."""

        async def in_slot() -> Any:
            async with self._promise_gate_slots:
                return await make_write()

        return await asyncio.wait_for(in_slot(), timeout=PROMISE_GATE_TIMEOUT_SECONDS)

    def _track_promise_gate_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Start the gate work as a task and hold a strong reference until it ends (asyncio keeps only weak ones).
        The work logs its own failures, so nothing is logged here."""
        task = asyncio.ensure_future(coro)
        self._promise_gate_tasks.add(task)
        task.add_done_callback(self._promise_gate_tasks.discard)
        return task

    def _check_safety_net(
        self,
        turn_context: TurnContext,
        tool_results: list[ToolResult],
    ) -> None:
        """Log if a decision frame was active but record_decision wasn't called.

        WARNING for decision frame (mandatory), DEBUG for task/debug (optional).
        """
        frame_id = turn_context.frame.frame_id
        tool_names = {tr.tool_name for tr in tool_results}

        if "record_decision" in tool_names:
            return

        if frame_id in _REQUIRED_DECISION_FRAMES:
            logger.warning(
                "Safety net: frame=%s but record_decision was not called during turn "
                "(session decision_id=%s). Consider recording this decision.",
                frame_id,
                turn_context.decision_id,
            )
        elif frame_id in _OPTIONAL_DECISION_FRAMES:
            logger.debug(
                "Safety net: frame=%s, record_decision not called during turn (session decision_id=%s).",
                frame_id,
                turn_context.decision_id,
            )

    def _get_or_create_ledger(self, session_id: str) -> ExecutionLedger:
        """Get or create a session-scoped execution ledger."""
        if session_id not in self._ledgers:
            self._ledgers[session_id] = ExecutionLedger(session_id=session_id)
            logger.info("F026: Ledger created for session %s", session_id)
        return self._ledgers[session_id]

    def executed_tools(self, session_id: str) -> list[tuple[str, str]]:
        """``(tool_name, status)`` of every call this session's execution ledger recorded, in order.

        The continuation runner reads it BEFORE it ends the session (``end_conversation`` pops the
        ledger) to verify the model's ``progress`` claim: a ``learn_fact`` or ``ingest_document`` that
        succeeded is memory written (spec 4.5.4).
        """
        ledger = self._ledgers.get(session_id)
        return [(a.tool_name, a.status) for a in ledger.actions] if ledger else []

    def session_evidence(self, session_id: str) -> list[Evidence]:
        """Every call this session's execution ledger recorded, as claim evidence (failed ones marked).

        Read BEFORE the session ends, like ``executed_tools``: the continuation runner checks the turn's
        note against it (F099 gate hardening B).
        """
        ledger = self._ledgers.get(session_id)
        return ledger_evidence(ledger.actions) if ledger else []

    def _verify_claims(
        self,
        session_id: str,
        response_text: str,
        tool_results: list[ToolResult],
        ledger: ExecutionLedger,
    ) -> dict | None:
        """F026: Post-response claim verification and ghost planning detection.

        Note: Spec says block-and-rerun for external claims, but streaming
        can't unsend yielded text. Both paths use inject-correction-for-next-turn.
        Accepted limitation from plan review.

        Returns the claim check's result as logged (``f026_claim_verification``), for the F108 turn row; None
        when no claim verifier runs.
        """
        claim_check: dict | None = None
        # Audit CL-4 (2026-06-09, review follow-up): only SUCCESSFUL tool calls
        # this turn can ground an action claim. A blocked/errored bash or
        # web_fetch must not let "I pushed the code" verify — mirrors the
        # ledger-side status filter in ClaimVerifier.verify.
        turn_results = [tr for tr in tool_results if tr.error is None]
        turn_tool_names = [tr.tool_name for tr in turn_results]

        # Claim verification
        if self._claim_verifier:
            # Harness 2c: this turn's calls with their FULL arguments -- the
            # ledger's copy is bounded, and a `git push` can sit past the bound.
            turn_evidence = [
                Evidence(
                    tool_name=tr.tool_name,
                    args=evidence_args(tr.tool_name, tr.arguments or {}, limit=None, result=tr.result),
                    exit_code=bash_exit_code(tr.result) if is_shell_call(tr.tool_name) else None,
                    side_effect=classify_side_effect(tr.tool_name, tr.arguments or {}),
                )
                for tr in turn_results
            ]
            verification = self._claim_verifier.verify(
                response_text,
                turn_tool_names,
                ledger,
                turn_evidence=turn_evidence,
            )
            claim_check = {
                "verified": verification.verified,
                "claim_count": len(verification.claims),
                "claims": [
                    {"kind": c.kind, "evidence": c.evidence, "text": c.text[:120]} for c in verification.claims
                ],
                "turn": ledger.current_turn if ledger is not None else None,
                "violation_count": len(verification.violations),
                "violations": [
                    {
                        "claimed_text": v.claimed_text[:200],
                        "expected_tool": v.expected_tool,
                        "found_in_turn": v.found_in_turn,
                        "found_in_ledger": v.found_in_ledger,
                    }
                    for v in verification.violations
                ],
                "tool_names_this_turn": turn_tool_names,
                "mode": self._settings.claim_verification_mode,
            }
            self._log_f026_decision("f026_claim_verification", claim_check, session_id=session_id)
            if verification.verified:
                logger.info("F026 claims: verified (%d tools this turn)", len(turn_tool_names))
            else:
                mode = self._settings.claim_verification_mode
                if mode == "enforce":
                    logger.warning("Claim verification failed: %s", verification.correction)
                    self._pending_corrections.setdefault(session_id, []).append(verification.correction or "")
                elif mode == "warn":
                    logger.warning("Claim verification: %s", verification.correction)
                else:
                    logger.debug("Claim verification (shadow): %s", verification.correction)

        # Ghost planning detection (only on zero-tool turns, respects mode)
        if self._intent_tracker and not turn_tool_names:
            if self._intent_tracker.check_ghost_planning(response_text, turn_tool_names, ledger):
                mode = self._settings.claim_verification_mode
                if mode == "enforce":
                    logger.info("Ghost planning detected in session %s", session_id)
                    nudge = self._intent_tracker.build_nudge()
                    self._pending_corrections.setdefault(session_id, []).append(nudge)
                elif mode == "warn":
                    logger.warning("Ghost planning detected (warn) in session %s", session_id)
                else:
                    logger.debug("Ghost planning detected (shadow) in session %s", session_id)
        return claim_check

    async def _get_or_create_conversation(self, session_id: str) -> Conversation:
        """Get existing or create new conversation with LRU eviction.

        008.1 Phase 3: If conversation not in memory, check Heart for
        persisted state (survives container restarts). Restore if found.
        """
        if session_id in self._conversations:
            # Move to end (most recently used)
            self._conversations.move_to_end(session_id)
            return self._conversations[session_id]

        # Evict oldest if at capacity
        while len(self._conversations) >= MAX_CONVERSATIONS:
            evicted_id, _ = self._conversations.popitem(last=False)
            self._compaction_locks.pop(evicted_id, None)
            self._ledgers.pop(evicted_id, None)  # F026
            self._pending_corrections.pop(evicted_id, None)  # F026

        # 008.1 Phase 3: Try to restore from Heart persistence
        conversation = await self._restore_conversation(session_id)
        if conversation is None:
            conversation = Conversation(session_id=session_id)

        self._conversations[session_id] = conversation
        return conversation

    async def _stream_with_keepalive(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        call_context: CallContext | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Wrap _call_api_stream with keepalive events during initial wait.

        Emits keepalives every keepalive_interval seconds until the first
        real event arrives from Anthropic. After that, events flow directly.
        F108: closing this wrapper closes the client's stream too, so a segment the runner abandons (an ``error``
        event) ends its recorded call now, not at a later garbage-collection hop.
        """
        interval = self._settings.keepalive_interval
        stream = self._call_api_stream(system_prompt, messages, tools, call_context=call_context)

        # Wait for first event with keepalives — use a persistent task
        # to avoid cancelling the generator's __anext__ on timeout
        next_task: asyncio.Task[StreamEvent] | None = None
        try:
            while True:
                if next_task is None:
                    next_task = asyncio.create_task(stream.__anext__())
                try:
                    event = await asyncio.wait_for(asyncio.shield(next_task), timeout=interval)
                    next_task = None  # consumed
                    yield event
                    break  # got first event, switch to direct passthrough
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    if next_task.done():
                        # Task finished during our timeout handling
                        try:
                            yield next_task.result()
                            next_task = None
                            break
                        except StopAsyncIteration:
                            return
                    yield StreamEvent(type="keepalive")

            # After first event, pass through directly
            async for event in stream:
                yield event
        finally:
            if next_task is not None and not next_task.done():
                next_task.cancel()
                try:
                    await next_task
                except (asyncio.CancelledError, StopAsyncIteration):
                    pass
            # F108: after the pending step is done (closing a running generator raises).
            await _close_stream(stream)

    def _maybe_inject_episode_id(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        session_id: str | None,
    ) -> dict[str, Any]:
        """Return tool_input with source_episode_id injected for learn_fact calls.

        F022: Facts learned during an active episode should be linked to that
        episode via source_episode_id so link_episode_deterministic() can create
        fact→episode graph edges.  The model never needs to know the UUID;
        injection happens transparently server-side.

        Returns the original dict unchanged for all other tools, or if no active
        episode exists for the session.

        NOTE (P1-1 limitation): falls back to None after process restart because
        _active_episodes is in-memory only.  A proper fix requires adding
        session_id to the Episode DB schema so we can query the active episode
        from DB when the in-memory dict misses.  Tracked as follow-up migration.
        """
        if tool_name != "learn_fact" or "source_episode_id" in tool_input:
            return tool_input
        if not session_id:
            return tool_input
        active_ep = self._cognitive.get_active_episode_id(session_id)
        if not active_ep:
            return tool_input
        return {**tool_input, "source_episode_id": active_ep}

    def _note_ingress(self, session_id: str | None, tool_name: str, tool_input: dict[str, Any]) -> None:
        """Outside-content shadow: tell the cognitive layer, before a call runs, which tool this session
        dispatches; it keeps the ones that bring in outside content, so a write later in the same turn
        sees them. Not called with NOUS_OUTSIDE_CONTENT_TAGGING_MODE off (a membership test, so a mock
        setting reads as off), so a turn is unchanged and a layer stand-in without the method is never
        asked. The layer's method never raises."""
        if session_id and getattr(self._settings, "outside_content_tagging_mode", "off") in ("shadow", "on"):
            self._cognitive.note_tool_dispatch(session_id, tool_name, tool_input)

    async def _dispatch_with_keepalive(
        self,
        name: str,
        args: dict[str, Any],
        session_id: str | None = None,
        turn_number: int | None = None,  # F091: caller-captured, see _tool_loop
        context: ExecutionContext | None = None,  # harness Phase 1a
        outcome: CallOutcome | None = None,  # harness Phase 2b
        turn_id: UUID | None = None,  # F111: commit's idempotency key
        received: ReceivedCall | None = None,
        executor: Callable[..., Awaitable[tuple[str, bool]]] | None = None,
    ) -> AsyncGenerator[StreamEvent | DispatchOutcome, None]:
        """Execute a tool, yielding keepalive events during long execution.

        Yields StreamEvent(type="keepalive") every `keepalive_interval` seconds
        while the tool is running. The final yield is a tuple (result_text, is_error).
        If the tool exceeds `tool_timeout`, it is cancelled and an error is returned.
        ``outcome`` is handed to dispatch INSIDE its task -- this generator is
        resumed in new tasks, so nothing context-bound may span a yield.
        """
        interval = self._settings.keepalive_interval
        timeout = self._settings.tool_timeout
        if name == "publish_page":
            timeout = self._settings.a2ui_page_publish_timeout_seconds + 1
        self._note_ingress(session_id, name, args)

        # As in the non-streaming loop, a per-turn tool has no global dispatcher registration.
        task = asyncio.create_task(
            asyncio.wait_for(
                executor(**args)
                if executor is not None
                else self._dispatcher.dispatch(
                    name,
                    args,
                    session_id=session_id,
                    turn_number=turn_number,  # F091 (caller-captured)
                    context=context,  # harness Phase 1a
                    outcome=outcome,  # harness Phase 2b
                    turn_id=turn_id,
                    stream=True,  # F111 PR B1: only stream_chat dispatches through here
                    **({"received": received} if received is not None else {}),
                ),
                timeout=timeout,
            )
        )

        try:
            while not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=interval)
                except TimeoutError:
                    if task.done():
                        break
                    yield StreamEvent(type="keepalive")
                except Exception:
                    # Task raised — will be handled below via task.result()
                    break

            timed_out = False
            try:
                result_text, is_error = task.result()
            except TimeoutError:
                logger.warning("Tool '%s' timed out after %ds", name, timeout)
                result_text = f"Tool '{name}' timed out after {timeout}s"
                is_error = True
                # Harness Phase 1b: the call's outcome is unknown, not a failure
                # — the cancelled task's worker thread may still complete it.
                timed_out = True
            except Exception as e:
                result_text = str(e)
                is_error = True

            yield DispatchOutcome(result_text, is_error, timed_out)
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

    async def _mail_memory(self, ctx, result):
        """Keep this reply out of generic extraction. The user's own messages stay in the ordinary transcript."""
        from nous.heart.schemas import OUTSIDE_REPORT_SOURCE
        from nous.integrations.mail_privacy import chat_summary, screened, shorten

        answer = shorten(screened(result.response_text), 900)
        result.response_text = result.full_reply = MAIL_REPLY
        result.thinking_blocks = []
        for tool in result.tool_results:
            if tool.tool_name == "read_email":
                tool.arguments, tool.result = recorded(tool.tool_name, tool.arguments, tool.result)
            elif ctx.mail.private_call(tool.tool_name):
                tool.arguments, tool.result, tool.error = {}, None, None
        if ctx.mail.google or ctx.mail.from_update or ctx.kind != "interactive" or not answer or result.error:
            return  # the mailbox check owns its own atomic checkpoint
        content, tags = chat_summary(ctx.mail.sources, answer)
        try:
            await self._heart.learn(FactInput(
                content=content, category="concept", tags=tags, source=OUTSIDE_REPORT_SOURCE,
            ))
        except Exception as exc:
            logger.warning("Could not remember the chat's mail summary (%s)", type(exc).__name__)

    @staticmethod
    def _isolate_mail(conversation, messages, cut_point):
        # Separate while the original turn boundaries still exist, before compaction or extraction.
        for index, message in enumerate(conversation.messages):
            if message.mail:
                messages[index] = {**messages[index], "content": MAIL_REPLY}
                if index < cut_point:
                    message.content = MAIL_REPLY

    def _format_messages(self, conversation: Conversation) -> list[dict[str, Any]]:
        """Format conversation history for API calls. Pure, sync, no side effects.

        When compaction is enabled, returns ALL messages (compaction manages size).
        Otherwise, limits to last MAX_HISTORY_MESSAGES messages (legacy behavior).
        """
        if self._settings.compaction_enabled:
            return [{"role": m.role, "content": m.content} for m in conversation.messages]
        recent = conversation.messages[-MAX_HISTORY_MESSAGES:]
        return [{"role": m.role, "content": m.content} for m in recent]

    def _format_history_text(self, conversation: Conversation) -> str:
        """Format conversation history as readable text for reflection."""
        lines = []
        if conversation.summary:
            lines.append(f"[Previous context summary]\n{conversation.summary}\n")
        recent = conversation.messages[-MAX_HISTORY_MESSAGES:]
        for msg in recent:
            role_label = "User" if msg.role == "user" else "Assistant"
            # F024 F6: content may be a multimodal list — prefer text_content,
            # else stringify str content, else a placeholder.
            text = (
                msg.text_content
                if getattr(msg, "text_content", "")
                else (msg.content if isinstance(msg.content, str) else "[multimodal message]")
            )
            lines.append(f"{role_label}: {MAIL_REPLY if msg.mail else text}")
        return "\n\n".join(lines)

    # ------------------------------------------------------------------
    # Conversation persistence (008.1 Phase 3)
    # ------------------------------------------------------------------

    async def _save_conversation(self, agent_id: str, session_id: str, conversation: Conversation) -> None:
        """Persist conversation state to Heart after compaction."""
        try:
            # F024 F1 (critical leak fix): route every message's content through
            # the sanitizer so base64 / text-file bodies never reach
            # heart.conversation_state — even if compaction hasn't compacted the
            # live message yet (this runs inside the start-of-turn gate).
            messages_json = [
                {
                    "role": m.role,
                    "content": MAIL_REPLY if m.mail else sanitize_blocks_for_storage(m.content, m.attachments),
                }
                for m in conversation.messages
            ]
            await self._heart.save_conversation_state(
                agent_id=agent_id,
                session_id=session_id,
                summary=conversation.summary,
                messages=messages_json,
                turn_count=len(conversation.turn_contexts),
                compaction_count=conversation.compaction_count,
            )
            logger.debug("Saved conversation state for session %s", session_id)
        except Exception:
            logger.warning("Failed to save conversation state for session %s", session_id)

    async def _chat_turns(self, session_id: str) -> list[ChatTurn]:
        """F127: the finished turns of a session of the owner's chat; none for any other session or on a failure."""
        if is_background_session(session_id):
            return []
        try:
            return list(await self._heart.chat_transcript.turns(session_id))
        except Exception as exc:
            logger.warning("F127: the owner's chat could not be read for a session (%s)", type(exc).__name__)
            return []

    async def _restore_conversation(self, session_id: str) -> Conversation | None:
        """Restore a conversation that is not in memory: the state saved by a compaction, if there is one, and the
        turns of the owner's chat after it. For that chat the cognitive layer's session comes back too."""
        if session_id.startswith(INTENT_SESSION_PREFIX):
            return None  # F099 2e: a continuation thread is rebuilt from rows every arrival, never restored
        conversation, saved_at = await self._load_saved_conversation(session_id)
        if turns := await self._chat_turns(session_id):
            conversation = conversation or Conversation(session_id=session_id)
            shown = await attachment_store.with_saved_paths(turns, session_id, self._settings)
            self._add_chat_turns(conversation, shown, saved_at)
            await self._cognitive.restore_session(session_id, turns)
            logger.info("F127: session rebuilt from %d turn(s) of the owner's chat", len(turns))
        return conversation

    @staticmethod
    def _add_chat_turns(conversation: Conversation, turns: list[ChatTurn], saved_at: datetime | None) -> None:
        """Append what the saved state does not hold. No limit: the turn's own compaction decides about the length."""
        messages = conversation.messages
        first = 0
        if saved_at is not None:
            first = next((i for i, turn in enumerate(turns) if turn.ended_at > saved_at), len(turns))
            if messages and messages[-1].role == "user":
                # A compaction saves in the middle of a turn: its question is in the state, its reply is not. The turn
                # is found by its text (in the state the files come before it), as another may have waited meanwhile.
                content = messages[-1].content
                asked = content if isinstance(content, str) else content and content[-1].get("text")
                same = [
                    i
                    for i, turn in enumerate(turns)
                    if turn.asked_at <= saved_at
                    and asked
                    in (turn.content, next((part["text"] for part in turn.parts if part["type"] == "text"), turn.user))
                ]
                if same:
                    first = same[-1]
                # shortcut: a message of files only has no text to find, and then the turn before `first` is taken when
                # no later save of the reply exists; save the message's id with the state if that ever goes wrong.
                elif first and (first == len(turns) or turns[first].asked_at > saved_at):
                    first -= 1
                messages.append(Message(role="assistant", content=turns[first].assistant, mail=turns[first].mail))
                first += 1
        for turn in turns[first:]:
            messages.append(Message(role="user", content=turn.content, text_content=turn.user))
            messages.append(Message(role="assistant", content=turn.assistant, mail=turn.mail))

    async def _load_saved_conversation(self, session_id: str) -> tuple[Conversation | None, datetime | None]:
        """The state a compaction saved in Heart and when, or nothing."""
        try:
            state = await self._heart.load_conversation_state(
                agent_id=self._settings.agent_id,
                session_id=session_id,
            )
            if state is None:
                return None, None

            messages_data = state.get("messages") or []
            messages = [
                Message(role=m["role"], content=m["content"])
                for m in messages_data
                if isinstance(m, dict) and "role" in m and "content" in m
            ]

            conversation = Conversation(
                session_id=session_id,
                messages=messages,
                summary=state.get("summary"),
                compaction_count=state.get("compaction_count", 0),
            )
            logger.info(
                "Restored conversation for session %s (%d messages, %d compactions)",
                session_id,
                len(messages),
                conversation.compaction_count,
            )
            saved_at = state.get("updated_at")
            return conversation, datetime.fromisoformat(saved_at) if saved_at else None
        except Exception:
            logger.warning("Failed to restore conversation for session %s", session_id)
            return None, None

    async def _delete_conversation_state(self, session_id: str) -> None:
        """Remove persisted conversation state on session end.

        Logged at WARNING with stack trace on failure: a silently-leaked
        conversation_state row will re-hydrate stale messages on the next
        session use ("user comes back tomorrow and gets ghost messages"),
        which is hard to diagnose after the fact. The idle-timeout path
        newly exercises this code, so visibility matters more now.
        """
        try:
            await self._heart.delete_conversation_state(
                agent_id=self._settings.agent_id,
                session_id=session_id,
            )
        except Exception:
            logger.warning(
                "Failed to delete conversation state for session %s",
                session_id,
                exc_info=True,
            )
