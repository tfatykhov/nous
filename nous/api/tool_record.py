"""What of a tool call its record keeps (F108, ``tool_call_log``), for the tool whose texts are not repeated there.

``task_assign`` gives a member a task: the brief is in the task's own row, and the answer to a task that was not started
quotes it. The record keeps who, what number and how long, and the answer's first line.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_KEPT = ("member", "task", "continues", "tools", "persona", "model")
_LENGTHS = ("title", "brief", "done_when", "justify")


def recorded(name: str, tool_input: Any, result_text: str | None) -> tuple[Any, str | None]:
    """``(input, result)`` of a call as its record keeps them: unchanged for any other tool."""
    if name != "task_assign":
        return tool_input, result_text
    given = tool_input if isinstance(tool_input, Mapping) else {}
    kept: dict[str, Any] = {key: given[key] for key in _KEPT if key in given}
    kept |= {f"{key}_chars": len(given[key]) for key in _LENGTHS if isinstance(given.get(key), str)}
    if isinstance(given.get("inputs"), list):
        kept["inputs"] = len(given["inputs"])
    return kept, None if result_text is None else result_text.split("\n", 1)[0]
