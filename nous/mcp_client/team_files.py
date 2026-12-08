"""Expand a granted member's checked file references only for the outgoing MCP request."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any

from nous.api.call_outcome import ArtifactAccess
from nous.mcp_client.config import FILE_SLOT, FileOperation
from nous.team_task import ARTIFACT_PATH, TeamTaskError

PREFIX = "nous-artifact:"
_REFERENCE = re.compile(f"{PREFIX}((?:{ARTIFACT_PATH})?)")


async def prepare_arguments(
    tool: str, arguments: dict[str, Any], access: ArtifactAccess, limit: int
) -> dict[str, Any] | None:
    """Return a fresh argument tree, or None for an ordinary call. A reference is a whole string value, or a token
    inside a longer one (code that decodes the file, for one). Count repeated references at wire size."""
    # Each slot's pieces alternate text and paths. With uploads off (no limit), only a value that begins with a
    # reference is one, as before: other text may name the scheme (Nous's own docs, for one) and goes out as it is.
    slots: list[tuple[dict | list, str | int, list[str]]] = []

    def copy_value(value: Any, parent: dict | list, key: str | int) -> Any:
        if isinstance(value, str) and (value.startswith(PREFIX) or (limit and PREFIX in value)):
            pieces = _REFERENCE.split(value)
            if not all(pieces[1::2]):
                raise TeamTaskError("a team file reference must name one assigned file")
            slots.append((parent, key, pieces))
            return "".join(pieces[::2])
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

    # Bound the full call including ordinary arguments, the RPC envelope and a generous request ID. JSON escapes text
    # character by character and base64 needs no escape, so each occurrence adds exactly its encoded length.
    remaining = limit - _request_bytes(tool, expanded)
    if remaining < 0:
        raise TeamTaskError("the request exceeds this service's team file limit")
    occurrences = [path for _, _, pieces in slots for path in pieces[1::2]]
    paths = list(dict.fromkeys(occurrences))
    files = await access.read(paths, 3 * (remaining // 4))
    if sum(4 * ((len(files[path]) + 2) // 3) for path in occurrences) > remaining:
        raise TeamTaskError("the request exceeds this service's team file limit")
    encoded = {path: base64.b64encode(files[path]).decode("ascii") for path in paths}
    for parent, key, pieces in slots:
        parent[key] = "".join(encoded[piece] if i % 2 else piece for i, piece in enumerate(pieces))
    return expanded


def _request_bytes(tool: str, arguments: dict[str, Any]) -> int:
    """Conservative outgoing JSON size, including envelope, request ID and escaped non-ASCII text."""
    request = {"jsonrpc": "2.0", "id": 10**32, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    return len(json.dumps(request, ensure_ascii=True))


async def prepare_file_operation(
    operation: FileOperation, arguments: dict[str, Any], access: ArtifactAccess, limit: int
) -> tuple[dict[str, Any], str]:
    """Fill the reviewed template with the checked bytes, and return the digest expected from its recipient."""
    ref = arguments.get("file")
    if set(arguments) != {"file"} or not isinstance(ref, str) or not ref.startswith("nous-artifact:"):
        raise TeamTaskError("a file operation takes exactly one assigned file reference")
    path = ref.removeprefix("nous-artifact:")
    if not path:
        raise TeamTaskError("a team file reference must name one assigned file")
    if limit <= 0:
        raise TeamTaskError("team file uploads are disabled for this service")
    if not access.allowed():
        raise TeamTaskError("this service is no longer granted to the member")

    # FileOperation validated exactly one slot in a string value. JSON adds no escapes for this
    # marker or canonical base64, so replacing it changes the wire size by precisely that difference.
    template = json.dumps(operation.arguments, ensure_ascii=True)
    remaining = limit - _request_bytes(operation.tool, operation.arguments) + len(FILE_SLOT)
    if remaining < 0:
        raise TeamTaskError("the request exceeds this service's team file limit")
    files = await access.read([path], 3 * (remaining // 4))
    if not access.allowed():
        raise TeamTaskError("this service is no longer granted to the member")
    data = files[path]
    if 4 * ((len(data) + 2) // 3) > remaining:
        raise TeamTaskError("the request exceeds this service's team file limit")
    encoded = base64.b64encode(data).decode("ascii")
    return json.loads(template.replace(FILE_SLOT, encoded)), hashlib.sha256(data).hexdigest()


def verify_file_receipt(raw: Any, digest: str) -> bool:
    """Accept a digest-only result. An SDK may mirror its structured receipt in a single JSON text block."""
    if raw.isError or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return False
    structured = raw.structuredContent
    if structured is not None and structured != {"sha256": digest}:
        return False
    if not raw.content:
        return structured is not None
    if len(raw.content) != 1 or raw.content[0].type != "text":
        return False
    text = raw.content[0].text
    if len(text) > 512:  # a digest and its JSON wrapper fit comfortably, even with formatting
        return False
    if structured is None and text.strip() == digest:
        return True
    try:
        # Preserve duplicate keys so a conflicting receipt cannot pass by keeping only its last digest.
        return json.loads(text, object_pairs_hook=list) == [("sha256", digest)]
    except ValueError:
        return False
