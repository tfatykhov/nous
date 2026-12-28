"""Protocol v1. Only this closed set of fields crosses a connection."""

import hashlib
import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from nous.peers.transport import Refused

Reason = Literal["Arrange a time", "Coordinate a plan", "Ask a question", "Pass on a note", "Answer", "Withdrawal"]
ORDER = "Delivery history differs. Disconnect and pair again."
UPGRADE = "Check both versions before retrying."
WAITING = "Waiting for the other Nous."


class Packet(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    version: Literal[1] = 1
    id: UUID
    seq: int = Field(gt=0, strict=True, le=2**31 - 1)
    topic: UUID
    kind: Literal["message", "question", "remember", "answer", "withdraw"]
    target: UUID | None = None
    body: str = Field(max_length=2000)
    reason: Reason

    @model_validator(mode="after")
    def valid(self):
        if (self.kind in {"answer", "withdraw"}) != bool(self.target):
            raise ValueError
        if self.kind == "withdraw":
            if self.body or self.reason != "Withdrawal":
                raise ValueError
        elif not self.body.strip() or not self.body.replace("\n", "").isprintable():
            raise ValueError
        if (self.kind == "answer") != (self.reason == "Answer") or (self.kind == "withdraw") != (
            self.reason == "Withdrawal"
        ):
            raise ValueError
        return self

    def digest(self):
        return hashlib.sha256(self.model_dump_json().encode()).digest()

    def ack(self):
        return {"id": str(self.id), "seq": self.seq, "digest": self.digest().hex()}


def wire(event):
    fields = {k: getattr(event, k) for k in Packet.model_fields if k not in {"seq", "version"}}
    return Packet(seq=event.seq or 1, **fields)


def key(value):
    try:
        return UUID(str(value))
    except ValueError:
        raise Refused("Choose an existing connection or message.") from None


async def read(request, limit):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > limit:
            raise Refused("Message too large.")
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise Refused("Invalid message.") from None
    if not isinstance(payload, dict):
        raise Refused("Invalid message.")
    return payload
