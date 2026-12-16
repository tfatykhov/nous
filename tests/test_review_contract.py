"""The team review's shared contract (``nous/goals/review_contract.py``): pure, no database."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import get_args

from nous.goals import review, review_contract
from nous.goals.review_contract import ReviewActionRefused
from tests.review_contract_fixtures import held_cycle, review_view


def test_values_shared_with_review_are_equal() -> None:
    assert review_contract.MODEL_AUTO == review.REVIEW_MODEL_AUTO


def test_settings_route_and_phases() -> None:
    assert (review_contract.ENABLED_SETTING, review_contract.ENABLED_DEFAULT) == ("goal_review_enabled", True)
    assert (review_contract.MODEL_SETTING, review_contract.MODEL_DEFAULT) == ("goal_review_model", "auto")
    assert review_contract.RESTART_ROUTE == "/goals/{ref}/review/restart"
    assert get_args(review_contract.Phase) == ("building", "ready", "reviewing", "findings", "passed", "held")
    assert get_args(review_contract.HeldReason) == (
        "two_failed_reviews",
        "unresolved",
        "reviewer_unavailable",
        "no_capacity",
    )
    assert review_contract.STATUS == {"stale": 409, "ineligible": 409, "not_available": 503}


def test_contract_imports_neither_store_nor_review() -> None:
    code = (
        "import sys, nous.goals.review_contract\n"
        "print(sorted({'nous.goals.store', 'nous.goals.review'} & set(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def test_the_service_is_a_view_and_a_restart() -> None:
    methods = {name for name in vars(review_contract.ReviewService) if not name.startswith("_")}
    assert methods == {"view", "restart_fixing"}


def test_refusal_statuses() -> None:
    for code, status in review_contract.STATUS.items():
        exc = ReviewActionRefused(code, "why")
        assert (exc.code, exc.status, str(exc)) == (code, status, "why")


def test_fixtures_are_legal_and_json() -> None:
    view = review_view()
    cycle = view["cycle"]
    assert cycle is not None and cycle["phase"] == "held" and cycle["held_reason"]
    assert cycle["can_restart"] and cycle["sched_date"] is None  # restart is for one-off goals only
    assert set(cycle) == set(review_contract.CycleView.__annotations__)
    assert set(view) == set(review_contract.ReviewView.__annotations__)
    assert json.loads(json.dumps(view)) == view
    assert json.loads(json.dumps(held_cycle(n=2, version=7)))["n"] == 2
