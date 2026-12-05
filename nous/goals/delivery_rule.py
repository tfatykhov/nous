"""Owner-selected destination, kept artifact and prerequisite steps for a team's delivery."""

import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

StepId = Annotated[str, Field(pattern=r"^s[1-9][0-9]{0,8}$")]


def configured_chat(settings: Any) -> str | None:
    value = str(getattr(settings, "telegram_chat_id", "") or "").strip()
    return str(int(value)) if re.fullmatch(r"-?[0-9]{1,19}", value) and int(value) != 0 else None


class DeliveryRule(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    step_id: StepId
    required_steps: list[StepId] = Field(max_length=100)
    artifact_path: str = Field(
        pattern=r"^tasks/[1-9][0-9]{0,8}/out/kept-[1-9][0-9]{0,3}-[A-Za-z0-9_][A-Za-z0-9._-]{0,79}$"
    )
    chat_id: str = Field(pattern=r"^-?[1-9][0-9]{0,18}$")

    @model_validator(mode="after")
    def _prerequisites(self):
        if self.step_id in self.required_steps or len(set(self.required_steps)) != len(self.required_steps):
            raise ValueError("prerequisites must be distinct steps other than the delivery step")
        return self
