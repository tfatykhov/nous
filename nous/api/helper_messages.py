"""One owner-chat tool for corrections to a helper or an answer to its question."""

from dataclasses import replace

from sqlalchemy import String, cast, func, select
from sqlalchemy.exc import SQLAlchemyError

from nous import team_handoff, worker_options
from nous.api.execution_context import ExecutionContext
from nous.api.tool_data import as_tool_data
from nous.brain import intentions
from nous.cognitive.ledger_store import secret_matches
from nous.heart.censor_actions import gate_subtask_task
from nous.heart.chat_transcript import current_message
from nous.heart.subtasks import SubtaskQueueFull, corrections, queue_correction
from nous.storage.models import ChatMessage, Intention, Subtask

SCHEMA = {
    "name": "message_helper",
    "description": (
        "Correct a running spawn_task or answer a blocked one in this conversation. "
        "Use the run ID and a short message with only the details needed for this task."
    ),
    "input_schema": {
        "type": "object", "additionalProperties": False,
        "properties": {"run": {"type": "string"}, "text": {"type": "string", "maxLength": 500}},
        "required": ["run", "text"],
    },
}
UNAVAILABLE = "Choose a helper started in this owner conversation."
ENDED = "This helper has ended and cannot take a message."


class HelperRefused(ValueError):
    """A refusal safe to return to the owner."""


async def _load(s, settings, turn, digits, *, lock=False):
    if (turn.suggested or turn.stopped or turn.finished or turn.cut or not settings.subtask_hardening_enabled
            or turn.origin not in ("web", "phone", "companion", "telegram")):
        raise HelperRefused(UNAVAILABLE)
    owner = await current_message(s, settings.agent_id, {
        "origin": turn.origin, "session": turn.session_id, "turn": turn.id,
    })
    query = select(Subtask).where(
        Subtask.agent_id == settings.agent_id, Subtask.parent_session_id == turn.session_id,
        Subtask.dag_node_id.is_(None), Subtask.metadata_.has_key("helper"),
        func.replace(cast(Subtask.id, String), "-", "").startswith(digits, autoescape=True),
    ).limit(2)
    matches = list(await s.scalars(query.with_for_update() if lock else query))
    if len(matches) != 1 or not owner or owner.status != "done":
        raise HelperRefused(UNAVAILABLE)
    run = matches[0]
    origin = await s.get(ChatMessage, run.metadata_["helper"]["turn"])
    ctx = ExecutionContext.for_subtask(run, "helper")
    if (not origin or origin.session_id != turn.session_id or origin.agent_id != settings.agent_id
            or origin.role != "assistant" or ctx.kind != "subtask" or ctx.team_task or ctx.box
            or ctx.authority != intentions.AUTHORITY_OWNER):
        raise HelperRefused(UNAVAILABLE)
    if run.metadata_.get("answered_by"):
        raise HelperRefused("This helper was already answered. Its continuation is " + run.metadata_["answered_by"] + ".")
    blocked = run.status == "completed" and run.final_outcome == "incomplete_blocked"
    if not blocked and run.status not in ("running", "pending"):
        raise HelperRefused(ENDED)
    if run.status == "running" and run.started_at:
        now = await s.scalar(select(func.clock_timestamp()))
        if (now - run.started_at).total_seconds() >= min(run.timeout_seconds, settings.subtask_max_timeout):
            raise HelperRefused(ENDED)
    if worker_options.run_problem(settings, run):
        raise HelperRefused("This helper's original permissions are no longer available.")
    return run, owner, ctx, blocked


async def _intention(s, run, ctx, settings, blocked):
    if not ctx.intention_id:
        return None
    root = await s.get(Intention, ctx.intention_id, with_for_update=True)
    now = await s.scalar(select(func.clock_timestamp()))
    if (not root or root.agent_id != settings.agent_id or root.root_id != root.id
            or root.source_kind != intentions.SOURCE_SUBTASK or root.source_id != str(run.id)
            or root.origin_kind != "interactive" or root.origin_session_id != run.parent_session_id
            or root.authority != intentions.AUTHORITY_OWNER or root.root_cancelled_at or root.root_expired_at
            or (root.deadline and root.deadline <= now)):
        raise HelperRefused(ENDED)
    if not blocked:
        return None
    if not intentions.enabled(settings):
        raise HelperRefused("This helper's original limits are unavailable.")
    spec = intentions.with_bounds(intentions.IntentionSpec(
        intent=root.intent, origin_kind=root.origin_kind, origin_authority=root.authority,
        origin_session_id=root.origin_session_id, origin_channel=root.origin_channel,
        wake_policy=root.wake_policy,
    ), settings)
    if root.deadline:
        hours = (root.deadline - now).total_seconds() / 3600
        spec = replace(spec, ttl_hours=min(spec.ttl_hours or hours, hours))
    return spec


async def _checked(runner, run, text, blocked):
    previous = corrections(run)
    if not blocked and text in previous:
        raise HelperRefused("That correction is already queued.")
    parts = [run.task, *previous]
    if blocked:
        report = run.report_jsonb or {}
        parts.append("Earlier work:\n" + as_tool_data(team_handoff.summary({**report, "status": "blocked"})))
    parts.append("Message from Nous: " + text)
    brief = "\n\n".join(parts)
    refused, gated = await gate_subtask_task(runner._heart, brief)
    if refused or not gated.startswith(brief):
        raise HelperRefused("The helper's input check refused this message.")
    # The same guidance that spawn_task would append must reach the next worker step.
    return gated if blocked else text + gated[len(brief):]


def message_tool(db, settings, runner, turn):
    async def message_helper(run=None, text=None, **other):
        digits = run.lower().removeprefix("subtask-").replace("-", "") if isinstance(run, str) else ""
        if other or len(digits) not in (8, 32) or any(c not in "0123456789abcdef" for c in digits):
            return "Give one full helper ID or its unique first eight characters.", True
        if not isinstance(text, str) or not text.strip() or len(text) > 500 or "\0" in text or secret_matches(text):
            return "Give one message of up to 500 characters without keys or passwords.", True
        try:
            async with db.session() as s:
                before, owner, ctx, blocked = await _load(s, settings, turn, digits)
                previous = corrections(before)
            checked = await _checked(runner, before, text, blocked)
            async with db.session() as s:
                # Cancellation also takes the root before the worker. Recheck the whole stamp below.
                spec = await _intention(s, before, ctx, settings, blocked)
                row, current, _, waiting = await _load(s, settings, turn, digits, lock=True)
                if (before.id != row.id or before.task != row.task or owner.id != current.id
                        or owner.parts != current.parts
                        or waiting != blocked or previous != corrections(row) or before.metadata_ != row.metadata_):
                    raise HelperRefused("The helper changed. Check its latest result before sending again.")
                if blocked:
                    follow = await runner._heart.subtasks.resume_helper(s, row, checked, spec)
                    answer = f"Answered. The helper continues in run {follow.id}."
                else:
                    if not queue_correction(row, previous, checked):
                        raise HelperRefused("This helper has reached its correction limit.")
                    answer = "Queued for the helper's next model step if it takes one."
                if turn.cut or turn.finished or turn.stopped:
                    raise HelperRefused("The owner chat has ended.")
                await s.commit()
            return answer, False
        except HelperRefused as exc:
            return str(exc), True
        except (SQLAlchemyError, OSError, TimeoutError):
            return "Could not confirm delivery. Check the helper before trying again.", True
        except SubtaskQueueFull:
            return "The queue is full. Try again later.", True
        except ValueError:
            return "The helper cannot continue. No new run started.", True

    return SCHEMA, message_helper
