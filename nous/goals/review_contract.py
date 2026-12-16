"""The review gate's shared contract: what the owner side (PR C) and the gate (PR D) agree on.

Binding design: codex-tasks/TEAM-REVIEW-SPEC-FINAL-2026-12-15.md, with TEAM-REVIEW-CD-COMBINED-ANSWERS-2026-12-16.md
winning where they differ. Kept free of ``nous.goals.store`` and ``nous.goals.review`` (which imports the store), so C
can build and test against it alone; values shared with ``review.py`` are copied and pinned equal by a test.

Modes of an agent at this boot (``ReviewService.mode``):

=========  ===================================================================================================
dormant    Verified absence of an activation request, a marker and any review state: B behaviour (no review
           schema, reserve, notices or restart). The owner may change the settings and request activation.
blocked    A request or a marker exists but this boot has not passed coverage, or the state is unreadable, or
           there are unexplained review rows: team operations stay blocked, never legacy.
ready      This process holds the agent lock, the marker is committed and this boot's coverage passed.
=========  ===================================================================================================

Only an explicit ``"dormant"`` permits the legacy paths. A false ``agent_ready`` or an unknown state means blocked.
The settings below are live policy; neither of them authorizes activation, only the owner's request plus a restart.
"""

from __future__ import annotations

from typing import Literal, Protocol, TypedDict

Mode = Literal["dormant", "blocked", "ready"]
CycleState = Literal["open", "cleared", "held", "superseded", "closed"]  # migration 150
CheckResult = Literal["pass", "fail", "not_run"]  # review.Check.result

# Settings (C adds them to config.py and the registry): the emergency switch and the reviewer model.
ENABLED_SETTING = "goal_review_enabled"
ENABLED_DEFAULT = True
MODEL_SETTING = "goal_review_model"
MODEL_AUTO = "auto"  # == review.REVIEW_MODEL_AUTO; otherwise a Claude model id from worker_options
MODEL_DEFAULT = MODEL_AUTO

# nous_system.config keys, each followed by the agent id. The request is the owner's, written once by
# POST /goals/reviews/activate; the marker is written by D only, last, after coverage (== review.ACTIVATION_KEY_PREFIX).
REQUEST_KEY_PREFIX = "goal_review_activation_requested_at:"
ACTIVATION_KEY_PREFIX = "goal_review_activated_at:"

# Owner-guarded REST routes (C mounts them; the agent is resolved server-side, never from the body).
# 202 {"requested_at": ISO, "pending_restart": true}; idempotent, a repeat answers the first requested_at.
ACTIVATE_ROUTE = "/goals/reviews/activate"
# Body {"n": int, "version": int}; 200 RestartResult, 409 {"error": reason, "code": "stale" | "ineligible"}.
RESTART_ROUTE = "/goals/{ref}/review/restart"
# Body {"dispatch_id": str, "outcome": "sent" | "not_sent"}; 200 ResolveResult, 409 stale/ineligible, 503 not_available.
RESOLVE_ROUTE = "/goals/{ref}/review/resolve"
# 200 ReviewStatus: the agent's review state for the Team card (blocked when the server has no service).
STATUS_ROUTE = "/goals/reviews/status"
# GET /goals/{ref} answers the goal with one more field, "review": ReviewView.


class Check(TypedDict):
    """One check of the accepted verdict. ``refs`` are the evidence (``obs-<call_id>`` runs or quoted sources)."""

    id: str
    result: CheckResult
    refs: list[str]


class CycleView(TypedDict):
    """The goal's current cycle. Findings and check text are untrusted reviewer text: render bounded and escaped."""

    n: int
    version: int  # the compare-and-set counter the restart button sends back
    state: CycleState
    sched_date: str | None  # ISO date of a daily goal's day; None for a one-off
    round: int  # 0 before the first review, then 1 or 2
    hold_reason: str | None  # set exactly when state == "held"
    findings: list[str]
    checks: list[Check]
    can_restart: bool  # a current, activated, held cycle of a one-off goal (daily goals have no restart)


class UncertainSend(TypedDict):
    """A send of the goal whose outcome is unknown: it holds the goal until the owner says whether it arrived."""

    dispatch_id: str  # the id the resolve button sends back
    item: str  # what was being sent (a file or report name; untrusted, render as text)
    kind: str  # the kind of send, e.g. "file" or "report"
    at: str  # ISO time of the send
    reason: str  # why its outcome is unknown, in words (untrusted)


ResolveOutcome = Literal["sent", "not_sent"]


class ResolveResult(TypedDict):
    dispatch_id: str
    outcome: ResolveOutcome  # sent: the delivery is released; not_sent: it is retried


class ReviewView(TypedDict):
    """The goal-detail ``review`` field. ``cycle`` is None unless mode is ``ready`` and the goal has an activated cycle.
    ``pending_restart``: the owner requested activation and this (still dormant) process has not restarted yet."""

    mode: Mode
    pending_restart: bool
    enabled: bool
    model: str
    cycle: CycleView | None
    uncertain: list[UncertainSend]  # empty unless mode is ``ready``


class ActivationResult(TypedDict):
    requested_at: str  # ISO timestamp of the first request (server time)
    pending_restart: bool


class ReviewStatus(TypedDict):
    """The agent's review state at this boot, for the owner's Team card."""

    mode: Mode
    requested_at: str | None  # ISO time of the owner's activation request, None if never requested
    pending_restart: bool  # requested, and this (still dormant) process has not restarted yet
    activated_at: str | None  # ISO time of the activation marker, None until a boot activated review
    problem: str | None  # why the gate is blocked, in plain words (untrusted, shown bounded); None unless blocked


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
    """The gate as the owner side sees it. D implements it; C only calls it."""

    def mode(self, agent_id: str) -> Mode:
        """This boot's mode for the agent; blocked unless proven dormant or ready (see the module table)."""

    def agent_ready(self, agent_id: str) -> bool:
        """Mode is ``ready``. False never means dormant."""

    async def view(self, agent_id: str, goal_id: str) -> ReviewView:
        """The goal's ``review`` field: no cycle data until ready and activated."""

    async def resolve_unknown(
        self, agent_id: str, goal_id: str, dispatch_id: str, *, outcome: ResolveOutcome, actor: str
    ) -> ResolveResult:
        """The owner says whether a send of unknown outcome arrived: ``sent`` releases it, ``not_sent`` retries it.
        Raises ``ReviewActionRefused`` ``stale`` (already resolved or another goal's) or ``ineligible`` (not ready)."""

    async def status(self, agent_id: str) -> ReviewStatus:
        """The agent's review state: its mode, the owner's request, whether it waits for a restart, when activated."""

    async def request_activation(self, agent_id: str, *, actor: str) -> ActivationResult:
        """Record the owner's request once (server identity and time). Nothing changes until a controlled restart
        runs the protected boot; there is no live transition and no reset."""

    async def restart_fixing(self, agent_id: str, goal_id: str, *, n: int, version: int, actor: str) -> RestartResult:
        """Restart fixing of a current, activated, held one-off cycle, even without a review row: under the goal lock
        compare ``version``, supersede it, carry its unresolved findings, open cycle n+1 and resume once, atomically.
        Raises ``ReviewActionRefused`` ``stale`` (another version) or ``ineligible`` (daily, not held, not ready)."""


class DormantReviewService:
    """The stand-in until D lands: no gate in this build. D replaces it unconditionally; a D whose boot or wiring fails
    must report ``blocked``, never fall back to this class."""

    def mode(self, agent_id: str) -> Mode:
        return "dormant"

    def agent_ready(self, agent_id: str) -> bool:
        return False

    async def view(self, agent_id: str, goal_id: str) -> ReviewView:
        return ReviewView(
            mode="dormant",
            pending_restart=False,
            enabled=ENABLED_DEFAULT,
            model=MODEL_DEFAULT,
            cycle=None,
            uncertain=[],
        )

    async def status(self, agent_id: str) -> ReviewStatus:
        return ReviewStatus(mode="dormant", requested_at=None, pending_restart=False, activated_at=None, problem=None)

    async def request_activation(self, agent_id: str, *, actor: str) -> ActivationResult:
        raise ReviewActionRefused("not_available", "this build has no review gate")

    async def restart_fixing(self, agent_id: str, goal_id: str, *, n: int, version: int, actor: str) -> RestartResult:
        raise ReviewActionRefused("not_available", "this build has no review gate")

    async def resolve_unknown(
        self, agent_id: str, goal_id: str, dispatch_id: str, *, outcome: ResolveOutcome, actor: str
    ) -> ResolveResult:
        raise ReviewActionRefused("not_available", "this build has no review gate")
