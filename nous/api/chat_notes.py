"""Working notes of a chat reply: "Let me check the calendar." right before a tool call.

The stored reply stays whole. When it ends, the place of each note is written beside its text part, and a client that
asks for ``notes`` gets the text without them and each one at the step it introduced. The rule is careful: a note too
many in the reply is better than a missing sentence, so only plain English words that promise a look are taken.
"""

from __future__ import annotations

import re
from typing import Any

_WORD = r"[^\W\d_]+(?:['’-][^\W\d_]+)*"
_VERB = (
    r"(?:check(?: for)?|look(?: (?:at|for|into|through|up))?|search(?: (?:for|through))?|read(?: through)?|find"
    r"|(?:take|have) a (?:quick |closer )?look(?: (?:at|into|through))?)"
)
_THE = r"(?:the|a|an|my|your|our|their|its|this|that|these|those|both)"
_SOON = r"(?: (?:first|now|just|also|quickly|next|then))?"
# One look at one thing. The thing has at most two words, so a second action ("... and book it") does not fit in.
_NOTE = re.compile(
    rf"(?:(?:(?:okay|ok|sure|alright|first|next|now|then),? )?(?:i['’]ll|i will|let me){_SOON} {_VERB}"
    rf"|(?:first|next|now|then),? i{_SOON} (?:check|look(?: at)?|search|read))"
    rf"(?: {_THE})?(?P<thing>(?: {_WORD}){{0,2}}?)(?: (?:first|now|quickly))?(?:\.{{1,3}}|…|:)?",
    re.IGNORECASE,
)
# In so few words, any of these still says more than what is looked at: an action, a condition or a time.
_SAYS_MORE = frozenset(
    "and or plus to by off in out on up over with from via using while for after before until once when if whether "
    "because since although though as so then not never no nothing without but i you we "
    "soon later again tomorrow tonight today every daily weekly monthly minute minutes hour hours day days week weeks "
    "month months morning afternoon evening night monday tuesday wednesday thursday friday saturday sunday "
    "forward please".split()
)


def is_note(text: str) -> bool:
    """Whether ``text`` only says that Nous will look at one thing now, in one short sentence."""
    found = _NOTE.fullmatch(text.strip())
    return bool(found) and not _SAYS_MORE.intersection(found["thing"].lower().split())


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
