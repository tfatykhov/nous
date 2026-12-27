"""Recognize explicit delegation in a verified owner message, before ordinary chat."""

import hashlib
import hmac
import json
import re

_START = re.compile(
    r"^(?:please\s+)?(?:start|create|launch|open|set up)\s+(?:a |an |the )?(?:new |background |durable )*goal\b[\s:,-]*(?:to\s+|for\s+)?",
    re.I,
)
_ACTION = re.compile(
    r"^(?:please\s+)?(?:make|create|produce|build|write|prepare|compile|research|investigate|generate|design|record|assemble|work on)\s+",
    re.I,
)
_DELIVERY = re.compile(
    r"\b(?:in the background(?=$|[.,;!?]|\s+(?:and|while|until|then)\b)|as a (?:background )?goal|(?:and|then)\s+(?:send|deliver|post|share|report)\b.{0,90}\b(?:here|this chat|to me|me)\b)",
    re.I | re.S,
)
_REFERENCE = re.compile(
    r"^(?:please\s+)?(?:work on|do|finish|complete|continue|handle|start|make|create|produce|build|write|prepare|compile|research|investigate|generate|design|record|assemble)\s+(?:this|it|that)(?=$|[.,:;!?]|\s+(?:in|and|as|for|on|please|today)\b)",
    re.I,
)


def objective(text: str) -> str | None:
    """None routes to chat. Empty requests a concrete objective. Preserve the owner's instructions."""
    text = text.strip()
    if re.match(r"^/goal(?:\s|$)", text, re.I):
        task = text[5:].strip()
    else:
        if re.search(r"\b(?:do not|don['’]t|never)\s+(?:start|create|open)\s+(?:a |the )?goal\b", text, re.I):
            return None
        request = re.sub(r"^(?:can|could|would) you\s+", "", text, flags=re.I)
        if match := _START.match(request):
            task = request[match.end() :].strip()
            if re.match(r"^G-\d+\b", task, re.I):
                return None  # A request about an existing goal.
        elif _ACTION.match(request) and _DELIVERY.search(
            re.sub(r""""[^"]*"|“[^”]*”|`[^`]*`|(?<!\w)'[^']*'(?!\w)""", "", request)
        ):
            task = request
        else:
            return None
    return (
        ""
        if not re.search(r"\w", task) or _REFERENCE.match(task) or task.lower().strip(".!?") in {"this", "that", "it"}
        else task
    )


def signature(token: str, chat_id: int, sender_id: int, message_id: int, text: str, *, tap: bool = False) -> str:
    """Bind the Telegram bot's owner check to one message. A general chat API secret cannot mint this proof."""
    data = json.dumps(
        ["nous.telegram.goal.tap" if tap else "nous.telegram.goal.v1", chat_id, sender_id, message_id, text], ensure_ascii=True, separators=(",", ":")
    ).encode()
    return hmac.new(token.encode(), data, hashlib.sha256).hexdigest()
