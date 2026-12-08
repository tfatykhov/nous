"""Durable claims and provider receipts for a goal's designated Telegram delivery: one per goal, or one per session
root (each day) for a goal that runs every day."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert

from nous.api.call_outcome import TelegramDelivery as Binding
from nous.storage.models import Goal
from nous.storage.models import TelegramDelivery as Row


class DeliveryConflict(Exception):
    """A different approved artifact or an unresolved attempt already owns the goal's delivery."""


class UnconfirmedDelivery(DeliveryConflict):
    """Telegram may have accepted this upload."""


def _identity(binding: Binding) -> dict:
    return {
        "agent_id": binding.agent_id,
        "step_id": binding.step_id,
        "producer_root_id": binding.producer_root_id,
        "path": binding.path,
        "chat_id": binding.chat_id,
        "sha256": binding.sha256,
    }


async def claim(binding: Binding) -> tuple[UUID | None, int | None]:
    """Commit the unknown outcome before the transport can run. Only a definite refusal can be retried."""
    identity = _identity(binding)
    attempt = uuid4()
    insert_row = insert(Row).values(goal_id=binding.goal_id, **identity, state="unknown", attempt_id=attempt)
    stmt = insert_row.on_conflict_do_update(
        index_elements=[Row.goal_id, Row.producer_root_id],
        set_={"attempt_id": attempt, "state": "unknown", "updated_at": func.now()},
        where=and_(Row.state == "refused", *(getattr(Row, key) == value for key, value in identity.items())),
    ).returning(Row.attempt_id)
    async with binding.db.session() as session:
        # Held to the commit: two claims of one goal take turns, so its one-delivery check and insert are one step.
        await session.execute(select(Goal.id).where(Goal.id == binding.goal_id).with_for_update())
        if not binding.recurring:  # one delivery per goal: another root's receipt owns it
            other = await session.scalar(
                select(Row.goal_id).where(
                    Row.goal_id == binding.goal_id,
                    Row.producer_root_id != binding.producer_root_id,
                    Row.day_closed.is_(False),  # a closed day's receipt: the goal ran every day then
                )
            )
            if other is not None:
                raise DeliveryConflict("This goal already has a different delivery binding.")
        if not binding.replay_only and (await session.execute(stmt)).scalar_one_or_none() == attempt:
            await session.commit()
            return attempt, None
        row = (
            await session.execute(
                select(Row).where(Row.goal_id == binding.goal_id, Row.producer_root_id == binding.producer_root_id)
            )
        ).scalar_one_or_none()
        if row is None:
            raise DeliveryConflict("The closed delivery step has no confirmed receipt.")
        if any(getattr(row, key) != value for key, value in identity.items()):
            raise DeliveryConflict("This goal already has a different delivery binding.")
        if row.state == "sent":
            return None, row.message_id
        if row.state == "refused":
            raise DeliveryConflict("The closed delivery step has no confirmed receipt.")
        raise UnconfirmedDelivery("A previous delivery may have reached Telegram. Its receipt is unconfirmed.")


async def finish(binding: Binding, attempt: UUID, message_id: int | None, *, media_evidence: dict | None = None) -> None:
    """Record a definitive refusal or acknowledgement for exactly the attempt that contacted Telegram."""
    values = (
        {"state": "refused"}
        if message_id is None
        else {
            "state": "sent",
            "message_id": message_id,
            "sent_at": func.now(),
            "media_evidence": media_evidence,
        }
    )
    async with binding.db.session() as session:
        result = await session.execute(
            update(Row)
            .where(
                Row.goal_id == binding.goal_id,
                Row.agent_id == binding.agent_id,
                Row.attempt_id == attempt,
                Row.state == "unknown",
            )
            .values(**values, updated_at=func.now())
            .returning(Row.goal_id)
        )
        if result.scalar_one_or_none() is None:
            raise UnconfirmedDelivery("The delivery attempt no longer holds its claim.")
        await session.commit()
