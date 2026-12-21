"""Thinking blocks sent back only after a prefix a request already sent (preserved thinking's prefix check).

A thinking block is bound to its prefix: the ``system``, ``tools`` and messages of the request that produced it.
Anthropic's docs ("Prefix checks on thinking blocks", read 2026-12-21) give a 400 on Claude Opus 5.6 and Sonnet 5.6
for a block sent back after that prefix changed, and a possible 400 on the 5.5 models; measured the same day, the API
dropped the block instead. Nous's tool loop changes earlier turns (tool-result pruning, a warning added to the system
prompt, status lines), so before each request the thinking of an assistant message whose prefix no request sent is left
out of it, which is right in either case. The API allows leaving thinking out; only what is before it must not change.
"""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from typing import Any

THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})
# The prefixes of the requests sent, as digests: one per request, process-wide (a prefix is content, the same in any
# conversation). Each tool-loop round adds one; the oldest go first.
SENT_MAX = 8192
_sent: OrderedDict[bytes, None] = OrderedDict()


def _without_cache_control(value: Any) -> Any:
    """``value`` without its ``cache_control`` keys: they say where to cache, and the check does not read them."""
    if isinstance(value, dict):
        return {k: _without_cache_control(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_without_cache_control(v) for v in value]
    return value


def _step(digest: bytes, part: Any) -> bytes:
    """The digest of a prefix ``digest`` followed by ``part`` (parsed JSON: key order does not count)."""
    text = json.dumps(_without_cache_control(part), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(digest + text.encode()).digest()


def _has_thinking(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") in THINKING_TYPES for b in content)


def bind(payload: dict[str, Any]) -> dict[str, Any]:
    """``payload``, or a copy whose assistant messages after a changed prefix carry no thinking; either way the
    request's own prefix is recorded, for the thinking of its reply. Never changes ``payload`` or its messages."""
    digest = _step(b"", {"system": payload.get("system"), "tools": payload.get("tools")})
    messages = payload.get("messages") or []
    kept: list[Any] | None = None
    for index, message in enumerate(messages):
        if isinstance(message, dict) and message.get("role") == "assistant" and _has_thinking(message):
            if digest not in _sent:
                content = [
                    b for b in message["content"] if not (isinstance(b, dict) and b.get("type") in THINKING_TYPES)
                ]
                # shortcut: a message of thinking only is kept (left empty it is refused), so it can still fail the
                # check; rare (a reply cut off while thinking). Upgrade if such 400s show in model_call_attempt.
                if content:
                    kept = kept if kept is not None else list(messages)
                    message = kept[index] = {**message, "content": content}
        digest = _step(digest, message)
    _sent[digest] = None
    _sent.move_to_end(digest)
    while len(_sent) > SENT_MAX:
        _sent.popitem(last=False)
    return payload if kept is None else {**payload, "messages": kept}
