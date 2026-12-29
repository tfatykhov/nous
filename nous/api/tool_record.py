"""What of a tool call its record keeps (F108, ``tool_call_log``), for the tool whose texts are not repeated there.

``task_assign`` gives a member a task: the brief is in the task's own row, and the answer to a task that was not started
quotes it. The record keeps who, what number and how long, each cut to what such a value can be, and the answer's
first line.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from nous.api.tool_classes import google_tool

_KEPT = {"member": 30, "type": 30, "task": 0, "continues": 0, "tools": 60, "persona": 80, "model": 80}
_TOOLS_KEPT = 20
_LENGTHS = ("title", "brief", "done_when", "justify")


def _cut(value: Any, limit: int) -> Any:
    """A number as it is, a text and the texts of a list to ``limit`` characters, and the class of anything else."""
    if type(value) is int and abs(value) < 10**6:
        return value
    if isinstance(value, str) and limit:
        return value[:limit]
    if isinstance(value, list) and limit:
        return [_cut(item, limit) for item in value[:_TOOLS_KEPT] if isinstance(item, str)]
    return type(value).__name__


def recorded(name: str, tool_input: Any, result_text: str | None) -> tuple[Any, str | None]:
    """``(input, result)`` of a call as its record keeps them: unchanged for any other tool."""
    if name == "publish_page":
        return {}, ""
    if google_tool(name):
        return {}, ""
    if name == "read_email":
        return {}, mail_preview(result_text)
    if name in {"bash", "run_python"} and isinstance(tool_input, Mapping) and "keys" in tool_input:
        from nous.integrations.command_keys import NAME

        keys = tool_input["keys"]
        names = [k for k in keys if isinstance(k, str) and NAME.fullmatch(k)] if isinstance(keys, list) else []
        from nous.cognitive.execution_ledger import redact_error_text

        field = "command" if name == "bash" else "code"
        command = tool_input.get(field)
        kept_input = {"keys": names}
        if isinstance(command, str):
            kept_input[field] = redact_error_text(command)
        return kept_input, result_text
    if name != "task_assign":
        return tool_input, result_text
    given = tool_input if isinstance(tool_input, Mapping) else {}
    kept: dict[str, Any] = {key: _cut(given[key], limit) for key, limit in _KEPT.items() if key in given}
    kept |= {f"{key}_chars": len(given[key]) for key in _LENGTHS if isinstance(given.get(key), str)}
    if isinstance(given.get("inputs"), list):
        kept["inputs"] = len(given["inputs"])
    return kept, None if result_text is None else result_text.split("\n", 1)[0]


def mail_preview(result: str | None) -> str:
    """Only the explicitly selected header fields. A malformed, refused or changed result retains nothing."""
    try:
        from nous.api.tool_data import OPEN
        from nous.team_task import LINE_PREFIX

        if result and result.startswith(OPEN + "\n" + LINE_PREFIX):
            rows = json.loads(result.split("\n", 2)[1].removeprefix(LINE_PREFIX))
            return json.dumps([{key: row[key] for key in ("sender", "subject", "size")} for row in rows])
    except (ValueError, IndexError, KeyError, TypeError):
        pass
    return ""
