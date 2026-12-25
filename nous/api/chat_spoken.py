"""Read aloud in the owner's chat. Shared examples with both clients in tests/fixtures/chat/spoken.json."""

import re
from collections.abc import Iterator

from nous.tables_to_lists import _is_fence, _is_separator, table_cells

_SCREEN = {
    "table": "Table on screen.",
    "code": "Code on screen.",
    "chart": "Chart on screen.",
    "card": "Card on screen.",
    "surface": "Card on screen.",
}
_EMOJI = re.compile("[\U0001f000-\U0001faff\u2600-\u27bf\u2b00-\u2bff\u2300-\u23ff\u200d\ufe0f\u20e3]")
_SPAN = r"`([^`]+)`|!?\[([^\[\]]*)\]\((https?://(?:[^\s()]|\([^()]*\))+)\)"
_INLINE = re.compile(_SPAN + r"|(https?://[^\s<>\"`]+)|\*\*|(?<!\d)\*|\*(?!\d)", re.I)
_LIST = re.compile(r"^\s*(?:(\d{1,9})[.)]|[-*+])\s+(.*)")


def _clean(words: str) -> str:
    return re.sub(" +", " ", _EMOJI.sub(" ", words)).strip()


def _inline(match: re.Match) -> str:
    code, label, address, bare = match.groups()
    if code:
        return code
    if bare:
        return "Link" + bare[len(bare.rstrip(".,?!;:)]")) :]
    if address:
        name = re.sub(r"^https?://", "", label.strip(), flags=re.I).rstrip("/")
        if re.match(r"^(https?://|www\.)\S+$", label.strip(), re.I) or name == address.split("://", 1)[1].rstrip("/"):
            return "Link"
        return label.replace("*", "")
    return ""


_STOP = re.compile(r"""[.!?]["’”']?(?=\s)""")


def _complete(line: str, *, first: bool = False) -> str:
    """Never commit an unfinished token, link label, inline code span or numbered-list marker."""
    # Complete inline spans can contain punctuation that is not a sentence boundary.
    cut = 0
    item = _LIST.match(line)
    for match in re.finditer(_SPAN + r"|[`\[]|" + _STOP.pattern, line, re.I):
        if match[0] in ("`", "["):
            break
        # A span has a group, also an image's "![".
        if match.lastindex is None and (not item or match.start() >= item.start(2)):
            before = _INLINE.sub(_inline, re.sub(r"^#{1,6}\s+", "", line[: match.start()]))
            if match[0] == "." and _clean(before).isdigit():
                continue  # "### 1. Setup": pieces() keeps the number with its title
            cut = match.end()
            if first and _clean(before) + match[0] not in _SCREEN.values():
                break
    return line[:cut]


def _blocks(text: str, growing: bool = False, *, first: bool = False) -> Iterator[str]:
    lines = [re.sub(r"^(?: {0,3}>(?!=) ?)+", "", line) for line in text.splitlines()]
    if growing and text.endswith(("\n", "\r")):
        lines.append("")
    i = 0
    previous_mark = None
    number = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        table = "|" in line and i < len(lines) and _is_separator(lines[i], len(table_cells(line)))
        maybe_table = growing and "|" in line and i >= len(lines) - 1
        if (table or maybe_table) and not _is_fence(line):
            # An unpiped opening like "Here are prices. Item | Cost" can become a table
            # after its first sentence was heard. Keep that prose on both sides of save.
            if lead := _complete(line.partition("|")[0], first=first):
                yield from _blocks(lead)
            if maybe_table:
                return
        if growing and i == len(lines):
            line = _complete(line, first=first)
        item = _LIST.match(line)
        if not item:
            previous_mark = None
        if _is_fence(line):
            start = line.strip()
            mark = start[0]
            lang = start.lstrip(mark)
            width = len(start) - len(lang)
            body_start = i
            while i < len(lines) and not (len(lines[i].strip()) >= width and not lines[i].strip().strip(mark)):
                i += 1
            if growing and i >= len(lines) - 1:
                return
            if lang.strip().lower() in {"text", "txt", "markdown", "md", "email", "mail"}:
                yield _clean("\n".join(lines[body_start:i]))
            else:
                yield _SCREEN["code"]
            i += 1
        elif table:
            i += 1
            while i < len(lines) and "|" in lines[i] and not _is_fence(lines[i]):
                i += 1
            if growing and i >= len(lines) - 1:
                return
            yield _SCREEN["table"]
        elif item:
            words = _clean(_INLINE.sub(_inline, item[2]))
            if item[1]:
                mark = line[: item.start(2)]
                number = number + 1 if mark == previous_mark else int(item[1])
                previous_mark = mark
                if words:
                    words = f"{number}. {words}"
            else:
                previous_mark = None
            yield words
        else:
            yield _clean(_INLINE.sub(_inline, re.sub(r"^#{1,6}\s+", "", line)))


def ready(parts: list[dict]) -> bool:
    """Only prose can make a running reply readable. Skip announcements and never build an audio queue."""
    for i, part in enumerate(parts):
        if part["type"] != "text":
            continue
        for block in _blocks(part["text"], i == len(parts) - 1, first=True):
            if block and block not in _SCREEN.values():
                return True
    return False


def spoken(parts: list[dict], *, growing: bool = False) -> list[str]:
    words = []
    for i, part in enumerate(parts):
        kind = part.get("type")
        blocks = _blocks(part["text"], growing and i == len(parts) - 1) if kind == "text" else [_SCREEN.get(kind, "")]
        for block in blocks:
            if block and not (words and block == words[-1] and block in _SCREEN.values()):
                words.append(block)
    return words if any(word not in _SCREEN.values() for word in words) else []


def pieces(parts: list[dict], *, growing: bool = False) -> list[str]:
    """Each sentence keeps its index even when another sentence arrives or the turn ends."""
    out = []
    for block in spoken(parts, growing=growing):
        start = 0
        for stop in _STOP.finditer(block + " "):
            if start == 0 and stop[0] == "." and block[: stop.start()].isdigit():
                continue
            _append(out, block[start : stop.end()].strip())
            start = stop.end()
        _append(out, block[start:].strip())
    return out


def _append(out: list[str], sentence: str) -> None:
    while sentence:
        limit = 500 if out else 160
        end = len(sentence)
        if end > limit:
            space = sentence.rfind(" ", 0, limit + 1)
            end = space if space > 0 else limit
        out.append(sentence[:end].rstrip())
        sentence = sentence[end:].lstrip()
