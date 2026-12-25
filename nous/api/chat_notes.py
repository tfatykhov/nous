"""Working notes of a chat reply: "Let me check the calendar." right before a tool call.

The stored reply stays whole. When it ends, the place of each note is written beside its text part, and a client that
asks for ``notes`` gets the text without them and each one at the step it introduced. The rule is careful: a note too
many in the reply is better than a missing sentence, so only plain English words that promise a look are taken.
"""

from __future__ import annotations

import re
from typing import Any

NOTE_MAX_CHARS = 200
_WORD = r"[^\W\d_]+(?:['’-][^\W\d_]+)*"
_VERB = r"(?:check|look|search|read|find|fetch|review|compare|(?:take|have) a (?:quick |closer )?look)"
_SOON = r"(?: (?:first|now|just|also|quickly|next|then))?"
_SENTENCE = re.compile(
    rf"(?:(?:(?:okay|ok|sure|alright|first|next|now|then),? )?(?:i['’]ll|i will|let me){_SOON} {_VERB}"
    rf"|(?:first|next|now|then),? i{_SOON} (?:check|look|search|read))\b(?P<rest>(?: {_WORD})*)",
    re.IGNORECASE,
)
# These begin a second thing Nous will do: "check the price and order it".
_ALSO = {"and", "or", "plus", "to", "by", "off"}
# Any of these can carry a fact, a condition or a promise for later, which must not leave the reply.
_SAYS_MORE = _ALSO | frozenset(
    "i i'll you we it's that's but because since although though however as so then not never no nothing without don't "
    "is are was were has have had can cannot can't will won't should must may might need needs means says "
    "after before until once when while later soon again tomorrow tonight today every daily weekly monthly "
    "minute minutes hour hours day days week weeks month months morning afternoon evening night "
    "monday tuesday wednesday thursday friday saturday sunday forward please tell let send write ask call".split()
)
_ASKS = {"if", "whether"}  # after these comes a question, which states nothing


def is_note(text: str) -> bool:
    """Whether ``text`` only says that Nous will look at something now: one or two short sentences."""
    text = text.strip()
    if len(text) > NOTE_MAX_CHARS:
        return False
    sentences = re.split(r"(?<=[.…]) ", re.sub(r"(?:\.{1,3}|…|:)$", "", text))
    if len(sentences) > 2:
        return False
    for sentence in sentences:
        found = _SENTENCE.fullmatch(re.sub(r"(?:\.{1,3}|…)$", "", sentence))
        if not found:
            return False
        words = found["rest"].lower().replace("’", "'").split()
        asks = next((i for i, word in enumerate(words) if word in _ASKS), len(words))
        if _SAYS_MORE.intersection(words[:asks]) or ({"i", "i'll", "then", "but"} | _ALSO).intersection(words[asks:]):
            return False
    return True


def moved(parts: list[dict[str, Any]], steps: dict[str, Any] | None) -> tuple[list[dict[str, Any]], Any]:
    """The parts without the marked notes, and the steps with them. A part keeps its position, also when it is empty.
    Both as they are when a mark does not fit."""
    if not steps or not any(part.get("notes") for part in parts):
        return parts, steps
    shown, items = [], [dict(item) for item in steps["items"]]
    for part in parts:
        text = part.get("text", "")
        for note in part.get("notes", ()):
            if text[note["at"] : note["at"] + len(note["text"])] != note["text"] or note["step"] >= len(items):
                return parts, steps
            item = items[note["step"]]
            item["notes"] = [*item.get("notes", ()), note["text"]]
        for note in reversed(part.get("notes", ())):
            text = text[: note["at"]].rstrip(" \t") + re.sub(r"^\s*\n", "", text[note["at"] + len(note["text"]) :])
        shown.append({**part, "text": text} if part.get("notes") else part)
    return shown, {**steps, "items": items}
