"""Next steps of a chat reply: up to two lines ``[[next: Set a monitor for new updates]]`` at its very end.

They are taken out of the text while it streams in, before anything else reads it: the reader, the conversation, the
checks of the reply and memory never see a mark. A mark that is not at the end, or that stands in a code block or a
quote, is ordinary text, so a reply can explain it.
"""

from __future__ import annotations

import re
import unicodedata

STEPS_MAX = 2
STEP_MAX_CHARS = 60  # Nous is asked for 40 (runner.py), and sometimes writes a few more

_MARK = re.compile(r" {0,3}\[\[next:(.*)\]\][ \t\r]*", re.IGNORECASE)
_CUT_MARK = re.compile(r" {0,3}\[\[(?:n(?:e(?:x(?:t(?::(?:(?!\]\]).)*)?)?)?)?)?", re.IGNORECASE)
_MAYBE_MARK = re.compile(r" {0,3}(?:\[|\[\[(?:n(?:e(?:x(?:t(?::.*)?)?)?)?)?)?", re.IGNORECASE)
_FENCE = re.compile(r" {0,3}(?:(`)``+|(~)~~+)([^`]*)")
_ADDRESS = re.compile(r"://|www\.|@|\w\.[a-z]{2,}(?:\W|$)", re.IGNORECASE)


def _valid(words: str) -> bool:
    return (
        0 < len(words) <= STEP_MAX_CHARS
        and any(char.isalpha() for char in words)
        and not words.startswith("/")
        and not re.search(r"[\[\]<>`]", words)
        and not _ADDRESS.search(words)
        and not any(unicodedata.category(char).startswith("C") for char in words)
    )


class NextSteps:
    """Holds back what can be the marks at the end of the text, and the white space before them."""

    def __init__(self) -> None:
        self._held = ""
        self._line = ""  # the start of the current line, as far as it was given out
        self._fence = ""

    def feed(self, text: str) -> str:
        """The text that can be shown now."""
        self._held += text
        line, fence, start, shown = self._line, self._fence, 0, 0
        while start < len(self._held):
            end = self._held.find("\n", start)
            piece = self._held[start : end if end >= 0 else None]
            mark = _MARK.fullmatch(piece) or (end < 0 and _MAYBE_MARK.fullmatch(piece))
            if piece.strip() and (line or fence or not mark):
                shown = start + len(piece.rstrip())
                self._line, self._fence = (line + piece)[:80], fence
            line = (line + piece)[:80]
            if end < 0:
                break
            if found := _FENCE.fullmatch(line):
                sign = found[1] or found[2]
                fence = "" if fence == sign and not found[3].strip() else fence or sign
            line, start = "", end + 1
        out, self._held = self._held[:shown], self._held[shown:]
        return out

    def finish(self) -> tuple[str, list[str]]:
        """The text ends here: what is left of it, and the steps it offers. A mark that was cut off is dropped."""
        held, self._held, self._line = self._held, "", ""
        lines = held.split("\n")
        marks = [found for line in lines if (found := _MARK.fullmatch(line))]
        if marks or any(_CUT_MARK.fullmatch(line) and line.strip() for line in lines):
            words = [found[1].strip() for found in marks]
            return "", list(dict.fromkeys(filter(_valid, words)))[:STEPS_MAX]
        return held, []

    def take(self, text: str) -> tuple[str, list[str]]:
        """A whole text at once."""
        out = self.feed(text)
        rest, steps = self.finish()
        return out + rest, steps
