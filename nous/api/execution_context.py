"""Which harness path is running a turn (harness-autonomy roadmap, Phase 1a).

Before this module the only context signal reaching tool dispatch was
``is_background: bool`` — heartbeat triage, dynamic checks, callbacks,
schedules, DAG nodes, companion agent actions and spawn_task all collapsed to
the same value. A capability policy (Phase 2a), an idempotency key (Phase 2b)
and the durable ledger (Phase 1b) each need to know WHICH path is running, so
the caller that starts a turn says so once, here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, get_args
from uuid import UUID

from nous import team_task, worker_options
from nous.api.chat_screens import Screens
from nous.api.tool_classes import BOX_TOOLS, google_tool
from nous.brain.intentions import AUTHORITIES, AUTHORITY_INTERNAL, AUTHORITY_OWNER
from nous.heart.job_runs import FIX_KEY

ContextKind = Literal[
    "interactive",         # REST /chat, /chat/stream — a person is in the loop
    "mcp",                 # MCP tool call — another agent is waiting on the answer
    "subtask",             # spawn_task / spawn_sync (worker or inline)
    "dag_node",            # a subtask launched by the DAG orchestrator
    "scheduled",           # a schedule_task fire
    "agent_action",        # F092.2 companion app.act tap
    "heartbeat_triage",    # heartbeat cognitive triage of findings
    "heartbeat_check",     # F034.5 DynamicCheck run
    "heartbeat_callback",  # F034.6 on_complete callback
    "dag_summary",         # F087 agent-authored DAG summary
    "background",          # a background turn whose caller named no kind
    "continuation",        # F099: Nous's own turn on a background result (internal_only)
    "approved_action",     # F099: one owner-approved proposal, run with no model
]
CONTEXT_KINDS: tuple[str, ...] = get_args(ContextKind)
# A caller is waiting on the turn. Everything else runs with nobody in the loop.
FOREGROUND_KINDS: frozenset[str] = frozenset({"interactive", "mcp"})
# bash's timeout, when the call names none, in a background turn that is not short
# (ExecutionContext.is_short_turn); a short turn keeps the 30 s foreground default. With the
# default NOUS_TOOL_TIMEOUT (120 s) the runner's own per-tool wait ends such a call at the same
# moment and replaces bash's retry hint with its generic timeout; prod runs 2000 s.
BACKGROUND_BASH_TIMEOUT = 120  # seconds
# Background kinds that are short all the same: a person waits on a companion tap, and a
# heartbeat check (DynamicCheck.timeout, 30 s by default) and a DAG summary
# (NOUS_DAG_DELIVERY_AGENT_SUMMARY_TIMEOUT_SECONDS, 120 s) are bounded as a whole.
SHORT_BACKGROUND_KINDS: frozenset[str] = frozenset({"agent_action", "heartbeat_check", "dag_summary"})

# Session ids of the sessions nobody converses in. ExecutionContext.is_background is
# per turn and is gone by the time a session ends; code that has only the session id
# (an episode's facts, at summary time) uses is_background_session. Literals, because
# the modules that mint them import this one:
#   subtask-          handlers/subtask_worker.py, subtask_executor.py, api/tools.py
#   schedule-         handlers/task_scheduler.py (a scheduled continuation's session,
#                     which subtask_worker.py runs instead of subtask-)
#   heartbeat-        heartbeat/runner.py (triage)
#   dynamic-check-    heartbeat/dynamic.py
#   dynamic-callback- heartbeat/runner.py
#   intent-           brain/continuation.py INTENT_SESSION_PREFIX
#   proposal-         handlers/continuation_runner.py (an approved action)
#   dag-              api/idempotency.py SUMMARY_SESSION_PREFIX ("dag-summary-")
#   claude-           the claude-jobs runner reporting a job over /chat
BACKGROUND_SESSION_PREFIXES: tuple[str, ...] = (
    "subtask-",
    "schedule-",
    "heartbeat-",
    "dynamic-check-",
    "dynamic-callback-",
    "intent-",
    "proposal-",
    "dag-",
    "claude-",
)


def is_background_session(session_id: str | None) -> bool:
    """True for a session id minted by a background path. Anything else,
    including no session id, counts as a conversation."""
    return bool(session_id) and session_id.startswith(BACKGROUND_SESSION_PREFIXES)


def _as_uuid(value: Any) -> UUID | None:
    if value is None or isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


class OutsideMark:
    """Whether a coordinator's turn may read text from outside. It is set, never unset: a turn that gives out such
    a task reads what comes of it in the same turn."""

    def __init__(self, on: bool = False) -> None:
        self._on = on

    def set(self) -> None:
        self._on = True

    def __bool__(self) -> bool:
        return self._on


@dataclass(frozen=True)
class ChatDelivery:
    """A destination bound by the owner route, never by model input or a platform string."""

    app: bool
    save: Callable[[str, bytes, str | None], Awaitable[str | None]] = field(repr=False, compare=False)
    # Hears a browser run's id and how many pictures of its page it has. None: no pictures are taken.
    view: Callable[[str, int], None] | None = field(default=None, repr=False, compare=False)
    # Keeps the pictures of a computer that Nous uses through a connected service. None: none are taken.
    screens: Screens | None = field(default=None, repr=False, compare=False)
    picture: Callable[[str], Awaitable[bool]] | None = field(default=None, repr=False, compare=False)
    owner_turn: int | None = field(default=None, repr=False, compare=False)


@dataclass
class TurnModel:
    """Last model sent in this turn, shared by its call and dispatch contexts."""

    name: str | None = None
    backup: str | None = None
    effort: str | None = None  # Empty keeps the original per-call behavior, None is not yet pinned.
    visible: bool = False
    plan_rules: tuple[str, ...] = field(default=(), repr=False)
    plan: Any = field(default=None, repr=False, compare=False)  # Private transport state for this turn only.
    shown_facts: list[tuple[str, str, bool]] = field(default_factory=list, repr=False, compare=False)


def mail_update(about) -> bool:
    return getattr(about, "source_key", "").startswith(("gmail:", "mail:"))


@dataclass
class MailTurn:
    """Per-turn. A heartbeat can open only the messages the check selected."""

    allowed: frozenset[str] | None = None
    opened: bool = False
    from_update: bool = False
    sources: dict[str, tuple[str, str, str]] = field(default_factory=dict, repr=False)
    notes: dict[str, str] = field(default_factory=dict)
    unknown: bool = False
    offsets: dict[str, int | None] = field(default_factory=dict)
    google: set[str] = field(default_factory=set)
    draft_recipients: set[str] = field(default_factory=set, repr=False)
    lookup_urls: set[str] = field(default_factory=set, repr=False)

    def remember_links(self, text: str, *, private: bool = False) -> None:
        from nous.integrations.mail_privacy import decode_mail_text, lookup_links, screened

        if private:
            text = decode_mail_text(text)
        if "://" not in text:
            return
        links = lookup_links(text)
        if private and links:
            links.intersection_update(lookup_links(screened(text)))
        self.lookup_urls.update(links)

    def draft_note(self, reply: str) -> str:
        missing = [address for address in sorted(self.draft_recipients) if address not in reply]
        if not missing:
            return ""
        return "Draft saved for " + ", ".join(missing) + ". Nothing was sent."

    @property
    def calendar_only(self) -> bool:
        return self.google == {"google-calendar"} and not self.sources and not self.from_update

    @property
    def source_name(self) -> str:
        if self.calendar_only:
            return "Calendar"
        if "google-calendar" in self.google:
            return "Mail and calendar"
        return "Mail"

    def private_call(self, name: str) -> bool:
        """The mailbox keeps its own header-only preview. Other private calls retain no content."""
        return name != "read_email" and (google_tool(name) or self.opened or self.allowed is not None)


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Immutable description of the harness path running a turn."""

    kind: ContextKind
    session_id: str | None = None
    # The session that CREATED this turn's subtask (heart.subtasks.parent_session_id).
    # Prod has subtasks spawned by dag-summary turns; without this their origin
    # is invisible and they look like plain spawns.
    parent_session_id: str | None = None
    subtask_id: UUID | None = None
    dag_id: UUID | None = None
    dag_node_id: UUID | None = None
    dag_node_name: str | None = None
    schedule_id: str | None = None
    surface_id: str | None = None
    # Tools a heartbeat check or callback declared (Phase 2a policy). None:
    # nothing declared -- an empty list is the DB default and means "all".
    declared_tools: tuple[str, ...] | None = None
    check_name: str | None = None  # the check a callback belongs to
    # One logical run across its retries (a heartbeat callback's attempts):
    # the Phase 2b idempotency scope, so a retry cannot re-send.
    run_id: str | None = None
    # Phase 2.8: the DAG node is declared undoable — every tool call from
    # this turn must use a compensable tool.
    undoable: bool = False
    # F098: where the conversation lives ('telegram:<chat_id>'), never a
    # session id. Set by REST chat; spawn_task / dag_create store it so the
    # result reaches the conversation after its session has expired.
    channel: str | None = None
    # F099 Phase 0a: the spawning turn's Plan decision (TurnContext.decision_id).
    # pre_turn sets it after this frozen context was built, so the runner
    # carries it in with dataclasses.replace once pre_turn returns.
    decision_id: str | None = None
    # F099 I3: the intention this turn works under, read from the subtask
    # row's lineage stamp (metadata.intention) or a DAG check's. A spawn from
    # this turn joins that lineage. Phase 1 only carries it: nothing narrows
    # a tool set on ``authority`` until Phase 2.
    intention_id: UUID | None = None
    root_intention_id: UUID | None = None
    authority: str = AUTHORITY_OWNER
    # F099 Phase 2: set only by the continuation runner (a continuation turn) and
    # by execute_approved_proposal (an approved_action call). Defaults leave every
    # other context unchanged.
    proposal_id: UUID | None = None  # approved_action: the proposal being run
    arrival_id: UUID | None = None  # continuation: the arrival this turn decides
    claim_token: UUID | None = None  # continuation: the claim this turn runs under
    spawn_blocked: bool = False  # continuation: the root is at its depth or spawn limit
    # The bound on the whole turn in seconds, when it is set per turn: a subtask row's
    # timeout_seconds, which the worker and the inline spawn path wait for (a DAG node's row
    # carries the node's timeout).
    turn_timeout: int | None = None
    # F123: the tools stamped on the subtask's row (worker_options.worker_tools_of): the only ones this turn may call
    # besides its final report. None: the usual tools.
    worker_tools: frozenset[str] | None = None
    # The stamp of a team task's run on its subtask's row (team_task.task_of), team_task.UNREADABLE for one that cannot
    # be read. None: any other turn.
    team_task: team_task.TeamTask | None = None
    solo_box: team_task.SoloBox | None = None
    # A decision turn of a goal session that was started with a team: its tools and calls are held to
    # tool_policy.coordinator_allows. Set by the continuation runner from the session's row.
    coordinator: bool = False
    # A coordinator's turn whose goal has given a member that can go online a task: what it reads can come from outside,
    # and so can what it stores (tools.py marks its memory writes). A mark (OutsideMark) can be set during the turn.
    outside: bool | OutsideMark = False
    # Successful public web tools in this turn. They affect fact provenance only.
    web_reads: set[str] = field(default_factory=set, compare=False, repr=False, kw_only=True)
    private_reads: set[str] = field(default_factory=set, compare=False, repr=False)
    mail: MailTurn = field(default_factory=MailTurn, compare=False, repr=False)
    turn_model: TurnModel = field(default_factory=TurnModel, repr=False, compare=False)
    # The first task of a team's session (team_task.PLANNING_KEY on the row): it runs no model and has no task stamp.
    team_planning: bool = False
    # An online team task's run given out while the owner let online members share a folder (team_task.SHARED_OUT_KEY).
    shared_out: bool = False
    # A review role's run (team_task.REVIEW_KEY on a team task's row): shown no memory, rules or lessons.
    review: bool = False
    box_warn_at: float | None = None  # UTC timestamp for the task's time warning
    chat_delivery: ChatDelivery | None = None
    # The owner pressed a next step that Nous had suggested. It has fewer rights than a message in the owner's own
    # words (tool_policy.suggested_step_violation), and what it starts is internal_only.
    suggested_step: bool = False
    # A check-and-fix run (FIX_KEY on its row): a fire of its schedule that tool_policy.scheduled_run leaves out.
    job_fix: bool = False

    def __post_init__(self) -> None:
        if self.suggested_step and self.kind != "interactive":
            raise ValueError("only a message of the owner can be a suggested step")
        if self.chat_delivery is not None and self.kind != "interactive":
            raise ValueError("only an interactive owner chat can attach a file")
        if self.kind not in CONTEXT_KINDS:
            raise ValueError(f"unknown execution context kind {self.kind!r}")
        if self.authority not in AUTHORITIES:
            raise ValueError(f"unknown authority {self.authority!r}")
        if self.kind == "approved_action" and (self.proposal_id is None or len(self.declared_tools or ()) != 1):
            raise ValueError("an approved_action context needs a proposal_id and exactly one declared tool")
        if self.kind == "continuation" and (
            self.authority != AUTHORITY_INTERNAL or self.intention_id is None or self.root_intention_id is None
        ):
            raise ValueError("a continuation context is internal_only and names its intention and its root")
        if self.team_task not in (None, team_task.UNREADABLE) and (
            self.kind != "subtask"
            or self.authority != AUTHORITY_INTERNAL
            or self.team_task.root_id != self.root_intention_id
        ):
            raise ValueError("a team task's context is an internal_only subtask of its task's root")
        if self.coordinator and self.kind != "continuation":
            raise ValueError("only a continuation context is a coordinator's")

    @property
    def helper_turn(self) -> int | None:
        """Only a foreground owner chat may create or direct its own standalone helpers."""
        if (self.kind == "interactive" and self.chat_delivery and self.authority == AUTHORITY_OWNER
                and self.mail.allowed is None and not (self.suggested_step or self.mail.opened
                                                       or self.outside or self.intention_id)):
            return self.chat_delivery.owner_turn
        return None

    @property
    def mail_lookups(self) -> bool:
        return self.kind == "interactive" and not self.suggested_step and self.box is None and self.mail.allowed is None

    def read_update(self, about) -> None:
        if mail_update(about):
            self.mail.from_update = True
            if about.source_key.startswith("gmail:"):
                self.read_google("gmail", "Gmail update")
            else:
                self._read_mail("read_email")

    def read_google(self, service: str, name: str) -> None:
        self.mail.google.add(service)
        self._read_mail(name)

    def read_mail_report(self) -> None:
        """The turn shows the report of a run that opened unverified mail (MAIL_KEY): it is held as after an opened
        mail update."""
        self.mail.from_update = True
        self._read_mail("read_email")

    def _read_mail(self, name: str) -> None:
        self.mail.opened = self.mail.unknown = True
        self.private_reads.add(name)
        if isinstance(self.outside, OutsideMark):
            self.outside.set()

    @property
    def is_background(self) -> bool:
        return self.kind not in FOREGROUND_KINDS

    @property
    def writes_no_memory(self) -> bool:
        """A turn of a team: nothing is stored from it by itself (facts, episodes, chunks, procedures, decisions,
        censors). A coordinator's own memory tools still write."""
        return (self.coordinator or self.team_task is not None or self.team_planning or self.solo_box is not None
                or self.mail.allowed is not None)

    @property
    def one_folder(self) -> bool:
        """A turn whose write_file is held to ``write_folder``, and to nothing else."""
        return self.coordinator or self.team_task is not None

    @property
    def write_folder(self) -> team_task.WriteFolder | None:
        """Where a ``one_folder`` turn writes: a coordinator in its session's folder, a team task's run in its task's,
        and one with the sandbox (a relay and a credentialed service need it) in its task's notes only. None:
        nowhere."""
        if self.coordinator:
            return team_task.session_folder(self.root_intention_id)
        if self.team_task is None:
            return None
        return self.team_task.notes if self.box is not None else self.team_task.folder

    @property
    def write_folders(self) -> tuple[team_task.WriteFolder, ...]:
        """Every folder a ``one_folder`` turn writes in: ``write_folder``, then for a team task's run the folder it
        shares with the members of its side (``team_task.shared_of``). Empty: nowhere."""
        first = self.write_folder
        if first is None:
            return ()
        if self.coordinator or self.team_task in (None, team_task.UNREADABLE) or self.worker_tools is None:
            return (first,)
        shared = team_task.shared_of(self.team_task.root_id, tuple(self.worker_tools), self.shared_out)
        return (first,) if shared is None else (first, shared)

    @property
    def box(self) -> team_task.TeamTask | team_task.SoloBox | None:
        """The team task whose run may call the tools of the separate box (F125): one whose stamp could be read and
        whose list names one. None: any other turn."""
        if self.solo_box is not None:
            return self.solo_box
        if self.team_task in (None, team_task.UNREADABLE) or not BOX_TOOLS.intersection(self.worker_tools or ()):
            return None
        return self.team_task

    @property
    def is_short_turn(self) -> bool:
        """Someone waits on the turn, or the turn would end before a call at bash's background default could."""
        if not self.is_background or self.kind in SHORT_BACKGROUND_KINDS:
            return True
        return self.turn_timeout is not None and self.turn_timeout <= BACKGROUND_BASH_TIMEOUT

    @classmethod
    def for_subtask(cls, subtask: Any, session_id: str) -> ExecutionContext:
        """Derive the context of a subtask turn from its ``heart.subtasks`` row.

        The row says who created it: the DAG orchestrator stamps ``dag_node_id``
        + ``metadata.dag_id``/``node_name``; companion agent actions stamp
        ``metadata.a2ui_surface_id``; the scheduler stamps
        ``metadata.schedule_id``. A row with none of them is a plain spawn —
        ``parent_session_id`` still says which session spawned it.
        ``getattr`` defaults keep SimpleNamespace test doubles working.
        ``metadata.intention`` (F099) is the lineage stamp: no lookup, so
        nothing here can fail open. ``metadata.team`` (``team_task.task_of``)
        goes with a tool list: a row that has no list, or a stamp that cannot
        be read, may only send its final report.
        """
        meta = getattr(subtask, "metadata_", None)
        if not isinstance(meta, dict):
            meta = {}
        dag_node_id = _as_uuid(getattr(subtask, "dag_node_id", None))
        kind: ContextKind
        if dag_node_id is not None or meta.get("dag_id"):
            kind = "dag_node"
        elif meta.get("a2ui_surface_id"):
            kind = "agent_action"
        elif meta.get("schedule_id"):
            kind = "scheduled"
        else:
            kind = "subtask"
        intention_id, root_intention_id, authority = lineage_from_stamp(meta.get("intention"))
        worker_tools = worker_options.worker_tools_of(meta)
        team = team_task.task_of(
            meta, plain=kind == "subtask" and authority == AUTHORITY_INTERNAL, root_id=root_intention_id
        )
        if team is not None and (team == team_task.UNREADABLE or worker_tools is None):
            worker_tools = worker_options.LOCKED
        solo = None
        if team_task.SOLO_BOX_KEY in meta:
            run_id = _as_uuid(getattr(subtask, "id", None))
            options = meta.get(worker_options.STAMP_KEY)
            if (
                meta[team_task.SOLO_BOX_KEY] is True
                and team is None
                and kind == "subtask"
                and root_intention_id
                and run_id
                and authority == AUTHORITY_INTERNAL
                and isinstance(options, dict)
                and set(options) == {"tools"}
                and worker_tools == BOX_TOOLS
            ):
                solo = team_task.SoloBox(run_id, root_intention_id)
            else:
                worker_tools = worker_options.LOCKED
        ctx = cls(
            kind=kind,
            session_id=session_id,
            parent_session_id=getattr(subtask, "parent_session_id", None) or None,
            subtask_id=_as_uuid(getattr(subtask, "id", None)),
            dag_id=_as_uuid(meta.get("dag_id")),
            dag_node_id=dag_node_id,
            dag_node_name=meta.get("node_name") or None,
            schedule_id=meta.get("schedule_id") or None,
            surface_id=meta.get("a2ui_surface_id") or None,
            undoable=bool(meta.get("undoable")),
            intention_id=intention_id,
            root_intention_id=root_intention_id,
            authority=authority,
            # 0 or missing: the worker falls back to NOUS_SUBTASK_DEFAULT_TIMEOUT, so no per-turn bound.
            turn_timeout=getattr(subtask, "timeout_seconds", None) or None,
            worker_tools=worker_tools,
            team_task=team,
            solo_box=solo,
            team_planning=team_task.PLANNING_KEY in meta,
            shared_out=team is not None and meta.get(team_task.SHARED_OUT_KEY) is True,
            review=team is not None and team_task.REVIEW_KEY in meta,
            job_fix=FIX_KEY in meta,
        )
        if kind == "scheduled" and isinstance(task := getattr(subtask, "task", None), str):
            from nous.handlers.schedule_guard import RECEIPT_START

            # The links of the schedule's own text are lookups after a mail read, as the owner's words are in chat.
            # Not a guard's receipt the worker appends (its command's output), nor a retry's message.
            ctx.mail.remember_links(task.partition(RECEIPT_START)[0])
        return ctx


def lineage_from_stamp(stamp: Any) -> tuple[UUID | None, UUID | None, str]:
    """``(intention_id, root_intention_id, authority)`` from a lineage stamp.

    No stamp: a row from before F099, or made with the flag off, so owner. A
    stamp that cannot be read fails CLOSED to internal_only: a damaged
    lineage may only lose tools, never gain them (I3).
    """
    if stamp is None:
        return None, None, AUTHORITY_OWNER
    if not isinstance(stamp, dict):
        return None, None, AUTHORITY_INTERNAL
    intention_id = _as_uuid(stamp.get("id"))
    root_id = _as_uuid(stamp.get("root_id"))
    authority = stamp.get("authority")
    if intention_id is None or root_id is None or authority not in AUTHORITIES:
        return intention_id, root_id, AUTHORITY_INTERNAL
    return intention_id, root_id, authority


def resolve_context(
    context: ExecutionContext | None,
    *,
    is_background: bool,
    session_id: str | None,
) -> ExecutionContext:
    """The context a turn actually runs under.

    An explicit context wins; its ``is_background`` is authoritative. Callers
    that pass only the legacy flag get ``interactive`` or the generic
    ``background`` kind. ``is_background=True`` with a foreground context is a
    programming error — the two disagree about whether anyone is waiting.
    """
    if context is None:
        return ExecutionContext(
            kind="background" if is_background else "interactive",
            session_id=session_id,
        )
    if is_background and not context.is_background:
        raise ValueError(f"is_background=True contradicts a foreground ExecutionContext ({context.kind})")
    return context


class DeliveryRefused(Exception):
    """A bounded, model-visible reason a designated team delivery cannot proceed."""
