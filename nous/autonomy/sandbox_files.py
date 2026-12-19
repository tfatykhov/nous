"""F125: the files the application shares with the separate boxes (docs/reference/sandbox.md).

``SandboxFiles`` writes the settings files the sandbox's programs read, from the owner's settings (``nous/autonomy``)
and the goals' own (``nous/goals``), when one of them changes (``changed``, ``goals_changed``) and once a minute: each
whole, and replaced in one step. A failed write, or goals that could not be read, is kept as ``problem`` and tried
again. The first file is written once one of the programs has a status. A file that gets old closes the home network
and the repositories. It does not turn the sandbox off: who runs a command asks the owner's settings.

- ``gate.json``: the master switch, the home network, the goals that may use the sandbox and whether the home network is
  open to each, no address blocked, and the largest number of bytes the gate takes.
- ``relay.json``: those goals and their repositories, those where each may merge and those its team made; none while
  the sandbox is off.
- ``keeper/start-*.json``: a snapshot when a session of a goal that may use the sandbox starts. It stays until it is
  answered and is then deleted. Other files of the folder are not touched.

``read_parts`` reads the status files of the sandbox's programs and ``status`` says what they mean, in one sentence.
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
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from nous.autonomy import sandbox
from nous.autonomy.sandbox import GoalSandbox

logger = logging.getLogger(__name__)

# The two folders of the application's container (docker-compose.yml).
CONF = Path("/run/nous-boxes-conf")
STATUS = Path("/run/nous-boxes-status")

EVERY_S = 60.0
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

_BOX = re.compile(r"box([1-9])")
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")  # an account of the code host, as box/relay.py reads it
_REQUEST = re.compile(r"start-[0-9]{1,16}-g[1-9][0-9]{0,3}\.json")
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


def sites_used(goal: str, now: float) -> dict[str, dict[str, int]]:
    """Share a goal's counts across dashboard refreshes within the same minute."""
    return _site_counts(STATUS / "gate", goal, now - now % EVERY_S)


@lru_cache(maxsize=16)
def _site_counts(folder: Path, goal: str, now: float) -> dict[str, dict[str, int]]:
    """Read this goal's last seven days from both bounded gate logs, including pre-v3 host fields."""
    counts = {"reached": {}, "refused": {}}
    for name in ("gate.log.1", "gate.log"):
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(folder / name, flags)
            with os.fdopen(fd, "rb") as log:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                for line in log.read(8 * 1024 * 1024).splitlines():
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict) or row.get("goal") != goal:
                            continue
                        when = datetime.fromisoformat(row["t"])
                        if when.tzinfo is None or not now - 7 * 86400 <= when.timestamp() <= now + 60:
                            continue
                        host = row.get("name", row.get("host"))
                        if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9.:_-]{1,253}", host):
                            continue
                        host = host.lower().removesuffix(".")
                        verdict = row["verdict"]
                        if not isinstance(verdict, str) or not host:
                            continue
                        key = "reached" if verdict == "ok" or verdict.startswith("ended:") else "refused"
                        counts[key][host] = counts[key].get(host, 0) + 1
                    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
                        continue
        except OSError:
            continue
    return counts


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
    """What the sandbox's programs last wrote; None for a file that is not there or is not one. ``boxes``: by number,
    for each folder that is there."""

    installed: bool
    boxes: Mapping[int, Mapping[str, Any] | None] = field(default_factory=dict)
    gate: Mapping[str, Any] | None = None
    relay: Mapping[str, Any] | None = None
    keeper: Mapping[str, Any] | None = None


def read_parts() -> Parts:
    """Read the status files. ``installed``: the settings folder is there and one of the programs has run."""
    try:
        numbers = sorted(int(m[1]) for entry in STATUS.iterdir() if (m := _BOX.fullmatch(entry.name)))
    except OSError:
        numbers = []
    boxes = {n: read_object(STATUS / f"box{n}" / "box.json") for n in numbers}
    gate = read_object(STATUS / "gate" / "gate.json")
    relay = read_object(STATUS / "relay" / "relay.json")
    keeper = read_object(STATUS / "keeper" / "status.json", KEEPER_BYTES)
    installed = CONF.is_dir() and any(part is not None for part in (*boxes.values(), gate, relay, keeper))
    return Parts(installed, boxes, gate, relay, keeper)


def relay_login(parts: Parts) -> str | None:
    """The account of the relay's key, as its status says while it reports; None while that is not known."""
    relay = parts.relay
    login = relay.get("login") if relay is not None else None
    if not isinstance(login, str) or not _LOGIN.fullmatch(login):
        return None
    return None if _old(_time_of(relay, "written"), time.time(), PART_OLD_S) else login


def _answers(keeper: Mapping[str, Any] | None) -> dict[str, str]:
    """The keeper's answers by request: its state."""
    rows = keeper.get("answers") if keeper is not None else None
    if not isinstance(rows, list):
        return {}
    return {
        row["id"]: _word(row.get("state")) for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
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


def session_started(settings: Any, goal: Any, n: int) -> None:
    """Ask for a snapshot when session ``n`` of ``goal`` starts, if its team may use the sandbox: one for the session,
    however often its start is tried. Never raises."""
    try:
        if sandbox.goal_refusal(settings, goal) is None and (CONF / "keeper").is_dir():
            _ask("start", "session_start", n, f"g{goal.short_id}", time.time())
    except Exception as exc:
        logger.warning("F125: no snapshot was asked for at the start of a session (%s)", type(exc).__name__)


async def _no_goals() -> dict[str, GoalSandbox]:
    return {}


@dataclass
class SandboxFiles:
    """The settings files of one agent's sandbox (see the module docstring). ``goals`` reads what each goal that may use
    it has, by its name there."""

    settings: Any
    goals: Callable[[], Awaitable[Mapping[str, GoalSandbox]]] = _no_goals
    # When the files could first not be written; None while they can.
    problem: float | None = None
    _changed: asyncio.Event = field(default_factory=asyncio.Event)
    _task: asyncio.Task[None] | None = None

    def changed(self) -> None:
        """A setting was applied, or a goal changed: write the files now."""
        self._changed.set()

    def start(self) -> None:
        """Write the files now, at each change and once a minute."""
        global _running_files
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="sandbox-files")
            _running_files = self

    async def close(self) -> None:
        """Stop writing (at shutdown). After ten minutes the gate closes the home network and the relay everything."""
        global _running_files
        task, self._task = self._task, None
        if _running_files is self:
            _running_files = None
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
        try:
            parts = await asyncio.to_thread(self._parts)
            if parts is not None:
                # Only what is on needs them: an off has to arrive also while they cannot be read.
                goals = dict(await self.goals()) if on else {}
                await asyncio.to_thread(self._sync, parts, on, home, goals, time.time())
            self.problem = None
        except Exception as exc:
            if self.problem is None:
                # The class only: an error's text can repeat what it was given.
                logger.error("F125: the sandbox's settings could not be written (%s)", type(exc).__name__)
                self.problem = time.time()

    def _parts(self) -> Parts | None:
        """The status files; None while this server has no sandbox to write for."""
        parts = read_parts()
        # Once a file is there, it goes on being written: an off has to arrive also while no status can be read.
        return parts if parts.installed or (CONF / "gate.json").exists() else None

    def _sync(self, parts: Parts, on: bool, home: bool, goals: Mapping[str, GoalSandbox], now: float) -> None:
        written = datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds")
        restricted = any(goal.net != "open" for goal in goals.values())
        _write(
            CONF / "gate.json",
            {
                "v": 3 if restricted else 2,
                "on": on,
                "home_open": home,
                "goals": {
                    name: {
                        "home_open": goal.home_open,
                        **({"net": goal.net, "allow": list(goal.allow)} if restricted else {}),
                    }
                    for name, goal in goals.items()
                },
                "blocked": [],
                "out_mb_hour": OUT_MB_HOUR,
                "written": written,
            },
        )
        goals = {name: goal for name, goal in goals.items() if goal.net != "off"}
        listed = {name: list(goal.repositories) for name, goal in goals.items()}
        merge = {name: list(goal.merge) for name, goal in goals.items() if goal.merge}
        # Those its team made that are still listed, in any spelling, whatever the switch says now: the relay makes one
        # of them, and never takes over one it did not. Without this a listed name is forwarded as the owner's own.
        made = {
            name: rows
            for name, goal in goals.items()
            if (rows := [item for item in goal.repositories if item.lower() in {m.lower() for m in goal.made}])
        }
        # Version 2 while no goal may merge, 3 while none has a made repository, so that an older relay goes on working
        # until then.
        relay = {"v": 2, "goals": listed}
        if merge or made:
            relay = {"v": 3, "goals": listed, "merge": merge}
        if made:
            relay = {**relay, "v": 4, "made": made}
        _write(CONF / "relay.json", {**relay, "written": written})
        self._clean(parts)

    def _clean(self, parts: Parts) -> None:
        """Make the folder of the requests, and delete those that were answered."""
        requests = CONF / "keeper"
        if not requests.is_dir():
            requests.mkdir()
            os.chmod(requests, 0o755)
        answers = _answers(parts.keeper)
        with os.scandir(requests) as listing:
            names = [entry.name for entry, _ in zip(listing, range(REQUESTS_MAX), strict=False)]
        for name in names:
            if _REQUEST.fullmatch(name) and answers.get(name.removesuffix(".json")) in _FINAL:
                (requests / name).unlink(missing_ok=True)


_running_files: SandboxFiles | None = None


def goals_changed() -> None:
    """A goal was changed: the files of the process are written now (where it writes any)."""
    if _running_files is not None:
        _running_files.changed()


def goals_change_with(session: AsyncSession) -> None:
    """A goal was changed in ``session``: the files are written when its transaction is committed."""
    event.listen(session.sync_session, "after_commit", lambda _session: goals_changed())


# ---- what the status files mean ----------------------------------------------------------------------------------

_BOX_WHY = {
    "not_checked": "it has not been checked yet",
    "work": "its work folder is not a file system of its own",
    "shm": "its shared memory is not limited",
    "keeper": "the snapshot keeper is not ready",
    "canary": "a check of the server's protection did not pass",
    "public": "a check of the direct way out did not pass",
    "name": "a check of the name lookup did not pass",
    "gate": "the web gate is not ready",
    "place": "it could not record what it holds",
}
_KEEPER_WHY = {
    "work_no_access": "the folder cannot be opened",
    "work_replaced": "another disk is in the folder's place",
    "store_shared": "the snapshots have no disk of their own",
    "store_full": "the disk of the snapshots is full",
    "no_space": "the folder's disk is full",
    "state_damaged": "the keeper's own record is damaged",
    "disk_error": "the disk answered with an error",
    "other_goal": "its snapshots belong to another goal with the same number",
    "interrupted": "a snapshot was interrupted",
}
_GATE_WHY = {
    "starting": "it has not been checked yet",
    "off": "it has not read that the sandbox is on",
    "not_configured": "a value of the server is missing",
    "settings": "it cannot read its settings",
}
_RELAY_WHY = {**_GATE_WHY, "checks": "a check did not pass", "list": "it cannot read the list"}
_STARTING = "its checks have not been made yet"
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
    goals: int,
    repositories: bool,
    files: SandboxFiles | None,
    now: float,
) -> dict[str, Any]:
    """The sentence about the sandbox now: ``tone`` (``off``, ``ok``, ``warn`` or ``error``), ``text`` and since when,
    where that is known. ``goals``: how many may use it; ``repositories``: whether one of them has any."""
    if files is not None and files.problem is not None:
        return _line("error", NOT_WRITTEN if mode == "on" else f"{NOT_WRITTEN} {MAY_GO_ON}", int(files.problem))
    if not parts.installed:
        return _line("off", NOT_INSTALLED)
    running = _running(parts, now)
    if mode != "on":
        return _line("warn", f"Off. {running} still running.") if running else _line("off", "Off. No command can run.")
    times = {
        **{f"box {n}": _time_of(box, "written") for n, box in parts.boxes.items()},
        "the web gate": _time_of(parts.gate, "written"),
        "the snapshot keeper": _time_of(parts.keeper, "time"),
    }
    down = [name for name, at in times.items() if _old(at, now, PART_OLD_S)]
    boxes_down = [name for name in down if name.startswith("box ")]
    if len(boxes_down) == len(parts.boxes) or len(boxes_down) < len(down):
        seen = [at for name in down if (at := times[name]) is not None and at <= now + AHEAD_S]
        words = " and ".join(down or ["the boxes"])
        verb = "does" if len(down) == 1 else "do"
        return _line("error", f"Closed: {words} {verb} not report.", max(seen, default=None))
    assert parts.gate is not None and parts.keeper is not None
    if parts.keeper.get("ready") is not True:
        return _line("error", f"Closed: the snapshot keeper is not ready, {_problem_of(parts.keeper)}.")
    if parts.gate.get("home") == "closed":
        why = _because(_word(parts.gate.get("why")), _GATE_WHY)
        return _line("warn", f"Closed: the web gate is closed ({why}).", _time_of(parts.gate, "home_since"))
    closed = {
        name: "it does not report" if name in boxes_down else _box_why(parts.boxes[int(name[4:])])
        for name in times
        if name.startswith("box ")
    }
    closed = {name: why for name, why in closed.items() if why is not None}
    if len(closed) < len(parts.boxes):  # one that starts again, for another goal, opens in a moment
        closed = {name: why for name, why in closed.items() if why != _STARTING}
    if len(closed) == len(parts.boxes):
        reasons = list(dict.fromkeys(closed.values()))
        return _line("error", f"Closed: {', and '.join(reasons)}.")
    may = f"{goals or 'No'} active goal{'' if goals <= 1 else 's'} may use it{'' if goals else ' yet'}."
    text = f"On. {may}"
    if closed:
        ones = " ".join(f"{name.capitalize()} is closed: {why}." for name, why in closed.items())
        return _line("warn", f"{text} {ones} The other one goes on.")
    home = _home_line(parts.gate, now)
    if home["tone"] != "ok":
        return {**home, "text": f"{text} {home['text']}"}
    problem = parts.keeper.get("problem")
    if isinstance(problem, dict):
        return _line(
            "warn", f"{text} No new snapshot is made: {_problem_of(parts.keeper)}.", _whole(problem.get("since"))
        )
    if repositories and (relay := _relay_why(parts.relay, now)) is not None:
        return _line("warn", f"{text} The repositories cannot be reached: {relay}.")
    return _line("ok", f"{text} All checks pass. {home['text']} {running or 'No command is'} running.")


def _problem_of(keeper: Mapping[str, Any]) -> str:
    problem = keeper.get("problem")
    return _because(_word(problem.get("code")) if isinstance(problem, dict) else "", _KEEPER_WHY)


def _box_why(box: Mapping[str, Any] | None) -> str | None:
    """Why a box that reports is closed, or None. One whose first checks run is starting: it opens in a moment."""
    if box is None or box.get("open") is True:
        return None
    codes = box.get("why")
    known = [_word(code) for code in codes[:10]] if isinstance(codes, list) else []
    if known == ["not_checked"]:
        return _STARTING
    return ", and ".join(list(dict.fromkeys(_because(code, _BOX_WHY) for code in known)) or [_UNKNOWN])


def _running(parts: Parts, now: float) -> str:
    """``2 commands``, while a box that reports counts any; else empty."""
    count = sum(
        _whole(box.get("commands")) or 0
        for box in parts.boxes.values()
        if box is not None and not _old(_time_of(box, "written"), now, PART_OLD_S)
    )
    return f"{count} command{'' if count == 1 else 's'}" if count else ""


def goal_status(parts: Parts, name: str, now: float) -> dict[str, Any]:
    """What the programs say of one goal: its newest snapshot, why none is made, and whether a command of it runs."""
    rows = parts.keeper.get("goals") if parts.keeper is not None else None
    row = rows.get(name) if isinstance(rows, dict) else None
    row = row if isinstance(row, dict) else {}
    problem = row.get("problem")
    runs = any(
        box is not None and box.get("goal") == name and (_whole(box.get("commands")) or 0) > 0
        for box in parts.boxes.values()
        if not _old(_time_of(box, "written"), now, PART_OLD_S)
    )
    return {
        "running": runs,
        "last_snapshot": _iso(_whole(row.get("last"))),
        "no_snapshot": _because(_word(problem.get("code")), _KEEPER_WHY) if isinstance(problem, dict) else None,
    }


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
