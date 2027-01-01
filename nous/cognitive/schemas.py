"""Pydantic DTOs for the Cognitive Layer inputs and outputs.

These models define the data contract between the Cognitive Layer
and its consumers (the Runtime in 005).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from nous.resource_link_privacy import diagnostic_copy

# Model context window sizes (tokens)
MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    "claude-sonnet-4-6": 1_000_000,
    "claude-opus-4-6": 1_000_000,
    "claude-sonnet-4-5": 200_000,
    "claude-opus-4-5": 200_000,
    "claude-haiku-4-5": 200_000,
    "claude-haiku-5-5": 1_000_000,
    # Each 1M (Claude models table, 2026-11). A key matches as a part of the model id, the longest first.
    "claude-opus-5": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-fable-5": 1_000_000,
    "claude-mythos-5": 1_000_000,
    "claude-opus-4-8": 1_000_000,
    "claude-opus-4-7": 1_000_000,
    "gpt-4o": 128_000,
    "gpt-4-turbo": 128_000,
}

COMPACTION_THRESHOLD_RATIO = 0.60
KEEP_RECENT_RATIO = 0.20

# F016 Phase 4: Per-tool decay profiles for content-type-aware pruning
TOOL_DECAY_PROFILES: dict[str, str] = {
    "read_file": "preserve",
    "list_files": "aggressive",
    "recall_deep": "aggressive",
    "bash": "standard",
    "box_run": "standard",
    "run_python": "standard",
    "web_search": "conservative",
    "web_fetch": "conservative",
}

# #179: tools whose oversized results may escalate to the 'bulk' decay
# profile. POSITIVE allowlist (codex round 12): only operation-shaped tools
# qualify — for retrieval tools (registered or future) re-running is cheap
# and benign, so the bulk do-NOT-re-run stub would be wrong; defaulting
# unknown tools to escalation mislabeled cache_retrieve/recall_deep/etc.
BULK_ESCALATION_TOOLS: frozenset[str] = frozenset({"bash", "box_run", "run_python"})

# Profile -> (soft_trim_age, metadata_degrade_age, hard_clear_age)
DECAY_PROFILE_AGES: dict[str, tuple[int, int, int]] = {
    "preserve": (8, 999, 20),     # Skip metadata degradation
    "aggressive": (2, 4, 8),
    "standard": (3, 8, 12),       # Default
    "conservative": (5, 10, 15),
    # #179: assigned dynamically by size, not by tool — a single oversized
    # result (e.g. one run_python holding a 350-call sweep) is one
    # un-prunable block under per-tool ages and triggers replay loops.
    "bulk": (1, 2, 4),
}

FRAME_TOOL_WINDOWS: dict[str, int] = {
    "debug": 4,
    "decision": 3,
    "task": 2,
    "question": 2,
    "conversation": 2,
    "creative": 1,
}


@dataclass
class SessionMetadata:
    """Tracks session-level signals for episode significance."""

    turn_count: int = 0
    tools_used: set[str] = field(default_factory=set)  # P2: set not list for O(1) lookup
    total_user_chars: int = 0
    total_assistant_chars: int = 0
    has_explicit_remember: bool = False
    transcript: list[str] = field(default_factory=list)
    # Tools that brought in outside content, in first-dispatch order, each once. Filled at dispatch
    # time (CognitiveLayer.note_tool_dispatch), only with NOUS_OUTSIDE_CONTENT_TAGGING_MODE not off.
    outside_tools: list[str] = field(default_factory=list)
    # A session-wide correction signal cannot identify which turn supplied the words.
    interactive_only: bool = False
    # A team's session (ExecutionContext.writes_no_memory): nothing is stored from it by itself.
    writes_no_memory: bool = False


class FrameType(StrEnum):
    TASK = "task"
    QUESTION = "question"
    DECISION = "decision"
    CREATIVE = "creative"
    CONVERSATION = "conversation"
    DEBUG = "debug"


class FrameSelection(BaseModel):
    """Result of frame selection."""

    frame_id: str
    frame_name: str
    confidence: float = Field(ge=0.0, le=1.0)
    match_method: str  # pattern | default | carried | referent | critic | direct
    description: str | None = None
    default_category: str | None = None
    default_stakes: str | None = None
    questions_to_ask: list[str] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CarriedFrame:
    """F110 v2: the frame a session carries into its next turn (the carry rule in FrameEngine.select).

    ``strength`` (3 after a keyword or critic selection, one less per inherited turn) sets the carry
    confidence, ``0.3 * strength``; at 0 the frame is spent and not carried. ``turns`` is the
    cognitive layer's bookkeeping; select() does not read it.
    """

    frame_id: str
    strength: int
    turns: int


class ContextBudget(BaseModel):
    """Token and turn budgets for context assembly.

    Token budgets (total, identity, … episodes): max estimated tokens per section.
    Turn budget (conversation_window): number of recent user turns checked for
    dedup so the context engine doesn't inject memories already visible in
    the conversation.
    """

    # -- Token budgets (estimated tokens per section) --
    total: int = 8000
    identity: int = 500
    user_profile: int = 200  # Tier 1: preference/person/rule facts (always loaded)
    censors: int = 300
    frame: int = 500
    working_memory: int = 700
    decisions: int = 2000
    facts: int = 1500
    procedures: int = 1500
    episodes: int = 1000
    # -- Turn budget (not tokens) --
    conversation_window: int = 5  # Recent user turns used for dedup

    @classmethod
    def for_frame(cls, frame_id: str, overrides: dict[str, int] | None = None) -> ContextBudget:
        """Return frame-adaptive budget with per-frame conversation windows (D7).

        Args:
            frame_id: The cognitive frame type.
            overrides: Optional dict of field overrides applied on top of
                per-frame defaults (e.g. from Settings.context_budget_overrides).
        """
        budgets = {
            "conversation": cls(total=3000, decisions=500, facts=500, procedures=0, episodes=600, conversation_window=3),
            "question": cls(total=6000, decisions=1000, facts=1500, procedures=500, episodes=500, conversation_window=5),
            "task": cls(total=8000, conversation_window=5),
            "decision": cls(total=12000, decisions=3000, facts=2000, procedures=2000, episodes=1000, conversation_window=8),
            "creative": cls(total=6000, censors=100, decisions=1000, facts=1500, procedures=500, episodes=500, conversation_window=4),
            "debug": cls(total=10000, decisions=1500, facts=1000, procedures=2500, episodes=1000, conversation_window=6),
        }
        budget = budgets.get(frame_id, cls())
        if overrides:
            budget.apply_overrides(overrides)
        return budget

    def apply_overrides(self, overrides: dict[str, int]) -> None:
        """Apply budget overrides with REPLACE semantics (F6).

        Each key in overrides maps to a field name on this model.
        Values replace (not add to) the current allocation.
        """
        for key, value in overrides.items():
            if hasattr(self, key):
                setattr(self, key, value)


class ContextSection(BaseModel):
    """A section of assembled context."""

    priority: int  # 1-8 (1=highest)
    label: str
    content: str
    token_estimate: int  # rough char/4 estimate
    tier: str = "dynamic"  # F036: "static", "semi_stable", or "dynamic"


class BuildResult(BaseModel):
    """Output of ContextEngine.build() — system prompt + recalled IDs (F1)."""

    system_prompt: str
    sections: list[ContextSection] = Field(default_factory=list)
    shown_facts: list[tuple[str, str, bool]] = Field(default_factory=list, exclude=True, repr=False)
    recalled_ids: dict[str, list[str]] = Field(default_factory=dict)
    recalled_content_map: dict[str, str] = Field(default_factory=dict)
    recalled_score_map: dict[str, float] = Field(default_factory=dict)
    sections_by_tier: dict[str, str] = Field(default_factory=dict)  # F036: tier -> joined text
    # F119 PR 3: what the Entity Profiles leg matched and showed (or would have shown, in trace mode): keys and
    # numbers only. None when the leg did not run (off, a turn not marked for it, or a turn that recalls no facts).
    entity_profiles: dict | None = None
    # F091: the finalized-but-uncommitted retrieval trace. `rendered` means
    # "reached the model", and whether it did is not known until AFTER build —
    # a pre-turn censor block discards the prompt entirely. pre_turn commits
    # this only once the prompt is actually going to be used, so a blocked turn
    # cannot claim a delivery it never made. Excluded from serialization.
    retrieval_trace: Any = Field(default=None, exclude=True, repr=False)

    def fixed_rules(self) -> tuple[str, ...]:
        """Select at the source. Even the static cache tier can contain learned procedure descriptions."""
        trusted = {
            "Identity",
            "Context Safety",
            "Recall Before Clarifying",
            "Tools Outrank Memory",
            "Procedure Awareness",
        }
        return tuple(
            f"## {s.label}\n\n{s.content}"
            for s in sorted(self.sections, key=lambda section: section.priority)
            if s.tier == "static" and s.label in trusted
        )


class TurnContext(BaseModel):
    """Output of pre_turn -- everything the agent needs."""

    system_prompt: str
    frame: FrameSelection
    fixed_rules: tuple[str, ...] = Field(default=(), exclude=True, repr=False)
    decision_id: str | None = None  # Set if frame is 'decision' or 'task'
    active_censors: list[str] = Field(default_factory=list)
    censor_blocked: bool = False  # F078: set if an `abort` censor matched user input (hard cut)
    censor_block_reason: str | None = None  # Reason for the abort
    # F078: set when a `refuse`-tier censor matched. The LLM still runs, but
    # runner strips the state-modifying tool denylist for the turn (R6).
    refuse_active: bool = False
    context_token_estimate: int = 0
    recalled_decision_ids: list[str] = Field(default_factory=list)
    shown_facts: list[tuple[str, str, bool]] = Field(default_factory=list, exclude=True, repr=False)
    recalled_fact_ids: list[str] = Field(default_factory=list)
    recalled_procedure_ids: list[str] = Field(default_factory=list)
    recalled_episode_ids: list[str] = Field(default_factory=list)
    recalled_content_map: dict[str, str] = Field(default_factory=dict)
    recalled_score_map: dict[str, float] = Field(default_factory=dict)
    diagnostic_nudges: str = ""  # F024: Critic diagnostic observations
    censor_injected_context: dict[str, str] = Field(default_factory=dict)  # F031: censor_id -> action results
    sections_by_tier: dict[str, str] = Field(default_factory=dict)  # F036: tier -> joined text
    # F108: the data of this turn's critic_classified event (the turn record keeps a copy); None when no critic ran.
    critic_verdict: dict | None = None
    # F110: the critic's recommended frame as a label for the turn log: a frame id the critic was offered, "unknown"
    # for anything else (the verdict's critic_frame is the critic model's own text); None when no critic ran or its
    # model gave no frame (CriticResult.from_model False: the recommendation is the heuristic's frame).
    critic_frame: str | None = None
    # F119 PR 3: the build's Entity Profiles record (BuildResult.entity_profiles); the turn log keeps it in
    # memory_context. None when the leg did not run.
    entity_profiles: dict | None = None
    # F108: the turn's F035 trace id, minted by pre_turn with the bus's id generator. post_turn makes it the root
    # turn_completed event's event_id and trace_id, and the runner puts it on each of the turn's model-call rows.
    trace_id: str | None = None
    interactive: bool = False
    # A team's turn (ExecutionContext.writes_no_memory): nothing is stored from it by itself.
    writes_no_memory: bool = False
    # The turn shows the text of a run that opened unverified mail (job_runs.MAIL_KEY), or one whose mark cannot be
    # read: the runner holds it as after a mail read (ExecutionContext.read_mail_report).
    reads_mail_report: bool = Field(default=False, exclude=True)


class ToolResult(BaseModel):
    """Representation of a tool call result for post_turn."""

    tool_name: str
    arguments: dict = Field(default_factory=dict)
    result: str | None = None
    error: str | None = None
    duration_ms: int | None = None

    @field_validator("arguments", "result", "error", mode="before")
    @classmethod
    def _diagnostic_copy(cls, value: Any) -> Any:
        return diagnostic_copy(value)


class TurnResult(BaseModel):
    """Input to post_turn -- what happened during the turn."""

    response_text: str  # the text after the last tool: what the checks judge and a decision is described by
    full_reply: str | None = None  # all text the reader saw, for the transcript; None: response_text is all there is
    tool_results: list[ToolResult] = Field(default_factory=list)
    error: str | None = None
    duration_ms: int | None = None
    thinking_blocks: list[str] = Field(default_factory=list)
    model: str | None = None


class Assessment(BaseModel):
    """Monitor engine output."""

    decision_id: str | None = None
    intended: str | None = None
    actual: str
    surprise_level: float = Field(ge=0.0, le=1.0, default=0.0)
    facts_extracted: int = 0
    episode_recorded: bool = False
