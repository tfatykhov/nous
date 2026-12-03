"""Run owner-configured credentialed operations on behalf of a checked sandbox task."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from nous import team_task
from nous.api.call_outcome import current_outcome
from nous.api.tool_classes import SANDBOX_SERVICE_PREFIX, McpIdentity, forget_mcp_tool, mcp_tool_identity, note_mcp_tool
from nous.goals.grants import identity_token
from nous.integrations.service_request import INPUT_MAX_BYTES, ServiceRequestError

if TYPE_CHECKING:
    from uuid import UUID

    from nous.integrations.service_credentials import ServiceDescriptor

logger = logging.getLogger(__name__)


def _answer(message: str, *, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": message}], "is_error": error}


class SandboxServices:
    def __init__(self, dispatcher, store, box, request_output):
        self.dispatcher = dispatcher
        self.store = store
        self.box = box
        self.request_output = request_output
        self._names: set[str] = set()
        self._lock = asyncio.Lock()

    async def reload(self) -> None:
        async with self._lock:
            services = await self.store.list_active() if self.box is not None else []
            self.close()
            for descriptor in services:
                name = SANDBOX_SERVICE_PREFIX + descriptor.name
                if self.dispatcher.is_registered(name):
                    continue
                identity = McpIdentity(
                    descriptor.id,
                    descriptor.revision,
                    f"{descriptor.name} (sandbox service)",
                    server_name=descriptor.name,
                    server_host=urlsplit(descriptor.url).hostname or "",
                )
                schema = {
                    "type": "object",
                    "description": (
                        f"Call {descriptor.name} once in this assigned task. Send input to the owner's fixed service "
                        f"and receive its .{descriptor.extension} output as a sandbox file path."
                    ),
                    "properties": {"input": {"type": "string", "minLength": 1, "maxLength": INPUT_MAX_BYTES}},
                    "required": ["input"],
                    "additionalProperties": False,
                }
                self.dispatcher.register(name, partial(self._call, descriptor, name, identity), schema)
                note_mcp_tool(name, background=True, identity=identity)
                self._names.add(name)

    def close(self) -> None:
        for name in self._names:
            self.dispatcher.unregister(name)
            forget_mcp_tool(name)
        self._names.clear()

    async def _call(
        self,
        descriptor: ServiceDescriptor,
        name: str,
        identity: McpIdentity,
        *,
        input: str,
        _box: team_task.TeamTask | None = None,
        _run_id: UUID | None = None,
    ) -> dict:
        outcome = current_outcome()
        if (
            _box is None
            or _run_id is None
            or outcome is None
            or outcome.resource_link_tool != name
            or outcome.artifact_access is None
        ):
            return _answer("This service requires an assigned and granted sandbox task.", error=True)
        try:
            valid = isinstance(input, str) and input.strip() and len(input.encode("utf-8")) <= INPUT_MAX_BYTES
        except UnicodeEncodeError:
            valid = False
        if not valid:
            return _answer("Service input must contain 1 to 4096 UTF-8 bytes.", error=True)
        grant = outcome.artifact_access

        async def authorize() -> None:
            if not grant.allowed() or mcp_tool_identity(name) != identity:
                raise team_task.TeamTaskError("the credentialed service grant changed")
            await team_task.check_service_assignment(_box, _run_id, name, identity_token(identity))
            access = await self.box.access(_box)
            if access.left <= 0 or await self.store.get_current(descriptor.name) != descriptor:
                raise team_task.TeamTaskError("the sandbox task or service changed")

        try:
            await authorize()
            key = await self.store.open_key(descriptor)
            if not await self.store.claim_call(_run_id, descriptor):
                return _answer("This service call was already claimed or its configuration changed.", error=True)
            await authorize()
            outcome.uncertain = True
            data = await self.request_output(descriptor, key, input)
            await authorize()
            path = await self.box.stage_service_output(_box, data, descriptor.extension, authorize=authorize)
        except ServiceRequestError as exc:
            return _answer(f"{exc} The service may have processed the request.", error=True)
        except Exception as exc:
            # An HTTP, credential or filesystem exception may include secrets, provider text or the owner's URL.
            logger.warning("Sandbox service %s failed (%s)", descriptor.name, type(exc).__name__)
            message = (
                "The service may have processed the request. Delivery of the output could not be confirmed."
                if outcome.uncertain
                else "The sandbox service call was refused before transmission."
            )
            return _answer(message, error=True)
        outcome.uncertain = False
        return _answer(f"Sandbox file {path} ({len(data)} bytes, SHA-256 {hashlib.sha256(data).hexdigest()}).")
