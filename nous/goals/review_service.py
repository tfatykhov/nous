"""The team review as the owner side sees it (``review_contract.ReviewService``): the goal's ``review`` field, and
Restart fixing of a held one-off cycle."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select, update

from nous.cognitive.ledger_store import redact_output
from nous.goals import review_contract, review_flow
from nous.goals.quote import neutralize
from nous.goals.review_contract import CycleView, RestartResult, ReviewActionRefused, ReviewView
from nous.goals.store import JOURNAL_MAX_CHARS, clip
from nous.storage.models import Goal, GoalReview, GoalReviewCycle, GoalSession, TeamTask

TERMINAL_GOALS = ("done", "failed", "cancelled")
RESTARTED = "restart"  # a cycle's opened_by when Restart fixing opened it
# The holds that judge the work: Restart fixing releases one of them once a goal. A hold of the review's own means
# (reviewer_unavailable, no_capacity) is no failure of the work and may be restarted again.
QUALITY_HOLDS = ("two_failed_reviews", "unresolved")


async def restart_used(s: Any, cycle: GoalReviewCycle) -> bool:
    """Whether Restart fixing already released a quality hold of the goal (that cycle is ``superseded``)."""
    used = await s.scalar(
        select(GoalReviewCycle.n)
        .where(
            GoalReviewCycle.agent_id == cycle.agent_id,
            GoalReviewCycle.goal_id == cycle.goal_id,
            GoalReviewCycle.state == "superseded",
            GoalReviewCycle.hold_reason.in_(QUALITY_HOLDS),
        )
        .limit(1)
    )
    return used is not None


def restart_refusal(goal: Goal | None, cycle: GoalReviewCycle, used: bool) -> str | None:
    """Why Restart fixing may not run on ``cycle`` now, or None: a held cycle of an unfinished one-off team goal,
    always for a hold of the review's own means, once a goal for a quality hold. The one rule of the view's
    ``can_restart`` and of the restart itself."""
    if goal is None:
        return "the goal is gone"
    if goal.daily_at_minute is not None or cycle.sched_date is not None:
        return "a goal that runs every day has no Restart fixing"
    if goal.state in TERMINAL_GOALS or not goal.team:
        return f"the goal is {goal.state}"
    if cycle.state != "held":
        return "the review is not held"
    if cycle.hold_reason in QUALITY_HOLDS and used:
        return "this goal's fixing was restarted once already"
    return None


def lead_text(text: str, limit: int) -> str:
    """A role's words (a finding, a hold's reason) as the lead and the owner are shown them, on every path: a value
    that looks like a secret masked, no tag or delimiter of a prompt, then cut to ``limit``."""
    return clip(neutralize(redact_output(text)), limit)


def _finding_texts(review: GoalReview | None, *, notes: bool = False) -> list[str]:
    """Only blocking findings follow a restart. Older verdicts have no separate notes."""
    verdict = review.verdict if review is not None and isinstance(review.verdict, dict) else {}
    found = verdict.get("notes", [])
    if not notes:
        note_ids = {item.get("id") for item in found if isinstance(item, dict)}
        found = [
            item for item in (*verdict.get("upheld", []), *verdict.get("unresolved", []))
            if isinstance(item, dict) and item.get("id") not in note_ids
        ]
    return [
        lead_text(f"{f.get('id')} ({f.get('severity')}) {f.get('file')}:{f.get('line')}: {f.get('claim')}", 600)
        for f in found
        if isinstance(f, dict)
    ]


def phase_of(cycle: GoalReviewCycle, latest: GoalReview | None) -> str:
    if cycle.state == "held":
        return "held"
    if latest is None:
        return "building"
    if latest.state in ("queued", "frozen"):
        return "ready"
    if latest.state == "running":
        return "reviewing"
    if latest.rev == cycle.rev and latest.state == "pass":
        return "passed"
    if latest.rev == cycle.rev and latest.state == "findings":
        return "findings"
    return "building"  # fixes, or a candidate that went stale


def _top_up(goal, cycle, latest):
    if (not goal or not goal.team or goal.state not in ("active", "paused") or goal.pending_request
            or cycle.state != "held" or cycle.hold_reason != "no_capacity" or not latest
            or latest.state != "failed" or latest.rev != cycle.rev):
        return None
    verdict = latest.verdict or {}
    total = verdict.get("required_total")
    if (goal.total_budget == verdict.get("original_total") and type(total) is int
            and goal.total_budget < total <= 1_000_000_000):
        return total
    return None


class GoalReviewService:
    """``view`` and ``restart_fixing`` over the review cycles. The settings are read at each call."""

    def __init__(self, database: Any, settings: Any, store: Any) -> None:
        self._db = database
        self._settings = settings
        self._store = store

    async def view(self, agent_id: str, goal_id: str) -> ReviewView:
        settings = self._settings
        enabled = settings.goal_review_enabled is True
        model = str(settings.goal_review_model or review_contract.MODEL_DEFAULT)
        async with self._db.session() as s:
            cycle = await s.scalar(
                select(GoalReviewCycle).where(
                    GoalReviewCycle.agent_id == agent_id,
                    GoalReviewCycle.goal_id == uuid.UUID(goal_id),
                    GoalReviewCycle.current.is_(True),
                )
            )
            if cycle is None:
                return ReviewView(enabled=enabled, model=model, cycle=None)
            latest = await review_flow.latest_review(s, cycle)
            failed = min(2, await review_flow.failures(s, cycle))
            used = cycle.state == "held" and await restart_used(s, cycle)
            goal = await s.scalar(select(Goal).where(Goal.id == cycle.goal_id, Goal.agent_id == agent_id))
        phase = phase_of(cycle, latest)
        held = cycle.hold_reason if phase == "held" else None
        shown = latest if phase in ("findings", "held") else None
        why = shown.verdict.get("why") if held and shown is not None and isinstance(shown.verdict, dict) else None
        carried = [lead_text(text, 600) for text in cycle.carried or [] if isinstance(text, str)]  # masked again
        return ReviewView(
            enabled=enabled,
            model=model,
            cycle=CycleView(
                n=int(cycle.n),
                version=int(cycle.version),
                phase=phase,  # type: ignore[typeddict-item]
                generation=int(latest.generation) if latest is not None else 0,
                round=int(failed),
                sched_date=cycle.sched_date.isoformat() if cycle.sched_date is not None else None,
                held_reason=held,  # type: ignore[typeddict-item]
                required_total=_top_up(goal, cycle, latest) if enabled else None,
                held_why=lead_text(why, 2000) if isinstance(why, str) and why else None,
                findings=[*carried, *_finding_texts(shown)],
                notes=_finding_texts(latest if phase == "passed" else shown, notes=True),
                checks=[],
                can_restart=restart_refusal(goal, cycle, used) is None,
            ),
        )

    async def restart_fixing(self, agent_id: str, goal_id: str, *, n: int, version: int, actor: str,
                             required_total: int | None = None) -> RestartResult:
        """Under the session's, the goal's and the cycle's locks: compare ``n`` and ``version``, check that the
        cycle may restart (``restart_refusal``), carry its findings and its build tasks into cycle n+1 (the work stays
        the work: its outputs, and its tasks that did not finish), tell the lead the findings in the journal and
        resume the goal once, in one transaction."""
        gid = uuid.UUID(goal_id)
        async with self._db.session() as s:
            await s.execute(  # the order every writer takes: the open session, the goal, the cycle
                select(GoalSession.id)
                .where(GoalSession.agent_id == agent_id, GoalSession.goal_id == gid, GoalSession.ended_at.is_(None))
                .with_for_update()
            )
            goal = await s.scalar(
                select(Goal)
                .where(Goal.id == gid, Goal.agent_id == agent_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            cycle = await review_flow.current_cycle(s, agent_id, gid)
            if goal is None or cycle is None or (cycle.n, cycle.version) != (n, version):
                raise ReviewActionRefused("stale", "the review changed since it was shown: look again")
            if required_total is not None:
                latest = await review_flow.latest_review(s, cycle)
                if (actor != "owner" or not review_flow.enabled(self._settings) or type(required_total) is not int
                        or required_total != _top_up(goal, cycle, latest)):
                    raise ReviewActionRefused("stale", "The review or budget changed. Check the goal again.")
                now = await s.scalar(select(func.clock_timestamp()))
                old = goal.total_budget
                goal.total_budget, goal.updated_at = required_total, now
                if goal.state == "paused" and goal.pause_reason == "waiting_for_owner":
                    goal.state, goal.pause_reason = "active", None
                if goal.state == "active":
                    goal.next_wake_at = now
                cycle.state, cycle.hold_reason, cycle.notice_key = "open", None, None
                cycle.version += 1
                cycle.updated_at = now
                latest.state, latest.updated_at = "invalid", now
                latest.verdict = {"outcome": "deferred", "session": latest.verdict["session"], "reason": "total"}
                self._store.add_journal_row(s, gid, "state", f"Owner raised total from {old:,} to "
                                            f"{required_total:,} tokens to resume review {n}.", actor=actor)
                await s.commit()
                return RestartResult(n=n)
            if (why := restart_refusal(goal, cycle, await restart_used(s, cycle))) is not None:
                raise ReviewActionRefused("ineligible", why)
            now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
            latest = await review_flow.latest_review(s, cycle)
            kept = [lead_text(text, 600) for text in cycle.carried or [] if isinstance(text, str)]  # masked again
            carried = [*kept, *_finding_texts(latest)]
            cycle.current, cycle.state = False, "superseded"
            cycle.version += 1
            cycle.updated_at = now
            await s.flush()  # the current flag is cleared before the next row (partial unique index)
            s.add(
                GoalReviewCycle(
                    agent_id=agent_id,
                    goal_id=gid,
                    n=cycle.n + 1,
                    current=True,
                    version=0,
                    rev=0,
                    state="open",
                    sched_date=None,
                    activated_at=now,
                    opened_by=RESTARTED,
                    carried=carried[:50],
                )
            )
            await s.flush()  # the new cycle exists before its tasks point at it
            await s.execute(
                update(TeamTask)
                .where(
                    TeamTask.agent_id == agent_id,
                    TeamTask.goal_id == gid,
                    TeamTask.cycle_n == cycle.n,
                    TeamTask.purpose == "build",
                )
                .values(cycle_n=cycle.n + 1)
                .execution_options(synchronize_session=False)
            )
            if goal.state == "paused" and goal.pause_reason == "waiting_for_owner" and goal.pending_request is None:
                goal.state, goal.pause_reason, goal.next_wake_at, goal.updated_at = "active", None, now, now
            said = (
                f"The owner restarted the fixing: review cycle {cycle.n + 1} opened with "
                f"{len(carried)} finding(s) carried"
            )
            if carried:  # the reviewer's words: data for the lead, escaped as any member's report
                found = "\n".join(f"- {lead_text(str(text), 600)}" for text in carried[:50])
                said += f". Fix these, then call ready_for_review again:\n{found}"
            self._store.add_journal_row(s, gid, "state", clip(said, JOURNAL_MAX_CHARS), actor=actor)
            await s.commit()
        return RestartResult(n=cycle.n + 1)
