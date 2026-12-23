"""Markdown tables to lists, for chat clients that cannot draw a table.

Not the Telegram converter (``sanitize_telegram``): that one turns the header row into a bullet, also rewrites headers
and rules. This one changes tables only.
"""

from __future__ import annotations

_SEP_CELLS = frozenset("-:")


def table_cells(line: str) -> list[str]:
    """Split one table line on pipes that are not escaped; one linear pass, no regular expression."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    last = "".join(cur).strip()
    if last or not s.endswith("|"):  # a trailing pipe closes the row; it does not open one more cell
        cells.append(last)
    return cells


def _is_separator(line: str, width: int) -> bool:
    cells = table_cells(line)
    return len(cells) == width and "|" in line and all(c and "-" in c and set(c) <= _SEP_CELLS for c in cells)


def _is_fence(line: str) -> bool:
    """Whether the line opens or closes a code block. One with a further backtick (```npm i```) is text."""
    s = line.lstrip()
    return s.startswith("~~~") or (s.startswith("```") and "`" not in s.lstrip("`"))


def tables_to_lists(text: str) -> str:
    """Return ``text`` with every Markdown table outside a code fence written as a list.

    The header becomes a bold line and each row a ``- a — b`` item. An empty cell is written "–", so no value moves
    under another heading; a header or row with nothing in it is left out. A header line without its separator line is
    plain text, so while a table is being written its header changes once, and then the rows grow like any other text.
    """
    if "|" not in text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if _is_fence(line):
            in_fence = not in_fence  # an unclosed fence keeps the rest of the text as code
        if in_fence or "|" not in line or i + 1 >= len(lines):
            out.append(line)
            i += 1
            continue
        header = table_cells(line)
        if not _is_separator(lines[i + 1], len(header)):
            out.append(line)
            i += 1
            continue
        names = [" ".join(cell.replace("**", " ").split()) for cell in header]
        if any(names):
            out.append("**" + " — ".join(name or "–" for name in names) + "**")
        i += 2
        while i < len(lines) and lines[i].strip() and "|" in lines[i]:
            cells = table_cells(lines[i])
            if any(cells):
                out.append("- " + " — ".join(c or "–" for c in cells))
            i += 1
    return "\n".join(out)
