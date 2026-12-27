"""Sample review views for the owner side's UI and API tests (``nous/goals/review_contract.py`` shapes)."""

from __future__ import annotations

from nous.goals.review_contract import CycleView, ReviewView


def held_cycle(n: int = 1, version: int = 3) -> CycleView:
    """A one-off goal's cycle held after its second failed review, restartable."""
    return CycleView(
        n=n,
        version=version,
        phase="held",
        generation=2,
        round=2,
        sched_date=None,
        held_reason="two_failed_reviews",
        held_why=None,
        required_total=None,
        notes=[],
        findings=["F1: the report cites a file that is not in the candidate"],
        checks=[
            {"id": "c1", "result": "pass", "refs": ["obs-call_1"]},
            {"id": "c2", "result": "fail", "refs": ["obs-call_2"]},
            {"id": "c3", "result": "not_run", "refs": []},
        ],
        can_restart=True,
    )


def phase_cycles() -> dict[str, CycleView]:
    """One valid cycle per phase (and per hold reason), as the contract's rules allow them."""
    quiet = {
        "notes": [],
        "findings": [],
        "checks": [],
        "can_restart": False,
        "held_reason": None,
        "held_why": None,
        "required_total": None,
        "sched_date": None,
    }
    return {
        "building": CycleView(n=1, version=0, phase="building", generation=0, round=0, **quiet),
        "fixing": CycleView(n=1, version=4, phase="building", generation=1, round=1, **quiet),
        "ready": CycleView(n=1, version=1, phase="ready", generation=1, round=0, **quiet),
        "reviewing": CycleView(n=1, version=2, phase="reviewing", generation=2, round=1, **quiet),
        "findings": CycleView(
            n=1, version=3, phase="findings", generation=1, round=1, **{**quiet, "findings": ["F1: no tests ran"]}
        ),
        "passed": CycleView(
            n=2, version=5, phase="passed", generation=1, round=0, **{**quiet, "sched_date": "2026-12-16"}
        ),
        "held-two-failed": held_cycle(),
        "held-unresolved": CycleView(
            n=1,
            version=2,
            phase="held",
            generation=1,
            round=0,
            **{**quiet, "held_reason": "unresolved", "can_restart": True},
        ),
        "held-unavailable": CycleView(
            n=1, version=1, phase="held", generation=1, round=1, **{**quiet, "held_reason": "reviewer_unavailable"}
        ),
        "held-no-capacity": CycleView(
            n=1,
            version=1,
            phase="held",
            generation=0,
            round=0,
            **{**quiet, "held_reason": "no_capacity", "sched_date": "2026-12-16"},
        ),
    }


def review_view(cycle: CycleView | None = None) -> ReviewView:
    """A goal's review view, by default with a held cycle."""
    return ReviewView(enabled=True, model="auto", cycle=cycle if cycle is not None else held_cycle())
