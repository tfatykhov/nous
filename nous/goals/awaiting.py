"""F114 goals: what a goal's sessions wait on the owner for, for the Goals screen and the dashboard's badges.

A goal's session is a continuation chain (``nous.goals.roots``); what a chain waits on the owner for is the
continuation's own list (``continuation.awaiting_ids``, the one the Intentions card shows): the pending approval
requests and the open questions of its latest arrivals. The roots read are those of the goal's sessions that have an
intention ``awaiting_owner`` now, whatever the session's age and whether it is still open (an ask leaves its chain
waiting after the session closed). Workflow approval steps are not part of it: they are answered on the Workflows
screen.

Read-only, in the caller's transaction: one query for the roots, then the continuation's three, then (for one goal in
full) one for each list that has ids. A goal that is not draft, active or paused is not read.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nous.autonomy.tool_labels import tool_label
from nous.brain import continuation
from nous.goals.store import LIVE_STATES, PAUSED_TEXT, RESUMED_TEXT
from nous.storage.models import Goal, GoalJournal, GoalSession, Intention, IntentionArrival, ResultInbox


async def waiting_ids(
    session: AsyncSession, agent_id: str, goal_ids: Sequence[UUID], *, settings: Any, now: datetime
) -> dict[UUID, tuple[list[str], list[str]]]:
    """Per goal of ``goal_ids``, the ids of the approval requests and the questions its sessions wait on the owner
    for, as ``(proposal_ids, question_ids)``; a goal with none is not in the answer."""
    if not goal_ids:
        return {}
    pairs = (
        await session.execute(
            select(GoalSession.goal_id, GoalSession.root_id)
            .where(
                GoalSession.agent_id == agent_id,
                GoalSession.goal_id.in_(list(goal_ids)),
                GoalSession.root_id.is_not(None),
                exists().where(
                    Intention.agent_id == agent_id,
                    Intention.root_id == GoalSession.root_id,
                    Intention.state == continuation.STATE_AWAITING_OWNER,
                ),
            )
            .order_by(GoalSession.goal_id, GoalSession.n)
        )
    ).all()
    if not pairs:
        return {}
    by_root = await continuation.awaiting_ids(
        session, agent_id, list({root_id for _goal_id, root_id in pairs}), settings=settings, now=now
    )
    out: dict[UUID, tuple[list[str], list[str]]] = {}
    for goal_id, root_id in pairs:
        proposal_ids, question_ids = by_root.get(root_id, ([], []))
        if proposal_ids or question_ids:
            mine = out.setdefault(goal_id, ([], []))
            mine[0].extend(proposal_ids)
            mine[1].extend(question_ids)
    return out


async def waiting_counts(
    session: AsyncSession, agent_id: str, goal_ids: Sequence[UUID], *, settings: Any, now: datetime
) -> dict[UUID, int]:
    """How many approval requests and questions each goal's sessions wait on the owner for (0 for none)."""
    found = await waiting_ids(session, agent_id, goal_ids, settings=settings, now=now)
    return {goal_id: sum(map(len, found.get(goal_id, ([], [])))) for goal_id in goal_ids}


async def resume_offers(session: AsyncSession, goal: Goal, question_ids: list[UUID], now: datetime) -> dict[UUID, UUID]:
    """Bind a question to the owner's current Pause. Check again under the goal lock when answering.
    Stop now and cancellation also set pause_reason to owner, but never offer to resume them here."""
    pause = await current_pause(session, goal, now) if question_ids else None
    if pause is None:
        return {}
    eligible = await session.scalars(
        select(ResultInbox.source_id)
        .join(IntentionArrival, IntentionArrival.id == ResultInbox.arrival_id)
        .join(GoalSession, GoalSession.root_id == IntentionArrival.root_id)
        .where(
            GoalSession.goal_id == goal.id,
            GoalSession.agent_id == goal.agent_id,
            GoalSession.ended_at.is_(None),
            IntentionArrival.agent_id == goal.agent_id,
            ResultInbox.agent_id == goal.agent_id,
            ResultInbox.source_kind == continuation.SOURCE_INTENTION_REPORT,
            ResultInbox.msg_type == continuation.MSG_QUESTION,
            ResultInbox.source_id.in_(question_ids),
            ResultInbox.created_at > pause.created_at,
        )
    )
    return {qid: pause.id for qid in eligible}


async def waiting_items(
    session: AsyncSession, agent_id: str, goal: Goal, *, settings: Any, now: datetime
) -> dict[str, list[dict[str, Any]]]:
    """What ``goal``'s sessions wait on the owner for, in full (``continuation.awaiting_items``): ``proposals`` and
    ``questions``, each oldest first, a proposal with its tool's ``label`` (``tool_label``). Both empty, with no read,
    for a goal that is not draft, active or paused."""
    if goal.state not in LIVE_STATES:
        return {"proposals": [], "questions": []}
    found = await waiting_ids(session, agent_id, [goal.id], settings=settings, now=now)
    proposal_ids, question_ids = found.get(goal.id, ([], []))
    items = await continuation.awaiting_items(session, agent_id, proposal_ids, question_ids, settings=settings)
    offers = await resume_offers(session, goal, [UUID(q) for q in question_ids], now)
    for question in items["questions"]:
        if pause := offers.get(UUID(question["id"])):
            question["resume_pause"] = str(pause)
    for proposal in items["proposals"]:
        proposal["label"] = tool_label(proposal["tool"])
    return items


async def waiting_total(session: AsyncSession, agent_id: str, *, settings: Any) -> int:
    """How many approval requests and questions the sessions of all the agent's draft, active and paused goals wait
    on the owner for, by the database's clock: the Goals badge of the dashboard's navigation."""
    now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    goal_ids = list(
        (await session.execute(select(Goal.id).where(Goal.agent_id == agent_id, Goal.state.in_(LIVE_STATES)))).scalars()
    )
    counts = await waiting_counts(session, agent_id, goal_ids, settings=settings, now=now)
    return sum(counts.values())


async def answer_notice(db, agent_id, recorded):
    """Explain a remaining hold. Only an ordinary owner pause may get a separate Resume button."""
    from dataclasses import replace

    from nous.goals.store import format_short_id

    async with db.session() as s:
        goal = await s.scalar(
            select(Goal)
            .join(GoalSession, GoalSession.goal_id == Goal.id)
            .join(IntentionArrival, IntentionArrival.root_id == GoalSession.root_id)
            .where(Goal.agent_id == agent_id, Goal.state == "paused", IntentionArrival.id == recorded.arrival_id)
        )
        if goal is None:
            return recorded
        now = await s.scalar(select(func.clock_timestamp()))
        pause = await current_pause(s, goal, now)
        why = {
            "budget": "Review the token budget on Goals.",
            "deadline": "Review the deadline on Goals.",
            "waiting_for_owner": "Check the review or completion decision on Goals.",
        }.get(goal.pause_reason, "Open Goals to review the hold.")
        text = f"Answer recorded. {format_short_id(goal.short_id)} is still paused."
        return replace(
            recorded, hold=text + (" Resume to continue." if pause else " " + why), pause_id=pause.id if pause else None
        )


async def resume_current(db, settings, pause_id):
    from nous.goals.store import GoalRefused, GoalStore

    store = GoalStore(db, settings.agent_id, settings)
    async with db.session() as s:
        goal_id = await s.scalar(
            select(GoalJournal.goal_id).where(
                GoalJournal.agent_id == settings.agent_id,
                GoalJournal.id == pause_id,
            )
        )
    if not goal_id or not settings.goals_enabled:
        raise GoalRefused("This pause is no longer current.")
    return await store.resume(goal_id, actor="owner", pause_id=pause_id)


async def current_pause(session: AsyncSession, goal: Goal, now: datetime) -> GoalJournal | None:
    if (
        goal.state != "paused"
        or goal.pause_reason != "owner"
        or goal.pending_request
        or (goal.deadline_at is not None and goal.deadline_at <= now)
    ):
        return None
    pause = await session.scalar(
        select(GoalJournal)
        .where(
            GoalJournal.agent_id == goal.agent_id,
            GoalJournal.goal_id == goal.id,
            GoalJournal.kind == "state",
            GoalJournal.actor == "owner",
            GoalJournal.text.startswith(PAUSED_TEXT)
            | GoalJournal.text.startswith("Stop asked.")
            | GoalJournal.text.startswith(RESUMED_TEXT),
        )
        .order_by(GoalJournal.seq.desc())
        .limit(1)
    )
    if pause is None or pause.text != PAUSED_TEXT:
        return None
    return pause
