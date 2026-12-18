"""F038: Pydantic schemas for DAG orchestration."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from enum import Enum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from nous.observability.task_scoring import parse_pr_check

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class DAGNodeType(str, Enum):  # noqa: UP042 -- StrEnum changes str()/format() output (e.g. dag/approval.py)
    """Types of DAG execution nodes."""

    subtask = "subtask"
    check = "check"
    gate = "gate"
    callback = "callback"
    # F066.1 — fix-stage recovery. Fix nodes are dispatched by the
    # orchestrator's _try_fix_failed_nodes hook (NOT by _find_ready_nodes /
    # _dispatch_ready_nodes), so they sit in 'pending' until their parent
    # transitions to 'failed'.
    fix = "fix"
    # Harness Phase 3 — waits durably on a person's answer on a companion card.
    approval = "approval"
    # Typed wait (migration 093): a job, PR or file condition the orchestrator
    # evaluates in-process. No model, no shell.
    wait = "wait"


class DAGStatus(str, Enum):  # noqa: UP042 -- StrEnum changes str()/format() output (e.g. dag/approval.py)
    """Status of a DAG execution."""

    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"
    partial = "partial"


class DAGNodeStatus(str, Enum):  # noqa: UP042 -- StrEnum changes str()/format() output (e.g. dag/approval.py)
    """Status of an individual DAG node."""

    pending = "pending"
    ready = "ready"
    running = "running"
    awaiting_check = "awaiting_check"
    # Harness Phase 3 — an approval node parked on a person's answer.
    awaiting_input = "awaiting_input"
    completed = "completed"
    failed = "failed"
    blocked = "blocked"
    cancelled = "cancelled"
    # F066.1 — terminal state set by fix-node action 'skip_and_continue'.
    # Treated like 'completed' for dependency resolution; distinguished in
    # telemetry so operators can see which nodes were intentionally bypassed.
    skipped = "skipped"


# ---------------------------------------------------------------------------
# Edge / Node specs
# ---------------------------------------------------------------------------

EdgeType = Literal["dependency", "cancel_cascade", "context_flow", "on_failure"]

# Harness Phase 3 §3.8: the ONE predecessor-edge set. Readiness, wave
# computation, failure propagation and retry's unblock all read it — the last
# two used to follow `dependency` alone, so a failed node's context_flow-only
# successor stayed pending forever and wedged its DAG `running`.
PREDECESSOR_EDGE_TYPES: frozenset[str] = frozenset({"dependency", "context_flow"})

# Harness Phase 2.8: the ONE set of edges a node waits along. A node waits for
# its predecessors, and a fix node for its parent (on_failure): the fix fires
# when the parent fails and is retired as completed when the parent finishes
# without failing, which releases whatever hangs below the fix. The approval
# validator (what an answer releases) and retry_node (what a retry unblocks)
# both read it — the validator used to follow predecessor edges alone, so a
# node hung below a fix node ran after an unanswered proceed default unchecked.
# Not cancel_cascade: its target waits for nothing and starts with its wave.
WAIT_EDGE_TYPES: frozenset[str] = PREDECESSOR_EDGE_TYPES | {"on_failure"}


# F066.1 — vocabulary for the `fix_actions` field on fix nodes.
FixAction = Literal[
    "retry_as_is",
    "retry_with_amended_prompt",
    "mark_unrecoverable",
    "skip_and_continue",
]
_VALID_FIX_ACTIONS = frozenset({"retry_as_is", "retry_with_amended_prompt", "mark_unrecoverable", "skip_and_continue"})


class DAGEdgeSpec(BaseModel):
    """Specification for an edge between two DAG nodes."""

    from_node: str = Field(..., min_length=1, description="Source node name")
    to_node: str = Field(..., min_length=1, description="Target node name")
    edge_type: EdgeType = "dependency"


# Harness Phase 3 §3.1.
APPROVAL_QUESTION_MAX_CHARS = 2000
APPROVAL_MIN_WAIT_SECONDS = 900


class ApprovalOption(BaseModel):
    """One answer on an approval card."""

    id: str = Field(..., pattern=r"^[a-z0-9_-]{1,40}$")
    label: str = Field(..., min_length=1, max_length=80)
    outcome: Literal["proceed", "stop"]


# Typed waits (migration 093). Every string is checked with re.fullmatch: a
# pattern's `$` would also match before a trailing newline.
JOB_ID_RE = re.compile(r"job-\d{8}-\d{6}-[0-9a-f]{8}")  # runner.sh's job directory names
PR_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PR_HEAD_RE = re.compile(r"[0-9a-fA-F]{7,40}")  # a commit sha, short or full
GITHUB_LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
# A pr wait asks GitHub at most once a minute, whatever interval was given.
PR_WAIT_POLL_FLOOR_SECONDS = 60
FILE_WAIT_PATH_MAX_CHARS = 300


def file_wait_path_problem(path: str) -> str | None:
    """Why ``path`` is no path a file wait may name, or None. Lexical only: where it
    resolves (symlinks followed) is checked against the workspace at poll time."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return "path may not hold control characters"
    for part in path.split("/"):
        if part == "..":
            return "path may not contain '..'"
        if part.startswith("."):
            return f"path may not have a hidden component ({part!r})"
    return None


class JobWait(BaseModel):
    """Wait for a Claude Code job (``claude-jobs/<job_id>``): ``finished`` is any final
    status, ``completed`` passes only on ``completed``."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["job"]
    job_id: str
    until: Literal["finished", "completed"] = "finished"

    @field_validator("job_id")
    @classmethod
    def _job_id(cls, value: str) -> str:
        if not JOB_ID_RE.fullmatch(value):
            raise ValueError("job_id must be a job id like job-20261027-101500-ab12cd34")
        return value


class PrWait(BaseModel):
    """Wait for a pull request on GitHub. ``repo`` defaults to NOUS_GITHUB_DEFAULT_REPO."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["pr"]
    number: int = Field(..., ge=1)
    repo: str | None = None
    head: str | None = None
    until: Literal["merged", "closed", "head_changed", "checks_done", "review_on_head"]
    reviewer: str | None = None

    @field_validator("repo")
    @classmethod
    def _repo(cls, value: str | None) -> str | None:
        if value is not None and (
            not PR_REPO_RE.fullmatch(value) or any(part in (".", "..") for part in value.split("/"))
        ):
            raise ValueError("repo must be owner/name")
        return value

    @field_validator("head")
    @classmethod
    def _head(cls, value: str | None) -> str | None:
        if value is not None and not PR_HEAD_RE.fullmatch(value):
            raise ValueError("head must be a commit sha (7 to 40 hex characters)")
        return value

    @field_validator("reviewer")
    @classmethod
    def _reviewer(cls, value: str | None) -> str | None:
        if value is not None and not GITHUB_LOGIN_RE.fullmatch(value):
            raise ValueError("reviewer must be a GitHub login or the start of one")
        return value

    @model_validator(mode="after")
    def _until_fields(self) -> PrWait:
        if self.until == "head_changed" and self.head is None:
            raise ValueError("until 'head_changed' needs head (the sha it waits to move away from)")
        if self.reviewer is not None and self.until != "review_on_head":
            raise ValueError("reviewer is allowed only with until 'review_on_head'")
        return self


class FileWait(BaseModel):
    """Wait for a file or directory under the workspace (no hidden component)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["file"]
    path: str = Field(..., min_length=1, max_length=FILE_WAIT_PATH_MAX_CHARS)
    nonempty: bool = False

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        problem = file_wait_path_problem(value)
        if problem is not None:
            raise ValueError(problem)
        return value


WaitFor = Annotated[JobWait | PrWait | FileWait, Field(discriminator="kind")]
_WAIT_FOR = TypeAdapter(WaitFor)


def parse_wait_for(raw: object) -> JobWait | PrWait | FileWait:
    """The typed wait ``raw`` describes. Raises pydantic's ValidationError."""
    return _WAIT_FOR.validate_python(raw)


def effective_poll_interval(kind: str | None, interval: int | None) -> int | None:
    """The interval a node is polled at: a pr wait never below the floor."""
    if kind == "pr":
        return max(interval or 0, PR_WAIT_POLL_FLOOR_SECONDS)
    return interval


# A DAG created by a background (internal_only) turn may wait only through
# typed conditions: a wait node, or the built-in PR check, which the
# orchestrator runs without a shell. task_scoring.parse_pr_check is the one
# definition of that check, so the scorer and this rule cannot disagree.
class LineageShellCheckRefused(ValueError):
    """A lineage DAG carries a completion_check other than the built-in PR check."""


def self_completion_blocked() -> bool:
    from nous.autonomy import tool_guard

    guard = tool_guard.current()
    return guard is not None and guard.denies("heartbeat_check", None, "heartbeat_check_manage")


SELF_COMPLETION_REFUSED = (
    "Check management is disabled. Use a typed wait or an explicit built-in PR completion check."
)


def lineage_refuses_check(completion_check: str | None) -> bool:
    """Whether a lineage DAG may not run this completion_check: any non-blank
    command except exactly the built-in PR check."""
    cmd = (completion_check or "").strip()
    return bool(cmd) and parse_pr_check(cmd) is None


def lineage_shell_check_message(names: Sequence[str]) -> str:
    """The one refusal text, for dag_create and for the orchestrator. It starts
    with "Refused:", never "Completion check", which the task scorer reads as a
    check that ran and failed."""
    nodes = ", ".join(f"'{name}'" for name in names)
    return (
        f"Refused: node(s) {nodes} carry a shell completion_check, which a DAG created by a background turn may "
        "not run. Wait through a typed condition instead: a node of type 'wait' with wait_for "
        '{"kind": "job" | "pr" | "file", ...} (job: a Claude Code job id; pr: a pull request; file: a path in the '
        "workspace). The one completion_check such a DAG may carry is the built-in PR check, exactly "
        "'python -m nous.dag.typed_checks pr <owner/repo> --pr <n>' (or --head <branch>, optionally with "
        "--job-file <path>)."
    )


class DAGNodeSpec(BaseModel):
    """Specification for a single DAG node."""

    name: str = Field(..., min_length=1, max_length=100, description="Unique node name within the DAG")
    type: DAGNodeType = Field(..., description="Node execution type")
    instructions: str = Field("", description="Instructions or prompt for this node")
    description: str = Field("", description="Human-readable description")
    tools: list[str] | None = Field(None, description="Allowed tools for this node")
    # F123: both stored in dag_nodes.worker_options; ``tools`` keeps its own meaning.
    persona: str | None = Field(None, description="Skill whose text a subtask node's worker gets")
    only_tools: list[str] | None = Field(None, description="The only tools a subtask node's worker gets")
    frame_type: str | None = Field(None, description="Cognitive frame type")
    model: str | None = Field(None, description="LLM model override")
    timeout_seconds: int | None = Field(
        None,
        ge=1,
        description=(
            "Execution timeout (seconds). None means 'use NOUS_DAG_NODE_DEFAULT_TIMEOUT'. "
            "Values above NOUS_DAG_NODE_MAX_TIMEOUT are clamped at insert."
        ),
    )
    completion_condition: str | None = Field(None, description="Optional completion condition")
    completion_check: str | None = Field(
        None, description="Shell command polled each tick. Exit 0 = success, 1 = failed, 2 = still running."
    )
    completion_check_interval: int | None = Field(
        None, ge=1, description="Seconds between completion check polls. Default: every tick."
    )
    max_check_attempts: int | None = Field(
        None, ge=1, description="Max poll attempts before failure. Default: unlimited (timeout-based)."
    )
    # F064.1: stall detection. Per-node override of the global default at
    # NOUS_DAG_NODE_DEFAULT_STALL_TIMEOUT. Cascade (matches
    # orchestrator._effective_stall_timeout):
    #   - None → use global default (which may itself be 0 to globally disable)
    #   - 0    → explicitly disabled for THIS node, regardless of global
    #            (Symphony §8.5 stall_timeout_ms <= 0 semantics)
    #   - >0   → use this value; clamped to NOUS_DAG_NODE_MAX_STALL_TIMEOUT
    # Must be <= the effective wall-clock timeout — enforced in DAGStore.create()
    # because it has access to Settings for the default-applies case.
    stall_timeout_seconds: int | None = Field(
        None,
        ge=0,
        description=(
            "Stall timeout (seconds). None = inherit the global default "
            "(NOUS_DAG_NODE_DEFAULT_STALL_TIMEOUT). 0 = explicitly disabled for this node. "
            "When > 0, the orchestrator fails the node if no activity ping arrived within "
            "this window. Clamped to NOUS_DAG_NODE_MAX_STALL_TIMEOUT at insert."
        ),
    )

    # F066.1 — fix-stage recovery. Set only when type=='fix'.
    parent_node: str | None = Field(
        None,
        description=(
            "F066.1: for fix nodes only — name of the node this fix attaches "
            "to. The fix fires when the parent transitions to 'failed' "
            "(after F061's bounded retry, where applicable)."
        ),
    )
    fix_actions: list[FixAction] | None = Field(
        None,
        description=(
            "F066.1: for fix nodes only — allowed action vocabulary the LLM "
            "may choose from. Must be a non-empty subset of "
            "{retry_as_is, retry_with_amended_prompt, mark_unrecoverable, "
            "skip_and_continue}."
        ),
    )
    max_fix_attempts: int = Field(
        1,
        ge=1,
        le=3,
        description=(
            "F066.1: maximum number of fix attempts per parent failure. "
            "Default 1 (one fix attempt). After exhaustion the parent stays "
            "in its terminal state."
        ),
    )
    expected_modes: list[str] = Field(
        default_factory=list,
        description=(
            "F066.1: declared failure modes for typed dispatch (Phase 2). "
            "Phase 1 ignores this field — kept in the schema for forward "
            "compatibility with the eventual typed-dispatch executor."
        ),
    )

    # Harness Phase 2.8 — undoable declaration. When true, the harness
    # enforces at runtime that every tool call from this node is compensable.
    undoable: bool = Field(
        False,
        description="Declare that this node's effects can be undone. Runtime-enforced: "
        "non-compensable tool calls are refused.",
    )

    # Harness Phase 3 — approval nodes (type='approval' only).
    options: list[ApprovalOption] | None = Field(
        None, description="2-4 answers, each 'proceed' or 'stop'; at least one of each."
    )
    default_option: str | None = Field(
        None,
        description="Option id applied when nobody answers by the deadline.",
    )
    recommended_option: str | None = Field(None, description="Option id highlighted on the card. Default: none.")
    answer_timeout_seconds: int | None = Field(
        None,
        ge=APPROVAL_MIN_WAIT_SECONDS,
        description="Seconds allowed for an answer (default NOUS_DAG_APPROVAL_DEFAULT_WAIT_SECONDS).",
    )

    # Typed waits (type='wait' only): the condition the orchestrator polls.
    wait_for: WaitFor | None = Field(None, description="The typed condition a wait node polls.")

    @model_validator(mode="after")
    def _validate_approval_fields(self) -> DAGNodeSpec:
        approval_only = {
            "options": self.options,
            "default_option": self.default_option,
            "recommended_option": self.recommended_option,
            "answer_timeout_seconds": self.answer_timeout_seconds,
        }
        if self.type != DAGNodeType.approval:
            given = sorted(k for k, v in approval_only.items() if v)
            if given:
                raise ValueError(f"Node '{self.name}': {given} are allowed only on approval nodes")
            return self
        # dag_create passes every one of these as n.get(...), and LLM-authored
        # JSON routinely emits [] / "" / 0 for "none" — all falsy values count
        # as "not given"; a real value would be silently meaningless, so reject it.
        runs_nothing = {
            "tools": self.tools,
            "persona": self.persona,
            "frame_type": self.frame_type,
            "model": self.model,
            "timeout_seconds": self.timeout_seconds,
            "stall_timeout_seconds": self.stall_timeout_seconds,
            "completion_condition": self.completion_condition,
            "completion_check": self.completion_check,
            "completion_check_interval": self.completion_check_interval,
            "max_check_attempts": self.max_check_attempts,
            "parent_node": self.parent_node,
            "fix_actions": self.fix_actions,
        }
        given = sorted(k for k, v in runs_nothing.items() if v)
        if given:
            raise ValueError(f"Approval node '{self.name}' does not take {given}: it runs nothing")
        if not self.instructions.strip():
            raise ValueError(f"Approval node '{self.name}' needs the question in 'instructions'")
        if len(self.instructions) > APPROVAL_QUESTION_MAX_CHARS:
            raise ValueError(
                f"Approval node '{self.name}': the question is capped at {APPROVAL_QUESTION_MAX_CHARS} characters"
            )
        options = self.options or []
        if not 2 <= len(options) <= 4:
            raise ValueError(f"Approval node '{self.name}' needs 2-4 options")
        ids = [o.id for o in options]
        if len(set(ids)) != len(ids):
            raise ValueError(f"Approval node '{self.name}': option ids must be unique")
        if {o.outcome for o in options} != {"proceed", "stop"}:
            raise ValueError(f"Approval node '{self.name}' needs at least one 'proceed' and one 'stop' option")
        by_id = {o.id: o for o in options}
        if self.default_option not in by_id:
            raise ValueError(f"Approval node '{self.name}': default_option must name one of {ids}")
        # A 'proceed' default is allowed ONLY when the graph validator
        # confirms all downstream nodes are undoable AND the flag is on.
        # The per-node validator stores the outcome for the graph check.
        # (see validate_dag's _validate_proceed_defaults)
        if self.recommended_option is not None and self.recommended_option not in by_id:
            raise ValueError(f"Approval node '{self.name}': recommended_option must name one of {ids}")
        return self

    @model_validator(mode="after")
    def _validate_wait_fields(self) -> DAGNodeSpec:
        if self.type != DAGNodeType.wait:
            if self.wait_for is not None:
                raise ValueError(f"Node '{self.name}': wait_for is allowed only on wait nodes")
            return self
        # As for approval nodes, falsy values ([] / "" / 0) count as not given.
        runs_nothing = {
            "instructions": self.instructions.strip(),
            "tools": self.tools,
            "persona": self.persona,
            "frame_type": self.frame_type,
            "model": self.model,
            "completion_condition": self.completion_condition,
            "completion_check": self.completion_check,
            "stall_timeout_seconds": self.stall_timeout_seconds,
            "parent_node": self.parent_node,
            "fix_actions": self.fix_actions,
            "undoable": self.undoable,
        }
        given = sorted(k for k, v in runs_nothing.items() if v)
        if given:
            raise ValueError(
                f"Wait node '{self.name}' does not take {given}: it runs no model (put any note in description)"
            )
        if self.wait_for is None:
            raise ValueError(f"Wait node '{self.name}' needs wait_for, with kind 'job', 'pr' or 'file'")
        return self

    @model_validator(mode="after")
    def _validate_worker_options(self) -> DAGNodeSpec:
        self.persona = (self.persona or "").strip() or None
        if self.type != DAGNodeType.subtask and (self.persona is not None or self.only_tools is not None):
            raise ValueError(f"Node '{self.name}': persona and only_tools are allowed only on subtask nodes")
        return self


# ---------------------------------------------------------------------------
# DAG create request
# ---------------------------------------------------------------------------

MAX_NODES = 10
MAX_WAVES = 4  # waves 0-3
MAX_PARALLEL_PER_WAVE = 4


class DAGCreateRequest(BaseModel):
    """Request to create a new DAG execution."""

    name: str = Field(..., min_length=1, max_length=200, description="DAG name")
    description: str = Field("", description="DAG description")
    source: Literal["conversation", "critic", "heartbeat", "schedule"] = "conversation"
    original_request: str | None = Field(None, description="Original user request")
    token_budget: int | None = Field(None, gt=0, description="Token budget for the entire DAG")
    nodes: list[DAGNodeSpec] = Field(..., min_length=1, description="Nodes in the DAG")
    edges: list[DAGEdgeSpec] = Field(default_factory=list, description="Edges between nodes")
    # F064.2: per-DAG per-frame-type dispatch cap. None = no per-DAG cap
    # (operators may still set NOUS_DAG_GLOBAL_MAX_CONCURRENT_BY_FRAME).
    # Each value must be >= 1 — values < 1 would silently block the bucket.
    max_concurrent_by_frame_type: dict[str, int] | None = Field(
        None,
        description=(
            "Per-frame-type dispatch cap dict {frame_type: max_concurrent}. "
            "When NOUS_DAG_FRAME_CONCURRENCY_ENABLED=true, the orchestrator "
            "consults this dict (plus the env-var override) before launching "
            "a wave. Missing frames are uncapped; nodes with frame_type=None "
            "are bucketed under '_default'."
        ),
    )

    # F098: where dag_create was called from; routes the outcome to the
    # conversation's result inbox. None for scheduler/heartbeat DAGs.
    origin_channel: str | None = None
    origin_session_id: str | None = None
    # F101: the schedule whose run created the DAG (injected by ToolDispatcher on a
    # scheduled turn, never the model's), so it counts as that schedule's active run.
    schedule_id: UUID | None = None

    @model_validator(mode="after")
    def validate_dag(self) -> DAGCreateRequest:
        """Validate DAG structure: unique names, valid edges, no cycles, wave/parallel limits.

        F064.1 note: stall_timeout_seconds <= effective wall-clock timeout is
        enforced in DAGStore.create() (which has access to Settings and so
        can compare against the resolved default when timeout_seconds is
        omitted). The schema-level pure-data validator can't reach Settings
        without breaking layering — addressing codex P2 by relying on the
        store-level check exclusively avoids a half-enforcement that misses
        the default-applies case.
        """
        # F064.2: every per-frame cap must be a positive integer. A 0 would
        # silently block all DAGs of that frame — fail fast at construction.
        if self.max_concurrent_by_frame_type is not None:
            for frame, cap in self.max_concurrent_by_frame_type.items():
                if cap < 1:
                    raise ValueError(f"max_concurrent_by_frame_type['{frame}']={cap} is invalid; values must be >= 1")

        # F064.3: insert-time sanitize node names against the workspace
        # safety regex. Loaded lazily to keep schema → settings layering
        # one-directional (settings imports schemas, not the other way).
        try:
            from nous.config import Settings as _Settings
            from nous.config import shared_settings
            from nous.dag._workspace import sanitize_segment

            settings = shared_settings() or _Settings()
            if settings.dag_workspace_safety_enabled:
                for n in self.nodes:
                    sanitize_segment(n.name)  # raises on unsafe — surfaced to caller
        except ImportError:  # pragma: no cover — defensive
            pass

        # --- max nodes ---
        if len(self.nodes) > MAX_NODES:
            raise ValueError(f"DAG cannot have more than {MAX_NODES} nodes (got {len(self.nodes)})")

        # --- unique names ---
        names = [n.name for n in self.nodes]
        name_set = set(names)
        if len(name_set) != len(names):
            dupes = [n for n in names if names.count(n) > 1]
            raise ValueError(f"Duplicate node names: {set(dupes)}")

        # --- edge references exist ---
        for edge in self.edges:
            if edge.from_node not in name_set:
                raise ValueError(f"Edge references unknown node: '{edge.from_node}'")
            if edge.to_node not in name_set:
                raise ValueError(f"Edge references unknown node: '{edge.to_node}'")
            if edge.from_node == edge.to_node:
                raise ValueError(f"Self-loop detected on node: '{edge.from_node}'")

        # --- F066.1: fix-node structural constraints ---
        nodes_by_name: dict[str, DAGNodeSpec] = {n.name: n for n in self.nodes}
        fix_nodes = [n for n in self.nodes if n.type == DAGNodeType.fix]
        for fn in fix_nodes:
            # Fix node MUST declare parent_node + fix_actions.
            if not fn.parent_node:
                raise ValueError(f"Fix node '{fn.name}' must declare parent_node")
            if not fn.fix_actions:
                raise ValueError(f"Fix node '{fn.name}' must declare a non-empty fix_actions list")
            invalid = [a for a in fn.fix_actions if a not in _VALID_FIX_ACTIONS]
            if invalid:
                raise ValueError(
                    f"Fix node '{fn.name}' has invalid actions: {invalid}. Allowed: {sorted(_VALID_FIX_ACTIONS)}"
                )
            # parent_node must reference a real node in the DAG.
            if fn.parent_node not in name_set:
                raise ValueError(f"Fix node '{fn.name}' references unknown parent_node '{fn.parent_node}'")
            # No fix-of-fix.
            parent = nodes_by_name[fn.parent_node]
            if parent.type == DAGNodeType.fix:
                raise ValueError(f"Fix node '{fn.name}' has another fix node as parent — fix-of-fix is forbidden")

        # At most one fix child per parent (count on_failure edges per source).
        on_failure_count_by_parent: dict[str, int] = {}
        on_failure_inbound_by_fix: dict[str, int] = {}
        for edge in self.edges:
            if edge.edge_type == "on_failure":
                # The TARGET must be a fix node; the SOURCE is the parent.
                tgt = nodes_by_name.get(edge.to_node)
                src = nodes_by_name.get(edge.from_node)
                if tgt is None or tgt.type != DAGNodeType.fix:
                    raise ValueError(f"on_failure edge target '{edge.to_node}' must be a fix node")
                if src is None or src.type == DAGNodeType.fix:
                    raise ValueError(f"on_failure edge source '{edge.from_node}' cannot be another fix node")
                on_failure_count_by_parent[edge.from_node] = on_failure_count_by_parent.get(edge.from_node, 0) + 1
                on_failure_inbound_by_fix[edge.to_node] = on_failure_inbound_by_fix.get(edge.to_node, 0) + 1

        # Every fix node MUST have exactly one on_failure inbound edge,
        # AND that edge's source MUST equal fn.parent_node.
        # Build (fix_name → set of edge sources) so we can compare.
        on_failure_sources_by_fix: dict[str, list[str]] = {}
        for edge in self.edges:
            if edge.edge_type == "on_failure":
                on_failure_sources_by_fix.setdefault(edge.to_node, []).append(edge.from_node)

        for fn in fix_nodes:
            inbound = on_failure_inbound_by_fix.get(fn.name, 0)
            if inbound != 1:
                raise ValueError(f"Fix node '{fn.name}' must have exactly one on_failure inbound edge; found {inbound}")
            # Source of the on_failure edge MUST match parent_node, or
            # runtime lookup (by parent_node string) won't find this fix
            # when the cited edge's source fails (Codex round-2 P2).
            sources = on_failure_sources_by_fix.get(fn.name, [])
            if sources and sources[0] != fn.parent_node:
                raise ValueError(
                    f"Fix node '{fn.name}' parent_node='{fn.parent_node}' "
                    f"but its on_failure edge source is '{sources[0]}'. "
                    f"These must match — the runtime fix dispatcher keys "
                    f"by parent_node string."
                )
        # At most one fix child per parent.
        for parent_name, count in on_failure_count_by_parent.items():
            if count > 1:
                raise ValueError(f"Node '{parent_name}' has {count} fix children; at most one is allowed")

        # --- Harness Phase 3 §3.1: approval-node structure ---
        approval_names = {n.name for n in self.nodes if n.type == DAGNodeType.approval}
        if approval_names:
            gating = {e.from_node for e in self.edges if e.edge_type in PREDECESSOR_EDGE_TYPES}
            for name in sorted(approval_names - gating):
                raise ValueError(
                    f"Approval node '{name}' gates nothing: add a context_flow edge from it to the node it guards"
                )
            downstream = self._downstream_of(approval_names)
            for fn in fix_nodes:
                if fn.parent_node in approval_names:
                    raise ValueError(
                        f"Fix node '{fn.name}' cannot attach to approval node "
                        f"'{fn.parent_node}': a declined answer is an answer, not a "
                        "failure to repair"
                    )
                if fn.parent_node in downstream and "retry_with_amended_prompt" in (fn.fix_actions or []):
                    raise ValueError(
                        f"Fix node '{fn.name}' may not use retry_with_amended_prompt: "
                        f"'{fn.parent_node}' runs under an approval, and amending its "
                        "instructions would run text nobody approved (use retry_as_is)"
                    )

        # --- cycle detection + wave computation ---
        waves = self.compute_waves()

        # Fix nodes are left out of both limits: the orchestrator never
        # dispatches one by wave (_find_ready_nodes skips them), it runs one
        # only when its parent fails. Both problems are reported together,
        # one per line, so a caller can fix them in one attempt.
        counted = [w for name, w in waves.items() if nodes_by_name[name].type != DAGNodeType.fix]
        limit_problems: list[str] = []

        # --- max waves ---
        if counted:
            max_wave = max(counted)
            if max_wave >= MAX_WAVES:
                limit_problems.append(
                    f"DAG exceeds maximum {MAX_WAVES} waves (0-{MAX_WAVES - 1}), got wave {max_wave}; "
                    "merge sequential steps into one node or split the work into separate DAGs"
                )

        # --- max parallel per wave ---
        wave_counts: dict[int, int] = defaultdict(int)
        for w in counted:
            wave_counts[w] += 1
        for w, count in sorted(wave_counts.items()):
            if count > MAX_PARALLEL_PER_WAVE:
                limit_problems.append(
                    f"Wave {w} has {count} parallel nodes, max is {MAX_PARALLEL_PER_WAVE} (fix nodes are not "
                    "counted); merge nodes or move some behind a dependency edge"
                )
        if limit_problems:
            raise ValueError("\n".join(limit_problems))

        # --- Harness Phase 2.8: proceed-default requires all downstream undoable ---
        self._validate_proceed_defaults(nodes_by_name)

        return self

    def _validate_proceed_defaults(self, nodes_by_name: dict[str, DAGNodeSpec]) -> None:
        """A 'proceed' default on an approval node is allowed ONLY when
        ``NOUS_DAG_APPROVAL_PROCEED_DEFAULT_ENABLED`` is true and every
        downstream acting node is declared ``undoable``."""
        approvals_with_proceed_default: list[DAGNodeSpec] = []
        for n in self.nodes:
            if n.type != DAGNodeType.approval or not n.options or not n.default_option:
                continue
            by_id = {o.id: o for o in n.options}
            opt = by_id.get(n.default_option)
            if opt and opt.outcome == "proceed":
                approvals_with_proceed_default.append(n)

        if not approvals_with_proceed_default:
            return

        try:
            from nous.config import Settings as _Settings
            from nous.config import shared_settings

            settings = shared_settings() or _Settings()
            enabled = settings.dag_approval_proceed_default_enabled
        except ImportError:  # pragma: no cover
            enabled = False

        for appr in approvals_with_proceed_default:
            if not enabled:
                raise ValueError(
                    f"Approval node '{appr.name}': default_option must be a 'stop' option — "
                    "an unanswered card must never approve the action it guards "
                    "(set NOUS_DAG_APPROVAL_PROCEED_DEFAULT_ENABLED=true to allow "
                    "proceed-defaults when downstream nodes are undoable)"
                )
            downstream = self._downstream_of({appr.name})
            acting = [
                nodes_by_name[name]
                for name in downstream
                if name in nodes_by_name
                and nodes_by_name[name].type in (DAGNodeType.subtask, DAGNodeType.callback, DAGNodeType.check)
            ]
            # A check node never counts as undoable, whatever it declares:
            # it runs as a dynamic heartbeat check whose execution context
            # does not carry the node's undoable flag (so nothing enforces
            # it), and the only compensable call a check may make is a
            # heartbeat_check_manage disable (codex P1 on #652).
            non_undoable = [n.name for n in acting if not n.undoable or n.type == DAGNodeType.check]
            if non_undoable:
                raise ValueError(
                    f"Approval node '{appr.name}': default_option is a 'proceed' option, "
                    f"but downstream acting nodes {non_undoable} are not declared undoable "
                    "(check nodes can never be undoable)"
                )
            # A completion_check is a model-authored shell command the
            # orchestrator runs directly (create_subprocess_shell): it never
            # passes tool authorization or snapshot capture, so `undoable`
            # cannot cover it. Any downstream node carrying one is refused.
            shell_checked = sorted(
                name
                for name in downstream
                if name in nodes_by_name and (nodes_by_name[name].completion_check or "").strip()
            )
            if shell_checked:
                raise ValueError(
                    f"Approval node '{appr.name}': default_option is a 'proceed' option, "
                    f"but downstream nodes {shell_checked} declare a completion_check -- a shell "
                    "command run outside the undoable tool path, which cannot be reverted"
                )

    def _downstream_of(self, roots: set[str]) -> set[str]:
        """Every node reachable from ``roots`` along WAIT_EDGE_TYPES."""
        adj: dict[str, list[str]] = defaultdict(list)
        for e in self.edges:
            if e.edge_type in WAIT_EDGE_TYPES:
                adj[e.from_node].append(e.to_node)
        seen: set[str] = set()
        stack = list(roots)
        while stack:
            for child in adj[stack.pop()]:
                if child not in seen:
                    seen.add(child)
                    stack.append(child)
        return seen

    def compute_waves(self) -> dict[str, int]:
        """Topological sort to assign wave numbers to nodes.

        Returns a dict mapping node name -> wave number.
        Raises ValueError if the graph contains a cycle.
        """
        # Build adjacency and in-degree maps (dependency + context_flow edges)
        name_set = {n.name for n in self.nodes}
        adj: dict[str, list[str]] = {n.name: [] for n in self.nodes}
        in_degree: dict[str, int] = {n.name: 0 for n in self.nodes}

        for edge in self.edges:
            if edge.edge_type in PREDECESSOR_EDGE_TYPES:
                adj[edge.from_node].append(edge.to_node)
                in_degree[edge.to_node] += 1

        # Kahn's algorithm
        queue = [n for n in name_set if in_degree[n] == 0]
        waves: dict[str, int] = {}

        # Assign wave 0 to all nodes with no incoming dependency edges
        for n in queue:
            waves[n] = 0

        processed = 0
        while queue:
            next_queue: list[str] = []
            for node in queue:
                processed += 1
                for neighbor in adj[node]:
                    in_degree[neighbor] -= 1
                    if in_degree[neighbor] == 0:
                        waves[neighbor] = waves[node] + 1
                        next_queue.append(neighbor)
            queue = next_queue

        if processed != len(name_set):
            raise ValueError("DAG contains a cycle")

        return waves
