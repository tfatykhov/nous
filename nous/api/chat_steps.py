"""Owner chat progress. Only fixed words, the owner's name for a connected service, durations and the runner's redacted
reason leave here."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from nous.api.chat_screens import new_run
from nous.api.tool_classes import TOOL_CLASSES, google_tool, mcp_tool_background, mcp_tool_identity
from nous.api.tool_loading import LOADER_NAME
from nous.tool_names import CHANGED_TOOLS

# Tools without a plain description (including writes to memory) use the generic line.
_WORDS = {
    "think": ("Thinking", "Thought", ()),
    "memory": (
        "Looking in memory",
        "Looked in memory",
        ("recall_deep", "get_procedure", "list_decisions", "read_skill"),
    ),
    "search": ("Searching the web", "Searched the web", ("web_search",)),
    "mail": ("Reading mail", "Read mail", ("read_email",)),
    "page": ("Reading a web page", "Read a web page", ("web_fetch",)),
    "browser": ("Using the browser", "Used the browser", ("browser_task",)),
    "command": ("Running a command", "Ran a command", ("bash", "run_python", "box_run", "db_query")),
    "file": (
        "Working with files",
        "Worked with files",
        ("read_file", "write_file", "read_goal_file", "box_keep", "ingest_document"),
    ),
    "media": ("Preparing web media", "Prepared web media", ("show_web_media",)),
    "chart": ("Drawing a chart", "Drew a chart", ("show_chart",)),
    "card": ("Building a card", "Built a card", ("compose_surface", "publish_page", "push_surface", "ask_with_card")),
    "send": ("Sending a file", "Sent a file", ("send_file",)),
    "helper": ("Waiting for a helper task", "Waited for a helper task", ("spawn_sync", "spawn_task")),
    "computer": ("Using the computer", "Used the computer", ()),
    "service": ("Using a connected service", "Used a connected service", ()),
    "other": ("Using a tool", "Used a tool", ()),
}
# Why a step failed, by the code its item keeps. A failure without a code keeps the client's "It did not work."
FAILURES = {
    "mistake": "Nous made a mistake in this step.",
    "slow": "It took too long.",
    "service": "The service reported an error.",
    "not_allowed": "This is not allowed.",
    "unsure": "It may have worked, but no confirmation came.",
}
# How messages of our own tools begin. Only a beginning is matched: what follows can quote anything.
_ERROR = r"(?:(?:Tool e|E)rror: ?)*"
_BEGINNINGS = {
    "slow": re.compile(
        _ERROR
        + r"(?:Command timed out after |execution timed out \(|Web search timed out|\[Subtask \w+ timed out after )"
    ),
    "mistake": re.compile(
        _ERROR
        + r"(?:Unknown tool: |\w+ is missing required argument|intent is required: |Exactly one of 'when' or 'every'"
        r"|Schedule error: (?:Cannot parse |Time is in the past|Interval must be ))"
    ),
    "not_allowed": re.compile(_ERROR + r"(?:chat_id not permitted|Blocked: |Blocked redirect |Refused to write )"),
}
_SCRIPT_MISTAKE = re.compile(
    r"Error: (?:Syntax|Indentation|Name|Type|Attribute|Key|Index|Value|Import|ModuleNotFound)Error: "
)
_SQLSTATE = re.compile(r"Error: ([0-9A-Z]{5}) ")
# mcp_client.bridge.WRAPPER_PREFIX, repeated: F112 lets only a few modules import the client. The test pins it.
_SERVICE_WROTE = "[Result from the external MCP server"
_SERVICE_SLOW = re.compile(r'Tool error: the call to the MCP server "[^"]*" timed out after ')
_SERVICE_ERROR = re.compile(r'Tool error: the MCP server "[^"]*" answered the call with an error ')
_KINDS = {name: kind for kind, (_, _, names) in _WORDS.items() for name in names}
_LIMIT = 40
_PATH = re.compile(r"(?<![\w:/\\.])(?:[A-Za-z]:|~)?(?:[/\\][\w.@+-]+){2,}[/\\]?")


def tool_kind(name: str) -> str:
    return "service" if name.startswith("mcp__") else _KINDS.get(name, "other")


def service_name(name: str) -> str | None:
    """The owner's name for the service that registered this tool. The tool's own name, which the model may have
    invented, is only looked up and never read for it."""
    identity = mcp_tool_identity(name)
    return identity.server_name or None if identity else None


def failure_code(name: str, text: str, uncertain: bool) -> str | None:
    """The code in ``FAILURES`` for a failed call, or None. ``text`` is read here only and never leaves; the text a
    connected service wrote is not read at all, only our line above it."""
    ran_out = text.startswith(f"Tool '{name}' timed out after ")
    if name in ("send_file", "send_email") and (uncertain or ran_out):
        return "unsure"
    if ran_out:
        return "slow"
    if name.startswith("mcp__"):
        if text.startswith(_SERVICE_WROTE) or _SERVICE_ERROR.match(text):
            return "service"
        return "slow" if _SERVICE_SLOW.match(text) else None
    if name == "db_query" and (found := _SQLSTATE.match(text)):
        state = found[1]
        if state in ("57014", "42501"):  # stopped by the time limit, no permission
            return "slow" if state == "57014" else "not_allowed"
        return "mistake" if state.startswith(("22", "42")) else None  # bad data in the query, a bad query
    if name == "run_python" and _SCRIPT_MISTAKE.match(text):
        return "mistake"
    return next((code for code, begins in _BEGINNINGS.items() if begins.match(text)), None)


def with_failures(steps: dict[str, Any]) -> dict[str, Any]:
    """A copy whose failed items carry the sentence of their code. A code this version does not know is left out."""
    items = []
    for item in steps["items"]:
        code = item.get("failure")
        item = {k: v for k, v in item.items() if k != "failure"}
        items.append({**item, "failure": FAILURES[code]} if code in FAILURES else item)
    return {**steps, "items": items}


def _label(kind: str, service: str | None, running: bool) -> str:
    if service:
        return f"{'Using' if running else 'Used'} {service}"
    return _WORDS[kind][0 if running else 1]


def card_step(name: str) -> dict[str, str]:
    """Only fixed words and the owner's name for a connected service may leave the dispatcher for a card."""
    kind = tool_kind(name)
    return {"kind": kind, "label": "Nous is working" if kind == "other" else _label(kind, service_name(name), True)}


def activity_name(name: str) -> str:
    """Keep known tool names for older clients, but never echo a name invented by the model."""
    if name in TOOL_CLASSES or name in CHANGED_TOOLS or name == LOADER_NAME or mcp_tool_background(name) is not None:
        return name
    return "other"


@dataclass
class _Step:
    kind: str
    start: float
    service: str | None = None  # the owner's name for it, only with the kind "service"
    detail: str | None = None
    state: str = "running"
    seconds: float = 0
    count: int = 1
    failure: str | None = None
    views: list[dict[str, Any]] = field(default_factory=list)  # runs and how many pictures each has

    def show(self, now: float) -> dict[str, Any]:
        running = self.state == "running"
        label = _label(self.kind, self.service, running)
        if self.count > 1:
            label += f", {self.count} times"
        return {
            "kind": self.kind,
            "label": label,
            "detail": self.detail,
            "state": self.state,
            "seconds": round(now - self.start if running else self.seconds, 1),
            "count": self.count,
            **({"failure": self.failure} if self.failure else {}),
            **({"views": [dict(view) for view in self.views]} if self.views else {}),
        }


@dataclass
class Steps:
    """A turn's timeline. Only the last line can be running."""

    items: list[_Step] = field(default_factory=list)
    start: float | None = None
    end: float | None = None
    mail: bool = False  # survives the timeline limit

    @property
    def running(self) -> _Step | None:
        return self.items[-1] if self.items and self.items[-1].state == "running" else None

    def _open(self, kind: str, now: float, service: str | None = None) -> None:
        if len(self.items) < _LIMIT:
            self.items.append(_Step(kind, now, service))

    def _close(self, now: float, state: str = "done") -> None:
        step = self.running
        if not step:
            return
        step.seconds = now - step.start
        step.state = state
        if step.kind == "think":
            if step.seconds < 10:
                self.items.pop()
        elif len(self.items) > 1 and state == "done":
            previous = self.items[-2]
            if (previous.kind, previous.service, previous.state) == (step.kind, step.service, "done"):
                previous.seconds += step.seconds
                previous.count += 1
                previous.detail = step.detail
                previous.views += step.views
                self.items.pop()

    def take(self, event: Any, reason: str | None) -> bool:
        """Consume one runner event. Elapsed time alone never wakes a waiting client."""
        now = time.monotonic()
        started = self.start is None
        if started:
            self.start = now
            self._open("think", now)
        active = self.running
        thinking = active and active.kind == "think"
        if event.type in ("text_delta", "text"):
            if thinking:
                self._close(now)
            return bool(thinking)
        if event.type in ("thinking_start", "redacted_thinking") and not active:
            self._open("think", now)
            return bool(self.running)
        if event.type not in ("tool_start", "tool_run", "tool_end") or event.tool_name == LOADER_NAME:
            return started
        if event.type == "tool_end":
            if google_tool(event.tool_name) or (
                event.tool_name == "read_email"
                and not event.is_error
                and (event.tool_input or {}).get("action") == "read"
            ):
                self.mail = True
            if not active or thinking:
                return False
            if event.is_error:
                active.failure = event.failure
            self._close(now, "failed" if event.is_error else "done")
            self._open("think", now)
            return True

        name = event.tool_name
        kind, service = tool_kind(name), service_name(name)
        if thinking:
            self._close(now)
        elif active:
            # All starts of a model answer can precede its first execution. Keep just the first.
            if event.type == "tool_start":
                return False
            if (active.kind, active.service) != (kind, service):
                self.items.pop()  # the resolved alias supersedes the provisional line
        if not self.running:
            self._open(kind, now, service)
        if self.running and reason and name != "read_email" and not google_tool(name) and not self.mail:
            reason = _PATH.sub(lambda path: re.split(r"[/\\]", path[0].rstrip("/\\"))[-1], reason)  # only the name
            self.running.detail = reason if len(reason) <= 120 else reason[:121].rpartition(" ")[0] or None
        return bool(self.running)

    def view(self, run: str, count: int, size: tuple[int, int] | None = None) -> bool:
        """A run has ``count`` pictures now, whether its step is still running or not. A browser run not seen before
        belongs to the running browser step. ``size``: the picture's; a row keeps its first. False when there is no
        step for it."""
        for item in reversed(self.items):
            for seen in item.views:
                if seen["run"] == run:
                    seen["count"] = count
                    if size and "width" not in seen:
                        seen["width"], seen["height"] = size
                    return True
        step = self.running
        if not step or step.kind != "browser":
            return False
        step.views.append({"run": run, "count": count})
        return True

    def computer(self, run: str | None) -> str | None:
        """The running step uses a computer whose last pictures are ``run``. The run its pictures go to: the same one,
        moved to this step while only computer calls have run since, so they share one row. Else a new one. It
        counts 0 pictures at first, which keeps their place."""
        step = self.running
        if not step or step.kind != "service":
            return run
        # Screens.begin is reached only for calls that may show the computer in this turn.
        step.kind, step.service = "computer", None
        for item in reversed(self.items):
            if item.kind not in ("think", "computer"):
                break
            for seen in item.views:
                if seen["run"] == run:
                    item.views.remove(seen)
                    step.views.append(seen)
                    return run
        run = new_run()
        step.views.append({"run": run, "count": 0, "source": "computer"})
        return run

    def finish(self, broken_off: bool) -> None:
        """Freeze the timeline before saving. Only a reply that broke off leaves its last step stopped."""
        self.end = time.monotonic()
        self._close(self.end, "stopped" if broken_off else "done")
        for step in self.items:
            step.views = [seen for seen in step.views if seen["count"]]

    def snapshot(self) -> dict[str, Any] | None:
        """Return a detached copy for a read or a save."""
        if not self.items or self.start is None:
            return {"seconds": 0, "items": [], "mail": True} if self.mail else None
        now = self.end if self.end is not None else time.monotonic()
        return {
            "seconds": round(now - self.start, 1),
            "items": [step.show(now) for step in self.items],
            **({"mail": True} if self.mail else {}),
        }


def interrupted(steps: dict[str, Any] | None) -> dict[str, Any] | None:
    """End the last saved line after a restart, keeping its last known duration."""
    if steps and steps["items"] and steps["items"][-1]["state"] == "running":
        last = steps["items"][-1]
        if last["kind"] == "think" and last["seconds"] < 10:
            steps["items"].pop()
            if not steps["items"]:
                return None
        else:
            label = _WORDS[last["kind"]][1]
            if last["kind"] == "service":  # the saved label is all that still has the service's name
                label = "Used" + last["label"].removeprefix("Using")
            last.update(state="stopped", label=label)
    return steps
