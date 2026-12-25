"""Calibration engine for computing decision accuracy metrics.

All metrics are computed via SQL aggregation — no row-level loading into Python.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import case, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from nous.brain.schemas import GRADED_OUTCOMES, CalibrationReport
from nous.storage.models import Decision, DecisionReason

# F118 on for decisions (the owner's switch ``outside_judge_decisions_mode``): the first outside judge's latest verdict
# on a decision replaces its own outcome in calibration (here and the dashboard's calibration screen), and only there,
# when it is a grade the judge is sure of.
# The brain imports nothing of nous.judge (tests/test_outside_judge_wiring.py); a test pins these two to its constants.
OUTSIDE_JUDGE = "background_model"  # nous.judge.model_judge.NAME, the first judge
OUTSIDE_VERSION = "dj-3"  # nous.judge.instructions.INSTRUCTION_VERSION, the current decision instructions
OUTSIDE_MIN_CONFIDENCE = 0.7
OUTSIDE_UNCHECKED_LABEL = "result_not_checked"
_GRADED_SQL = ", ".join(f"'{o}'" for o in GRADED_OUTCOMES)


def outside_outcome_sql(decisions: str) -> str:
    """The outcome of the decision row ``decisions`` (a table name or alias) as calibration reads it with the switch
    on: the first judge's ``ok`` verdict on it under the current instructions (``OUTSIDE_VERSION``, one row per
    version by ``uq_judge_verdicts_subject``; an older version's verdict never counts) when that is a graded outcome
    with a confidence of at least ``OUTSIDE_MIN_CONFIDENCE`` and without ``OUTSIDE_UNCHECKED_LABEL``, and judged on the
    decision's current grade (its claim time not before the decision's latest ``reviewed_at``: a grade given again
    later makes the older verdict stale); else its own outcome. Only a decision the agent graded takes the judge's
    grade (noise, superseded and pending stay as they are). One SQL text for both readers, so the brain's report and
    the dashboard agree; its values are code constants."""
    d = decisions
    return f"""(CASE WHEN {d}.outcome IN ({_GRADED_SQL}) THEN COALESCE((
        SELECT CASE WHEN v.verdict IN ({_GRADED_SQL})
                         AND v.confidence >= CAST({OUTSIDE_MIN_CONFIDENCE} AS real)
                         AND NOT v.labels @> '["{OUTSIDE_UNCHECKED_LABEL}"]'::jsonb
                    THEN v.verdict END
        FROM nous_system.judge_verdicts v
        WHERE v.agent_id = {d}.agent_id AND v.subject_kind = 'decision' AND v.subject_id = {d}.id
          AND v.judge_name = '{OUTSIDE_JUDGE}' AND v.judge_version = '{OUTSIDE_VERSION}' AND v.status = 'ok'
          AND ({d}.reviewed_at IS NULL OR v.claim_at >= {d}.reviewed_at)
        LIMIT 1), {d}.outcome) ELSE {d}.outcome END)"""


def outside_outcome() -> Any:
    """``outside_outcome_sql`` for the ORM's ``brain.decisions``."""
    return literal_column(outside_outcome_sql(Decision.__table__.fullname))


def _scoring(agent_id: str, decisions_mode: str):
    """Use the same outcomes and denominator in every calibration breakdown."""
    outcome = Decision.outcome
    if decisions_mode == "on":
        outcome = outside_outcome()
    # Outcome binary mapping for SQL
    outcome_binary = case(
        (outcome == "success", 1.0),
        (outcome == "partial", 0.5),
        else_=0.0,
    )

    # Directional accuracy: correct if confidence direction matches outcome
    is_correct = case(
        (
            (Decision.confidence >= 0.5) & (outcome.in_(["success", "partial"])),
            1.0,
        ),
        (
            (Decision.confidence < 0.5) & (outcome == "failure"),
            1.0,
        ),
        else_=0.0,
    )

    # Base filter: scorable decisions for this agent. Only the three
    # prediction outcomes count toward calibration — 'noise' and
    # 'superseded' are non-predictions (sweep artifact / replaced) and
    # 'pending'/NULL are unresolved, so all are excluded from the
    # Brier/ECE denominator (in_() drops NULL too).
    # Exclude abandoned decisions (outcome='failure', confidence=0.0) which
    # contribute (0.0 - 0.0)^2 = 0.0 to Brier score, artificially improving it
    reviewed_filter = (
        (Decision.agent_id == agent_id)
        & (outcome.in_(GRADED_OUTCOMES))
        & ~((Decision.outcome == "failure") & (Decision.confidence == 0.0))
    )

    return outcome, outcome_binary, is_correct, reviewed_filter


async def model_stats(session: AsyncSession, agent_id: str, decisions_mode: str) -> dict:
    _, outcome_binary, correct, reviewed = _scoring(agent_id, decisions_mode)
    rows = await session.execute(
        select(
            Decision.model,
            func.count().label("count"),
            func.avg(correct).label("accuracy"),
            func.avg(func.power(Decision.confidence - outcome_binary, 2)).label("brier_score"),
        )
        .where(reviewed)
        .group_by(Decision.model)
        .order_by(func.count().desc(), Decision.model)
    )
    return {
        row.model or "Not recorded": {
            "count": row.count,
            "accuracy": float(row.accuracy) if row.count >= 20 else None,
            "brier_score": float(row.brier_score) if row.count >= 20 else None,
        }
        for row in rows
    }


class CalibrationEngine:
    """Compute calibration metrics from Postgres data. ``settings`` (optional) is read at each compute, so the owner's
    switch ``outside_judge_decisions_mode`` applies at once."""

    def __init__(self, settings: Any = None) -> None:
        self._settings = settings

    async def compute(self, session: AsyncSession, agent_id: str) -> CalibrationReport:
        """Compute full calibration report.

        Metrics:
        1. Brier Score = mean((confidence - outcome_binary)^2)
           - outcome_binary: success=1, partial=0.5, failure=0
        2. Accuracy = directional agreement (confidence >= 0.5 AND outcome in success/partial,
                      OR confidence < 0.5 AND outcome = failure)
        3. Confidence stats = mean and stddev of all confidence values
        4. Per-category breakdown = {category: {count, accuracy, brier_score}}
        5. Per-reason-type breakdown = {type: {count, brier_score}}
        """
        mode = getattr(self._settings, "outside_judge_decisions_mode", "off")
        outcome, outcome_binary, is_correct, reviewed_filter = _scoring(agent_id, mode)

        # --- Total and reviewed counts ---
        # Exclude abandoned decisions (outcome='failure', confidence=0.0) from
        # reviewed count, consistent with the Brier score filter
        count_result = await session.execute(
            select(
                func.count().label("total"),
                func.count()
                .filter(
                    (outcome.in_(GRADED_OUTCOMES)) & ~((Decision.outcome == "failure") & (Decision.confidence == 0.0))
                )
                .label("reviewed"),
            ).where(Decision.agent_id == agent_id)
        )
        counts = count_result.one()
        total_decisions = counts.total
        reviewed_decisions = counts.reviewed

        # If no reviewed decisions, return early with nulls
        if reviewed_decisions == 0:
            return CalibrationReport(
                total_decisions=total_decisions,
                reviewed_decisions=0,
            )

        # --- Brier score, accuracy, confidence stats ---
        brier_expr = func.power(Decision.confidence - outcome_binary, 2)

        stats_result = await session.execute(
            select(
                func.avg(brier_expr).label("brier_score"),
                func.avg(is_correct).label("accuracy"),
                func.avg(Decision.confidence).label("confidence_mean"),
                func.stddev(Decision.confidence).label("confidence_stddev"),
            ).where(reviewed_filter)
        )
        stats = stats_result.one()

        # --- Per-category breakdown ---
        cat_result = await session.execute(
            select(
                Decision.category,
                func.count().label("count"),
                func.avg(is_correct).label("accuracy"),
                func.avg(brier_expr).label("brier_score"),
            )
            .where(reviewed_filter)
            .group_by(Decision.category)
        )
        category_stats = {}
        for row in cat_result:
            category_stats[row.category] = {
                "count": row.count,
                "accuracy": float(row.accuracy) if row.accuracy is not None else None,
                "brier_score": (float(row.brier_score) if row.brier_score is not None else None),
            }

        # --- Per-reason-type breakdown ---
        # Use a subquery to deduplicate: one row per (decision, reason_type)
        # so a decision with N reasons of the same type only contributes its
        # Brier error once per type.
        reason_brier = func.power(Decision.confidence - outcome_binary, 2)

        deduped = (
            select(
                DecisionReason.type.label("reason_type"),
                Decision.id.label("decision_id"),
                reason_brier.label("brier"),
            )
            .join(DecisionReason, DecisionReason.decision_id == Decision.id)
            .where(reviewed_filter)
            .group_by(DecisionReason.type, Decision.id, Decision.confidence, Decision.outcome)
            .subquery()
        )

        reason_result = await session.execute(
            select(
                deduped.c.reason_type,
                func.count().label("count"),
                func.avg(deduped.c.brier).label("brier_score"),
            ).group_by(deduped.c.reason_type)
        )
        reason_type_stats = {}
        for row in reason_result:
            reason_type_stats[row.reason_type] = {
                "count": row.count,
                "brier_score": (float(row.brier_score) if row.brier_score is not None else None),
            }

        return CalibrationReport(
            total_decisions=total_decisions,
            reviewed_decisions=reviewed_decisions,
            brier_score=(float(stats.brier_score) if stats.brier_score is not None else None),
            accuracy=float(stats.accuracy) if stats.accuracy is not None else None,
            confidence_mean=(float(stats.confidence_mean) if stats.confidence_mean is not None else None),
            confidence_stddev=(float(stats.confidence_stddev) if stats.confidence_stddev is not None else None),
            category_stats=category_stats,
            model_stats=await model_stats(session, agent_id, mode),
            reason_type_stats=reason_type_stats,
        )
