"""SQLAlchemy ORM models for all 20 Nous tables across 3 schemas."""

import uuid
from datetime import date, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    REAL,
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    FetchedValue,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Single declarative base for all schemas."""

    pass


# =============================================================================
# NOUS_SYSTEM SCHEMA
# =============================================================================


class PeerSettings(Base):
    __tablename__ = "member_sharing"  # Migration 176. Existing installations retain the original table name.
    __table_args__ = {"schema": "nous_system"}

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    pending: Mapped[dict] = mapped_column(JSONB, default=dict)
    paused: Mapped[bool] = mapped_column(Boolean, server_default="false")


class Peer(Base):
    """A direct, individually revocable connection. Keep its history after disconnect."""
    __tablename__ = "peers"
    __table_args__ = {"schema": "nous_system"}

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text)
    invited: Mapped[bool] = mapped_column(Boolean)
    version: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(Text, default="connected")
    incoming: Mapped[bytes | None] = mapped_column(LargeBinary)
    key_id: Mapped[str | None] = mapped_column(Text)
    nonce: Mapped[bytes | None] = mapped_column(LargeBinary)
    sealed: Mapped[bytes | None] = mapped_column(LargeBinary)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sent: Mapped[int] = mapped_column(Integer, default=0)
    received: Mapped[int] = mapped_column(Integer, default=0)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int] = mapped_column(Integer, default=0)
    notice: Mapped[str] = mapped_column(Text, default="")


class PeerEvent(Base):
    """One ordered outbox entry or inbound receipt. A topic may span several direct connections."""
    __tablename__ = "peer_events"
    __table_args__ = (
        ForeignKeyConstraint(["agent_id", "peer_id"], ["nous_system.peers.agent_id", "nous_system.peers.id"]),
        UniqueConstraint("agent_id", "peer_id", "outgoing", "seq"),
        Index("ix_peer_history", "agent_id", "peer_id", "created"),
        {"schema": "nous_system"},
    )

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    peer_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    outgoing: Mapped[bool] = mapped_column(Boolean)
    seq: Mapped[int | None] = mapped_column(Integer)
    digest: Mapped[bytes | None] = mapped_column(LargeBinary)
    topic: Mapped[uuid.UUID] = mapped_column(UUID)
    kind: Mapped[str] = mapped_column(Text)
    target: Mapped[uuid.UUID | None] = mapped_column(UUID)
    body: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    remembered: Mapped[bool] = mapped_column(Boolean, default=False)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    context: Mapped[dict] = mapped_column(JSONB, default=dict)


class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = {"schema": "nous_system"}

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    active: Mapped[bool | None] = mapped_column(Boolean, server_default="true")
    is_initiated: Mapped[bool | None] = mapped_column(Boolean, server_default="false")
    last_active: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    frames: Mapped[list["Frame"]] = relationship(back_populates="agent")


class AgentIdentity(Base):
    __tablename__ = "agent_identity"
    __table_args__ = {"schema": "nous_system"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), ForeignKey("nous_system.agents.id"), nullable=False)
    section: Mapped[str] = mapped_column(String(50), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_by: Mapped[str | None] = mapped_column(String(50))
    previous_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("nous_system.agent_identity.id"))


class Frame(Base):
    __tablename__ = "frames"
    __table_args__ = {"schema": "nous_system"}

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    agent_id: Mapped[str | None] = mapped_column(String(100), ForeignKey("nous_system.agents.id"))
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    activation_patterns = mapped_column(ARRAY(Text), nullable=True)
    default_category: Mapped[str | None] = mapped_column(String(50))
    default_stakes: Mapped[str | None] = mapped_column(String(20))
    questions_to_ask = mapped_column(ARRAY(Text), nullable=True)
    agencies_to_activate = mapped_column(ARRAY(Text), nullable=True)
    suppressed_frames = mapped_column(ARRAY(Text), nullable=True)
    frame_censors = mapped_column(ARRAY(Text), nullable=True)
    usage_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    last_used: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool | None] = mapped_column(Boolean, server_default="true")
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    agent: Mapped["Agent | None"] = relationship(back_populates="frames")


class Event(Base):
    __tablename__ = "events"
    __table_args__ = {"schema": "nous_system"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(100))
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # F035.2: Causal chain tracing
    event_id: Mapped[str | None] = mapped_column(String(12), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(12), nullable=True, index=True)
    caused_by: Mapped[str | None] = mapped_column(String(12), nullable=True)


class ConsolidationCycle(Base):
    """F035.6: one envelope row per sleep/consolidation cycle."""

    __tablename__ = "consolidation_cycles"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'completed', 'failed')",
            name="ck_consolidation_cycles_status",
        ),
        {"schema": "nous_system"},
    )

    cycle_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    trace_id: Mapped[str | None] = mapped_column(String(12))
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="running")
    phases_run = mapped_column(ARRAY(Text), nullable=True)
    totals: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")


class ConsolidationAction(Base):
    """F035.6: per-mutation changelog row, grouped by ``cycle_id``."""

    __tablename__ = "consolidation_actions"
    __table_args__ = {"schema": "nous_system"}

    action_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    # Nullable: orphan rows survive an envelope-write failure (recoverable by trace_id).
    cycle_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("nous_system.consolidation_cycles.cycle_id", ondelete="SET NULL"),
        nullable=True,
    )
    trace_id: Mapped[str | None] = mapped_column(String(12))
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    phase: Mapped[str] = mapped_column(Text, nullable=False)
    op: Mapped[str] = mapped_column(Text, nullable=False)
    target_ids = mapped_column(ARRAY(UUID(as_uuid=True)), nullable=True)
    before: Mapped[dict | list | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict | list | None] = mapped_column(JSONB, nullable=True)
    rationale: Mapped[str | None] = mapped_column(Text)
    # Monotonic per-cycle recording order; created_at alone ties on batch inserts.
    seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# =============================================================================
# BRAIN SCHEMA
# =============================================================================


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (
        CheckConstraint(
            "category IN ('architecture', 'process', 'tooling', 'security', 'integration')",
            name="ck_decisions_category",
        ),
        CheckConstraint(
            "stakes IN ('low', 'medium', 'high', 'critical')",
            name="ck_decisions_stakes",
        ),
        CheckConstraint(
            "outcome IN ('pending', 'success', 'partial', 'failure', 'noise', 'superseded')",
            name="ck_decisions_outcome",
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    context: Mapped[str | None] = mapped_column(Text)
    pattern: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    model: Mapped[str | None] = mapped_column(Text)
    # F058: pre-calibration confidence as recorded by the agent.
    # `confidence` (above) holds the calibrated value used by all gates;
    # `confidence_raw` preserves the original for calibration eval.
    confidence_raw: Mapped[float | None] = mapped_column(Float, nullable=True)
    # F058 retirement: the factor actually applied to produce `confidence`,
    # and when. Without these the calibration probe has to infer the factor
    # from the confidence/confidence_raw ratio, which no timestamp column can
    # disambiguate once _update starts rescaling historical rows.
    calibration_factor: Mapped[float | None] = mapped_column(Float, nullable=True)
    calibration_applied_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    category: Mapped[str] = mapped_column(String(50), nullable=False)
    stakes: Mapped[str] = mapped_column(String(20), nullable=False)
    quality_score: Mapped[float | None] = mapped_column(Float)
    outcome: Mapped[str | None] = mapped_column(String(20), server_default="pending")
    outcome_result: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # id of the decision that replaced this one when outcome='superseded'
    # (lineage marker, not a graph edge). NULL for every other outcome.
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brain.decisions.id"), nullable=True
    )
    session_id: Mapped[str | None] = mapped_column(String(100))
    reviewer: Mapped[str | None] = mapped_column(String(50))
    embedding = mapped_column(Vector(1536), nullable=True)
    embedding_b = mapped_column(Vector(1536), nullable=True)
    # search_tsv is GENERATED ALWAYS — do not map, read-only DB-side
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    tags: Mapped[list["DecisionTag"]] = relationship(back_populates="decision", cascade="all, delete-orphan")
    reasons: Mapped[list["DecisionReason"]] = relationship(back_populates="decision", cascade="all, delete-orphan")
    bridge: Mapped["DecisionBridge | None"] = relationship(
        back_populates="decision", cascade="all, delete-orphan", uselist=False
    )
    thoughts: Mapped[list["Thought"]] = relationship(back_populates="decision", cascade="all, delete-orphan")


class DecisionTag(Base):
    __tablename__ = "decision_tags"
    __table_args__ = {"schema": "brain"}

    decision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("brain.decisions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tag: Mapped[str] = mapped_column(String(100), primary_key=True)

    # Relationships
    decision: Mapped["Decision"] = relationship(back_populates="tags")


class DecisionReason(Base):
    __tablename__ = "decision_reasons"
    __table_args__ = (
        CheckConstraint(
            "type IN ('analysis', 'pattern', 'empirical', 'authority',"
            " 'intuition', 'analogy', 'elimination', 'constraint')",
            name="ck_reasons_type",
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    decision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("brain.decisions.id", ondelete="CASCADE"),
        nullable=False,
    )
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    decision: Mapped["Decision"] = relationship(back_populates="reasons")


class DecisionBridge(Base):
    __tablename__ = "decision_bridge"
    __table_args__ = {"schema": "brain"}

    decision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("brain.decisions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    structure: Mapped[str | None] = mapped_column(Text)
    function: Mapped[str | None] = mapped_column(Text)

    # Relationships
    decision: Mapped["Decision"] = relationship(back_populates="bridge")


class Thought(Base):
    __tablename__ = "thoughts"
    __table_args__ = {"schema": "brain"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    decision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("brain.decisions.id", ondelete="CASCADE"),
        nullable=False,
    )
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    decision: Mapped["Decision"] = relationship(back_populates="thoughts")


class GraphEdge(Base):
    __tablename__ = "graph_edges"
    __table_args__ = (
        UniqueConstraint("source_id", "target_id", "relation", name="uq_edges_src_tgt_rel"),
        CheckConstraint(
            "relation IN ('supports', 'contradicts', 'supersedes', 'related_to', 'caused_by', "
            "'informed_by', 'evidence_for', 'discussed_in', 'extracted_from', "
            "'part_of', 'summarized_by', "             # F070 catch-up (migration 051)
            "'happened_before', "                       # F075 (migration 053)
            "'co_occurred', "                           # Gap-1 formation (migration 055)
            "'refines')",                               # F027 REFINEMENT (migration 095)
            name="ck_edges_relation",
        ),
        CheckConstraint(
            "source_type IN ('decision', 'fact', 'episode', 'procedure', 'chunk')",  # F070 catch-up
            name="ck_edges_source_type",
        ),
        CheckConstraint(
            "target_type IN ('decision', 'fact', 'episode', 'procedure', 'chunk')",  # F070 catch-up
            name="ck_edges_target_type",
        ),
        # F065: provenance tier — see edge_provenance.classify().
        # 'co_mention' added by F076 (migration 054); 'co_occurrence' by Gap-1 formation
        # (migration 055); keep in sync so schemas built from this metadata accept them.
        CheckConstraint(
            "extraction_method IN ('deterministic', 'heuristic', 'inferred', 'co_mention', 'co_occurrence')",
            name="ck_edges_extraction_method",
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False, server_default="decision")
    target_type: Mapped[str] = mapped_column(String(20), nullable=False, server_default="decision")
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    relation: Mapped[str] = mapped_column(String(50), nullable=False)
    weight: Mapped[float | None] = mapped_column(Float, server_default="1.0")
    auto_linked: Mapped[bool | None] = mapped_column(Boolean, server_default="false")
    # F065: provenance tier; default 'heuristic' so direct constructions
    # that forget to pass it still get a safe value at the DB level. The
    # writer plumbing (edge_provenance.classify) sets this explicitly at
    # every write site; the DB default is defense in depth. We set both
    # `default` (client-side, applied by SQLAlchemy on flush when omitted)
    # and `server_default` (DB-level, applied when raw SQL inserts omit
    # the column) so the default applies regardless of insert path.
    extraction_method: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="heuristic",
        server_default="heuristic",
    )
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # F044 tinyHippo-Lite v1 — STC state machine (migration 061). Defaults keep
    # feature-off bit-identical: every edge is a 'tagged'/ltp_count=0 no-op until
    # the (flag-gated) reinforcement hooks start counting re-derivations.
    consolidation_state: Mapped[str] = mapped_column(
        String, nullable=False, default="tagged", server_default="tagged"
    )
    ltp_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_ltp_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class GraphHubSnapshot(Base):
    """F065: rank/degree snapshots for session-start hub-shift detection.

    Lives in brain schema with no FTS / vector index — rows must never
    appear as candidates in recall_deep (pollute the retrieval corpus).
    """

    __tablename__ = "graph_hub_snapshots"
    __table_args__ = (
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    node_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    node_type: Mapped[str] = mapped_column(String(20), nullable=False)
    degree: Mapped[int] = mapped_column(Integer, nullable=False)
    rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Guardrail(Base):
    __tablename__ = "guardrails"
    __table_args__ = (
        UniqueConstraint("agent_id", "name", name="uq_guardrails_agent_name"),
        CheckConstraint(
            "severity IN ('warn', 'block', 'absolute')",
            name="ck_guardrails_severity",
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    condition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, server_default="warn")
    priority: Mapped[int | None] = mapped_column(Integer, server_default="100")
    activation_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    last_activated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool | None] = mapped_column(Boolean, server_default="true")
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CalibrationSnapshot(Base):
    __tablename__ = "calibration_snapshots"
    __table_args__ = {"schema": "brain"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    total_decisions: Mapped[int | None] = mapped_column(Integer)
    reviewed_decisions: Mapped[int | None] = mapped_column(Integer)
    brier_score: Mapped[float | None] = mapped_column(Float)
    accuracy: Mapped[float | None] = mapped_column(Float)
    confidence_mean: Mapped[float | None] = mapped_column(Float)
    confidence_stddev: Mapped[float | None] = mapped_column(Float)
    category_stats: Mapped[dict | None] = mapped_column(JSONB)
    reason_stats: Mapped[dict | None] = mapped_column(JSONB)
    snapshot_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Intention(Base):
    """F099: why a piece of background work was spawned (one row per spawn).

    Written by the store that creates the work row, in the same transaction.
    A root has ``root_id == id``; ``root_cancelled_at`` / ``root_expired_at``
    live on root rows only and are what "the root is open" means.
    """

    __tablename__ = "intentions"
    __table_args__ = (
        UniqueConstraint("agent_id", "source_kind", "source_id", name="uq_intentions_source"),
        CheckConstraint("source_kind IN ('subtask', 'dag', 'schedule', 'review')", name="chk_intentions_source_kind"),
        CheckConstraint(
            "wake_policy IN ('continue', 'remember', 'report', 'none', 'container')",
            name="chk_intentions_wake_policy",
        ),
        CheckConstraint("authority IN ('owner', 'internal_only')", name="chk_intentions_authority"),
        CheckConstraint(
            "state IN ('pending', 'result_ready', 'deciding', 'awaiting_owner', 'closed', 'cancelled', 'expired')",
            name="chk_intentions_state",
        ),
        CheckConstraint(
            "close_reason IS NULL OR close_reason IN "
            "('resolved', 'legacy', 'delivered', 'cancelled', 'expired', 'fallback_report', 'failed_report')",
            name="chk_intentions_close_reason",
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    root_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.intentions.id"), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.intentions.id"))
    depth: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    source_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    source_id: Mapped[str] = mapped_column(Text, nullable=False)
    intent: Mapped[str] = mapped_column(Text, nullable=False)
    origin_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    origin_session_id: Mapped[str | None] = mapped_column(Text)
    origin_channel: Mapped[str | None] = mapped_column(Text)
    origin_decision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    wake_policy: Mapped[str] = mapped_column(String(20), nullable=False)
    authority: Mapped[str] = mapped_column(String(20), nullable=False, default="owner", server_default="owner")
    expected_result: Mapped[str | None] = mapped_column(Text)
    assumptions: Mapped[list | None] = mapped_column(JSONB)
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default="pending")
    close_reason: Mapped[str | None] = mapped_column(String(20))
    root_cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    root_expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # F099 2e (migration 085): tokens (in + out) that failed attempts of a claim spent, on the claim's deepest
    # intention. A retried attempt writes no arrival row, so this is where its cost is kept.
    failed_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    result_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class IntentionArrival(Base):
    """F099 Phase 2: one arrival decision of a root's continuation.

    One row per claim, in order (``n``). ``intention_ids`` lists every intention
    the claim took (one arrival consumes a batch). Written by the runner in
    Phase 2c, in the fenced commit. ``progress_claimed`` is the model's claim,
    ``progress`` the verified value.
    """

    __tablename__ = "intention_arrivals"
    __table_args__ = (
        UniqueConstraint("agent_id", "root_id", "n", name="uq_intention_arrivals_root_n"),
        CheckConstraint(
            "decision IS NULL OR decision IN ('continue', 'revise', 'drop', 'report', 'ask')",
            name="chk_intention_arrivals_decision",
        ),
        CheckConstraint(
            "outcome IN ('resolved', 'fallback_report', 'failed_report')", name="chk_intention_arrivals_outcome"
        ),
        CheckConstraint(
            "gate_reason IS NULL OR gate_reason IN ('cancelled', 'expired', 'past_deadline', 'budget_turns', "
            "'budget_tokens', 'budget_stall', 'limit_depth', 'limit_spawns', 'plan_resolved')",
            name="chk_intention_arrivals_gate_reason",
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    root_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.intentions.id"), nullable=False)
    n: Mapped[int] = mapped_column(Integer, nullable=False)
    intention_ids: Mapped[list] = mapped_column(ARRAY(UUID(as_uuid=True)), nullable=False)
    inbox_ids: Mapped[list] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, default=list, server_default="{}"
    )
    report_ids: Mapped[list] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, default=list, server_default="{}"
    )
    claim_token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    decision: Mapped[str | None] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(Text)
    progress_claimed: Mapped[bool | None] = mapped_column(Boolean)
    progress: Mapped[bool | None] = mapped_column(Boolean)
    confidence: Mapped[float | None] = mapped_column(Float)
    gate_reason: Mapped[str | None] = mapped_column(String(40))
    # False: waiting tasks started by themselves in this turn and the coordinator gave out none (migration 142).
    planning: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    decision_record_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class IntentionProposal(Base):
    """F099 Phase 2: an action the continuation may not take itself, staged for the owner.

    ``staged`` until the arrival's fenced commit makes it ``pending`` (Phase
    2d); the default at the deadline is a reject.
    """

    __tablename__ = "intention_proposals"
    __table_args__ = (
        CheckConstraint(
            "state IN ('staged', 'pending', 'approved', 'executing', 'rejected', 'expired', 'executed', "
            "'failed', 'cancelled')",
            name="chk_intention_proposals_state",
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    intention_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brain.intentions.id"), nullable=False
    )
    root_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.intentions.id"), nullable=False)
    arrival_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.intention_arrivals.id"))
    tool: Mapped[str] = mapped_column(String(100), nullable=False)
    arguments: Mapped[dict] = mapped_column(JSONB, nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    repeat_of: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    blocked_subtask_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="staged", server_default="staged")
    claim_token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ledger_key: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(Text)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Goal(Base):
    """F114: a goal worked on in background sessions (migration 113).

    Every state change is a targeted UPDATE guarded by the expected state (``nous/goals/store.py``), never a save
    of the whole row. ``short_id`` is assigned by the database (``G-0007``). The migration's length and JSON-shape
    CHECKs are not repeated here: the SQLite test schema cannot create them.
    """

    __tablename__ = "goals"
    __table_args__ = (
        Index("uq_goals_id_agent", "id", "agent_id", unique=True),  # migration 150: the review records' owner key
        CheckConstraint("preset IN ('small', 'medium', 'large', 'custom')", name="goals_preset_check"),
        CheckConstraint("total_budget BETWEEN 1 AND 1000000000", name="goals_total_budget_check"),
        CheckConstraint("day_budget > 0", name="goals_day_budget_check"),
        CheckConstraint("deadline_days BETWEEN 1 AND 90", name="goals_deadline_days_check"),
        CheckConstraint("sandbox_net IN ('open', 'allowlist', 'off')", name="goals_sandbox_net_check"),
        CheckConstraint("sessions_per_day BETWEEN 1 AND 24", name="goals_sessions_per_day_check"),
        CheckConstraint("min_interval_seconds >= 60", name="goals_min_interval_seconds_check"),
        CheckConstraint("jobs_per_day BETWEEN 0 AND 20", name="goals_jobs_per_day_check"),
        CheckConstraint("stall_limit BETWEEN 1 AND 10", name="goals_stall_limit_check"),
        CheckConstraint("mode IN ('contained', 'commands')", name="chk_goals_mode_value"),
        CheckConstraint("mode_hours IS NULL OR mode_hours BETWEEN 1 AND 2160", name="goals_mode_hours_check"),
        CheckConstraint(
            "daily_at_minute IS NULL OR daily_at_minute BETWEEN 0 AND 1439", name="chk_goals_daily_at_minute"
        ),
        CheckConstraint(
            "state IN ('draft', 'active', 'paused', 'done', 'failed', 'cancelled')", name="goals_state_check"
        ),
        CheckConstraint(
            "pause_reason IS NULL OR pause_reason IN "
            "('owner', 'budget', 'stalled', 'waiting_for_owner', 'error', 'deadline')",
            name="goals_pause_reason_check",
        ),
        CheckConstraint("proposed_by IN ('owner', 'agent', 'host')", name="goals_proposed_by_check"),
        CheckConstraint(
            "pending_request IS NULL OR pending_request IN ('run_now', 'stop', 'cancel')",
            name="goals_pending_request_check",
        ),
        CheckConstraint("(state = 'paused') = (pause_reason IS NOT NULL)", name="chk_goals_pause"),
        CheckConstraint("state IN ('draft', 'cancelled') OR deadline_at IS NOT NULL", name="chk_goals_deadline"),
        CheckConstraint("day_budget <= total_budget", name="chk_goals_day_within_total"),
        CheckConstraint("(pending_request IS NULL) = (pending_request_at IS NULL)", name="chk_goals_request"),
        CheckConstraint(
            "(mode = 'contained' AND mode_hours IS NULL AND mode_until IS NULL) "
            "OR (mode = 'commands' AND mode_hours IS NOT NULL)",
            name="chk_goals_mode",
        ),
        CheckConstraint(
            "mode_until IS NULL OR deadline_at IS NULL OR mode_until <= deadline_at", name="chk_goals_mode_end"
        ),
        CheckConstraint(
            "team = FALSE "
            "OR (team_size IS NOT NULL AND team_size BETWEEN 1 AND 6 "
            "AND tasks_per_session IS NOT NULL AND tasks_per_session BETWEEN 1 AND 24 "
            "AND planning_rounds IS NOT NULL AND planning_rounds BETWEEN 2 AND 40 "
            "AND session_budget IS NOT NULL AND session_budget BETWEEN 100000 AND 5000000 "
            "AND task_token_cap IS NOT NULL AND task_token_cap BETWEEN 20000 AND 500000)",
            name="chk_goals_team",
        ),
        CheckConstraint(
            "NOT (team AND mode = 'commands') OR COALESCE(server_access ? 'generation', FALSE)",
            name="chk_goals_team_mode",
        ),
        CheckConstraint(
            "(team_formation IN ('eligible', 'requested') AND NOT team) OR (team_formation = 'formed' AND team)",
            name="chk_goals_team_formation",
        ),
        CheckConstraint("NOT sandbox OR (team AND NOT mix_private_web)", name="chk_goals_sandbox"),
        Index(
            "goals_telegram_receipt",
            "agent_id",
            "origin_channel",
            "telegram_message_id",
            unique=True,
            postgresql_where=text("telegram_message_id IS NOT NULL"),
        ),
        {"schema": "brain"},
    )
    __mapper_args__ = {"eager_defaults": True}  # short_id comes back in the INSERT's RETURNING

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    short_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, server_default=FetchedValue())
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    delivery_rule: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    objective: Mapped[str] = mapped_column(Text, nullable=False)
    done_when: Mapped[str] = mapped_column(Text, nullable=False)
    preset: Mapped[str] = mapped_column(Text, nullable=False)
    total_budget: Mapped[int] = mapped_column(BigInteger, nullable=False)
    day_budget: Mapped[int] = mapped_column(BigInteger, nullable=False)
    deadline_days: Mapped[int] = mapped_column(Integer, nullable=False)
    sessions_per_day: Mapped[int] = mapped_column(Integer, nullable=False)
    min_interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    jobs_per_day: Mapped[int] = mapped_column(Integer, nullable=False)
    quiet_hours_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    stall_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default="3")
    mode: Mapped[str] = mapped_column(Text, nullable=False, default="contained", server_default="contained")
    # 'commands': the goal's tasks may run any command for mode_hours hours (migration 118); mode_until is that end, set
    # when a draft is approved, or at once when the owner allows an approved goal.
    targets: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    chat_offer: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    memory_companies: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    server_access: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    mode_hours: Mapped[int | None] = mapped_column(Integer)
    mode_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Goal pacing (migration 120): one session a day, from this minute of the day in NOUS_GOALS_TIMEZONE; NULL runs as
    # often as the limits allow. Read only with NOUS_GOALS_PACING_ENABLED on.
    daily_at_minute: Mapped[int | None] = mapped_column(Integer)
    # A goal worked on with a team (migration 127): the five numbers are set with ``team`` when it is created.
    team: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    standing_resources: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    standing_sandbox_denied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    team_formation: Mapped[str | None] = mapped_column(Text)
    team_size: Mapped[int | None] = mapped_column(Integer)
    tasks_per_session: Mapped[int | None] = mapped_column(Integer)
    planning_rounds: Mapped[int | None] = mapped_column(Integer)
    session_budget: Mapped[int | None] = mapped_column(BigInteger)
    task_token_cap: Mapped[int | None] = mapped_column(Integer)
    mix_private_web: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # What it has of the sandbox (migration 128): whether its team may use it, the home network, its repositories.
    sandbox: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    sandbox_net: Mapped[str] = mapped_column(Text, nullable=False, server_default="open")
    sandbox_net_allow: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    sandbox_home: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    sandbox_repositories: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default="'[]'::jsonb"
    )
    sandbox_merge: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    # Migration 148: whether its team may make repositories (None: as the owner's Team tab says), and those it made
    # (at most 3, checked by the database alone, as the merge list of 144).
    sandbox_make: Mapped[bool | None] = mapped_column(Boolean)
    sandbox_made: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    state: Mapped[str] = mapped_column(Text, nullable=False, default="draft", server_default="draft")
    pause_reason: Mapped[str | None] = mapped_column(Text)
    plan: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    # The files the owner attached (migration 146, nous/goals/attachments.py).
    attachments: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    proposed_by: Mapped[str] = mapped_column(Text, nullable=False)
    origin_channel: Mapped[str | None] = mapped_column(Text)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    pending_request: Mapped[str | None] = mapped_column(Text)
    pending_request_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_wake_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GoalSession(Base):
    """F114: one background session of a goal (migration 113).

    ``first_subtask_id`` is written before the subtask exists, so a start that stops between its two transactions
    can be repaired from that subtask's intention. At most one open session (``ended_at IS NULL``) per goal.
    """

    __tablename__ = "goal_sessions"
    __table_args__ = (
        UniqueConstraint("goal_id", "n", name="uq_goal_sessions_n"),
        UniqueConstraint("first_subtask_id", name="uq_goal_sessions_first_subtask"),
        Index("uq_goal_sessions_owner", "id", "goal_id", "agent_id", unique=True),  # migration 150: review owners
        CheckConstraint("n >= 1", name="goal_sessions_n_check"),
        CheckConstraint("trigger IN ('timer', 'run_now')", name="goal_sessions_trigger_check"),
        CheckConstraint(
            "outcome IN ('step_closed', 'no_step', 'asked', 'error', 'interrupted')", name="goal_sessions_outcome_check"
        ),
        CheckConstraint("spent >= 0", name="goal_sessions_spent_check"),
        CheckConstraint("steps_closed >= 0", name="goal_sessions_steps_closed_check"),
        CheckConstraint("(ended_at IS NULL) = (outcome IS NULL)", name="chk_goal_sessions_ended"),
        # The one-open-session rule. The migration's other indexes serve queries only.
        Index(
            "uq_goal_sessions_one_open",
            "goal_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
            sqlite_where=text("ended_at IS NULL"),
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goals.id"), nullable=False)
    n: Mapped[int] = mapped_column(Integer, nullable=False)
    trigger: Mapped[str] = mapped_column(Text, nullable=False)
    first_subtask_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    root_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(Text)
    spent: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    steps_closed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    summary: Mapped[str | None] = mapped_column(Text)
    # Whether the session was started with a team (migration 127): written when it starts, never changed.
    team: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # The scheduling day of a session of a goal that runs every day (migration 150): written when it starts, never
    # changed (``pacing.session_day``).
    sched_date: Mapped[date | None] = mapped_column(Date)


class GoalJournal(Base):
    """F114: the append-only record of a goal (migration 113). The store has no update or delete of it."""

    __tablename__ = "goal_journal"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('plan', 'progress', 'report', 'question', 'answer', 'owner_note', "
            "'state', 'done_claim', 'extension')",
            name="goal_journal_kind_check",
        ),
        CheckConstraint("actor IN ('owner', 'host', 'chain', 'harness')", name="goal_journal_actor_check"),
        {"schema": "brain"},
    )
    __mapper_args__ = {"eager_defaults": True}  # seq comes back in the INSERT's RETURNING

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    seq: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, server_default=FetchedValue())
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goals.id"), nullable=False)
    session_n: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GoalToolGrant(Base):
    """F115 per-goal tools: a tool the owner allowed one goal to use without asking (migration 117).

    A row is changed only to revoke it (``revoked_by`` and ``revoked_at``); a revoked row stays. The five ``server_*``,
    ``url_sha256`` and ``remote_tool`` columns hold an MCP tool's identity and are NULL for any other tool. The
    migration's name, length and MCP CHECKs are not repeated here: the SQLite test schema cannot create them.
    """

    __tablename__ = "goal_tool_grants"
    __table_args__ = (
        CheckConstraint("(revoked_by IS NULL) = (revoked_at IS NULL)", name="chk_goal_tool_grants_revoked"),
        Index(
            "uq_goal_tool_grants_active",
            "goal_id",
            "tool",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
            sqlite_where=text("revoked_at IS NULL"),
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goals.id"), nullable=False)
    tool: Mapped[str] = mapped_column(Text, nullable=False)
    server_name: Mapped[str | None] = mapped_column(Text)
    server_host: Mapped[str | None] = mapped_column(Text)
    server_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    url_sha256: Mapped[str | None] = mapped_column(Text)
    remote_tool: Mapped[str | None] = mapped_column(Text)
    granted_by: Mapped[str] = mapped_column(Text, nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    revoked_by: Mapped[str | None] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TeamTask(Base):
    """One task of a team's session (migration 127).

    What the task costs and how it ended are read from its run (``run_id``, a ``heart.subtasks`` row), never stored
    here. ``run_id`` is NULL only while ``not_started`` says why there is none: the check found details in it, it waits
    on the tasks ``after`` names, or one of those ended without being done (migration 141). The texts of a task with a run are never
    changed; ``rounds`` keeps the texts of the earlier rounds of a task that was not started. The migration's length and
    JSON-shape CHECKs are not repeated here: the SQLite test schema cannot create them.
    """

    __tablename__ = "team_tasks"
    __table_args__ = (
        CheckConstraint("extensions >= 0", name="team_tasks_extensions_check"),
        UniqueConstraint("session_id", "n", name="uq_team_tasks_n"),
        UniqueConstraint("session_id", "assign_key", name="uq_team_tasks_key"),
        Index("uq_team_tasks_owner", "id", "agent_id", "goal_id", "cycle_n", unique=True),  # migration 150
        ForeignKeyConstraint(
            ["agent_id", "goal_id", "cycle_n"],
            ["brain.goal_review_cycles.agent_id", "brain.goal_review_cycles.goal_id", "brain.goal_review_cycles.n"],
            name="fk_team_tasks_cycle",
        ),
        CheckConstraint("side IN ('out', 'private', 'neither')", name="team_tasks_side_check"),
        CheckConstraint(
            "not_started IN ('found', 'found_twice', 'waiting', 'blocked', 'dropped')",
            name="team_tasks_not_started_check",
        ),
        CheckConstraint("(run_id IS NULL) = (not_started IS NOT NULL)", name="chk_team_tasks_run"),
        CheckConstraint("difficulty IN ('simple', 'standard', 'hard')", name="team_tasks_difficulty_check"),
        CheckConstraint(
            "model_source IN ('explicit', 'type', 'difficulty', 'escalated')", name="team_tasks_model_source_check"
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goals.id"), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brain.goal_sessions.id"), nullable=False
    )
    root_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    n: Mapped[int] = mapped_column(Integer, nullable=False)
    assign_key: Mapped[str] = mapped_column(Text, nullable=False)
    help_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    server_run: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    member: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    brief: Mapped[str] = mapped_column(Text, nullable=False)
    done_when: Mapped[str] = mapped_column(Text, nullable=False)
    persona_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    persona_name: Mapped[str | None] = mapped_column(Text)
    persona_version: Mapped[int | None] = mapped_column(Integer)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    # Migration 151: the difficulty the lead rated, where ``model`` came from, the rule's version and what the call
    # asked for (type, model, difficulty), which tells its replay; NULL before it.
    difficulty: Mapped[str | None] = mapped_column(Text)
    model_source: Mapped[str | None] = mapped_column(Text)
    model_policy: Mapped[int | None] = mapped_column(Integer)
    selection: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    tools: Mapped[list] = mapped_column(JSONB, nullable=False)
    inputs: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    relay: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    continues_n: Mapped[int | None] = mapped_column(Integer)
    after: Mapped[list] = mapped_column(ARRAY(Integer), nullable=False, default=list, server_default="{}")
    token_cap: Mapped[int] = mapped_column(Integer, nullable=False)
    extended_to: Mapped[int | None] = mapped_column(Integer)
    extensions: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    text_hash: Mapped[str] = mapped_column(Text, nullable=False)
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), unique=True)
    not_started: Mapped[str | None] = mapped_column(Text)
    check_rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    rounds: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    lost_runs: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Migration 150: the review cycle a task was given out in. Its purpose (152): build, or delivery, a task given out
    # after its cycle's review passed that hands the reviewed work on.
    purpose: Mapped[str] = mapped_column(Text, nullable=False, default="build", server_default="build")
    cycle_n: Mapped[int | None] = mapped_column(Integer)
    # Migration 152: the lead dropped this build task, which ended without its work (``task_drop``), and why.
    dropped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dropped_why: Mapped[str | None] = mapped_column(Text)
    round_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class TeamTaskKeep(Base):
    """What one try of a team task kept, and where each file came from (migration 149, F126). A try is the task's run
    (``run_id``) and its ``lost_runs`` when that run started (``attempt``); ``files`` holds ``{source, kept_as, size,
    sha256}`` objects; ``sealed_at`` is set when the try's final collection ended complete, and ``partial`` marks a try
    that lost a keep: it is never sealed."""

    __tablename__ = "team_task_keeps"
    __table_args__ = {"schema": "brain"}

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brain.team_tasks.id"), primary_key=True
    )
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    files: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    partial: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class TelegramDelivery(Base):
    """A goal's designated Telegram upload, across coordinator sessions and restarts: one per goal, or one per
    session root (each day) for a goal that runs every day (migration 143)."""

    __tablename__ = "telegram_deliveries"
    __table_args__ = (
        CheckConstraint("state IN ('unknown', 'refused', 'sent')", name="telegram_delivery_state"),
        CheckConstraint(
            "(state = 'sent' AND message_id IS NOT NULL AND message_id > 0 AND sent_at IS NOT NULL) OR "
            "(state <> 'sent' AND message_id IS NULL AND sent_at IS NULL)",
            name="telegram_delivery_ack",
        ),
        ForeignKeyConstraint(  # migration 150: a receipt's dispatch is of its goal and agent
            ["dispatch_id", "goal_id", "agent_id"],
            [
                "brain.goal_review_dispatches.id",
                "brain.goal_review_dispatches.goal_id",
                "brain.goal_review_dispatches.agent_id",
            ],
            name="fk_telegram_deliveries_dispatch",
        ),
        {"schema": "brain"},
    )
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goals.id"), primary_key=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    step_id: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    producer_root_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    media_evidence: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    day_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    state: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Migration 150: the review dispatch that authorised this upload. NULL on a sent row is a legacy receipt.
    dispatch_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# The review gate's records (migration 150, built and inactive: nothing writes them until nous/goals/review.py's
# REVIEW_ACTIVE is on). The migration's regex, JSON-shape, lower(name) and per-kind dispatch checks are not
# repeated here.


class GoalReviewCycle(Base):
    """One review cycle of a goal: at most one ``current`` per goal, one per goal day; ``version`` is the
    compare-and-set counter, ``rev`` the candidate and criteria revision."""

    __tablename__ = "goal_review_cycles"
    __table_args__ = (
        UniqueConstraint("agent_id", "goal_id", "n", name="uq_goal_review_cycles_owner"),
        ForeignKeyConstraint(
            ["goal_id", "agent_id"], ["brain.goals.id", "brain.goals.agent_id"], name="fk_goal_review_cycles_goal"
        ),
        # The migration adds ON DELETE SET NULL (producer_session_id): SQLAlchemy 2.0 cannot spell the column list,
        # and a plain SET NULL would null goal_id and agent_id too.
        ForeignKeyConstraint(
            ["producer_session_id", "goal_id", "agent_id"],
            ["brain.goal_sessions.id", "brain.goal_sessions.goal_id", "brain.goal_sessions.agent_id"],
            name="fk_goal_review_cycles_session",
        ),
        CheckConstraint(
            "state IN ('open', 'cleared', 'held', 'superseded', 'closed')", name="goal_review_cycles_state_check"
        ),
        CheckConstraint("state <> 'held' OR hold_reason IS NOT NULL", name="chk_goal_review_cycles_held"),
        Index(
            "uq_goal_review_cycles_current",
            "goal_id",
            unique=True,
            postgresql_where=text("current"),
            sqlite_where=text("current"),
        ),
        Index(
            "uq_goal_review_cycles_day",
            "goal_id",
            "sched_date",
            unique=True,
            postgresql_where=text("sched_date IS NOT NULL"),
            sqlite_where=text("sched_date IS NOT NULL"),
        ),
        {"schema": "brain"},
    )

    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, primary_key=True)
    current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    rev: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    state: Mapped[str] = mapped_column(Text, nullable=False, default="open", server_default="open")
    sched_date: Mapped[date | None] = mapped_column(Date)
    producer_session_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Migration 152: one of two_failed_reviews, unresolved, reviewer_unavailable, no_capacity (the view's held_reason).
    hold_reason: Mapped[str | None] = mapped_column(Text)
    # Migration 152: the free text migration 150 allowed, kept where 152 replaced it by a code.
    hold_reason_legacy: Mapped[str | None] = mapped_column(Text)
    notice_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), unique=True)
    notice_sent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    carried: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    opened_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GoalReview(Base):
    """The review of one candidate (``generation``) of a cycle; ``round`` is its quality round, 1 or 2 (migration 152).
    Its role runs are ``GoalReviewTurn`` rows."""

    __tablename__ = "goal_reviews"
    __table_args__ = (
        UniqueConstraint("goal_id", "cycle_n", "generation", name="uq_goal_reviews_generation"),
        UniqueConstraint("id", "agent_id", name="uq_goal_reviews_owner"),
        UniqueConstraint("id", "agent_id", "goal_id", "cycle_n", name="uq_goal_reviews_cycle"),
        ForeignKeyConstraint(
            ["agent_id", "goal_id", "cycle_n"],
            ["brain.goal_review_cycles.agent_id", "brain.goal_review_cycles.goal_id", "brain.goal_review_cycles.n"],
            name="fk_goal_reviews_cycle",
        ),
        ForeignKeyConstraint(
            ["task_id", "agent_id", "goal_id", "cycle_n"],
            [
                "brain.team_tasks.id",
                "brain.team_tasks.agent_id",
                "brain.team_tasks.goal_id",
                "brain.team_tasks.cycle_n",
            ],
            name="fk_goal_reviews_task",
        ),
        CheckConstraint("round BETWEEN 1 AND 2", name="goal_reviews_round_check"),
        CheckConstraint(
            "state IN ('queued', 'frozen', 'running', 'pass', 'findings', 'invalid', 'stale', 'unresolved', 'failed')",
            name="goal_reviews_state_check",
        ),
        Index(
            "uq_goal_reviews_live",
            "goal_id",
            "cycle_n",
            unique=True,
            postgresql_where=text("state IN ('queued', 'frozen', 'running')"),
            sqlite_where=text("state IN ('queued', 'frozen', 'running')"),
        ),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    cycle_n: Mapped[int] = mapped_column(Integer, nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # The adversarial-review skill as pinned when the review started (migration 152).
    skill_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    skill_version: Mapped[int | None] = mapped_column(Integer)
    skill_hash: Mapped[str | None] = mapped_column(Text)
    task_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), unique=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    try_: Mapped[int | None] = mapped_column("try", Integer)
    request: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    request_hash: Mapped[str] = mapped_column(Text, nullable=False)
    criteria_rev: Mapped[str | None] = mapped_column(Text)
    requirements: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    cases: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    digest: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    model_reason: Mapped[str | None] = mapped_column(Text)
    rev: Mapped[int | None] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(Text, nullable=False, default="queued", server_default="queued")
    verdict: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    late: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GoalReviewItem(Base):
    """One frozen file or text of a review: its owner-facing ``name``, original path, snapshot and producer."""

    __tablename__ = "goal_review_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["review_id", "agent_id"],
            ["brain.goal_reviews.id", "brain.goal_reviews.agent_id"],
            name="fk_goal_review_items_review",
        ),
        CheckConstraint(
            "role IN ('deliverable', 'report', 'source', 'attachment')", name="goal_review_items_role_check"
        ),
        {"schema": "brain"},
    )

    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    review_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, primary_key=True)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    original_path: Mapped[str | None] = mapped_column(Text)
    snapshot_path: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    producer: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GoalReviewObservation(Base):
    """What one ``box_run`` call of a review try returned; the reviewer cites it as ``obs-<call_id>``."""

    __tablename__ = "goal_review_observations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["review_id", "agent_id"],
            ["brain.goal_reviews.id", "brain.goal_reviews.agent_id"],
            name="fk_goal_review_observations_review",
        ),
        {"schema": "brain"},
    )

    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    review_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    try_: Mapped[int] = mapped_column("try", Integer, primary_key=True)
    call_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tool: Mapped[str] = mapped_column(Text, nullable=False)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    ended: Mapped[str | None] = mapped_column(Text)
    terminated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    runtime_marker: Mapped[str | None] = mapped_column(Text)
    stdout_head: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GoalReviewTurn(Base):
    """One role run of a review (migration 152): the reviewer or the critic, by loop, exchange (1 to 3) and attempt.
    ``envelope`` is the machine envelope the harness read from the run, ``block`` the role's final block."""

    __tablename__ = "goal_review_turns"
    __table_args__ = (
        ForeignKeyConstraint(
            ["review_id", "agent_id", "goal_id", "cycle_n"],
            [
                "brain.goal_reviews.id",
                "brain.goal_reviews.agent_id",
                "brain.goal_reviews.goal_id",
                "brain.goal_reviews.cycle_n",
            ],
            name="fk_goal_review_turns_review",
        ),
        ForeignKeyConstraint(
            ["task_id", "agent_id", "goal_id", "cycle_n"],
            [
                "brain.team_tasks.id",
                "brain.team_tasks.agent_id",
                "brain.team_tasks.goal_id",
                "brain.team_tasks.cycle_n",
            ],
            name="fk_goal_review_turns_task",
        ),
        CheckConstraint("role IN ('reviewer', 'critic')", name="goal_review_turns_role_check"),
        CheckConstraint("state IN ('running', 'done', 'failed', 'late')", name="goal_review_turns_state_check"),
        {"schema": "brain"},
    )

    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    review_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    loop: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    exchange: Mapped[int] = mapped_column(Integer, primary_key=True)
    role: Mapped[str] = mapped_column(Text, primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    cycle_n: Mapped[int] = mapped_column(Integer, nullable=False)
    task_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), unique=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), unique=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, default="running", server_default="running")
    envelope: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    block: Mapped[str | None] = mapped_column(Text)
    # Migration 154: what the run was shown of the frozen work (review_runs.coverage_of), written by the harness only.
    coverage: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GoalReviewDispatch(Base):
    """One authorised send (``send_ordinary``, ``send_designated``: outcome, slot, exact attempt) or done claim
    (``claim``: journal seq and body hash). ``detail`` holds the switch-off required set and the reservation fence."""

    __tablename__ = "goal_review_dispatches"
    __table_args__ = (
        UniqueConstraint("id", "goal_id", "agent_id", name="uq_goal_review_dispatches_owner"),
        ForeignKeyConstraint(
            ["agent_id", "goal_id", "cycle_n"],
            ["brain.goal_review_cycles.agent_id", "brain.goal_review_cycles.goal_id", "brain.goal_review_cycles.n"],
            name="fk_goal_review_dispatches_cycle",
        ),
        ForeignKeyConstraint(
            ["review_id", "agent_id", "goal_id", "cycle_n"],
            [
                "brain.goal_reviews.id",
                "brain.goal_reviews.agent_id",
                "brain.goal_reviews.goal_id",
                "brain.goal_reviews.cycle_n",
            ],
            name="fk_goal_review_dispatches_review",
        ),
        CheckConstraint(
            "kind IN ('send_ordinary', 'send_designated', 'claim')", name="goal_review_dispatches_kind_check"
        ),
        CheckConstraint("authority IN ('review', 'switch_off')", name="goal_review_dispatches_authority_check"),
        Index("ix_goal_review_dispatches_slot", "agent_id", "goal_id", "logical_key"),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    cycle_n: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    authority: Mapped[str] = mapped_column(Text, nullable=False)
    review_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    digest: Mapped[str | None] = mapped_column(Text)
    rev: Mapped[int] = mapped_column(Integer, nullable=False)
    logical_key: Mapped[str | None] = mapped_column(Text)
    item_name: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(Text)
    resolved_chat: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str | None] = mapped_column(Text)
    attempt_ref: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    journal_seq: Mapped[int | None] = mapped_column(BigInteger)
    body_sha: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GoalNeed(Base):
    """One request for help across attempts of a goal."""
    __tablename__ = "goal_needs"
    __table_args__ = (UniqueConstraint("agent_id", "goal_id", "fingerprint"), {"schema": "brain"})

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goals.id", ondelete="CASCADE"))
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goal_sessions.id", ondelete="CASCADE"))
    fingerprint: Mapped[str] = mapped_column(Text)
    category: Mapped[int] = mapped_column(Integer)
    spec: Mapped[dict] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text, default="")
    solver: Mapped[str | None] = mapped_column(Text)
    consulted: Mapped[bool] = mapped_column(Boolean, default=False)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    asked: Mapped[bool] = mapped_column(Boolean, default=False)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    standing: Mapped[bool] = mapped_column(Boolean, default=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TeamMessage(Base):
    """One line of a team's log (migration 127): append only, only ``body`` is ever cleared."""

    __tablename__ = "team_messages"
    __table_args__ = (
        UniqueConstraint("agent_id", "source_key", name="uq_team_messages_source"),
        CheckConstraint(
            "kind IN ('goal', 'task', 'check', 'report', 'ask_owner', 'answer', 'note', 'limit')",
            name="team_messages_kind_check",
        ),
        {"schema": "brain"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goals.id"), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brain.goal_sessions.id"), nullable=False
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.team_tasks.id"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sender: Mapped[str] = mapped_column(Text, nullable=False)
    recipient: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    files: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    body_cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TeamCheck(Base):
    """One check of a task's texts (migration 127): its outcome and cost, with no text of them."""

    __tablename__ = "team_checks"
    __table_args__ = (
        CheckConstraint("result IN ('clean', 'found', 'unavailable')", name="team_checks_result_check"),
        CheckConstraint("reason IN ('timeout', 'error', 'malformed', 'day_limit')", name="team_checks_reason_check"),
        {"schema": "brain"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goals.id"), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brain.goal_sessions.id"), nullable=False
    )
    text_hash: Mapped[str] = mapped_column(Text, nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    result: Mapped[str] = mapped_column(Text, nullable=False)
    found: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    reason: Mapped[str | None] = mapped_column(Text)
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    calls: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# =============================================================================
# HEART SCHEMA
# =============================================================================


class Episode(Base):
    __tablename__ = "episodes"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('success', 'partial', 'failure', 'ongoing', 'abandoned')",
            name="ck_episodes_outcome",
        ),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    title: Mapped[str | None] = mapped_column(String(500))
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    frame_used: Mapped[str | None] = mapped_column(String(100))
    trigger: Mapped[str | None] = mapped_column(String(100))
    participants = mapped_column(ARRAY(Text), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(50))
    surprise_level: Mapped[float | None] = mapped_column(Float)
    lessons_learned = mapped_column(ARRAY(Text), nullable=True)
    embedding = mapped_column(Vector(1536), nullable=True)
    embedding_b = mapped_column(Vector(1536), nullable=True)
    tags = mapped_column(ARRAY(Text), nullable=True)
    # search_tsv is GENERATED ALWAYS — do not map, read-only DB-side
    active: Mapped[bool | None] = mapped_column(Boolean, server_default="true")
    encoded_censors = mapped_column(JSONB, nullable=True)
    compression_tier: Mapped[str | None] = mapped_column(String(20), server_default="raw")
    structured_summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    transcript: Mapped[str | None] = mapped_column(Text, nullable=True)  # F025 P3-C
    compaction_count: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # F022 follow-up (2026-05-01): session_id lets get_active_episode_id
    # fall back to DB lookup after process restart wipes the in-memory map.
    session_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    user_display_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    episode_chunks: Mapped[list["EpisodeChunk"]] = relationship(
        back_populates="episode", cascade="all, delete-orphan"
    )


class EpisodeChunk(Base):
    """F067: raw transcript chunks for episode-aware retrieval.

    Co-stored with lossy fact extraction (heart.facts) so verbatim tokens
    (names, numbers, exact quotes) remain searchable when the fact extractor
    discards them. Cascade-deleted with the parent episode.
    """

    __tablename__ = "episode_chunks"
    __table_args__ = {"schema": "heart"}

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    episode_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("heart.episodes.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding = mapped_column(Vector(1536), nullable=True)
    embedding_b = mapped_column(Vector(1536), nullable=True)
    # search_tsv is GENERATED ALWAYS — read-only DB-side
    # F069 (migration 052): distinguishes F067 dialogue transcript chunks
    # from F069 document-body chunks (and reserves 'code' for future).
    # Default 'dialogue' covers every row written before migration 052.
    source_kind: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="dialogue"
    )
    # F069: optional URL or workspace path for document chunks. NULL for
    # dialogue chunks (transcripts have no external referent).
    source_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    episode: Mapped["Episode"] = relationship(back_populates="episode_chunks")


# heart.episode_decisions was dropped by migration 068. It had a full write
# API and no runtime writer; episode <-> decision is now derived from the
# session both rows carry (nous/brain/graph_constants.py).


class Fact(Base):
    __tablename__ = "facts"
    __table_args__ = (
        # Migration 094: why the fact was deactivated.
        CheckConstraint(
            "deactivation_reason IS NULL"
            " OR deactivation_reason IN ('stale', 'superseded', 'merged', 'removed', 'user', 'rollback')",
            name="chk_facts_deactivation_reason",
        ),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str | None] = mapped_column(String(100))
    subject: Mapped[str | None] = mapped_column(String(500))
    confidence: Mapped[float | None] = mapped_column(Float, server_default="1.0")
    source: Mapped[str | None] = mapped_column(String(500))
    source_episode_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("heart.episodes.id"))
    source_decision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.decisions.id"))
    learned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_confirmed: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmation_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("heart.facts.id"))
    contradiction_of: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("heart.facts.id"))
    embedding = mapped_column(Vector(1536), nullable=True)
    embedding_b = mapped_column(Vector(1536), nullable=True)
    tags = mapped_column(ARRAY(Text), nullable=True)
    # search_tsv is GENERATED ALWAYS — do not map, read-only DB-side
    active: Mapped[bool | None] = mapped_column(Boolean, server_default="true")
    encoded_frame: Mapped[str | None] = mapped_column(String(100))
    encoded_censors = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # F023: Memory Admission Control
    admission_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    recall_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    last_recalled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # F021.1: Per-dimension scores for dashboard analytics
    admission_scores = mapped_column(JSONB, nullable=True, default=None)

    # F047: Actionability classification (learn-time verdict)
    actionable: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    actionable_confidence: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)

    # F075: Temporal fact extraction (learn-time event date + classification marker)
    event_date: Mapped[date | None] = mapped_column(Date, nullable=True, default=None)
    event_date_classified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )

    # 064 write-path adjudication (R1/R2): normalized conflict-slot keys,
    # in-source ordinal (authority signal for supersession policy), and the
    # R2.4 parametric-override marker.
    subject_key: Mapped[str | None] = mapped_column(String(200), nullable=True, default=None)
    attribute_key: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    source_ordinal: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    overrides_prior: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)

    # 065 (R3.1/F085): watermark for the entity-key backfill/extraction pass.
    entity_keys_extracted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )

    # 094: when and why the fact went inactive. Stamped on the active-to-inactive
    # transition, cleared on reactivation, NULL on active facts.
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    deactivation_reason: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)

    # 097: event time (valid_from/valid_to, the days the fact was true; an
    # event_date row is the one-day interval) and statement time (mentioned_at,
    # when the fact was said, see FactInput.mentioned_at; NULL = unknown,
    # readers use learned_at).
    valid_from: Mapped[date | None] = mapped_column(Date, nullable=True, default=None)
    valid_to: Mapped[date | None] = mapped_column(Date, nullable=True, default=None)
    mentioned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)

    # Relationships
    source_episode: Mapped["Episode | None"] = relationship(foreign_keys=[source_episode_id])
    source_decision: Mapped["Decision | None"] = relationship(foreign_keys=[source_decision_id])
    superseding_fact: Mapped["Fact | None"] = relationship(foreign_keys=[superseded_by], remote_side="Fact.id")
    contradicting_fact: Mapped["Fact | None"] = relationship(foreign_keys=[contradiction_of], remote_side="Fact.id")


class FactEntityKey(Base):
    """R3.1 (F085): entity-key index rows for keyed facts.

    No ORM relationship on purpose: facts are soft-deleted (Python-side
    cascade would never fire) and DB-level ON DELETE CASCADE covers test
    hard-deletes; skipping the relationship avoids async lazy-load traps.
    """

    __tablename__ = "fact_entity_keys"
    __table_args__ = {"schema": "heart"}

    fact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("heart.facts.id", ondelete="CASCADE"), primary_key=True
    )
    entity_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Procedure(Base):
    __tablename__ = "procedures"
    __table_args__ = {"schema": "heart"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    domain: Mapped[str | None] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    goals = mapped_column(ARRAY(Text), nullable=True)
    core_patterns = mapped_column(ARRAY(Text), nullable=True)
    core_tools = mapped_column(ARRAY(Text), nullable=True)
    core_concepts = mapped_column(ARRAY(Text), nullable=True)
    implementation_notes = mapped_column(ARRAY(Text), nullable=True)
    activation_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    success_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    failure_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    neutral_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    last_activated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    related_procedures = mapped_column(ARRAY(UUID(as_uuid=True)), nullable=True)
    censor_ids = mapped_column(ARRAY(UUID(as_uuid=True)), nullable=True)
    embedding = mapped_column(Vector(1536), nullable=True)
    embedding_b = mapped_column(Vector(1536), nullable=True)
    tags = mapped_column(ARRAY(Text), nullable=True)
    # Reasoning Maps L1 (migration 079): 'strategy' marks distilled strategy cards.
    kind: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # F064.4: skill runtime hints (concurrency_cap, timeout_override_seconds,
    # hooks, requires_human_review, schema_version). Always persisted when
    # the SkillManifest declares any of the new fields; consumer wiring is
    # deferred to F064.4-v2.
    runtime_metadata = mapped_column(JSONB, nullable=True)
    # search_tsv is GENERATED ALWAYS — do not map, read-only DB-side
    active: Mapped[bool | None] = mapped_column(Boolean, server_default="true")
    encoded_frame: Mapped[str | None] = mapped_column(String(100))
    encoded_censors = mapped_column(JSONB, nullable=True)
    # Dedup Phase 0 (migration 057): supersession bookkeeping. superseded_by points
    # at the canonical procedure that absorbed this one during consolidation; the
    # restart resurrection loop (bootstrap/reactivate) keys off it. Plain UUID (no DB
    # FK) — we never hard-delete procedures, so ON DELETE behavior is moot, and a
    # constraint-free column keeps migration 057 splitter-safe for the auto-migrator.
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # F102 (migration 092): the body's version; each body write bumps it and records a ProcedureVersion.
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    task_affinities: Mapped[list["ProcedureTaskAffinity"]] = relationship(
        back_populates="procedure", cascade="all, delete-orphan"
    )


class ProcedureVersion(Base):
    """One version of a procedure's body (F102, migration 092); every version, the current one included."""

    __tablename__ = "procedure_versions"
    __table_args__ = (
        UniqueConstraint("procedure_id", "version", name="uq_procedure_versions_version"),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    procedure_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("heart.procedures.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    domain: Mapped[str | None] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    goals = mapped_column(ARRAY(Text), nullable=True)
    core_patterns = mapped_column(ARRAY(Text), nullable=True)
    core_tools = mapped_column(ARRAY(Text), nullable=True)
    core_concepts = mapped_column(ARRAY(Text), nullable=True)
    implementation_notes = mapped_column(ARRAY(Text), nullable=True)
    tags = mapped_column(ARRAY(Text), nullable=True)
    kind: Mapped[str | None] = mapped_column(String(100), nullable=True)
    runtime_metadata = mapped_column(JSONB, nullable=True)
    # create, update_body, append_notes, dedupe_merge, restore, or backfill (the migration's v1).
    change_source: Mapped[str] = mapped_column(String(50), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    # The create request's key and its sha256, on the version that request wrote; the
    # (agent_id, idempotency_key) partial unique index lives in migration 092.
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ProcedureTaskAffinity(Base):
    """Tracks per-frame-type activation and outcome counts for a procedure (F037)."""

    __tablename__ = "procedure_task_affinity"
    __table_args__ = (
        UniqueConstraint("procedure_id", "frame_type", "agent_id", name="uq_proc_affinity"),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    procedure_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("heart.procedures.id", ondelete="CASCADE"),
        nullable=False,
    )
    frame_type: Mapped[str] = mapped_column(String(100), nullable=False)
    activation_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    active: Mapped[bool | None] = mapped_column(Boolean, server_default="true")

    # Relationship
    procedure: Mapped["Procedure"] = relationship(back_populates="task_affinities")


class RubricVersion(Base):
    __tablename__ = "rubric_versions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'superseded', 'rollback')",
            name="ck_rubric_versions_status",
        ),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), ForeignKey("nous_system.agents.id"), nullable=False)
    version: Mapped[str] = mapped_column(String(20), nullable=False)
    parent_version: Mapped[str | None] = mapped_column(String(20))
    change_reason: Mapped[str] = mapped_column(Text, nullable=False)
    dimensions: Mapped[list] = mapped_column(JSONB, nullable=False)
    outcome_correlations: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OutcomeSignal(Base):
    __tablename__ = "outcome_signals"
    __table_args__ = (
        CheckConstraint(
            "signal_type IN ('corrected', 'completed', 'praised', 'reworked', 'self_corrected')",
            name="ck_outcome_signals_type",
        ),
        CheckConstraint(
            "confidence BETWEEN 0 AND 1",
            name="ck_outcome_signals_confidence",
        ),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), ForeignKey("nous_system.agents.id"), nullable=False)
    episode_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("heart.episodes.id", ondelete="CASCADE"), nullable=False)
    signal_type: Mapped[str] = mapped_column(String(30), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, server_default="0.5")
    evidence: Mapped[str | None] = mapped_column(Text)
    self_improvement_scores: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Censor(Base):
    __tablename__ = "censors"
    __table_args__ = (
        # F078: steer | refuse | abort (was warn | block | absolute). Migration 056
        # remaps existing rows; this CHECK is also enforced in SQLite test mode, so it
        # must move in lockstep with the migration.
        CheckConstraint(
            "action IN ('steer', 'refuse', 'abort')",
            name="ck_censors_action",
        ),
        # F078: provenance drives the max-tier creation cap (auto<=steer, agent<=refuse,
        # human<=abort). Distinct from the legacy created_by audit field below.
        CheckConstraint(
            "provenance IN ('auto', 'agent', 'human')",
            name="ck_censors_provenance",
        ),
        # Legacy audit field (kept for history). 'auto_escalation' is no longer written
        # once F078 removes auto-escalation, but the value stays valid.
        CheckConstraint(
            "created_by IN ('manual', 'auto_failure', 'auto_escalation')",
            name="ck_censors_created_by",
        ),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    trigger_pattern: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False, server_default="steer")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    # F078: creation provenance — caps the max tier a censor may reach.
    provenance: Mapped[str] = mapped_column(String(20), nullable=False, server_default="human")
    # F078: when true, a refuse-tier censor does not strip tools for the turn.
    refuse_keep_tools: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    domain: Mapped[str | None] = mapped_column(String(100))
    learned_from_decision: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brain.decisions.id")
    )
    learned_from_episode: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("heart.episodes.id"))
    created_by: Mapped[str | None] = mapped_column(String(50), server_default="manual")
    activation_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    last_activated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    false_positive_count: Mapped[int | None] = mapped_column(Integer, server_default="0")
    last_false_positive: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    escalation_threshold: Mapped[int | None] = mapped_column(Integer, server_default="3")
    embedding = mapped_column(Vector(1536), nullable=True)
    embedding_b = mapped_column(Vector(1536), nullable=True)
    active: Mapped[bool | None] = mapped_column(Boolean, server_default="true")
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())

    trigger_action: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    action_instruction: Mapped[str | None] = mapped_column(Text, nullable=True)
    unblock_pattern: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Relationships
    source_decision: Mapped["Decision | None"] = relationship(foreign_keys=[learned_from_decision])
    source_episode: Mapped["Episode | None"] = relationship(foreign_keys=[learned_from_episode])


class WorkingMemory(Base):
    __tablename__ = "working_memory"
    __table_args__ = (
        UniqueConstraint("agent_id", "session_id", name="uq_wm_agent_session"),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    session_id: Mapped[str] = mapped_column(String(100), nullable=False)
    current_task: Mapped[str | None] = mapped_column(Text)
    current_frame: Mapped[str | None] = mapped_column(String(100))
    items: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="[]")
    open_threads: Mapped[dict | None] = mapped_column(JSONB, server_default="[]")
    max_items: Mapped[int | None] = mapped_column(Integer, server_default="20")
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ConversationState(Base):
    __tablename__ = "conversation_state"
    __table_args__ = (
        UniqueConstraint("agent_id", "session_id", name="uq_conversation_state_agent_session"),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    messages: Mapped[dict | None] = mapped_column(JSONB)
    turn_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    compaction_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ---------------------------------------------------------------------------
# 011.1: Subtasks & Scheduling (F009)
# ---------------------------------------------------------------------------


class Subtask(Base):
    """Background subtask queue entry."""

    __tablename__ = "subtasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="chk_subtask_status",
        ),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    parent_session_id: Mapped[str | None] = mapped_column(String(200))
    # F098: the channel (e.g. 'telegram:<chat_id>') the spawning turn ran on.
    # Unlike parent_session_id it outlives a session rollover.
    parent_channel: Mapped[str | None] = mapped_column(Text, nullable=True)
    task: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="pending")
    result: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    worker_id: Mapped[str | None] = mapped_column(String(100))
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default="120")
    frame_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    notify: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    delivered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_: Mapped[dict] = mapped_column(
        "metadata", JSONB, nullable=False, server_default="{}"
    )

    # F061: subtask hardening — populated by the hardened executor only.
    # Pre-flag rows have NULL final_outcome / report_jsonb and 0 counters.
    report_jsonb: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    final_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tool_calls_made: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    output_format: Mapped[str | None] = mapped_column(Text, nullable=True)
    success_criteria: Mapped[str | None] = mapped_column(Text, nullable=True)
    dag_node_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("nous_system.dag_nodes.id", ondelete="SET NULL"),
        nullable=True,
    )

    # F062: typed spawn_sync — caller-supplied schema + tri-state validation flag.
    payload_schema: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    payload_schema_valid: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class ResultInbox(Base):
    """F098: one finished background result waiting for the conversation.

    Routed by ``channel`` (preferred) or ``session_id``; claimed exactly once
    by setting ``delivered_at``. ``UNIQUE(source_kind, source_id,
    source_generation, agent_id)`` makes every writer idempotent, so the DAG bus
    listener and the F087 delivery backstop can both insert; a retried DAG
    (new ``delivery_generation``) gets a row of its own. F099 Phase 2: a row
    with ``channel`` and ``session_id`` both NULL is keyed by ``intention_id``
    alone and is read only by the continuation; ``source_kind =
    'intention_report'`` rows are owner-facing (REPORT, QUESTION, PROPOSAL).
    """

    __tablename__ = "result_inbox"
    __table_args__ = (
        UniqueConstraint("source_kind", "source_id", "source_generation", "agent_id", name="uq_result_inbox_source"),
        CheckConstraint(
            "source_kind IN ('subtask', 'dag', 'intention_report', 'review')", name="chk_result_inbox_source_kind"
        ),
        CheckConstraint(
            "msg_type IN ('INFORM', 'FAILURE', 'BLOCKED', 'REPORT', 'QUESTION', 'PROPOSAL')",
            name="chk_result_inbox_msg_type",
        ),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    channel: Mapped[str | None] = mapped_column(Text)
    session_id: Mapped[str | None] = mapped_column(Text)
    source_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    msg_type: Mapped[str] = mapped_column(String(20), nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(Text)
    reply_to: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_session_id: Mapped[str | None] = mapped_column(Text)
    wake_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # F099: the intention this result belongs to (no FK: a failed check must
    # never cost a result its row). Phase 1 records it; nothing routes on it.
    intention_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # F099 Phase 2: the arrival a QUESTION or PROPOSAL row belongs to, and the
    # proposal a PROPOSAL row shows (no FK, like intention_id).
    arrival_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # Owner push (Phase 2d): quiet-hours deferral, send stamp, the Telegram message id.
    push_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    push_message_id: Mapped[int | None] = mapped_column(BigInteger)


class ChannelSession(Base):
    """F098: the latest session on a channel, persisted across restarts."""

    __tablename__ = "channel_sessions"
    __table_args__ = ({"schema": "heart"},)

    agent_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    channel: Mapped[str] = mapped_column(Text, primary_key=True)
    session_id: Mapped[str] = mapped_column(Text, nullable=False)
    last_active: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class OwnerUpdate(Base):
    """One owner-facing background message. Its read state is independent of inbox delivery."""

    __tablename__ = "owner_updates"
    __table_args__ = (UniqueConstraint("agent_id", "source_key"), {"schema": "heart"})

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MailReceipt(Base):
    """Independent checkpoints for each message. No body, login or model response."""

    __tablename__ = "mail_receipts"
    __table_args__ = {"schema": "nous_system"}

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    account: Mapped[str] = mapped_column(Text, primary_key=True)
    folder: Mapped[str] = mapped_column(Text, primary_key=True)
    uidvalidity: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    uid: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[str] = mapped_column(Text)
    tries: Mapped[int] = mapped_column(Integer, default=0)
    fact_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    handed_over: Mapped[bool] = mapped_column(Boolean, default=False)
    failed: Mapped[bool] = mapped_column(Boolean, default=False)
    marked: Mapped[bool] = mapped_column(Boolean, default=False)


class ReadAloud(Base):
    """Account voice, sealed provider credential and daily character count (migration 167)."""

    __tablename__ = "read_aloud"
    __table_args__ = {"schema": "nous_system"}

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, default="device")
    voice: Mapped[str] = mapped_column(Text, default="aura-2-thalia-en")
    daily_limit: Mapped[int] = mapped_column(Integer, default=10000)
    used_day: Mapped[date | None] = mapped_column(Date)
    used_chars: Mapped[int] = mapped_column(Integer, default=0)
    key_id: Mapped[str | None] = mapped_column(Text)
    nonce: Mapped[bytes | None] = mapped_column(LargeBinary)
    ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)


class ChatMessage(Base):
    """F127: one message of the owner's chat with Nous (migration 160 says what each column holds)."""

    __tablename__ = "chat_messages"
    __table_args__ = (UniqueConstraint("agent_id", "client_key"), {"schema": "heart"})

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="done")
    parts: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    steps: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    session_id: Mapped[str | None] = mapped_column(Text)
    reply_to: Mapped[int | None] = mapped_column(BigInteger)
    client_key: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ChatFile(Base):
    """An immutable chat file, pending until linked to a message."""

    __tablename__ = "chat_files"
    __table_args__ = {"schema": "heart"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("heart.chat_messages.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text, nullable=False)
    media_type: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    caption: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ResultInboxState(Base):
    """F098: when the result inbox was first switched on for an agent.

    Written once, by the first process that starts with the flag on. The
    reconciler repairs only results that finished after it, so enabling the
    flag never backfills history (F098 §4.6).
    """

    __tablename__ = "result_inbox_state"
    __table_args__ = ({"schema": "heart"},)

    agent_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    enabled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ResultMemoryLog(Base):
    """F098 Phase C: one write-or-skip decision per finished result.

    The primary key decides which writer owns a source. ``episode_id`` is
    committed in the same transaction as the episode, so a retry resumes at
    the chunk step instead of writing a second episode.
    """

    __tablename__ = "result_memory_log"
    __table_args__ = (
        CheckConstraint("source_kind IN ('subtask')", name="result_memory_log_source_kind_check"),
        CheckConstraint("decision IN ('write', 'skip')", name="result_memory_log_decision_check"),
        CheckConstraint(
            "state IN ('pending', 'written', 'skipped', 'failed')", name="result_memory_log_state_check"
        ),
        {"schema": "heart"},
    )

    agent_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    source_kind: Mapped[str] = mapped_column(String(20), primary_key=True)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    decision: Mapped[str] = mapped_column(String(10), nullable=False)
    reason: Mapped[str] = mapped_column(String(40), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False, default="pending", server_default="pending")
    episode_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("heart.episodes.id", ondelete="SET NULL"), nullable=True
    )
    chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    chunk_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Schedule(Base):
    """Scheduled or recurring task."""

    __tablename__ = "schedules"
    __table_args__ = (
        CheckConstraint(
            "schedule_type IN ('once', 'recurring')",
            name="chk_schedule_type",
        ),
        CheckConstraint(
            "concurrency_policy IN ('coalesce_if_active', 'skip_if_active', 'always_enqueue')",
            name="chk_schedule_concurrency_policy",
        ),
        CheckConstraint(
            "catch_up_policy IN ('skip_missed', 'enqueue_missed_with_cap')",
            name="chk_schedule_catch_up_policy",
        ),
        CheckConstraint(
            "catch_up_cap IS NULL OR catch_up_cap BETWEEN 1 AND 25",
            name="chk_schedule_catch_up_cap",
        ),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    task: Mapped[str] = mapped_column(Text, nullable=False)
    schedule_type: Mapped[str] = mapped_column(String(20), nullable=False)
    fire_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    interval_seconds: Mapped[int | None] = mapped_column(Integer)
    cron_expr: Mapped[str | None] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    last_fired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_fire_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fire_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    max_fires: Mapped[int | None] = mapped_column(Integer)
    notify: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default="120")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_by_session: Mapped[str | None] = mapped_column(String(200))
    metadata_: Mapped[dict] = mapped_column(
        "metadata", JSONB, nullable=False, server_default="{}"
    )
    model: Mapped[str | None] = mapped_column(String(100))
    frame_type: Mapped[str | None] = mapped_column(String(20))
    # F064.5 v1 (Episode reuse). See migration 045 for column semantics.
    continuation_turns: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    continuation_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    continuation_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    continuation_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # F101 (migration 091). Read only when NOUS_SCHEDULE_POLICIES_ENABLED is on.
    concurrency_policy: Mapped[str] = mapped_column(
        Text, nullable=False, default="coalesce_if_active", server_default="coalesce_if_active"
    )
    catch_up_policy: Mapped[str] = mapped_column(
        Text, nullable=False, default="skip_missed", server_default="skip_missed"
    )
    # NULL: NOUS_SCHEDULE_CATCH_UP_CAP.
    catch_up_cap: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ToolCache(Base):
    """Cached original content of compressed tool results (F020)."""

    __tablename__ = "tool_cache"
    __table_args__ = (
        UniqueConstraint("session_id", "hash_key", name="uq_tool_cache_session_hash"),
        {"schema": "heart"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[str] = mapped_column(Text, nullable=False)
    hash_key: Mapped[str] = mapped_column(Text, nullable=False)
    tool_name: Mapped[str] = mapped_column(Text, nullable=False)
    tool_input: Mapped[dict | None] = mapped_column(JSONB)
    original_content: Mapped[str] = mapped_column(Text, nullable=False)
    compressed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    item_count: Mapped[int | None] = mapped_column(Integer)


class DynamicCheckModel(Base):
    """F034.5: Dynamic heartbeat check definition."""

    __tablename__ = "dynamic_checks"
    __table_args__ = {"schema": "nous_system"}

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(String, nullable=False, default="nous")
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(String, nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    tools: Mapped[list] = mapped_column(ARRAY(String), server_default="{}")
    cron_expr: Mapped[str | None] = mapped_column(String, nullable=True)
    interval_seconds: Mapped[int] = mapped_column(Integer, default=3600)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=30)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    urgent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_by: Mapped[str] = mapped_column(String, default="conversation")
    last_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    run_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True)
    on_complete_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    on_complete_tools: Mapped[list] = mapped_column(ARRAY(String), nullable=False, server_default="{}")
    metadata_: Mapped[dict] = mapped_column(
        "metadata", JSONB, server_default="{}"
    )


# ---------------------------------------------------------------------------
# F038: Unified DAG Orchestration
# ---------------------------------------------------------------------------


class ExecutionDAG(Base):
    """Top-level DAG orchestration unit."""

    __tablename__ = "execution_dags"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled', 'partial')",
            name="chk_dag_status",
        ),
        CheckConstraint(
            "source IN ('conversation', 'critic', 'heartbeat', 'schedule')",
            name="chk_dag_source",
        ),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    source: Mapped[str] = mapped_column(
        String(30), nullable=False, default="conversation", server_default="conversation"
    )
    original_request: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    token_budget: Mapped[int | None] = mapped_column(Integer)
    tokens_consumed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    result_summary: Mapped[str | None] = mapped_column(Text)
    postmortem: Mapped[dict | None] = mapped_column(JSONB)
    # F064.2: per-DAG per-frame-type dispatch cap dict {frame_type: max}.
    # NULL means no per-DAG cap (env override or unlimited).
    max_concurrent_by_frame_type: Mapped[dict | None] = mapped_column(JSONB)
    # F087: delivery bookkeeping. Reaching terminal and having the result
    # delivered are separate transitions, so a crash between them re-delivers
    # on the next tick rather than losing the notification. delivered_at is
    # also set on give-up, with delivery_error naming the reason, so an
    # undeliverable DAG stops looping but stays visible.
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    delivery_error: Mapped[str | None] = mapped_column(Text)
    # Caches an AGENT-AUTHORED summary so a retry of a failed required channel
    # reuses it instead of paying for another LLM turn (and writing another
    # episode). The deterministic template is cheap and never cached here.
    delivery_summary: Mapped[str | None] = mapped_column(Text)
    # Optimistic-concurrency token naming WHICH terminal outcome a delivery is
    # for. Bumped by reactivate_for_retry; every delivery write is fenced on
    # the value observed when the DAG was loaded, so a stale in-flight delivery
    # cannot mark a newer outcome delivered.
    delivery_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # F098: where dag_create was called from. NULL for scheduler/heartbeat
    # DAGs. The result inbox routes the DAG's outcome to origin_channel.
    origin_channel: Mapped[str | None] = mapped_column(Text, nullable=True)
    origin_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # F101 (migration 091): the schedule whose run created this DAG, so the
    # DAG counts as that schedule's active run. NULL for every other DAG.
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    nodes: Mapped[list["DAGNode"]] = relationship(
        "DAGNode",
        back_populates="dag",
        cascade="all, delete-orphan",
        order_by="DAGNode.wave, DAGNode.name",
    )
    edges: Mapped[list["DAGEdge"]] = relationship(
        "DAGEdge", back_populates="dag", cascade="all, delete-orphan"
    )

    def __init__(self, **kwargs: object) -> None:
        kwargs.setdefault("description", "")
        kwargs.setdefault("status", "pending")
        kwargs.setdefault("source", "conversation")
        kwargs.setdefault("tokens_consumed", 0)
        kwargs.setdefault("delivery_attempts", 0)
        kwargs.setdefault("delivery_generation", 0)
        super().__init__(**kwargs)


class DAGNode(Base):
    """Individual execution unit within a DAG."""

    __tablename__ = "dag_nodes"
    __table_args__ = (
        # F066.1 adds 'skipped' to status; 'fix' to node_type.
        CheckConstraint(
            "status IN ('pending', 'ready', 'running', 'awaiting_check', 'awaiting_input', "
            "'completed', 'failed', 'blocked', 'cancelled', 'skipped')",
            name="chk_dag_node_status",
        ),
        CheckConstraint(
            "node_type IN ('subtask', 'check', 'gate', 'callback', 'fix', 'approval', 'wait')",
            name="chk_dag_node_type",
        ),
        # Harness Phase 3 (migration 076): where an answer came from, not who.
        CheckConstraint(
            "answer_source IN ('companion', 'deadline', 'automatic')",
            name="chk_dag_node_answer_source",
        ),
        UniqueConstraint("dag_id", "name", name="uq_dag_node_name"),
        # Harness Phase 3 (076): the sweep's node-driven query (spec §3.7).
        Index(
            "idx_dag_nodes_awaiting_input",
            "dag_id",
            postgresql_where=text("status = 'awaiting_input'"),
            sqlite_where=text("status = 'awaiting_input'"),
        ),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    dag_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("nous_system.execution_dags.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    node_type: Mapped[str] = mapped_column(String(20), nullable=False)
    subtask_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    check_name: Mapped[str | None] = mapped_column(String(200))
    wave: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    instructions: Mapped[str | None] = mapped_column(Text)
    tools: Mapped[list | None] = mapped_column(JSONB)
    # F123: the persona and the only tools a subtask node's worker gets (nous/worker_options.py); None: none.
    worker_options: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    frame_type: Mapped[str | None] = mapped_column(String(30))
    model: Mapped[str | None] = mapped_column(String(100))
    timeout_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=120, server_default="120"
    )
    completion_condition: Mapped[str | None] = mapped_column(String(100))
    completion_check: Mapped[str | None] = mapped_column(Text)
    completion_check_interval: Mapped[int | None] = mapped_column(Integer)
    max_check_attempts: Mapped[int | None] = mapped_column(Integer)
    check_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    awaiting_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # F064.1: per-node activity timestamp updated by runner._tool_loop on
    # every iteration boundary. NULL = no ping yet (wall-clock is fallback).
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # F064.1: per-node stall timeout. NULL or 0 disables. Clamped at insert.
    stall_timeout_seconds: Mapped[int | None] = mapped_column(Integer)
    result: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    tokens_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # F087: set in the same UPDATE that marks the node terminal, so the
    # re-entrant _sync_subtask_node cannot roll the same node's tokens into
    # the DAG total twice. An explicit flag rather than `tokens_used != 0`
    # because a node legitimately consuming zero tokens must still be counted.
    tokens_counted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    injected_context: Mapped[str | None] = mapped_column(Text)

    # F066.1 — fix-stage recovery. parent_node names the node a fix attaches
    # to; fix_actions is the allowed action vocabulary for free-form dispatch;
    # max_fix_attempts caps fix re-runs per parent; fix_attempts_used tracks
    # consumed attempts; expected_modes is reserved for Phase 2 typed
    # dispatch (Phase 1 ignores it).
    parent_node: Mapped[str | None] = mapped_column(String(100), nullable=True)
    fix_actions: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    max_fix_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    fix_attempts_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    expected_modes: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default="'[]'::jsonb"
    )

    # Harness Phase 2.8 (migration 080): the node is declared undoable —
    # the harness enforces that every tool call from it uses a compensable tool.
    undoable: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    # Harness Phase 3 (migration 076): an approval node owns its question,
    # deadline and answer. approval_spec is authored and immutable; the rest
    # is written by the conditional transitions in nous/dag (spec §3.2).
    approval_spec: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    resume_proposal_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    answer_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    surface_id: Mapped[str | None] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    answered_by: Mapped[str | None] = mapped_column(Text)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answer_source: Mapped[str | None] = mapped_column(Text)
    answer_history: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Migration 089: one entry per attempt a reset discarded (nous/dag/attempts.py).
    attempt_history: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Migration 093: a wait node's typed condition (nous/dag/waits.py). NULL for every other type.
    wait_for: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    dag: Mapped["ExecutionDAG"] = relationship("ExecutionDAG", back_populates="nodes")

    def __init__(self, **kwargs: object) -> None:
        kwargs.setdefault("description", "")
        kwargs.setdefault("status", "pending")
        kwargs.setdefault("wave", 0)
        kwargs.setdefault("timeout_seconds", 120)
        kwargs.setdefault("tokens_used", 0)
        kwargs.setdefault("tokens_counted", False)
        kwargs.setdefault("check_attempts", 0)
        super().__init__(**kwargs)


class DAGEdge(Base):
    """Dependency/cascade/context relationship between DAG nodes."""

    __tablename__ = "dag_edges"
    __table_args__ = (
        UniqueConstraint(
            "dag_id", "from_node_id", "to_node_id", "edge_type", name="uq_dag_edge"
        ),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    dag_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("nous_system.execution_dags.id", ondelete="CASCADE"),
        nullable=False,
    )
    from_node_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("nous_system.dag_nodes.id", ondelete="CASCADE"),
        nullable=False,
    )
    to_node_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("nous_system.dag_nodes.id", ondelete="CASCADE"),
        nullable=False,
    )
    edge_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default="dependency", server_default="dependency"
    )

    dag: Mapped["ExecutionDAG"] = relationship("ExecutionDAG", back_populates="edges")

    def __init__(self, **kwargs: object) -> None:
        kwargs.setdefault("edge_type", "dependency")
        super().__init__(**kwargs)


class WorkQueueItem(Base):
    """F064.6: per-agent record of an external work-queue item.

    `dispatched_at IS NULL` is the "claimed but not yet linked to a DAG"
    sentinel. The cross-tick reconciler queries this state to recover
    orphan rows from partial-commit failures. See migration 046 for
    column semantics.
    """

    __tablename__ = "work_queue_items"
    __table_args__ = (
        UniqueConstraint(
            "agent_id", "source", "external_id",
            name="uq_work_queue_external",
        ),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # NULL = claimed but not yet dispatched (reconciler sentinel)
    dispatched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dag_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    terminal_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

class A2uiPage(Base):
    """A self-contained companion page. Its data stays on the surface."""

    __tablename__ = "a2ui_pages"
    __table_args__ = {"schema": "nous_system"}

    surface_id: Mapped[str] = mapped_column(
        ForeignKey("nous_system.a2ui_surfaces.surface_id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    html: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    script_hashes: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class A2uiSurface(Base):
    """F092: authoritative current state of an A2UI companion surface.

    `components` + `data_model` are the snapshot a client hydrates from;
    the outbox (A2uiOutbox) is only the delta log for connected SSE
    streams. See migration 071 for column semantics.
    """

    __tablename__ = "a2ui_surfaces"
    __table_args__ = (
        CheckConstraint("priority BETWEEN 0 AND 2", name="ck_a2ui_priority"),
        {"schema": "nous_system"},
    )

    surface_id: Mapped[str] = mapped_column(Text, primary_key=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    catalog_id: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="live")
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    components: Mapped[list] = mapped_column(JSONB, nullable=False)
    data_model: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    allowed_actions: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list
    )
    dedup_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    nonce: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    trace_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # F092.1 (migration 072): server-authoritative micro-app spec — refine
    # options, data_sources, provenance markers, compose metadata. NULL for
    # template surfaces.
    app_spec: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # F097 (migration 077): push INTENT, written inside this row's INSERT
    # transaction when the surface was created AND was worth notifying about.
    # Never written by a later UPDATE — `updated_at` drives epoch checks and
    # cap eviction, and a second write would open a window in which a fast
    # resolve reads NULL and skips the dismiss.
    push_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class A2uiPushInstallation(Base):
    """F097: one Android install that can receive companion pushes.

    `installation_id` is a UUID the app mints once per install and is an
    identifier, not a credential. `fcm_token` is cleared (not deleted) when
    FCM reports the token is dead, so the row survives as a record of the
    install with its `last_error` intact.
    """

    __tablename__ = "a2ui_push_installations"
    __table_args__ = ({"schema": "nous_system"},)

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    installation_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    platform: Mapped[str] = mapped_column(Text, nullable=False, default="android")
    fcm_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    app_version: Mapped[str] = mapped_column(Text, nullable=False, default="")
    notifications_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class A2uiDevice(Base):
    """Migration 115: one companion device paired with this Nous.

    The device proves itself with a token it was given once; only the token's SHA-256 (``token_sha256``) is stored.
    ``installation_id`` is the device's push installation id. ``revoked_at`` ends the device (the row is kept). The
    migration holds the CHECKs and the partial unique index (one live device per installation id). Written and read by
    ``nous/api/companion_devices.py`` only. Not read by the ``db_query`` reader.
    """

    __tablename__ = "a2ui_devices"
    __table_args__ = ({"schema": "nous_system"},)

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    token_sha256: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    installation_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Migration 161: the owner has allowed this device to use the owner's chat. Off by default; only the owner sets it.
    chat_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))


class A2uiOutbox(Base):
    """F092: per-envelope delta log consumed by the companion SSE stream.

    `seq` is the SSE event id; BIGSERIAL allocation is visible only at
    commit, so readers must use the lag-window watermark (service.py),
    never a bare `seq > watermark` scan.
    """

    __tablename__ = "a2ui_outbox"
    __table_args__ = ({"schema": "nous_system"},)

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    surface_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("nous_system.a2ui_surfaces.surface_id", ondelete="CASCADE"),
        nullable=False,
    )
    envelope: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class A2uiAction(Base):
    """F092: durable audit record of a companion user action.

    This table IS the audit trail of companion actions. `ledger_entry_id`
    is reserved: it can reference `nous_system.execution_ledger.id`
    (harness Phase 1b, migration 074) but nothing populates it yet.
    See migration 071.
    """

    __tablename__ = "a2ui_actions"
    __table_args__ = ({"schema": "nous_system"},)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    surface_id: Mapped[str] = mapped_column(Text, nullable=False)
    action_name: Mapped[str] = mapped_column(Text, nullable=False)
    # Who acted: oauth2-proxy X-Forwarded-User/-Email when fronted, else
    # 'unattributed' — an audit row must never imply human consent the
    # server cannot demonstrate. Sweep-written rows use 'system:expiry'.
    actor: Mapped[str] = mapped_column(Text, nullable=False, default="unattributed")
    source_component_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    context: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    data_model: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    ledger_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


LEDGER_STATUSES: tuple[str, ...] = ("pending", "success", "error", "blocked", "unknown")
LEDGER_SIDE_EFFECTS: tuple[str, ...] = ("write", "external", "irreversible")


class ExecutionLedgerEntry(Base):
    """Harness Phase 1b: durable record of one side-effecting tool call.

    See migration 074. Written by ``nous.cognitive.ledger_store.LedgerStore``:
    'pending' before dispatch, closed after. Holds no free text or tool
    output (``durable_key_args``, ``_summary``) unless detail capture is on:
    then ``input_text`` and ``output_text`` hold the redacted, bounded call
    input and output (migration 086).
    """

    __tablename__ = "execution_ledger"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'success', 'error', 'blocked', 'unknown')",
            name="ck_execution_ledger_status",
        ),
        CheckConstraint(
            "side_effect_type IN ('write', 'external', 'irreversible')",
            name="ck_execution_ledger_side_effect",
        ),
        # Harness Phase 2b (migration 075): at most one LIVE row per key --
        # pending, success or unknown hold it; error and blocked free it.
        Index(
            "uq_execution_ledger_idempotency", "agent_id", "tool_name", "idempotency_key",
            unique=True,
            postgresql_where=text(
                "idempotency_key IS NOT NULL AND status IN ('pending', 'success', 'unknown')"),
            sqlite_where=text(
                "idempotency_key IS NOT NULL AND status IN ('pending', 'success', 'unknown')"),
        ),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    subtask_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dag_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dag_node_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    turn: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    side_effect_type: Mapped[str] = mapped_column(String(20), nullable=False)
    key_args: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Phase 2b: set just before a KEYED call is dispatched; NULL on a pending
    # keyed row = never sent, so the sweep may free its key.
    dispatched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Migration 086: the call's input and output, redacted and capped. NULL
    # unless NOUS_EXECUTION_LEDGER_DETAIL_ENABLED was on, or after retention.
    input_text: Mapped[str | None] = mapped_column(Text)
    output_text: Mapped[str | None] = mapped_column(Text)


class ProcessRunLog(Base):
    """Migration 077: per-phase runtime heartbeat for fault detection.

    One row per periodic memory-process execution (e.g. 'sleep/stale_scan').
    Written by ``ProcessRecorder``; consumed by ``ProcessFaultCheck``.
    Fail-open: recorder errors never block the owning process.
    """

    __tablename__ = "process_run_log"
    __table_args__ = (
        CheckConstraint(
            "status IN ('started', 'finished', 'error', 'skipped')",
            name="ck_process_run_log_status",
        ),
        Index(
            "process_run_log_agent_process_idx",
            "agent_id", "process_name", "started_at",
        ),
        {"schema": "nous_system"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    process_name: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="started"
    )
    items_examined: Mapped[int | None] = mapped_column(Integer, nullable=True)
    items_changed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_: Mapped[dict | None] = mapped_column(
        "metadata", JSONB, nullable=True
    )


class CompensationSnapshot(Base):
    """Harness Phase 2.8: prior state before a compensable tool call.

    See migration 080. Linked to an execution ledger row; the compensator
    reads ``snapshot_data`` to undo the call on ``review.revert``.
    ``reverted_at IS NOT NULL`` makes double revert a no-op.

    For write_file, ``snapshot_data`` holds the previous file CONTENT
    (``prior_b64``, up to 1 MiB, not encrypted) -- unlike the ledger, which
    keeps only a hash of what was written. It is dropped when the snapshot
    is reverted; the row itself goes when its ledger row is pruned.
    """

    __tablename__ = "compensation_snapshots"
    __table_args__ = ({"schema": "nous_system"},)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    ledger_entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False,
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    tool_name: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_data: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    reverted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revert_result: Mapped[str | None] = mapped_column(Text, nullable=True)


class TaskScore(Base):
    """Migration 087: one deterministic row per finished task and scorer version.

    A subtask is the unit that is scored (a leaf). A DAG run and an intention root get a roll-up row with
    ``score`` NULL that holds counts only. Telemetry, in a schema of its own (``scoring``) that is meant to be owned
    by a separate database role, so the app can read the scores and not write them; until that role exists the app
    role owns the schema. Written only by ``nous.observability.task_score_job`` (a one-shot command meant to run as
    a separate service under that role), read by ``GET /dashboard/autonomy``, exposed to no agent tool.
    ``evidence`` holds the ids behind each count. See ``nous.observability.task_scoring``.
    """

    __tablename__ = "task_scores"
    __table_args__ = (
        UniqueConstraint("agent_id", "task_kind", "task_id", "scorer_version", name="uq_task_scores_task"),
        CheckConstraint("task_kind IN ('subtask', 'dag', 'intention')", name="ck_task_scores_kind"),
        # task_scoring.OUTCOMES. A database created before scorer v5 is brought to this list by
        # scripts/ops/db_roles.sql (the scoring schema is the administrator's, not a migration's).
        CheckConstraint(
            "outcome IN ('done_self', 'done_verified', 'done_checked', 'partial', 'failed', 'not_scored')",
            name="ck_task_scores_outcome",
        ),
        CheckConstraint("score IS NULL OR task_kind = 'subtask'", name="ck_task_scores_leaf_only"),
        CheckConstraint("outcome <> 'not_scored' OR score IS NULL", name="ck_task_scores_not_scored"),
        Index("idx_task_scores_agent_version_finished", "agent_id", "scorer_version", "finished_at"),
        {"schema": "scoring"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    task_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    task_id: Mapped[str] = mapped_column(Text, nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    scorer_version: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    not_scored_reason: Mapped[str | None] = mapped_column(String(20), nullable=True)
    owner_grade: Mapped[str | None] = mapped_column(String(20), nullable=True)
    owner_overrides: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    unverified_claims: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    harness_errors: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    refusals: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    children_scored: Mapped[int | None] = mapped_column(Integer, nullable=True)
    children_mean_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    settled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    evidence: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    first_scored_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    scored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ScorerHeartbeat(Base):
    """Migration 088: one row per agent saying when the scoring command last ran and how that pass ended.

    Every pass overwrites it: ``last_run_at``, ``last_status`` and ``last_error`` (the exception class name, never its
    message) describe the latest pass, ok or error; ``last_ok_at`` and ``rows_submitted`` the latest one that
    committed, in the same transaction as its scores. Telemetry in the ``scoring`` schema beside ``TaskScore``: written
    only by ``nous.observability.task_score_job``, read by ``GET /dashboard/autonomy``, exposed to no agent tool.
    """

    __tablename__ = "scorer_heartbeat"
    __table_args__ = (
        CheckConstraint("last_status IN ('ok', 'error')", name="ck_scorer_heartbeat_status"),
        CheckConstraint("(last_status = 'error') = (last_error IS NOT NULL)", name="ck_scorer_heartbeat_error"),
        {"schema": "scoring"},
    )

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scorer_version: Mapped[int] = mapped_column(Integer, nullable=False)
    last_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_status: Mapped[str] = mapped_column(String(8), nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(120), nullable=True)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rows_submitted: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CheckAudit(Base):
    """Migration 090: the owner's spot check of one sampled subtask whose own DAG node check passed.

    Written by the app: ``nous.audits.check_audit`` inserts the row (``surface_id`` NULL), pushes the weekly card, then
    sets ``surface_id``; the ``audit.verdict`` action sets ``verdict``, ``actor`` and ``answered_at`` once, on a row
    whose ``surface_id`` is the card's own. Read by the task scorer (``task_score_gatherer``), exposed to no agent tool.
    ``check_kind`` is ``task_scoring.check_kind`` of the node's ``completion_check``.
    """

    __tablename__ = "check_audits"
    __table_args__ = (
        UniqueConstraint("agent_id", "task_id", name="uq_check_audits_task"),
        CheckConstraint("verdict IN ('right', 'wrong')", name="ck_check_audits_verdict"),
        Index("idx_check_audits_agent_kind_answered", "agent_id", "check_kind", "answered_at"),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    task_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    node_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    check_kind: Mapped[str] = mapped_column(Text, nullable=False)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    surface_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor: Mapped[str | None] = mapped_column(Text, nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ProfileCard(Base):
    """Migration 096: the bounded profile card, one row per agent.

    Written by ``nous.heart.profile_card``: the sleep phase and ``POST /profile-card/rebuild`` replace ``entries``
    (the old ones move to ``previous_entries``); ``DELETE /profile-card/entries/{id}`` moves one line's text to
    ``rejected``. Each entry is ``{id, text, fact_ids}``.
    """

    __tablename__ = "profile_card"
    __table_args__ = ({"schema": "nous_system"},)

    agent_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    entries: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    previous_entries: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    source_hash: Mapped[str] = mapped_column(Text, nullable=False)
    rejected: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class EntityProfile(Base):
    """Migration 123 (F119): one entity's profile, one row per agent and entity key.

    Written by ``nous.heart.entity_profile``: the sleep phase and ``POST /entity-profiles/rebuild`` replace ``lines``
    (the lines that leave are added to ``previous_lines``). Each line is ``{id, text, fact_ids, said_on, date_from}``.
    ``status`` is ``profile``, ``not_entity``, ``owner``, ``asked`` or ``failed``; ``active`` is the soft delete.
    ``owner_verdict`` (migration 125) is null or the owner's ``{verdict: "not_entity", by, at}``.
    """

    __tablename__ = "entity_profile"
    __table_args__ = ({"schema": "nous_system"},)

    agent_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    entity_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    lines: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    previous_lines: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    rejected: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    source_hash: Mapped[str] = mapped_column(Text, nullable=False)
    fact_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    source_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # none_as_null: a verdict taken back is SQL NULL (what the writer and the list test), not a JSON null.
    owner_verdict: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    written_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class MemoryWriteHealthDaily(Base):
    """Migration 099: the daily memory write-health rollup, one row per agent per UTC day.

    Written by ``nous.observability.memory_write_health`` (the hourly ``memory_write_health`` heartbeat check); the
    current day's row is overwritten on each run. Read by the dashboard and by the ``db_query`` reader.
    """

    __tablename__ = "memory_write_health_daily"
    __table_args__ = ({"schema": "nous_system"},)

    agent_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    metrics: Mapped[dict] = mapped_column(JSONB, nullable=False)
    metrics_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ToolCallLog(Base):
    """Migration 100 (F108): one tool call the model asked for, refused and gated calls included.

    Written by the runner's recorder while ``NOUS_TOOL_CALL_LOG_ENABLED`` is on. ``call_index`` is the call's 0-based
    place in its turn across stream segments; ``tool_name`` is canonical, ``tool_name_called`` what the model sent;
    ``input_text``, ``result_preview`` and ``reason`` are redacted and capped by the writer. ``turn_id`` names an
    ``AgentTurnLog`` row (no foreign key: the turn row is written after its calls). ``result_text`` (migration 104) is
    the redacted full result of a call whose preview was cut, at most 20,000 characters, cleared after the model-call
    text retention. Read by the app and by the ``db_query`` reader, which never reads ``result_text``. The indexes are
    in the migration.
    """

    __tablename__ = "tool_call_log"
    __table_args__ = ({"schema": "nous_system"},)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    turn_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    call_index: Mapped[int] = mapped_column(Integer, nullable=False)
    work_kind: Mapped[str] = mapped_column(Text, nullable=False)
    context_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    subtask_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dag_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dag_node_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    tool_name: Mapped[str] = mapped_column(Text, nullable=False)
    tool_name_called: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    result_preview: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    result_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    is_error: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    error_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    refused_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ledger_entry_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)


class AgentTurnLog(Base):
    """Migration 100 (F108): one agent turn; ``id`` is the turn's ``turn_id``, supplied by the runner.

    Written when the turn ends, while ``NOUS_TOOL_CALL_LOG_ENABLED`` is on. ``trigger_text`` and ``reply_text`` are
    redacted and capped by the writer. The ``db_query`` reader reads every column except the text ones
    (``trigger_text``, ``reply_text``, ``error``, ``critic``, ``claim_check``: ``scripts/ops/db_roles.sql`` section 5d).
    Turn numbers repeat after compaction: order turns by ``started_at``. The indexes are in the migration.

    Migration 106 (F110): ``frame_reason`` (``FrameSelection.match_method``: why the frame was chosen),
    ``critic_frame`` (the frame the critic's model recommended: a frame id, or ``unknown`` for anything else, never its
    text; NULL when the critic did not run or its model gave no frame) and ``had_error`` (the turn ended with an
    error). Labels, unlike the text and JSON columns: the reader's grant can name them once
    ``scripts/ops/db_roles.sql`` lists them.
    """

    __tablename__ = "agent_turn_log"
    __table_args__ = ({"schema": "nous_system"},)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    turn_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    work_kind: Mapped[str] = mapped_column(Text, nullable=False)
    context_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    frame_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    frame_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    critic_frame: Mapped[str | None] = mapped_column(Text, nullable=True)
    had_error: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    trigger_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    memory_context: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    critic: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    claim_check: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    reply_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    tool_call_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ModelCallLog(Base):
    """Migration 101 (F108): one model call, or one minute of embedding or rerank calls (``call_count``).

    Written by the clients' recorder while ``NOUS_MODEL_CALL_LOG_ENABLED`` is on. ``purpose`` is ``unlabelled`` when the
    caller named none; ``label_source`` says where it came from (``explicit``, ``context`` or ``none``). ``input_total``
    is computed by the database. ``error_text`` is redacted and capped by the writer. The context columns are the
    runner's estimate (``section_tokens_est`` is ``context_log.token_breakdown`` renamed: a ``token_`` prefix trips the
    reader's credential check). ``turn_id`` names an ``AgentTurnLog`` row (no foreign key). Read by the app and by the
    ``db_query`` reader. The indexes are in the migration.
    """

    __tablename__ = "model_call_log"
    __table_args__ = ({"schema": "nous_system"},)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    group_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    is_fallback: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    label_source: Mapped[str] = mapped_column(Text, nullable=False)
    call_kind: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    turn_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    frame_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    subtask_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dag_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_estimated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    input_uncached: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_read: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_write: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_total: Mapped[int | None] = mapped_column(
        Integer,
        Computed("coalesce(input_uncached,0)+coalesce(cache_read,0)+coalesce(cache_write,0)", persisted=True),
        nullable=True,
    )
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default="1")
    call_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    section_tokens_est: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    total_tokens_est: Mapped[int | None] = mapped_column(Integer, nullable=True)
    context_window_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    utilization_pct: Mapped[float | None] = mapped_column(REAL, nullable=True)
    sections_present = mapped_column(ARRAY(Text), nullable=True)
    tools_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_names = mapped_column(ARRAY(Text), nullable=True)
    messages_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message_roles: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    loaded_facts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    loaded_decisions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    loaded_procedures: Mapped[int | None] = mapped_column(Integer, nullable=True)
    loaded_episodes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recent_conversations: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_break: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    cache_break_components = mapped_column(ARRAY(Text), nullable=True)
    cache_break_tokens_lost: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ModelCallAttempt(Base):
    """Migration 101 (F108): one HTTP attempt of a model call (its retries are its attempts), deleted with the call.

    ``error_text`` is redacted and capped by the writer. Read by the app and by the ``db_query`` reader.
    """

    __tablename__ = "model_call_attempt"
    __table_args__ = ({"schema": "nous_system"},)

    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("nous_system.model_call_log.id", ondelete="CASCADE"), primary_key=True
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_no: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_text: Mapped[str | None] = mapped_column(Text, nullable=True)


class ModelTextBlock(Base):
    """Migration 102 (F108): one block of model-call text (a system block, a message, the tool list or a response),
    stored once per agent under the sha256 hex of its body.

    Written by the model-call text store while ``NOUS_MODEL_CALL_TEXT_ENABLED`` (and the numbers) are on. ``body`` is
    redacted, its base64 attachments replaced and cut at ``NOUS_MODEL_CALL_TEXT_BLOCK_MAX_CHARS`` by the writer.
    ``created_at`` means last used: every store that sends the block again touches it. Not read by the ``db_query``
    reader.
    """

    __tablename__ = "model_text_block"
    __table_args__ = ({"schema": "nous_system"},)

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    hash: Mapped[str] = mapped_column(Text, primary_key=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    size_chars: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ModelCallBlockRef(Base):
    """Migration 102 (F108): one block of a model call, in order (``part`` then ``ord``), deleted with the call.

    ``part`` is ``system``, ``messages``, ``tools`` or ``response``. Not read by the ``db_query`` reader. The indexes
    are in the migration.
    """

    __tablename__ = "model_call_block_ref"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agent_id", "block_hash"], ["nous_system.model_text_block.agent_id", "nous_system.model_text_block.hash"]
        ),
        {"schema": "nous_system"},
    )

    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("nous_system.model_call_log.id", ondelete="CASCADE"), primary_key=True
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    part: Mapped[str] = mapped_column(Text, primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, primary_key=True)
    block_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ToolNote(Base):
    """Migration 103 (F108): a note about a repeated tool mistake, or a closed (declined or guard) pattern row.

    A closed row is inactive with an empty ``note_text`` and ``retired`` = ``{reason, at}``; it only blocks a
    re-review. Caps count rows with ``active`` and a non-empty ``note_text``. Written and read by the app only;
    ``ToolNoteStore`` owns every write. At most one active note per (agent, tool, kind, key).
    """

    __tablename__ = "tool_note"
    __table_args__ = (
        CheckConstraint("length(note_text) <= 300", name="tool_note_note_text_check"),
        Index(
            "uq_tool_note_active_pattern",
            "agent_id",
            "tool_name",
            "pattern_kind",
            "pattern_key",
            unique=True,
            postgresql_where=text("active"),
            sqlite_where=text("active"),
        ),
        Index("idx_tool_note_agent_created", "agent_id", "created_at"),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    tool_name: Mapped[str] = mapped_column(Text, nullable=False)
    pattern_kind: Mapped[str] = mapped_column(Text, nullable=False)
    pattern_key: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    note_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    baseline_rate: Mapped[float] = mapped_column(Float, nullable=False)
    baseline_calls: Mapped[int] = mapped_column(Integer, nullable=False)
    baseline_hits: Mapped[int] = mapped_column(Integer, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    retired: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    judged: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class McpServer(Base):
    """Migration 109 (F112): one external MCP server the agent may use.

    ``name`` is the middle part of its tools' names (``mcp__<name>__<tool>``); the migration's CHECK holds its shape.
    ``url`` is https with no credential in it, or http (migration 111) for a host the owner named in
    ``NOUS_MCP_CLIENT_ALLOW_PRIVATE_HOSTS``: the table holds the scheme, the application the list.
    ``background``: the owner's "available to background work" switch.
    Written by ``python -m nous.mcp_client.seed`` (``McpRegistry``), read by the MCP client at startup. Its stored
    credential, if any, is a row of ``nous_system.mcp_server_secrets`` (``McpServerSecret``). Not read by the
    ``db_query`` reader.
    """

    __tablename__ = "mcp_servers"
    __table_args__ = (
        UniqueConstraint("agent_id", "name", name="mcp_servers_agent_id_name_key"),
        CheckConstraint("transport IN ('streamable_http')", name="mcp_servers_transport_check"),
        CheckConstraint("team_artifact_max_bytes BETWEEN 0 AND 16777216", name="mcp_servers_team_artifact_limit"),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    transport: Mapped[str] = mapped_column(
        Text, nullable=False, default="streamable_http", server_default="streamable_http"
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    background: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Migration 112: the owner's "its images may reach the model" switch.
    images: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    file_operations: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    team_artifact_max_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    call_timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default="30")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class McpServerTool(Base):
    """Migration 109 (F112): one tool an MCP server listed, with the owner's permission for it.

    ``tool`` is the server's own name (sent back to it unchanged); ``description`` and ``input_schema`` are as the
    server listed them. ``permission``: ``allow`` is registered at startup; ``deny`` and ``ask`` are not (PR 1 has no
    approval path). Written by the seed command, read by the MCP client at startup.
    """

    __tablename__ = "mcp_server_tools"
    __table_args__ = (
        UniqueConstraint("agent_id", "server_id", "tool", name="mcp_server_tools_agent_id_server_id_tool_key"),
        CheckConstraint("permission IN ('allow', 'deny', 'ask')", name="mcp_server_tools_permission_check"),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    server_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("nous_system.mcp_servers.id"), nullable=False
    )
    tool: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    input_schema: Mapped[dict] = mapped_column(JSONB, nullable=False)
    read_only_hint: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    permission: Mapped[str] = mapped_column(Text, nullable=False, default="deny", server_default="deny")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class McpServerSecret(Base):
    """Migration 110 (F112 PR 2c): an MCP server's stored credential, sealed (``nous/mcp_client/secrets.py``).

    At most one per server (headers, or from PR 2d an OAuth record). ``nonce`` and ``ciphertext`` (AES-256-GCM, the
    tag included) open only with the key in ``NOUS_MCP_CLIENT_KEY_FILE`` and associated data naming the agent, the
    server's name, its URL and ``kind``; ``key_id`` names the key. ``header_names`` is plain, for display. ``id`` is
    the credential's version: the owner's set or replace deletes the row and inserts a new one. Goes with its server
    (ON DELETE CASCADE). Written by the owner's routes, read by the MCP client. Not read by the ``db_query`` reader.
    """

    __tablename__ = "mcp_server_secrets"
    gmail_check: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    __table_args__ = (
        UniqueConstraint("server_id", name="mcp_server_secrets_server_id_key"),
        CheckConstraint("kind IN ('headers', 'oauth')", name="mcp_server_secrets_kind_check"),
        {"schema": "nous_system"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    server_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("nous_system.mcp_servers.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    key_id: Mapped[str] = mapped_column(Text, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    header_names: Mapped[list] = mapped_column(ARRAY(Text), nullable=False, default=list, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CommandKey(Base):
    """A write-only credential for the environment of an individual command."""

    __tablename__ = "command_keys"
    __table_args__ = {"schema": "nous_system"}

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, primary_key=True)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    unattended: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    key_id: Mapped[str] = mapped_column(Text, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_used: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SandboxService(Base):
    __tablename__ = "sandbox_services"
    __table_args__ = (UniqueConstraint("agent_id", "name"), {"schema": "nous_system"})

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    definition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    version: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, default=uuid.uuid4)


class SandboxServiceKey(Base):
    __tablename__ = "sandbox_service_keys"
    __table_args__ = ({"schema": "nous_system"},)

    service_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("nous_system.sandbox_services.id", ondelete="CASCADE"), primary_key=True
    )
    key_id: Mapped[str] = mapped_column(Text, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class ProviderJob(Base):
    """One durable asynchronous provider submission slot of a team goal."""

    __tablename__ = "provider_jobs"
    __table_args__ = (UniqueConstraint("goal_id", "slot"), {"schema": "brain"})
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    goal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("brain.goals.id", ondelete="CASCADE"))
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    slot: Mapped[str] = mapped_column(Text, nullable=False)
    service: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[str] = mapped_column(Text, nullable=False)
    request_hash: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    provider_id: Mapped[str | None] = mapped_column(Text)
    result: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))
    polls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    next_poll: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SandboxServiceClaim(Base):
    __tablename__ = "sandbox_service_claims"
    __table_args__ = ({"schema": "nous_system"},)

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("heart.subtasks.id", ondelete="CASCADE"), primary_key=True
    )
    name: Mapped[str] = mapped_column(Text, primary_key=True)


class AutonomySetting(Base):
    """Migration 116 (F115): one limit the owner changed on the dashboard; ``key`` is a key of
    ``nous/autonomy/registry.py`` and ``value`` its JSON value. Written and read by ``nous/autonomy/store.py`` only.
    Not read by the ``db_query`` reader."""

    __tablename__ = "autonomy_settings"
    __table_args__ = ({"schema": "nous_system"},)

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_by: Mapped[str] = mapped_column(Text, nullable=False)


class AutonomySettingLog(Base):
    """Migration 116 (F115): one change of a limit or of a tool's setting: the value before and after (NULL is the
    host's value or the default), the proof the owner's route accepted (``actor``) and when. Written in the same
    transaction as the change, by ``nous/autonomy/store.py`` only. Not read by the ``db_query`` reader."""

    __tablename__ = "autonomy_settings_log"
    __table_args__ = ({"schema": "nous_system"},)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    key: Mapped[str] = mapped_column(Text, nullable=False)
    old_value: Mapped[Any] = mapped_column(JSONB(none_as_null=True), nullable=True)
    new_value: Mapped[Any] = mapped_column(JSONB(none_as_null=True), nullable=True)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ToolGuardRow(Base):
    """Migration 116 (F115): the owner's setting of one tool for one scope (``background``: every turn nobody
    converses in). The migration holds the CHECKs on ``scope``, ``setting`` and ``destructive_guard``. Written and
    read by ``nous/autonomy/store.py`` only. Not read by the ``db_query`` reader."""

    __tablename__ = "tool_guard"
    __table_args__ = ({"schema": "nous_system"},)

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    tool: Mapped[str] = mapped_column(Text, primary_key=True)
    setting: Mapped[str] = mapped_column(Text, nullable=False)
    destructive_guard: Mapped[str] = mapped_column(Text, nullable=False, server_default="common")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_by: Mapped[str] = mapped_column(Text, nullable=False)


class SandboxRelayClaim(Base):
    __tablename__ = "sandbox_relay_claims"
    __table_args__ = (CheckConstraint("calls BETWEEN 1 AND 32"), {"schema": "nous_system"})

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("heart.subtasks.id", ondelete="CASCADE"), primary_key=True
    )
    name: Mapped[str] = mapped_column(Text, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, nullable=False)
