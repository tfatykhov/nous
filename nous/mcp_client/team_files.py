"""Expand a granted member's checked file references only for the outgoing MCP request."""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from nous.team_task import TeamTaskError


@dataclass(frozen=True)
class ArtifactAccess:
    read: Callable[[Sequence[str], int], Awaitable[dict[str, bytes]]]
    allowed: Callable[[], bool]


async def prepare_arguments(
    tool: str, arguments: dict[str, Any], access: ArtifactAccess, limit: int
) -> dict[str, Any] | None:
    """Return a fresh argument tree, or None for an ordinary call. Count repeated references at wire size."""
    slots: list[tuple[dict | list, str | int, str]] = []

    def copy_value(value: Any, parent: dict | list, key: str | int) -> Any:
        if isinstance(value, str) and value.startswith("nous-artifact:"):
            path = value.removeprefix("nous-artifact:")
            if not path:
                raise TeamTaskError("a team file reference must name one assigned file")
            slots.append((parent, key, path))
            return ""
        if isinstance(value, dict):
            copied: dict = {}
            for field, item in value.items():
                copied[field] = copy_value(item, copied, field)
            return copied
        if isinstance(value, list):
            items: list = []
            for i, item in enumerate(value):
                items.append(copy_value(item, items, i))
            return items
        return value

    expanded: dict = {}
    for key, value in arguments.items():
        expanded[key] = copy_value(value, expanded, key)
    if not slots:
        return None
    if not limit:
        raise TeamTaskError("team file uploads are disabled for this service")
    if not access.allowed():
        raise TeamTaskError("this service is no longer granted to the member")

    # Bound the full call including ordinary arguments, the RPC envelope and a generous request ID.
    request = {"jsonrpc": "2.0", "id": 10**32, "method": "tools/call", "params": {"name": tool, "arguments": expanded}}
    remaining = limit - len(json.dumps(request, ensure_ascii=True).encode("ascii"))
    if remaining < 0:
        raise TeamTaskError("the request exceeds this service's team file limit")
    paths = list(dict.fromkeys(path for _, _, path in slots))
    files = await access.read(paths, 3 * (remaining // 4))
    if sum(4 * ((len(files[path]) + 2) // 3) for _, _, path in slots) > remaining:
        raise TeamTaskError("the request exceeds this service's team file limit")
    encoded = {path: base64.b64encode(files[path]).decode("ascii") for path in paths}
    for parent, key, path in slots:
        parent[key] = encoded[path]
    return expanded
