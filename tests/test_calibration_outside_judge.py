"""F118 on for decisions: with the owner's switch ``outside_judge_decisions_mode`` on, calibration reads the first
outside judge's latest sure grade of a decision in place of its own outcome (real Postgres, rolled back)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from nous.api.dashboard_queries import get_calibration_data
from nous.brain import calibration
from nous.brain.calibration import CalibrationEngine
from nous.judge import model_judge
from nous.judge.instructions import INSTRUCTION_VERSION
from nous.storage.models import Decision, DecisionReason

pytestmark = pytest.mark.postgres_only

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


async def _decision(session, agent: str, outcome: str, *, reason: str | None = None, reviewed_at=None) -> uuid.UUID:
    d = Decision(agent_id=agent, description="Move the backup", confidence=0.9, category="tooling", stakes="medium")
    d.outcome = outcome
    d.reviewed_at = reviewed_at
    session.add(d)
    await session.flush()
    if reason:
        session.add(DecisionReason(decision_id=d.id, type=reason, text="why"))
        await session.flush()
    return d.id


async def _verdict(session, agent: str, decision_id: uuid.UUID, verdict: str, confidence: float, **over) -> None:
    values = {
        "agent_id": agent,
        "subject_kind": "decision",
        "subject_id": decision_id,
        "judge_name": model_judge.NAME,
        "judge_version": INSTRUCTION_VERSION,
        "status": "ok",
        "verdict": verdict,
        "confidence": confidence,
        "labels": json.dumps(over.pop("labels", [])),
        "claim_at": T0,
        "judged_at": T0,
        **over,
    }
    columns = ", ".join(values)
    params = ", ".join(f"CAST(:{name} AS jsonb)" if name == "labels" else f":{name}" for name in values)
    await session.execute(text(f"INSERT INTO nous_system.judge_verdicts ({columns}) VALUES ({params})"), values)


async def test_on_a_sure_outside_grade_replaces_the_own_outcome_and_nothing_else_does(session):
    agent = f"test-cal-oj-{uuid.uuid4().hex[:8]}"
    # Taken: sure, seen, the first judge's latest ok verdict.
    taken = await _decision(session, agent, "success", reason="analysis", reviewed_at=T0 - timedelta(minutes=1))
    await _verdict(session, agent, taken, "failure", 0.8)  # its claim (T0) is the current grade's
    # Stale: graded again after the claim the judge saw, so its verdict no longer counts.
    stale = await _decision(session, agent, "success", reviewed_at=T0 + timedelta(days=1))
    await _verdict(session, agent, stale, "failure", 0.9)
    # Kept as its own: unsure; unseen result; cannot_tell; the second judge; the latest is a success.
    unsure = await _decision(session, agent, "success")
    await _verdict(session, agent, unsure, "failure", 0.69)
    unseen = await _decision(session, agent, "success")
    await _verdict(session, agent, unseen, "failure", 0.95, labels=["result_not_checked"])
    unsure_verdict = await _decision(session, agent, "success")
    await _verdict(session, agent, unsure_verdict, "cannot_tell", 0.99)
    second = await _decision(session, agent, "success")
    await _verdict(session, agent, second, "failure", 0.95, judge_name="jev")  # same version name, other judge
    errored = await _decision(session, agent, "success")
    await _verdict(session, agent, errored, "failure", 0.95, status="error")
    later = await _decision(session, agent, "success")
    await _verdict(session, agent, later, "success", 0.9)
    # An older instruction version never counts, even when it is the newest verdict.
    await _verdict(session, agent, later, "failure", 0.9, judge_version="dj-2", judged_at=T0 + timedelta(days=1))
    old_version = await _decision(session, agent, "success")
    await _verdict(session, agent, old_version, "failure", 0.9, judge_version="dj-2")
    # Taken at the bar exactly (the column is REAL).
    edge = await _decision(session, agent, "success")
    await _verdict(session, agent, edge, "failure", 0.7)
    # Never counted: superseded by its own outcome, and abandoned (its own failure at confidence 0).
    superseded = await _decision(session, agent, "superseded")
    await _verdict(session, agent, superseded, "failure", 0.9)
    abandoned = Decision(agent_id=agent, description="Dropped", confidence=0.0, category="tooling", stakes="low")
    abandoned.outcome = "failure"
    session.add(abandoned)
    await session.flush()
    await _verdict(session, agent, abandoned.id, "success", 0.9)

    off = await CalibrationEngine(SimpleNamespace(outside_judge_decisions_mode="off")).compute(session, agent)
    assert off.reviewed_decisions == 10 and off.brier_score == pytest.approx(0.01)

    switch = SimpleNamespace(outside_judge_decisions_mode="on")
    engine = CalibrationEngine(switch)
    on = await engine.compute(session, agent)
    assert on.reviewed_decisions == 10
    assert on.brier_score == pytest.approx((2 * 0.81 + 8 * 0.01) / 10)
    assert on.accuracy == pytest.approx(8 / 10)
    assert on.category_stats["tooling"]["brier_score"] == pytest.approx((2 * 0.81 + 8 * 0.01) / 10)
    assert on.reason_type_stats["analysis"]["brier_score"] == pytest.approx(0.81)

    switch.outside_judge_decisions_mode = "off"  # read at each compute: off again at once
    assert (await engine.compute(session, agent)).brier_score == pytest.approx(0.01)


async def test_without_settings_the_own_outcome_counts(session):
    agent = f"test-cal-oj-{uuid.uuid4().hex[:8]}"
    decision_id = await _decision(session, agent, "success")
    await _verdict(session, agent, decision_id, "failure", 0.99)
    assert (await CalibrationEngine().compute(session, agent)).brier_score == pytest.approx(0.01)


def test_the_judge_read_is_the_first_judge_under_the_current_instructions():
    assert calibration.OUTSIDE_JUDGE == model_judge.NAME
    assert calibration.OUTSIDE_VERSION == INSTRUCTION_VERSION


async def test_the_dashboards_calibration_screen_reads_the_same_outcomes(session):
    agent = f"test-cal-oj-{uuid.uuid4().hex[:8]}"
    taken = await _decision(session, agent, "success", reason="analysis")
    await _verdict(session, agent, taken, "failure", 0.8)
    kept = await _decision(session, agent, "success")
    await _verdict(session, agent, kept, "failure", 0.9, judge_version="dj-2")

    off = await get_calibration_data(session, agent)
    assert off["calibration_curve"][0]["successes"] == 2
    assert off["outcome_by_category"] == {"tooling": {"success": 2}}
    assert off["brier_history"][0]["brier_score"] == pytest.approx(0.01)

    on = await get_calibration_data(session, agent, "on")
    assert on["calibration_curve"][0]["successes"] == 1
    assert on["outcome_by_category"] == {"tooling": {"failure": 1, "success": 1}}
    assert on["outcome_by_stakes"] == {"medium": {"failure": 1, "success": 1}}
    assert on["reason_type_stats"]["analysis"]["successes"] == 0
    assert on["daily_decisions"][-1]["successes"] == 1
    brain = await CalibrationEngine(SimpleNamespace(outside_judge_decisions_mode="on")).compute(session, agent)
    assert on["brier_history"][0]["brier_score"] == pytest.approx(brain.brier_score) == pytest.approx(0.41)
