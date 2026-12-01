"""F125: the files the application shares with the separate box (docs/reference/sandbox.md).

``SandboxFiles`` writes the settings files the box's programs read, from the owner's settings (``nous/autonomy``), when
one of them changes and once a minute: each whole, and replaced in one step. A failed write is kept as ``problem`` and
tried again. The first file is written once one of the box's programs has a status.
A file that gets old closes the home network and the repositories. It does not turn the sandbox off: who runs a
command asks the owner's settings.

- ``gate.json``: on or off, the home network, the goal, no address blocked, and the largest number of bytes the gate
  takes.
- ``relay.json``: the goal and the repositories; none while the sandbox is off.
- ``keeper/pick-*.json``: the request that gives the empty work folder to the picked goal. One that was refused is made
  again, with a new id, after ``ASK_AGAIN_S``. ``keeper/start-*.json``: a snapshot when a session of the goal starts.
  Each stays until it is answered and is then deleted. Other files of the folder are not touched.
- ``picked.json``: the first goal the keeper gave the folder to, for this module alone. A keeper that later names
  another goal or none has another store than then, and is asked for nothing.

``read_parts`` reads the status files of the box's programs and ``status`` says what they mean, in one sentence.
They are read as what another program wrote: plain files only, not through a link, of a bounded size, and no word of
one is repeated: codes are looked up, and what is not known is said as such.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nous.autonomy import sandbox

logger = logging.getLogger(__name__)

# The two folders of the application's container (docker-compose.yml).
CONF = Path("/run/nous-box-conf")
STATUS = Path("/run/nous-box-status")

EVERY_S = 60.0
ASK_AGAIN_S = 600
# The largest number the gate takes: no limit.
OUT_MB_HOUR = 10_000_000
# A program writes its status at least every half minute (box, keeper) or minute (gate, relay).
PART_OLD_S = 180
# A round of checks older than this counts as failed (the gate and the relay say so too).
CHECKED_OLD_S = 600
AHEAD_S = 60
SMALL_BYTES = 64 * 1024
KEEPER_BYTES = 1024 * 1024
REQUESTS_MAX = 1000

_REQUEST = re.compile(r"(pick|start)-[0-9]{1,16}-(g[1-9][0-9]{0,17})\.json")
_FINAL = ("done", "refused", "failed")


# ---- reading ----------------------------------------------------------------------------------------------------


def _no_constant(_word: str) -> Any:
    raise ValueError("not a number")


def read_object(path: Path, limit: int = SMALL_BYTES) -> dict[str, Any] | None:
    """The JSON object of a plain file of at most ``limit`` bytes, not through a link and without waiting; None for
    anything else."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            raw = b""
            while len(raw) <= limit and (piece := os.read(fd, limit + 1 - len(raw))):
                raw += piece
        finally:
            os.close(fd)
        value = json.loads(raw, parse_constant=_no_constant) if len(raw) <= limit else None
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _whole(value: Any) -> int | None:
    """``value`` when it is a whole number a clock or a count can have."""
    return value if type(value) is int and 0 <= value < 1 << 40 else None


def _epoch(value: Any) -> int | None:
    """The second an ISO time with its offset names."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        at = datetime.fromisoformat(value)
        return _whole(int(at.timestamp())) if at.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _iso(second: int | None) -> str | None:
    if second is None:
        return None
    try:
        return datetime.fromtimestamp(second, UTC).isoformat()
    except (OverflowError, ValueError, OSError):
        return None


def _word(value: Any) -> str:
    return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class Parts:
    """What the box's programs last wrote; None for a file that is not there or is not one."""

    installed: bool
    box: Mapping[str, Any] | None = None
    gate: Mapping[str, Any] | None = None
    relay: Mapping[str, Any] | None = None
    keeper: Mapping[str, Any] | None = None
    goal: Mapping[str, Any] | None = None
    picked: str | None = None  # the goal of picked.json, as the owner reads it


def read_parts() -> Parts:
    """Read the status files. ``installed``: the settings folder is there and one of the programs has run."""
    keeper = read_object(STATUS / "keeper" / "status.json", KEEPER_BYTES)  # before the goal: an answer comes after it
    box = read_object(STATUS / "box" / "box.json")
    gate = read_object(STATUS / "gate" / "gate.json")
    relay = read_object(STATUS / "relay" / "relay.json")
    goal = read_object(STATUS / "keeper" / "goal.json")
    installed = CONF.is_dir() and any(part is not None for part in (box, gate, relay, keeper))
    return Parts(installed, box, gate, relay, keeper, goal, _picked())


def _picked() -> str | None:
    return sandbox.folder_ref((read_object(CONF / "picked.json") or {}).get("goal"))


def _folder_of(goal: Mapping[str, Any] | None) -> str | None:
    """The goal the work folder belongs to, as the owner reads it; None while it has none or the keeper does not say."""
    return sandbox.folder_ref(goal.get("goal")) if goal is not None and goal.get("state") == "ready" else None


async def folder_goal() -> str | None:
    """The goal the work folder belongs to, as the owner reads it, or None."""
    return await asyncio.to_thread(lambda: _picked() or _folder_of(read_object(STATUS / "keeper" / "goal.json")))


def _answers(keeper: Mapping[str, Any] | None) -> dict[str, tuple[str, str]]:
    """The keeper's answers by request: its state and code."""
    rows = keeper.get("answers") if keeper is not None else None
    if not isinstance(rows, list):
        return {}
    return {
        row["id"]: (_word(row.get("state")), _word(row.get("code")))
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }


# ---- writing ----------------------------------------------------------------------------------------------------


def _write(path: Path, value: Mapping[str, Any]) -> None:
    """Replace ``path`` with ``value`` in one step, readable for the box's programs."""
    part = path.with_name(f".{path.name}.part")
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as f:
        json.dump(value, f)
    os.chmod(part, 0o644)
    os.replace(part, path)


def _ask(kind: str, op: str, number: int, folder: str, now: float) -> None:
    name = f"{kind}-{number}-{folder}"
    path = CONF / "keeper" / f"{name}.json"
    _write(path, {"v": 1, "id": name, "time": int(now), "op": op, "goal": folder})


def session_started(settings: Any, number: int, n: int) -> None:
    """Ask for a snapshot when session ``n`` of the goal ``number`` starts, if the sandbox is on for it: one for the
    session, however often its start is tried. Never raises."""
    try:
        folder = sandbox.folder_name(settings.box_goal)
        if settings.box_mode == "on" and folder == f"g{number}" and (CONF / "keeper").is_dir():
            _ask("start", "session_start", n, folder, time.time())
    except Exception as exc:
        logger.warning("F125: no snapshot was asked for at the start of a session (%s)", type(exc).__name__)


@dataclass
class Refused:
    """The last request for the goal ``folder`` that was refused, and when."""

    folder: str
    code: str
    at: float


@dataclass
class SandboxFiles:
    """The settings files of one agent's box (see the module docstring)."""

    settings: Any
    # When the files could first not be written; None while they can.
    problem: float | None = None
    refused: Refused | None = None
    _changed: asyncio.Event = field(default_factory=asyncio.Event)
    _task: asyncio.Task[None] | None = None

    def changed(self) -> None:
        """A setting was applied: write the files now."""
        self._changed.set()

    def start(self) -> None:
        """Write the files now, at each change and once a minute."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="sandbox-files")

    async def close(self) -> None:
        """Stop writing (at shutdown). After ten minutes the gate closes the home network and the relay everything."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        while True:
            self._changed.clear()
            await self.sync()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), EVERY_S)

    async def sync(self) -> None:
        """Write the files once. Never raises: a failure is kept as ``problem``."""
        s = self.settings
        on, home = s.box_mode == "on", s.box_home_mode == "open"
        folder, repositories = sandbox.folder_name(s.box_goal), list(s.box_repositories)
        try:
            await asyncio.to_thread(self._sync, on, home, folder, repositories, time.time())
            self.problem = None
        except Exception as exc:
            if self.problem is None:
                # The class only: an error's text can repeat what it was given.
                logger.error("F125: the sandbox's settings could not be written (%s)", type(exc).__name__)
                self.problem = time.time()

    def _sync(self, on: bool, home: bool, folder: str, repositories: list[str], now: float) -> None:
        parts = read_parts()
        # Once a file is there, it goes on being written: an off has to arrive also while no status can be read.
        if not parts.installed and not (CONF / "gate.json").exists():
            return
        written = datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds")
        _write(
            CONF / "gate.json",
            {
                "v": 2,
                "on": on,
                "home_open": home,
                "goals": {folder: {"home_open": True}} if folder else {},
                "blocked": [],
                "out_mb_hour": OUT_MB_HOUR,
                "written": written,
            },
        )
        goals = {folder: repositories} if on and folder else {}
        _write(CONF / "relay.json", {"v": 2, "goals": goals, "written": written})
        self._pick(parts, folder if on else "", now)

    def _pick(self, parts: Parts, folder: str, now: float) -> None:
        """Ask the keeper to give the empty work folder to ``folder``; delete what it has answered."""
        requests = CONF / "keeper"
        if not requests.is_dir():
            requests.mkdir()
            os.chmod(requests, 0o755)
        answers = _answers(parts.keeper)
        if self.refused is not None and self.refused.folder != folder:
            self.refused = None
        waiting = False
        with os.scandir(requests) as listing:
            names = [entry.name for entry, _ in zip(listing, range(REQUESTS_MAX), strict=False)]
        for name in names:
            match = _REQUEST.fullmatch(name)
            if match is None:
                continue
            kind, goal = match.groups()
            state, code = answers.get(name.removesuffix(".json"), ("", ""))
            if state not in _FINAL and (state or goal == folder):
                waiting = waiting or kind == "pick"
                continue
            (requests / name).unlink(missing_ok=True)
            if kind == "pick" and goal == folder and state in ("refused", "failed"):
                self.refused = Refused(folder, code, now)
        theirs = _folder_of(parts.goal)
        if theirs is not None:
            self.refused = None
            if parts.picked is None:
                _write(CONF / "picked.json", {"v": 1, "goal": sandbox.folder_name(theirs)})
        if parts.picked is not None or parts.goal is None or parts.goal.get("state") != "none":
            return
        if folder and not waiting and (self.refused is None or now - self.refused.at >= ASK_AGAIN_S):
            _ask("pick", "change", int(now * 1000), folder, now)


# ---- what the status files mean ----------------------------------------------------------------------------------

_PART_WORDS = {"box": "command server", "gate": "web gate", "keeper": "snapshot keeper"}
_BOX_WHY = {
    "not_checked": "it has not been checked yet",
    "work": "its work folder is not a file system of its own",
    "shm": "its shared memory is not limited",
    "goal": "the keeper's folder is not there",
    "canary": "a check of the server's protection did not pass",
    "public": "a check of the direct way out did not pass",
    "name": "a check of the name lookup did not pass",
    "gate": "the web gate is not ready",
    "activity": "it could not record that a command starts",
}
_KEEPER_WHY = {
    "goal_fixed": "the folder belongs to another goal",
    "work_not_empty": "the folder is not empty",
    "work_no_access": "the folder cannot be opened",
    "work_replaced": "another disk is in the folder's place",
    "store_shared": "the snapshots have no disk of their own",
    "store_full": "the disk of the snapshots is full",
    "no_space": "the folder's disk is full",
    "state_damaged": "the keeper's own record is damaged",
    "disk_error": "the disk answered with an error",
}
_GATE_WHY = {
    "starting": "it has not been checked yet",
    "off": "it has not read that the sandbox is on",
    "not_configured": "a value of the server is missing",
    "settings": "it cannot read its settings",
}
_RELAY_WHY = {**_GATE_WHY, "checks": "a check did not pass", "list": "it cannot read the list"}
_UNKNOWN = "this version does not know the reason"
_HOME_WORDS = {
    "open": "The web gate lets the home network through.",
    "closed_by_owner": "The home network is closed by you.",
    "closed_by_check": "The home network is closed by a failed check of the server's protection.",
    "closed_by_settings": "The home network is closed: the web gate cannot read its settings.",
    "closed_by_host": "The home network is closed: the server's never list has an entry that is not an address.",
}
NOT_INSTALLED = "Not set up on this server. Its containers have to be started there first."
NOT_WRITTEN = (
    "Your settings have not all reached the sandbox. It may go on with those from before. After ten minutes without "
    "new ones the home network and the repositories are closed."
)
MAY_GO_ON = "It may still be on: commands may go on running."


def _time_of(part: Mapping[str, Any] | None, key: str) -> int | None:
    """When a part wrote its status. Two write a second, two an ISO time."""
    value = part.get(key) if part is not None else None
    return _epoch(value) if isinstance(value, str) else _whole(value)


def _old(second: int | None, now: float, limit: int) -> bool:
    return second is None or second < now - limit or second > now + AHEAD_S


def _line(tone: str, text: str, since: int | None = None) -> dict[str, Any]:
    return {"tone": tone, "text": text, "since": _iso(since)}


def _because(code: str, words: Mapping[str, str]) -> str:
    return words.get(code, _UNKNOWN)


def status(
    parts: Parts,
    *,
    mode: str,
    goal: str,
    goal_state: str | None,
    repositories: int,
    files: SandboxFiles | None,
    now: float,
) -> dict[str, Any]:
    """The sentence about the sandbox now: ``tone`` (``off``, ``ok``, ``warn`` or ``error``), ``text`` and since when,
    where that is known."""
    if files is not None and files.problem is not None:
        return _line("error", NOT_WRITTEN if mode == "on" else f"{NOT_WRITTEN} {MAY_GO_ON}", int(files.problem))
    if not parts.installed:
        return _line("off", NOT_INSTALLED)
    running = _running(parts.box, now)
    if mode != "on":
        return _line("warn", f"Off. {running} still running.") if running else _line("off", "Off. No command can run.")
    if not goal:
        return _line("warn", "Closed: no goal is picked.")
    if goal_state is None or goal_state in sandbox.FINISHED:
        gone = "is not there any more" if goal_state is None else "is finished"
        still = f"{running} still running." if running else "No command runs for it."
        return _line("warn", f"{goal} {gone}. Its files stay. {still}")
    times = {
        "box": _time_of(parts.box, "written"),
        "gate": _time_of(parts.gate, "written"),
        "keeper": _time_of(parts.keeper, "time"),
    }
    down = [name for name, at in times.items() if _old(at, now, PART_OLD_S)]
    if down:
        seen = [at for name in down if (at := times[name]) is not None and at <= now + AHEAD_S]
        words = " and the ".join(_PART_WORDS[name] for name in down)
        verb = "does" if len(down) == 1 else "do"
        return _line("error", f"Closed: the {words} {verb} not report.", max(seen, default=None))
    assert parts.box is not None and parts.gate is not None and parts.keeper is not None
    closed = _folder_line(parts, goal, files)
    if closed is not None:
        return closed
    if parts.gate.get("home") == "closed":
        why = _because(_word(parts.gate.get("why")), _GATE_WHY)
        return _line("warn", f"Closed: the web gate is closed ({why}).", _time_of(parts.gate, "home_since"))
    if parts.box.get("open") is not True:
        codes = parts.box.get("why")
        known = codes[:10] if isinstance(codes, list) else []
        reasons = list(dict.fromkeys(_because(_word(code), _BOX_WHY) for code in known)) or [_UNKNOWN]
        return _line("error", f"Closed: {', and '.join(reasons)}.")
    text = f"On for {goal}."
    home = _home_line(parts.gate, now)
    if home["tone"] != "ok":
        return {**home, "text": f"{text} {home['text']}"}
    if parts.keeper.get("activity") != "ok":
        return _line("warn", f"{text} A command may be refused: it cannot be recorded when commands run.")
    problem = parts.keeper.get("problem")
    if isinstance(problem, dict):
        why = _because(_word(problem.get("code")), _KEEPER_WHY)
        return _line("warn", f"{text} No new snapshot is made: {why}.", _whole(problem.get("since")))
    if repositories and (relay := _relay_why(parts.relay, now)) is not None:
        return _line("warn", f"{text} The repositories cannot be reached: {relay}.")
    return _line("ok", f"{text} All checks pass. {home['text']} {running or 'No command is'} running.")


def _running(box: Mapping[str, Any] | None, now: float) -> str:
    """``2 commands``, while a box that reports counts any; else empty."""
    count = 0 if box is None or _old(_time_of(box, "written"), now, PART_OLD_S) else _whole(box.get("commands")) or 0
    return f"{count} command{'' if count == 1 else 's'}" if count else ""


def _folder_line(parts: Parts, goal: str, files: SandboxFiles | None) -> dict[str, Any] | None:
    """Why the work folder is not the goal's, or None when it is."""
    folder = _folder_of(parts.goal)
    state = parts.goal.get("state") if parts.goal is not None else None
    if parts.picked not in (None, folder) and (folder is not None or state == "none"):
        return _line("error", f"Closed: the wrong store is mounted. The folder was given to {parts.picked}.")
    if folder == goal:
        return None
    if folder is not None:
        return _line("warn", f"Closed: the folder belongs to {folder}. Moving it comes later.")
    if state != "none":
        problem = parts.keeper.get("problem") if parts.keeper is not None else None
        code = _word(problem.get("code")) if isinstance(problem, dict) else ""
        since = _whole(problem.get("since")) if isinstance(problem, dict) else None
        return _line("error", f"Closed: the folder is not ready, {_because(code, _KEEPER_WHY)}.", since)
    refused = files.refused if files is not None else None
    if refused is not None:
        why = _because(refused.code, _KEEPER_WHY)
        return _line(
            "error", f"Closed: the folder could not be given to {goal}, {why}. It is tried again.", int(refused.at)
        )
    return _line("warn", f"Closed: the folder is being given to {goal}. This takes up to two minutes.")


def _relay_why(relay: Mapping[str, Any] | None, now: float) -> str | None:
    if relay is None:
        return "the relay has not been started"
    if _old(_time_of(relay, "written"), now, PART_OLD_S):
        return "the relay does not report"
    if _old(_time_of(relay, "checked"), now, CHECKED_OLD_S):
        return "its last check is too old"
    why = relay.get("why")
    return None if why is None else _because(_word(why), _RELAY_WHY)


def _home_line(gate: Mapping[str, Any], now: float) -> dict[str, Any]:
    """What the gate says of the home network. Open and closed by the owner are ``ok``."""
    state, checked = _word(gate.get("home")), _time_of(gate, "checked")
    text = _HOME_WORDS.get(state)
    if text is None:
        return _line("warn", f"The home network is not known: {_UNKNOWN}.")
    if state == "open" and _old(checked, now, CHECKED_OLD_S):
        return _line("warn", "The web gate's last check is too old.", checked)
    if state == "open" and type(gate.get("never")) is int and gate["never"] == 0:
        text += " No address is on the server's never list."
    return _line("ok" if state in ("open", "closed_by_owner") else "warn", text, _time_of(gate, "home_since"))
