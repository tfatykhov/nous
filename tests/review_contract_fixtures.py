"""Sample review views for the owner side's UI and API tests (``nous/goals/review_contract.py`` shapes)."""

from __future__ import annotations

from nous.goals.review_contract import CycleView, ReviewView


def held_cycle(n: int = 1, version: int = 3) -> CycleView:
    """A one-off goal's cycle held after round 2, restartable."""
    return CycleView(
        n=n,
        version=version,
        state="held",
        sched_date=None,
        round=2,
        hold_reason="round 2 did not pass",
        findings=["F1: the report cites a file that is not in the candidate"],
        checks=[
            {"id": "c1", "result": "pass", "refs": ["obs-call_1"]},
            {"id": "c2", "result": "fail", "refs": ["obs-call_2"]},
            {"id": "c3", "result": "not_run", "refs": []},
        ],
        can_restart=True,
    )


def ready_view(cycle: CycleView | None = None) -> ReviewView:
    """A ready agent's goal view, by default with a held cycle."""
    return ReviewView(
        mode="ready",
        pending_restart=False,
        enabled=True,
        model="auto",
        cycle=cycle if cycle is not None else held_cycle(),
    )
