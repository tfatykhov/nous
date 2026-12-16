"""The review gate's shared contract (``nous/goals/review_contract.py``): pure, no database."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

from nous.goals import review, review_contract
from nous.goals.review_contract import DormantReviewService, ReviewActionRefused
from tests.review_contract_fixtures import held_cycle, ready_view, uncertain_send


def test_values_shared_with_b_are_equal() -> None:
    assert review_contract.ACTIVATION_KEY_PREFIX == review.ACTIVATION_KEY_PREFIX
    assert review_contract.MODEL_AUTO == review.REVIEW_MODEL_AUTO


def test_settings_and_routes() -> None:
    assert (review_contract.ENABLED_SETTING, review_contract.ENABLED_DEFAULT) == ("goal_review_enabled", True)
    assert (review_contract.MODEL_SETTING, review_contract.MODEL_DEFAULT) == ("goal_review_model", "auto")
    assert review_contract.REQUEST_KEY_PREFIX == "goal_review_activation_requested_at:"
    assert review_contract.ACTIVATE_ROUTE == "/goals/reviews/activate"
    assert review_contract.RESTART_ROUTE == "/goals/{ref}/review/restart"
    assert review_contract.STATUS_ROUTE == "/goals/reviews/status"
    assert review_contract.RESOLVE_ROUTE == "/goals/{ref}/review/resolve"
    assert review_contract.STATUS == {"stale": 409, "ineligible": 409, "not_available": 503}


def test_contract_imports_neither_store_nor_review() -> None:
    code = (
        "import sys, nous.goals.review_contract\n"
        "print(sorted({'nous.goals.store', 'nous.goals.review'} & set(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def test_dormant_service() -> None:
    svc = DormantReviewService()
    assert svc.mode("a") == "dormant"
    assert svc.agent_ready("a") is False
    view = asyncio.run(svc.view("a", "g"))
    assert view["mode"] == "dormant" and view["cycle"] is None and view["pending_restart"] is False
    assert view["uncertain"] == []
    status = asyncio.run(svc.status("a"))
    assert status == {
        "mode": "dormant",
        "requested_at": None,
        "pending_restart": False,
        "activated_at": None,
        "problem": None,
    }
    for call in (
        svc.request_activation("a", actor="owner"),
        svc.restart_fixing("a", "g", n=1, version=1, actor="owner"),
        svc.resolve_unknown("a", "g", "d-1", outcome="sent", actor="owner"),
    ):
        with pytest.raises(ReviewActionRefused) as exc:
            asyncio.run(call)
        assert (exc.value.code, exc.value.status) == ("not_available", 503)


def test_refusal_statuses() -> None:
    assert ReviewActionRefused("stale", "x").status == 409
    assert ReviewActionRefused("ineligible", "x").status == 409


def test_fixtures_are_legal_and_json() -> None:
    view = ready_view()
    cycle = view["cycle"]
    assert cycle is not None and cycle["state"] == "held" and cycle["hold_reason"]
    assert cycle["can_restart"] and cycle["sched_date"] is None  # restart is for one-off goals only
    assert set(cycle) == set(review_contract.CycleView.__annotations__)
    assert set(view) == set(review_contract.ReviewView.__annotations__)
    assert json.loads(json.dumps(view)) == view
    assert json.loads(json.dumps(held_cycle(n=2, version=7)))["n"] == 2
    send = uncertain_send()
    assert set(send) == set(review_contract.UncertainSend.__annotations__)
    assert ready_view(uncertain=[send])["uncertain"] == [send]
