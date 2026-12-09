"""F118 on for decisions: with the owner's switch ``outside_judge_decisions_mode`` on, calibration reads the first
outside judge's latest sure grade of a decision in place of its own outcome (real Postgres, rolled back)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from nous.brain import calibration
from nous.brain.calibration import CalibrationEngine
from nous.judge import model_judge
from nous.storage.models import Decision, DecisionReason

pytestmark = pytest.mark.postgres_only

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


async def _decision(session, agent: str, outcome: str, *, reason: str | None = None) -> uuid.UUID:
    d = Decision(agent_id=agent, description="Move the backup", confidence=0.9, category="tooling", stakes="medium")
    d.outcome = outcome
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
        "judge_version": "dj-3",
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
    taken = await _decision(session, agent, "success", reason="analysis")
    await _verdict(session, agent, taken, "failure", 0.8)
    # Kept as its own: unsure; unseen result; cannot_tell; the second judge; the latest is a success.
    unsure = await _decision(session, agent, "success")
    await _verdict(session, agent, unsure, "failure", 0.69)
    unseen = await _decision(session, agent, "success")
    await _verdict(session, agent, unseen, "failure", 0.95, labels=["result_not_checked"])
    unsure_verdict = await _decision(session, agent, "success")
    await _verdict(session, agent, unsure_verdict, "cannot_tell", 0.99)
    second = await _decision(session, agent, "success")
    await _verdict(session, agent, second, "failure", 0.95, judge_name="jev", judge_version="jq-4:jev-1.14.0")
    later = await _decision(session, agent, "success")
    await _verdict(session, agent, later, "failure", 0.9, judge_version="dj-2", judged_at=T0 - timedelta(days=1))
    await _verdict(session, agent, later, "success", 0.9)
    # Never counted: superseded by its own outcome, and abandoned (its own failure at confidence 0).
    superseded = await _decision(session, agent, "superseded")
    await _verdict(session, agent, superseded, "failure", 0.9)
    abandoned = Decision(agent_id=agent, description="Dropped", confidence=0.0, category="tooling", stakes="low")
    abandoned.outcome = "failure"
    session.add(abandoned)
    await session.flush()
    await _verdict(session, agent, abandoned.id, "success", 0.9)

    off = await CalibrationEngine(SimpleNamespace(outside_judge_decisions_mode="off")).compute(session, agent)
    assert off.reviewed_decisions == 6 and off.brier_score == pytest.approx(0.01)

    switch = SimpleNamespace(outside_judge_decisions_mode="on")
    engine = CalibrationEngine(switch)
    on = await engine.compute(session, agent)
    assert on.reviewed_decisions == 6
    assert on.brier_score == pytest.approx((0.81 + 5 * 0.01) / 6)
    assert on.accuracy == pytest.approx(5 / 6)
    assert on.category_stats["tooling"]["brier_score"] == pytest.approx((0.81 + 5 * 0.01) / 6)
    assert on.reason_type_stats["analysis"]["brier_score"] == pytest.approx(0.81)

    switch.outside_judge_decisions_mode = "off"  # read at each compute: off again at once
    assert (await engine.compute(session, agent)).brier_score == pytest.approx(0.01)


async def test_without_settings_the_own_outcome_counts(session):
    agent = f"test-cal-oj-{uuid.uuid4().hex[:8]}"
    decision_id = await _decision(session, agent, "success")
    await _verdict(session, agent, decision_id, "failure", 0.99)
    assert (await CalibrationEngine().compute(session, agent)).brier_score == pytest.approx(0.01)


def test_the_judge_read_is_the_first_judge():
    assert calibration.OUTSIDE_JUDGE == model_judge.NAME
