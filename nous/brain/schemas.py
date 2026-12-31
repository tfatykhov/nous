"""Pydantic DTOs for all Brain inputs and outputs.

These models define the public contract for the Brain module.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, PrivateAttr, model_validator

# Type aliases using Literal for compile-time validation
CategoryType = Literal["architecture", "process", "tooling", "security", "integration"]
StakesType = Literal["low", "medium", "high", "critical"]
OutcomeType = Literal["pending", "success", "partial", "failure", "noise", "superseded"]
# The outcomes that grade a prediction: exactly the Brier/ECE denominator in
# calibration.py. Every other resolved outcome is a non-prediction (a sweep
# artifact or a replaced decision) and is excluded from calibration.
GRADED_OUTCOMES: tuple[str, ...] = ("success", "partial", "failure")
NON_PREDICTION_OUTCOMES: tuple[str, ...] = ("noise", "superseded")
RelationType = Literal[
    "supports", "contradicts", "supersedes", "related_to", "caused_by",
    "informed_by", "evidence_for", "discussed_in", "extracted_from",
    # F070 (2026-05-25): chunk graph edges
    "part_of", "summarized_by",
]
NodeType = Literal["decision", "fact", "episode", "procedure", "chunk"]
ReasonType = Literal[
    "analysis",
    "pattern",
    "empirical",
    "authority",
    "intuition",
    "analogy",
    "elimination",
    "constraint",
]


class ReasonInput(BaseModel):
    """A single reason supporting a decision."""

    type: ReasonType
    text: str


class RecordInput(BaseModel):
    """Input for brain.record()."""

    _basis_ids: list[UUID] = PrivateAttr(default_factory=list)

    description: str
    confidence: float = Field(ge=0.0, le=1.0)
    category: CategoryType
    stakes: StakesType
    context: str | None = None
    pattern: str | None = None
    tags: list[str] = []
    reasons: list[ReasonInput] = []
    session_id: str | None = None
    model: str | None = None


class ReviewInput(BaseModel):
    """Input for brain.review(). Validates outcome to prevent opaque DB errors.

    ``noise`` and ``superseded`` are non-prediction resolutions (a sweep artifact
    and a replaced decision, respectively). They are excluded from the
    Brier/ECE denominator in ``calibration.py``. ``pending`` is intentionally
    not accepted: review() resolves a decision, it does not un-resolve one.
    """

    outcome: Literal["success", "partial", "failure", "noise", "superseded"]
    result: str | None = None
    reviewer: str | None = None
    superseded_by: UUID | None = None

    @model_validator(mode="after")
    def _require_lineage_on_supersession(self) -> "ReviewInput":
        """A supersession without its successor is an orphan.

        codex #577 r2: enforcing this in the tool wrapper alone left the REST
        `review_decision` endpoint (which never even read `superseded_by`) and
        any future caller free to mint `outcome='superseded'` +
        `superseded_by=NULL` rows — 9 of 24 such rows in prod, and the reason
        the reported "superseded decisions outrank the current one" bug could
        not be fixed by lineage. Every entry point shares this choke point.
        """
        if self.outcome == "superseded" and self.superseded_by is None:
            raise ValueError(
                "superseded_by is required when outcome='superseded' — pass the "
                "UUID of the decision that replaces this one"
            )
        return self


class BridgeInfo(BaseModel):
    """Structure + function bridge definition for a decision."""

    structure: str | None = None
    function: str | None = None


class ThoughtInfo(BaseModel):
    """A deliberation thought attached to a decision."""

    id: UUID
    text: str
    created_at: datetime


class BasisChange(BaseModel):
    old_fact: str
    new_fact: str | None


class DecisionSummary(BaseModel):
    """Lightweight decision returned from queries."""

    id: UUID
    description: str
    confidence: float  # F058-calibrated
    confidence_raw: float | None = None  # As the agent stated it; None pre-F058
    category: CategoryType
    stakes: StakesType
    outcome: OutcomeType
    pattern: str | None = None
    tags: list[str] = []
    score: float | None = None  # Relevance score from search
    reviewed_at: datetime | None = None
    superseded_by: UUID | None = None
    basis_changes: list[BasisChange] = Field(default_factory=list)
    created_at: datetime


class DecisionDetail(BaseModel):
    """Full decision with all relations."""

    _basis_count: int = PrivateAttr(default=0)

    id: UUID
    agent_id: str
    description: str
    context: str | None = None
    pattern: str | None = None
    confidence: float
    category: CategoryType
    stakes: StakesType
    quality_score: float | None = None
    outcome: OutcomeType
    outcome_result: str | None = None
    reviewed_at: datetime | None = None
    reviewer: str | None = None
    superseded_by: UUID | None = None
    basis_changes: list[BasisChange] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    tags: list[str] = []
    reasons: list[ReasonInput] = []
    bridge: BridgeInfo | None = None
    thoughts: list[ThoughtInfo] = []


class GuardrailResult(BaseModel):
    """Result of guardrail check."""

    allowed: bool
    blocked_by: list[str] = []  # Names of blocking guardrails
    warnings: list[str] = []  # Names of warning guardrails


class CalibrationReport(BaseModel):
    """Calibration metrics."""

    total_decisions: int
    reviewed_decisions: int
    brier_score: float | None = None
    accuracy: float | None = None
    confidence_mean: float | None = None
    confidence_stddev: float | None = None
    model_stats: dict = {}
    category_stats: dict = {}  # {category: {count, accuracy, brier}}
    reason_type_stats: dict = {}  # {type: {count, brier}}


class GraphEdgeInfo(BaseModel):
    """A graph edge between two nodes (decisions, facts, episodes, procedures)."""

    source_id: UUID
    target_id: UUID
    source_type: str = "decision"
    target_type: str = "decision"
    relation: RelationType
    weight: float
    auto_linked: bool


class NeighborResult(BaseModel):
    """A graph neighbor with edge metadata."""

    id: UUID
    node_type: str
    description: str
    score: float | None = None
    edge_relation: str
    edge_weight: float
    created_at: datetime
    # F065: provenance tier of the edge connecting this neighbor.
    # Default 'heuristic' (fail-open) for any synthetic NeighborResult
    # constructed outside _neighbors (e.g. spreading-activation rows)
    # or for rows that somehow slip through the migration with NULL.
    extraction_method: str = "heuristic"
    # Retrieval score of the SEED this neighbor was expanded from (Path A
    # graph-neighbor scoring fix). Set by run_recall_pipeline when the
    # neighbor is collected (Stage 2b since Path A; Stage 2 decision
    # expansion and Stage 4 1-hop since plan 1.2); consumed by the pipeline
    # converters via _score_memory_neighbor when
    # graph_neighbor_seed_score_enabled. Spreading-activation rows keep None
    # BY DESIGN — their activation already composes the seed score per hop.
    seed_score: float | None = None
    # F106: the Path A associative query gate's multiplier on this neighbour's
    # score, set in Stage 2b only for a neighbour reached through an associative
    # edge while the gate is on. None means ungated (neutral);
    # _score_memory_neighbor multiplies by it.
    query_gate_factor: float | None = None
