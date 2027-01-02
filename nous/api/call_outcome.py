"""What a tool call learned about its own effect (harness Phase 2b).

The runner creates a CallOutcome per call and passes it to
ToolDispatcher.dispatch(), which exposes it to the handler through a context
variable set and reset INSIDE dispatch -- a single task. It never spans a
generator yield (stream_chat is resumed chunk by chunk in new tasks).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, BinaryIO
from uuid import UUID

from nous.api.chat_screens import Screens


@dataclass(frozen=True)
class ArtifactAccess:
    """Read the current member's assigned outputs and check its grant immediately before sending."""

    read: Callable[[Sequence[str], int], Awaitable[dict[str, bytes]]]
    allowed: Callable[[], bool]


@dataclass(frozen=True)
class TelegramDelivery:
    """An authorized coordinator's designated output. The runner constructs all fields."""

    agent_id: str
    goal_id: UUID
    step_id: str
    path: str
    producer_root_id: UUID
    file_path: str
    chat_id: str
    sha256: str
    db: Any
    copy: Callable[[int, BinaryIO], Awaitable[str]]
    authorize: Callable[[], Awaitable[None]]
    replay_only: bool = False
    recurring: bool = False  # a goal that runs every day: one delivery per session root, not one per goal
    video: str | None = None
    verify: Callable[[UUID], Awaitable[None]] | None = None


@dataclass
class CallOutcome:
    external_ref: str | None = None  # SMTP Message-ID, Telegram message_id or chat:<file id>
    # The image blocks a handler returned after its text (an MCP tool's or read_file's result, made by
    # nous.mcp_client.images), for the runner to send with the tool's result. Set by the dispatcher; never set for an
    # error result.
    images: list[dict] | None = None
    uncertain: bool = False  # the provider may have acted although the call failed
    # The usage of a model call the tool made itself (read_file's question): the runner adds it to the run's tokens.
    usage: dict[str, int] | None = None
    # Phase 2.8: resolve_decisions' review state before/after its write, one
    # dict per item ({"index": i, "prior", "written"}), read inside that item's
    # SAVEPOINT under a row lock (Brain.review_many captures=).
    review_capture: list[dict] | None = None
    # Phase 2.8: a heartbeat_check_manage disable's prior state and the
    # state token it wrote (DynamicCheckLoader.manage_check capture=).
    check_capture: dict | None = None
    # Phase 2.8: set by the runner for a disable in an undoable context: the
    # disable is refused (nothing changed) if it would cancel an active run.
    check_refuse_if_running: bool = False
    # Phase 2.8: ``async persist(session, capture)`` writing the capture into
    # this call's compensation snapshot on the MUTATION's own session, before
    # its commit -- so the change and its revert record commit together. Set
    # by the runner once the pre-dispatch snapshot exists; the handler hands
    # it to the mutation as ``capture["persist"]``, which sets
    # ``capture["persisted"]``.
    persist_written: Any = None
    # Phase 2.8: the resolved path a write_file snapshot was captured for.
    # write_file refuses to write anywhere else, so a symlink retargeted
    # between the snapshot and the write cannot mutate an unsnapshotted file.
    write_target: str | None = None
    # Phase 2.8: the state that snapshot recorded there (a sha256 hex, or
    # builtin_tools.ABSENT); write_file refuses to replace anything else.
    write_expected: str | None = None
    # Phase 2.8: this call's builtin_tools.WriteFence, so a revert can stop a
    # write orphaned by a cancelled call from landing after it.
    write_fence: Any = None
    # Phase 2.8: the per-path lock the runner holds for this write_file.
    write_lock: Any = None
    # Phase 2.8: the asyncio task running write_file's worker thread. A
    # cancelled call returns before the thread finishes; the runner releases
    # write_lock only once this task is done.
    write_worker: Any = None
    # Set after the final grant check for a team member's connected tool.
    resource_link_tool: str | None = None
    artifact_access: ArtifactAccess | None = None
    telegram_delivery: TelegramDelivery | None = None
    # The owner's chat turn this call runs in keeps pictures of a computer the call uses. Set by the dispatcher.
    screens: Screens | None = None
    watch: Any = None
    goal_granted: bool = False
    # Only a runner-authorized web_fetch for an owner chat preview receives this callback.
    picture: Callable[[str], Awaitable[bool]] | None = None
    # Only run_python gets a publisher bound to this turn's compose_surface permission.
    publish_app: Callable[[dict], Awaitable[dict]] | None = None
    interactive_recall: bool = False  # Set by dispatch, never taken from the model.
    facts: list[tuple[str, str]] | None = None  # Typed recall rows, still subject to output limits.


@dataclass(frozen=True)
class ReceivedCall:
    """A call as its tool receives it (``ToolDispatcher.receive``): the arguments, which of the tool's required ones are
    still ``missing``, which were ``recovered`` from another argument, whether the arguments differ from what the model
    sent (``changed``), and, when what the model sent cannot be made into one call, what it is told (``refusal``)."""

    args: Any
    missing: tuple[str, ...] = ()
    recovered: tuple[str, ...] = ()
    changed: bool = False
    refusal: str | None = None


_current: ContextVar[CallOutcome | None] = ContextVar("tool_call_outcome", default=None)


def current_outcome() -> CallOutcome | None:
    """The outcome of the call being dispatched, or None outside dispatch()."""
    return _current.get()
