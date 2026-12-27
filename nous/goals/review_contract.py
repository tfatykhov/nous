"""The team review's shared contract: what the owner side (PR C) and the review workflow (PR D) agree on.

Binding design: codex-tasks/TEAM-REVIEW-FLOW-BUILD-2026-12-16.md and TEAM-REVIEW-REDUCED-V2-ANSWERS-2026-12-16.md
(decision 65de7f90). A team goal's finished work is reviewed before the goal is marked done: the lead calls
``ready_for_review``, an independent reviewer checks the frozen candidate, findings go back to the team for fixing and
another review, and after two failed reviews in a cycle the goal is held for the owner. Sends are not gated.

Kept free of ``nous.goals.store`` and ``nous.goals.review`` (which imports the store), so C can build and test against
it alone; values shared with ``review.py`` are copied and pinned equal by a test.
"""

from __future__ import annotations

from typing import Literal, Protocol, TypedDict

# Where a cycle's review stands, in order: the team builds; the lead declared the work ready; the reviewer checks it;
# it found what must be fixed (the team fixes, then the lead declares it ready again); it passed; after two failed
# reviews it is held for the owner.
Phase = Literal["building", "ready", "reviewing", "findings", "passed", "held"]
CheckResult = Literal["pass", "fail", "not_run"]  # review.Check.result
# Why a cycle is held: two failed reviews; the reviewer and the critic did not agree; the reviewer could not run; not
# enough budget left to review.
HeldReason = Literal["two_failed_reviews", "unresolved", "reviewer_unavailable", "no_capacity"]

# Settings (C adds them to config.py and the registry): the switch and the reviewer model, both live.
ENABLED_SETTING = "goal_review_enabled"
ENABLED_DEFAULT = True
MODEL_SETTING = "goal_review_model"
MODEL_AUTO = "auto"  # == review.REVIEW_MODEL_AUTO; otherwise a Claude model id from worker_options
MODEL_DEFAULT = MODEL_AUTO

# Owner-guarded REST route (C mounts it; the agent is resolved server-side, never from the body).
# Body {"n": int, "version": int}; 200 RestartResult, 409 {"error": reason, "code": "stale" | "ineligible"}.
RESTART_ROUTE = "/goals/{ref}/review/restart"
# GET /goals/{ref} answers the goal with one more field, "review": ReviewView, or null when there is no review service.


class Check(TypedDict):
    """One check of the review. ``refs`` are the evidence (``obs-<call_id>`` runs or quoted sources)."""

    id: str
    result: CheckResult
    refs: list[str]


class CycleView(TypedDict):
    """The goal's current review cycle. Findings and check text are untrusted reviewer text: render bounded and
    escaped. Values are exact JSON types (an int is never a bool or a float); the goal route drops a view that breaks
    any rule below, with a warning, and the goal then shows no review (``goal_routes._review_shape_problem``):
    ``round`` is 2 exactly when ``held_reason`` is ``two_failed_reviews``; phase ``findings`` has ``round`` 1;
    phases ``ready``, ``reviewing``, ``findings`` and ``passed`` have ``generation`` 1 or more; ``can_restart`` only
    when held and ``sched_date`` is None."""

    n: int  # 1 or more
    version: int  # 0 or more: the compare-and-set counter the restart button sends back
    phase: Phase
    generation: int  # the candidate the lead declared ready, counted from 1 within the cycle; 0 before the first
    round: int  # failed quality reviews so far in this cycle: 0, 1 or 2
    sched_date: str | None  # ISO date (YYYY-MM-DD) of a daily goal's day; None for a one-off
    held_reason: HeldReason | None  # set exactly when phase == "held"
    # The harness's words for a hold of the review's own means (why the reviewer could not run), from the held review;
    # None otherwise. It can name a file of the work: render as text.
    required_total: int | None
    held_why: str | None
    findings: list[str]
    notes: list[str]  # non-blocking P3s, never carried into a restarted cycle
    checks: list[Check]
    # A current, held cycle of a one-off goal (daily goals have no restart): always for a hold of the review's own
    # means (reviewer_unavailable, no_capacity); once a goal for a quality hold (two_failed_reviews, unresolved).
    can_restart: bool


class ReviewView(TypedDict):
    """The goal-detail ``review`` field. ``enabled`` and ``model`` are the live settings; ``cycle`` is None until the
    goal has a review cycle."""

    enabled: bool
    model: str
    cycle: CycleView | None


class RestartResult(TypedDict):
    n: int  # the new cycle, opened with rounds reset and the unresolved findings carried


RefusalCode = Literal["stale", "ineligible", "not_available"]
STATUS = {"stale": 409, "ineligible": 409, "not_available": 503}


class ReviewActionRefused(Exception):
    """An owner action the service will not take. ``status`` is the HTTP answer; the text says why."""

    def __init__(self, code: RefusalCode, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.status = STATUS[code]


class ReviewService(Protocol):
    """The review as the owner side sees it. D implements it; C only calls it."""

    async def view(self, agent_id: str, goal_id: str) -> ReviewView:
        """The goal's ``review`` field."""

    async def restart_fixing(self, agent_id: str, goal_id: str, *, n: int, version: int, actor: str,
                             required_total: int | None = None) -> RestartResult:
        """Restart fixing of a current, held one-off cycle, once: under the goal lock compare ``version``, carry its
        unresolved findings, open cycle n+1 and resume the goal once, atomically. Raises ``ReviewActionRefused``
        ``stale`` (another version) or ``ineligible`` (daily, not held, already restarted)."""
