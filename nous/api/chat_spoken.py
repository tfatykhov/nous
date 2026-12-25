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
_INLINE = re.compile(
    r"`([^`]+)`|!?\[([^\[\]]*)\]\((https?://(?:[^\s()]|\([^()]*\))+)\)|"
    r"(https?://[^\s<>\"`]+)|\*\*|(?<!\d)\*|\*(?!\d)",
    re.I,
)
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


def _blocks(text: str) -> Iterator[str]:
    lines = [re.sub(r"^(?: {0,3}>(?!=) ?)+", "", line) for line in text.splitlines()]
    i = 0
    previous_mark = None
    number = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        item = _LIST.match(line)
        if not item:
            previous_mark = None
        if _is_fence(line):
            start = line.strip()
            mark = start[0]
            lang = start.lstrip(mark)
            width = len(start) - len(lang)
            first = i
            while i < len(lines) and not (len(lines[i].strip()) >= width and not lines[i].strip().strip(mark)):
                i += 1
            if lang.strip().lower() in {"text", "txt", "markdown", "md", "email", "mail"}:
                yield _clean("\n".join(lines[first:i]))
            else:
                yield _SCREEN["code"]
            i += 1
        elif "|" in line and i < len(lines) and _is_separator(lines[i], len(table_cells(line))):
            yield _SCREEN["table"]
            i += 1
            while i < len(lines) and "|" in lines[i] and not _is_fence(lines[i]):
                i += 1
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


def spoken(parts: list[dict]) -> list[str]:
    words = []
    for part in parts:
        kind = part.get("type")
        blocks = _blocks(part["text"]) if kind == "text" else [_SCREEN.get(kind, "")]
        for block in blocks:
            if block and not (words and block == words[-1] and block in _SCREEN.values()):
                words.append(block)
    return words if any(word not in _SCREEN.values() for word in words) else []


def pieces(parts: list[dict]) -> list[str]:
    """Prefer sentence ends. Bound first-play latency and how far the player pays ahead."""
    words = "\n".join(spoken(parts))
    out = []
    start = 0
    while start < len(words):
        end = min(len(words), start + (500 if out else 160))
        if end < len(words):
            stops = list(re.finditer(r"[.!?][\"’”']?(?=\s)|\n", words[start : end + 1]))
            cut = start + stops[-1].end() if stops else words.rfind(" ", start, end + 1)
            if start < cut <= end:
                end = cut
        if piece := words[start:end].strip():
            out.append(piece)
        start = end
    return out
