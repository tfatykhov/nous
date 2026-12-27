"""A review run's token cap and the words of its no_capacity hold (nous/goals/review_runs.py)."""

from __future__ import annotations

from types import SimpleNamespace

from nous.config import Settings
from nous.goals import review_runs


def _goal(cap: int) -> SimpleNamespace:
    return SimpleNamespace(task_token_cap=cap, session_budget=2_000_000, total_budget=6_000_000)


def test_a_review_run_takes_the_smaller_of_the_goals_cap_and_the_owners_review_cap():
    # mutant: the review run reserves the goal's whole task cap / a goal below the setting is raised to it
    settings = Settings(_env_file=None)
    assert settings.team_review_task_cap == 200_000
    assert review_runs.review_task_cap(_goal(500_000), settings) == 200_000
    assert review_runs.review_task_cap(_goal(150_000), settings) == 150_000
    settings.team_review_task_cap = 400_000  # the owner's value, set in place by the store
    assert review_runs.review_task_cap(_goal(500_000), settings) == 400_000


def test_the_hold_names_the_budget_that_ran_out():
    goal = _goal(500_000)
    assert review_runs.no_capacity_why(120_000, goal, 200_000) == (
        "The remaining review and lead need 200,000 tokens. Raise the total by 80,000 to 6,080,000 tokens to continue."
    )
    assert "200,005" in review_runs.no_capacity_why(-5, goal, 200_000)
    assert "total token budget" in review_runs.HOLD_WORDS["no_capacity"]
