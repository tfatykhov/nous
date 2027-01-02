"""F115: the owner's autonomy settings, stored with a record of each change and applied in place.

``AutonomyStore`` is built once, at start, from the shared ``Settings`` before anything reads a limit: it keeps the
host's value of each limit (``host``), lowered to the host's ceiling where it is above it (``baseline``, one warning
per key). ``load`` then applies the owner's stored values in one pass and installs the tool guard's snapshot. A
change (``set_limit``, ``clear_limit``, ``set_tool``, ``clear_tool``) is checked, written with its record in one
transaction, and only then applied: the limit set in place on the shared ``Settings`` (as ``PUT /heartbeat/config``
does), the tool guard's snapshot replaced. Changes run one at a time (an ``asyncio.Lock``); a reader never takes the
lock, and reads the old value until the change has been committed. The write and the apply are one unit: a request
cancelled meanwhile does not stop it (``asyncio.shield``), and once the commit has returned the apply runs whatever
is raised after it. A change to the value already saved writes nothing.

An entry (``registry.ENTRIES``) is changed the same way (``set_entry``, ``clear_entry``) and set as
its private attribute on the shared ``Settings``. A change that loosens a protection is refused (``NeedsConfirm``, with
the sentence to confirm) until it is sent again confirmed. ``undo`` restores the value a change replaced, as an ordinary
change. While the store is not loaded each entry is its default.

A stored value is checked again when it is loaded (the registry's range, the host's ceiling and the cross rule): one
that fails is skipped with a warning naming its key, and the limit stays the host's. Only scope ``background`` with
the settings ``allowed`` and ``denied`` is read or written; an ``allowed`` row changes nothing (the guard only takes
tools away). Nothing else in the code writes these tables.

A ``SETTINGS`` key (settings to UI) is changed the same way (``set_setting``, ``clear_setting``): its value is checked
for its JSON type and range, then validated by building a candidate ``Settings`` (``make_candidate``: the environment,
the owner's other settings and the change, keyed by each field's environment name) that must hold the value asked for,
and the candidate's value is what is written and set in place. At start a stored setting is applied only when its
newest record holds the same value and it passes the same checks; with ``NOUS_SETTINGS_OVERRIDES_IGNORED`` on, none is
applied and none can be saved (a reset still works).

A setting registered ``applies="restart"`` (a component copies it at start) is set in place only by the first ``load``:
after it (``started``), a save, a reset, the background read and a failed commit's read-back only change
``restart_saved``, the owner's values for the next start, and the value running stays as it was.

When the saved settings cannot be read at start, the store is not loaded (``loaded`` is False): every limit is the
host's (lowered to its ceiling), each setting keeps the value it had (the server's at start), the tool guard holds
every tool from background work and a companion tap (``ToolGuard.hold_all``), a change is refused, and the store reads
again in the background, from
``RETRY_FIRST_SECONDS`` doubling to ``RETRY_MAX_SECONDS``, until it can; then it applies what it read as ``load`` does.
A change whose commit raises may or may not have been saved: the store reads that one row and applies what it holds,
or, when that read fails too, is not loaded until the background read succeeds.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, get_args, get_origin

from pydantic import ValidationError
from sqlalchemy import bindparam, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from nous.api.tool_classes import MCP_TOOL_PREFIX
from nous.autonomy import registry, sandbox, tool_guard
from nous.autonomy.registry import (
    ASKING,
    ENTRIES,
    LIMITS,
    RETIRED_ENTRIES,
    RUNTIME_CONFIG_KEYS,
    SANDBOX,
    TEAM,
    Entry,
    Setting,
    by_key,
    ceiling_problem,
    cross_problem,
    entry_by_key,
    parse_ceilings,
    range_problem,
    setting_by_key,
    whole_number,
)
from nous.autonomy.sandbox import GoalSandbox
from nous.autonomy.sandbox_files import SandboxFiles
from nous.autonomy.tool_guard import HARNESS_TOOLS, ToolGuard, parse_locked_tools
from nous.config import Settings
from nous.storage.models import AutonomySetting, AutonomySettingLog, ToolGuardRow

logger = logging.getLogger(__name__)

__all__ = [
    "ASK_NOT_AVAILABLE",
    "BACKGROUND",
    "GUARD_NOT_AVAILABLE",
    "LOG_KINDS",
    "LOG_MAX",
    "NOT_LOADED_WRITE",
    "SCOPE_NOT_AVAILABLE",
    "SCOPE_UNKNOWN",
    "SETTING_NOT_AVAILABLE",
    "TOOL_SETTINGS",
    "AutonomyRefused",
    "AutonomyStore",
    "Change",
    "NeedsConfirm",
    "apply_stored_settings",
    "env_name",
    "plain",
    "stored_settings",
    "tool_key",
]

BACKGROUND = "background"
# The settings of a tool the owner may choose now.
TOOL_SETTINGS: tuple[str, ...] = ("allowed", "denied")
LOG_SHOWN = 20
NOT_AVAILABLE = "not available yet"
# The fixed answers to what the table can hold and this version does not offer yet.
ASK_NOT_AVAILABLE = f"Ask each time is {NOT_AVAILABLE}. A tool is Allowed or Not allowed."
SETTING_NOT_AVAILABLE = f"That setting is {NOT_AVAILABLE}. A tool is Allowed or Not allowed."
SCOPE_NOT_AVAILABLE = f"Settings for goal sessions are {NOT_AVAILABLE}. A tool's setting applies to background work."
SCOPE_UNKNOWN = "That scope is not known. A tool's setting applies to background work."
GOAL_SESSION = "goal_session"
GUARD_NOT_AVAILABLE = f"The destructive-command guard is {NOT_AVAILABLE}."
# While the saved settings could not be read.
# Background work and every other kind the hold covers beyond the owner's setting (the guard's table).
_NOT_LOADED_HELD = tool_guard.list_words(["background work", *tool_guard.also_held(tool_guard.NOT_READ)])
NOT_LOADED_TOOLS = (
    f"The saved settings could not be read; {_NOT_LOADED_HELD} "
    f"{'are' if tool_guard.also_held(tool_guard.NOT_READ) else 'is'} held from tools until they can."
)
NOT_LOADED_LIMITS = "Every limit is the server's own value until then."
NOT_LOADED_LIMITS_ONLY = "The saved settings could not be read; every limit is the server's own value until they can."
NOT_LOADED_WRITE = "The saved settings could not be read, so nothing can be changed until they can."
RETRY_FIRST_SECONDS = 5.0
RETRY_MAX_SECONDS = 300.0
LOG_MAX = 100
# What GET /autonomy/log may list: every change, the limits', the tools' (the entries about asking with them) or the
# team's entries.
LOG_KINDS: tuple[str, ...] = ("all", "limits", "tools", "team", "settings")
NO_CHANGE_TEXT = "There is no such change."
CHANGED_SINCE_TEXT = "That setting has changed since, so this change cannot be undone."
MOVED_TEXT = (
    "This setting has changed since the page was read. The page shows it as it is now: make your change again if you "
    "still want it."
)
# A change made without naming the change the page was read at.
ANY = object()
TOOL_KEY_PREFIX = "tool_guard:"
IGNORED_TEXT = (
    "Saved settings are switched off on this server (NOUS_SETTINGS_OVERRIDES_IGNORED), so a setting can only be reset "
    "here."
)
# The actor of a value copied in from nous_system.config at start (Phase 1b).
COPIED = "copied"
_TYPE_WORDS = {bool: "on or off (true or false)", int: "a whole number", float: "a number", str: "text"}
# The wait between two reads of the saved settings (its own name, so a test can replace it alone).
_sleep = asyncio.sleep


class AutonomyRefused(Exception):
    """A change the store refuses: ``status`` is the HTTP status the route answers, the text the sentence it says."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class NeedsConfirm(AutonomyRefused):
    """A change that loosens a protection, sent without the owner's confirmation (409): the text is what to confirm."""

    def __init__(self, message: str) -> None:
        super().__init__(409, message)


@dataclass(frozen=True)
class Change:
    """One record of a change: the key, the value before and after (None: the host's value or the default), who made
    it and when, and its number (``id``), which ``undo`` takes."""

    key: str
    old: Any
    new: Any
    actor: str
    at: datetime | None
    id: int = 0


def tool_key(tool: str, scope: str = BACKGROUND) -> str:
    """The record key of a tool's setting: ``tool_guard:<scope>:<tool>``."""
    return f"tool_guard:{scope}:{tool}"


def plain(value: Any) -> Any:
    """An entry's value as JSON writes it."""
    if isinstance(value, Mapping):
        return {key: plain(item) for key, item in value.items()}
    return [plain(item) for item in value] if isinstance(value, (list, tuple)) else value


def _errors_text(exc: ValidationError) -> str:
    """Each error of ``exc`` as its setting's label and its words, environment names put as labels. Only ``loc`` and
    ``msg`` are read: an error's input or context can hold another field's value."""
    # shortcut: msg is safe only while no registered key is read by a model validator; several validator messages
    # print other fields' values (config.py model validators), so a batch that registers such a key re-checks this.
    labels = {env_name(s.key): s.label for s in registry.SETTINGS} | {s.key: s.label for s in registry.SETTINGS}
    parts = []
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        msg = error["msg"]
        for name, label in labels.items():
            msg = msg.replace(name, label)
        where = labels.get(str(error["loc"][0]), "A setting") if error["loc"] else "A setting"
        parts.append(f"{where}: {msg}")
    return " ".join(f"{part.rstrip('.')}." for part in parts) or "That value is not accepted."


def env_name(key: str) -> str:
    """The environment variable of the ``Settings`` field ``key`` (its alias, else ``NOUS_<KEY>``)."""
    alias = Settings.model_fields[key].validation_alias
    return alias if isinstance(alias, str) else f"NOUS_{key.upper()}"


def _init_name(key: str) -> str:
    """The name ``Settings(...)`` takes ``key`` by: its alias when it has one (a field name would be ignored)."""
    alias = Settings.model_fields[key].validation_alias
    return alias if isinstance(alias, str) else key


def _restarts(key: str) -> bool:
    """Whether ``key`` is a setting that a component copies at start (``applies="restart"``)."""
    setting = setting_by_key(key)
    return setting is not None and setting.applies == "restart"


def setting_problem(setting: Setting, value: Any) -> str | None:
    """Why ``value`` cannot be the owner's value of ``setting``: not of the field's JSON type (a bool is not a number,
    ``"yes"`` is not a bool), not one of its ``choices`` or outside ``low``..``high``; else None."""
    kind = Settings.model_fields[setting.key].annotation
    if get_origin(kind) is Literal:
        choices = get_args(kind)
        if not any(type(value) is type(choice) and value == choice for choice in choices):
            return f"{setting.label} must be one of {', '.join(map(str, choices))}."
        return None
    if kind is str and setting.choices and value not in setting.choices:
        return f"{setting.label} must be one of {', '.join(setting.choices)}."
    if kind is float:
        fits = isinstance(value, (int, float)) and not isinstance(value, bool)
    else:
        fits = whole_number(value) if kind is int else type(value) is kind
    if not fits:
        return f"{setting.label} must be {_TYPE_WORDS.get(kind, 'a value of its kind')}."  # type: ignore[call-overload]
    if setting.low is not None and setting.high is not None and not setting.low <= value <= setting.high:
        unit = f" ({setting.unit})" if setting.unit else ""
        return f"{setting.label} must be from {setting.low:g} to {setting.high:g}{unit}."
    return None


async def stored_settings(session: Any, agent_id: str, rows: Iterable[tuple[str, Any]], *, ignored: bool) -> dict:
    """The stored ``SETTINGS`` rows among ``rows`` that may be applied: each one whose newest record holds the same
    value (a row written past the store has none) and that passes ``setting_problem``. One warning names each key
    skipped. ``ignored`` (``NOUS_SETTINGS_OVERRIDES_IGNORED``): none. The evals apply the same rows (``nous_eval``)."""
    wanted = {key: value for key, value in rows if setting_by_key(key) is not None}
    if ignored and wanted:
        logger.warning("NOUS_SETTINGS_OVERRIDES_IGNORED is on: the %d saved settings are not applied", len(wanted))
    if ignored or not wanted:
        return {}
    newest = (
        select(func.max(AutonomySettingLog.id))
        .where(AutonomySettingLog.agent_id == agent_id, AutonomySettingLog.key.in_(list(wanted)))
        .group_by(AutonomySettingLog.key)
    )
    logged = dict(
        (
            await session.execute(
                select(AutonomySettingLog.key, AutonomySettingLog.new_value).where(AutonomySettingLog.id.in_(newest))
            )
        ).all()
    )
    kept: dict[str, Any] = {}
    for key, value in wanted.items():
        if key not in logged or logged[key] != value:
            logger.warning("Settings: the stored value of %s has no matching change record; skipped", key)
        elif setting_problem(setting_by_key(key), value) is not None:  # type: ignore[arg-type]
            logger.warning("Settings: the stored value of %s is not one this version takes; skipped", key)
        else:
            kept[key] = value
    return kept


class AutonomyStore:
    """One agent's autonomy settings over its ``Settings`` object (see the module docstring)."""

    def __init__(
        self, database: Any, settings: Any, make_candidate: Callable[[dict[str, Any]], Any] | None = None
    ) -> None:
        self._db = database
        self._settings = settings
        # Builds a candidate Settings from the owner's settings keyed by init name (tests pass their own arguments).
        self.make_candidate: Callable[[dict[str, Any]], Any] = make_candidate or (lambda over: Settings(**over))
        self._agent_id: str = settings.agent_id
        self._lock = asyncio.Lock()
        # The host's values, read before anything is applied.
        self.host: dict[str, Any] = {limit.key: getattr(settings, limit.key) for limit in LIMITS}
        self.ceilings: dict[str, int] = parse_ceilings(settings.autonomy_ceilings)
        self.baseline: dict[str, Any] = dict(self.host)
        self.clamped: frozenset[str] = frozenset(
            key for key, ceiling in self.ceilings.items() if self.host[key] > ceiling
        )
        for key in sorted(self.clamped):
            self.baseline[key] = self.ceilings[key]
            logger.warning(
                "F115: %s from the environment (%s) is above its ceiling in NOUS_AUTONOMY_CEILINGS; %s is used",
                key,
                self.host[key],
                self.ceilings[key],
            )
        # The owner's values now applied, by key.
        self.owner: dict[str, int] = {}
        # SETTINGS: the server's value of each key and the keys the environment set, read before anything is applied,
        # and the owner's values now applied.
        self.setting_host: dict[str, Any] = {s.key: getattr(settings, s.key) for s in registry.SETTINGS}
        self.setting_from_env: frozenset[str] = frozenset(settings.model_fields_set) & set(self.setting_host)
        self.settings_owner: dict[str, Any] = {}
        # Every stored SETTINGS row as last read or written, applied or not (shown only; it goes live only by load).
        self.saved: dict[str, Any] = {}
        # Whether the first load has run: from then on a restart setting is never set in place.
        self.started = False
        # The owner's value of each restart setting for the next start (applied by the first load, or saved since).
        self.restart_saved: dict[str, Any] = {}
        # Called as fn(settings, old, new) after a SETTINGS key is set in place, for a component that copied it.
        self._hooks: dict[str, list[Callable[[Any, Any, Any], None]]] = {}
        # The owner's entries now applied, by key.
        self.entries: dict[str, Any] = {}
        # The parts of an owner's entry that may not stand now, by key: each part's name and why not.
        self.skipped: dict[str, dict[str, str]] = {}
        self.locked: frozenset[str] = (
            parse_locked_tools(settings.autonomy_locked_tools) if settings.tool_guard_enabled else frozenset()
        )
        # The owner's settings of tools for background work, by tool.
        self.tools: dict[str, str] = {}
        # Whether the saved settings were read (False until load reads them, and while they cannot be).
        self.loaded = False
        # Whether a read was applied in this run: once it was, a later loss of the store keeps the values it set.
        self.applied_once = False
        self._retry: asyncio.Task[None] | None = None
        # F125: the settings files of the separate box, written when one of its entries is applied (main.py starts it).
        self.sandbox = SandboxFiles(settings, self._sandbox_goals)

    async def _sandbox_goals(self) -> dict[str, GoalSandbox]:
        """What each goal that may use the sandbox has of it."""
        if not self._settings.goals_enabled:
            return {}
        async with self._db.session() as session:
            return await sandbox.allowed(session, self._agent_id, self._settings)

    # ---- applying ------------------------------------------------------------------------------------------------

    def _coerce(self, key: str, value: Any) -> Any:
        """``value`` with the type of the host's value (the two hour limits are floats); a setting's as validated."""
        if key not in self.host:
            return value
        return float(value) if isinstance(self.host[key], float) else int(value)

    @property
    def settings_apply(self) -> bool:
        """Whether the saved settings hold now: read once in this run and not ignored by the kill switch. A store
        that was read and then lost (a failed commit's read-back) keeps the values it last set, so this stays True."""
        return self.applied_once and not self._settings.settings_overrides_ignored

    def on_apply(self, key: str, fn: Callable[[Any, Any, Any], None]) -> None:
        """Call ``fn(settings, old, new)`` each time the setting ``key`` is set in place (a save, a reset, a load, a
        read-back), for a component that copied its value when it was built. Registered where that component exists.
        Never for a restart setting: it is not set in place after start, so a hook would not run."""
        setting = setting_by_key(key)
        assert setting is not None and setting.applies != "restart", key
        self._hooks.setdefault(key, []).append(fn)

    def _set(self, key: str, value: Any) -> None:
        new, hooks = self._coerce(key, value), self._hooks.get(key, ())
        old = getattr(self._settings, key) if hooks else None
        object.__setattr__(self._settings, key, new)
        for fn in hooks:
            try:
                fn(self._settings, old, new)
            except Exception as exc:
                # The class only; the value is set, and a hook never stops a load or a save.
                logger.warning("Settings: a running component did not take %s (%s)", key, type(exc).__name__)

    def entry_value(self, key: str) -> Any:
        """An entry's or a setting's value now, as the readers resolve it."""
        return getattr(self._settings, key)

    def shown_value(self, key: str) -> Any:
        """An entry's value as the owner saved it, its skipped parts included; the value in use when none is saved."""
        return self.entries.get(key, self.entry_value(key))

    def _without_skipped(self, entry: Entry, value: Any) -> Any:
        """``value`` without the skipped parts it keeps as they were saved: they are in use nowhere, and the owner can
        change another part without changing them."""
        skipped, saved = self.skipped.get(entry.key), self.entries.get(entry.key)
        if not skipped or not isinstance(value, Mapping) or not isinstance(saved, Mapping):
            return value
        rest = {key: item for key, item in value.items() if key not in skipped or item != saved.get(key)}
        return rest or value

    def _apply_entry(self, entry: Entry, value: Any, *, stored: bool) -> None:
        """Set ``entry`` to its stored value when there is one and it passes the check, else to its default. A list is
        set as a tuple and an object as a copy, so no reader can change it."""
        self.skipped.pop(entry.key, None)
        fits = stored and entry.check(value) is None
        applied = value if fits else entry.default
        if stored and not fits and entry.salvage is not None:
            # Saved before a part of it was judged differently: the rest of the owner's value stays in use, and the
            # default, which can hold more, never takes the place of an object.
            kept, bad = entry.salvage(value)
            if kept or bad:
                fits, applied = True, kept
            if isinstance(kept, str):
                value = kept  # a word is shown as the one in use
            if bad:
                self.skipped[entry.key] = bad
        if fits:
            self.entries[entry.key] = value
        else:
            self.entries.pop(entry.key, None)
        if isinstance(applied, Mapping):
            applied = {key: tuple(item) if isinstance(item, (list, tuple)) else item for key, item in applied.items()}
        elif isinstance(applied, list):
            applied = tuple(applied)
        setattr(self._settings, f"_{entry.key}", applied)
        if entry.card == SANDBOX or entry.key == "goal_resource_mode":
            self.sandbox.changed()

    def effective(self) -> dict[str, Any]:
        """Each limit's value now, as the readers resolve it."""
        return {limit.key: getattr(self._settings, limit.key) for limit in LIMITS}

    def source(self, key: str) -> str:
        """``owner`` for the owner's value, ``clamped`` for a host value lowered to its ceiling, else ``host``."""
        if key in self.owner:
            return "owner"
        return "clamped" if key in self.clamped else "host"

    def setting_source(self, key: str) -> str:
        """``here`` for the owner's value applied now (a restart setting's: saved for the next start), ``server`` for
        one the environment set, else ``default``."""
        if key in (self.restart_saved if _restarts(key) else self.settings_owner):
            return "here"
        return "server" if key in self.setting_from_env else "default"

    def _install_guard(self) -> None:
        if self._settings.tool_guard_enabled:
            denied = frozenset(tool for tool, setting in self.tools.items() if setting == "denied")
            tool_guard.install(ToolGuard(denied=denied, locked=self.locked, hold_all=not self.loaded))

    def _require_loaded(self) -> None:
        if not self.loaded:
            raise AutonomyRefused(503, NOT_LOADED_WRITE)

    def warn_unknown_locks(self, is_registered: Callable[[str], bool]) -> list[str]:
        """At start, once the tools are registered: one warning naming each name in ``NOUS_AUTONOMY_LOCKED_TOOLS`` that
        matches no registered tool, so locks nothing. An ``mcp__`` name is left out: its server may connect later.
        Returns the names warned about."""
        unknown = sorted(
            name for name in self.locked if not name.startswith(MCP_TOOL_PREFIX) and not is_registered(name)
        )
        if unknown:
            logger.warning(
                "NOUS_AUTONOMY_LOCKED_TOOLS names no registered tool for %s; those names lock nothing",
                ", ".join(name[:80] for name in unknown),
            )
        return unknown

    def not_loaded_message(self) -> str:
        """What the screen says while the saved settings could not be read."""
        if self._settings.tool_guard_enabled:
            return f"{NOT_LOADED_TOOLS} {NOT_LOADED_LIMITS}"
        return NOT_LOADED_LIMITS_ONLY

    async def load(self) -> None:
        """At start: apply the clamped host values and the owner's stored limits in one pass, and install the tool
        guard's snapshot. Off (``NOUS_AUTONOMY_SETTINGS_ENABLED``): nothing is read or changed. A stored value that
        fails a check is skipped with a warning. When the rows cannot be read the store is not loaded: the limits are
        the host's (lowered to its ceilings), the guard holds every tool from background work and a companion tap,
        and the rows are read again in the background until they can be."""
        if not self._settings.autonomy_settings_enabled:
            return
        try:
            rows, tool_rows, saved = await self._read()
        except Exception as exc:
            self._apply([], [], loaded=False)
            # The class only: an error's text can repeat what it was given.
            logger.error(
                "F115: the saved autonomy settings could not be read (%s): %s; reading them again in the background",
                type(exc).__name__,
                "tools are held and every limit is the host's"
                if self._settings.tool_guard_enabled
                else "every limit is the host's",
            )
            self._retry = asyncio.create_task(self._read_again(), name="autonomy-settings-read")
            self.started = True
            return
        self.saved = saved
        self._apply(rows, tool_rows, loaded=True)
        self.started = True

    async def close(self) -> None:
        """Stop reading again in the background and writing the sandbox's files (at shutdown)."""
        await self.sandbox.close()
        task, self._retry = self._retry, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _read_again(self) -> None:
        delay = RETRY_FIRST_SECONDS
        while True:
            await _sleep(delay)
            try:
                rows, tool_rows, saved = await self._read()
            except Exception as exc:
                delay = min(delay * 2, RETRY_MAX_SECONDS)
                logger.warning(
                    "F115: the saved autonomy settings could still not be read (%s); trying again in %d s",
                    type(exc).__name__,
                    int(delay),
                )
                continue
            async with self._lock:
                self.saved = saved
                self._apply(rows, tool_rows, loaded=True)
            logger.info("F115: the saved autonomy settings were read; the owner's limits and tool settings apply")
            return

    async def _read(self) -> tuple[list[tuple[str, Any]], list[tuple[str, str]], dict[str, Any]]:
        """The stored limits, entries and settings (only those ``stored_settings`` keeps), with the tool guard on the
        stored tool settings of scope ``background``, and every stored setting row as saved (applied or not)."""
        tool_rows: list[tuple[str, str]] = []
        await self._copy_runtime_config()
        async with self._db.session() as session:
            rows = [
                (row.key, row.value)
                for row in (
                    await session.execute(
                        select(AutonomySetting.key, AutonomySetting.value).where(
                            AutonomySetting.agent_id == self._agent_id
                        )
                    )
                ).all()
            ]
            kept = await stored_settings(
                session, self._agent_id, rows, ignored=self._settings.settings_overrides_ignored
            )
            saved = {key: value for key, value in rows if setting_by_key(key) is not None}
            rows = [(key, value) for key, value in rows if setting_by_key(key) is None] + list(kept.items())
            if self._settings.tool_guard_enabled:
                tool_rows = [
                    (row.tool, row.setting)
                    for row in (
                        await session.execute(
                            select(ToolGuardRow.tool, ToolGuardRow.setting).where(
                                ToolGuardRow.agent_id == self._agent_id, ToolGuardRow.scope == BACKGROUND
                            )
                        )
                    ).all()
                ]
        return rows, tool_rows, saved

    async def _copy_runtime_config(self) -> None:
        """Phase 1b: each ``RUNTIME_CONFIG_KEYS`` value in ``nous_system.config`` that this agent's saved row lacks or
        differs from becomes the owner's saved value, with a record (actor ``copied``), so the load applies it: the
        values RuntimeConfig kept before 1b, and one an older image (a rollback) changed since. Every save writes both
        rows and a reset deletes both, in one transaction, so a reset is never brought back. Not while the saved
        settings are ignored. A value this version does not take is skipped with a warning. Part of the read: a failure
        (nothing copied) fails it, so the store is not loaded and the background read tries the copy again."""
        if self._settings.settings_overrides_ignored:
            return
        async with self._db.session() as session:
            config = dict(
                (
                    await session.execute(
                        text("SELECT key, value FROM nous_system.config WHERE key IN :keys").bindparams(
                            bindparam("keys", expanding=True)
                        ),
                        {"keys": list(RUNTIME_CONFIG_KEYS)},
                    )
                ).all()
            )
            saved = dict(
                (
                    await session.execute(
                        select(AutonomySetting.key, AutonomySetting.value).where(
                            AutonomySetting.agent_id == self._agent_id, AutonomySetting.key.in_(list(config))
                        )
                    )
                ).all()
            )
            copied = []
            for key in sorted(key for key in config if key not in saved or saved[key] != config[key]):
                value = config[key]
                if setting_problem(setting_by_key(key), value) is not None:  # type: ignore[arg-type]
                    logger.warning("Settings: the value of %s in nous_system.config is not one this version takes", key)
                    continue
                await session.execute(
                    pg_insert(AutonomySetting)
                    .values(agent_id=self._agent_id, key=key, value=value, updated_by=COPIED)
                    .on_conflict_do_update(
                        index_elements=[AutonomySetting.agent_id, AutonomySetting.key],
                        set_={"value": value, "updated_by": COPIED, "updated_at": func.now()},
                    )
                )
                session.add(self._record(key, None, value, COPIED))  # None: a saved row is never an undo target
                copied.append(key)
            if copied:
                await session.commit()
                logger.info("Settings: copied %s from nous_system.config", ", ".join(copied))

    def _apply(self, rows: list[tuple[str, Any]], tool_rows: list[tuple[str, str]], *, loaded: bool) -> None:
        """Check and apply what was read in one pass (no await): the clamped host values and each stored limit that
        passes, then the settings and the tools; ``loaded`` False installs a guard that holds every tool and leaves each
        setting as it is."""
        owner: dict[str, int] = {}
        stored_entries: dict[str, Any] = {}
        stored: dict[str, Any] = {}
        for key, value in rows:
            if setting_by_key(key) is not None:
                stored[key] = value
                continue
            entry = entry_by_key(key)
            if entry is not None:
                stored_entries[key] = value
                if entry.check(value) is not None:
                    logger.warning("F115: the stored value of %s is not one this version reads; skipped", key)
                continue
            limit = by_key(key)
            if limit is None:
                logger.warning("F115: a stored autonomy setting has no limit of that name (%.40s); skipped", key)
                continue
            if range_problem(limit, value) is not None or ceiling_problem(limit, value, self.ceilings.get(key)):
                logger.warning("F115: the stored value of %s is outside its range or ceiling; skipped", key)
                continue
            owner[key] = value
        problem = cross_problem({**self.baseline, **owner}, changed=owner)
        if problem is not None:
            logger.warning(
                "F115: the stored subtask_default_timeout and subtask_max_timeout break the cross rule; both skipped"
            )
            owner.pop("subtask_default_timeout", None)
            owner.pop("subtask_max_timeout", None)
        values = {key: self.baseline[key] for key in self.clamped}
        values.update({key: self.baseline[key] for key in self.owner if key not in owner})
        values.update(owner)
        for key, value in values.items():
            self._set(key, value)
        self.owner = owner
        for entry in ENTRIES:
            self._apply_entry(entry, stored_entries.get(entry.key), stored=entry.key in stored_entries)
        self.tools = {}
        for tool, setting in tool_rows:
            if setting not in TOOL_SETTINGS or tool in HARNESS_TOOLS:
                logger.warning(
                    "F115: the stored setting of the tool %.200s is not one this version reads; skipped", tool
                )
                continue
            self.tools[tool] = setting
        self.loaded = loaded
        self._install_guard()
        if loaded:  # last, so nothing a setting does can stop the limits, entries and guard from loading
            self._apply_settings(stored)
            self.applied_once = True

    # ---- limits ------------------------------------------------------------------------------------------------

    def _limit(self, key: str) -> Any:
        limit = by_key(key)
        if limit is None:
            raise AutonomyRefused(404, f"There is no limit named {key[:40]!r}.")
        return limit

    async def _require_newest(self, session: Any, key: str, expected: Any) -> None:
        """Refuse (409) a change made for a setting whose newest change is not ``expected`` any more (None: no change
        yet). Asked inside the change's own transaction, under the lock."""
        if expected is ANY:
            return
        newest = (
            await session.execute(
                select(func.max(AutonomySettingLog.id)).where(
                    AutonomySettingLog.agent_id == self._agent_id, AutonomySettingLog.key == key
                )
            )
        ).scalar_one_or_none()
        if newest != expected:
            raise AutonomyRefused(409, MOVED_TEXT)

    async def set_limit(self, key: str, value: Any, actor: str, *, expected: Any = ANY) -> bool:
        """The owner's value of ``key``: refused (400) outside the range, (409) above the host's ceiling or when the
        cross rule fails, (503) while the saved settings could not be read; else written with its record in one
        transaction, then applied. False, and nothing written, when it is the value already saved."""
        limit = self._limit(key)
        self._require_loaded()
        problem = range_problem(limit, value)
        if problem is not None:
            raise AutonomyRefused(400, problem)
        problem = ceiling_problem(limit, value, self.ceilings.get(key))
        if problem is not None:
            raise AutonomyRefused(409, problem)
        return await asyncio.shield(self._set_limit(key, value, actor, expected))

    async def _set_limit(self, key: str, value: Any, actor: str, expected: Any) -> bool:
        async with self._lock:
            self._require_loaded()
            problem = cross_problem({**self.effective(), key: value}, changed=[key])
            if problem is not None:
                raise AutonomyRefused(409, problem)
            committed = False
            try:
                async with self._db.session() as session:
                    old = await self._locked_row(session, key)
                    await self._require_newest(session, key, expected)
                    if old is not None and old == value and self.owner.get(key) == value:
                        await session.rollback()
                        return False
                    await session.execute(
                        pg_insert(AutonomySetting)
                        .values(agent_id=self._agent_id, key=key, value=value, updated_by=actor)
                        .on_conflict_do_update(
                            index_elements=[AutonomySetting.agent_id, AutonomySetting.key],
                            set_={"value": value, "updated_by": actor, "updated_at": func.now()},
                        )
                    )
                    session.add(self._record(key, old, value, actor))
                    try:
                        await session.commit()
                    except BaseException as exc:
                        await self._after_failed_commit(exc, key=key)
                        raise
                    committed = True
            finally:
                if committed:
                    self._set(key, value)
                    self.owner[key] = value
            return True

    async def clear_limit(self, key: str, actor: str, *, expected: Any = ANY) -> bool:
        """Back to the host's value: the row deleted with its record in one transaction, then the baseline applied.
        False (and no record) when the owner had set nothing; 409 when the host's value would break the cross rule;
        503 while the saved settings could not be read."""
        self._limit(key)
        self._require_loaded()
        return await asyncio.shield(self._clear_limit(key, actor, expected))

    async def _clear_limit(self, key: str, actor: str, expected: Any) -> bool:
        async with self._lock:
            self._require_loaded()
            problem = cross_problem({**self.effective(), key: self.baseline[key]}, changed=[key])
            if problem is not None:
                raise AutonomyRefused(409, problem)
            committed = False
            try:
                async with self._db.session() as session:
                    old = await self._locked_row(session, key)
                    await self._require_newest(session, key, expected)
                    if old is None:
                        await session.rollback()
                        return False
                    await session.execute(
                        delete(AutonomySetting).where(
                            AutonomySetting.agent_id == self._agent_id, AutonomySetting.key == key
                        )
                    )
                    session.add(self._record(key, old, None, actor))
                    try:
                        await session.commit()
                    except BaseException as exc:
                        await self._after_failed_commit(exc, key=key)
                        raise
                    committed = True
            finally:
                if committed:
                    self._set(key, self.baseline[key])
                    self.owner.pop(key, None)
            return True

    # ---- entries -----------------------------------------------------------------------------------------------

    @staticmethod
    def _entry(key: str) -> Entry:
        entry = entry_by_key(key)
        if entry is None:
            raise AutonomyRefused(404, f"There is no setting named {key[:40]!r}.")
        return entry

    def dream_models(self) -> list[str]:
        directory = getattr(self._settings, "_model_providers", None)
        choices = registry._available_models(self._settings)
        if directory is None:
            return list(choices)
        profile = directory.profile
        return [name for name in dict.fromkeys([*choices, *profile._plan]) if profile.available(name, directory.claude)]

    def uses_models_page(self, key: str) -> bool:
        return getattr(self._settings, "_model_providers", None) is not None and key in {
            "goal_review_model", "file_analysis_model", "brief_check_model", "promise_gate_classifier_model",
            "query_expansion_timeout_seconds", "date_leg_timeout_seconds",
        }

    async def set_entry(self, key: str, value: Any, actor: str, *, confirm: bool = False, expected: Any = ANY) -> bool:
        """The owner's value of the entry ``key``: refused (400) when its check fails, (409, ``NeedsConfirm``) when the
        change loosens a protection and is not confirmed, (503) while the saved settings could not be read; else
        written with its record in one transaction, then applied. False, and nothing written, when it is the value
        already saved. ``expected`` is the number of the change the page was read at (None: no change yet): 409 when
        the setting has moved since."""
        entry = self._entry(key)
        self._require_loaded()
        problem = entry.check(self._without_skipped(entry, value))
        if problem is not None:
            raise AutonomyRefused(400, problem)
        return await asyncio.shield(self._set_entry(entry, value, actor, confirm, expected))

    async def _set_entry(self, entry: Entry, value: Any, actor: str, confirm: bool, expected: Any) -> bool:
        key = entry.key
        if self.uses_models_page(key):
            raise AutonomyRefused(409, "Use the Models page to change this model.")
        async with self._lock:
            self._require_loaded()
            # Judged under the lock, against the value now applied.
            if entry.choices is not None:
                known = entry.choices(self._settings)
                if not all(item in known for item in ([value] if isinstance(value, str) else value)):
                    raise AutonomyRefused(400, "Each entry must be one of the choices offered.")
            sentence = entry.loosens(self.entry_value(key), value)
            if sentence is not None and not confirm:
                raise NeedsConfirm(sentence)
            committed = False
            try:
                async with self._db.session() as session:
                    old = await self._locked_row(session, key)
                    await self._require_newest(session, key, expected)
                    if old is not None and old == value and self.entries.get(key) == value:
                        await session.rollback()
                        return False
                    if entry.stored is not None:
                        problem = await entry.stored(session, self._settings, self.entry_value(key), value)
                        if problem is not None:
                            raise AutonomyRefused(409, problem)
                    await session.execute(
                        pg_insert(AutonomySetting)
                        .values(agent_id=self._agent_id, key=key, value=value, updated_by=actor)
                        .on_conflict_do_update(
                            index_elements=[AutonomySetting.agent_id, AutonomySetting.key],
                            set_={"value": value, "updated_by": actor, "updated_at": func.now()},
                        )
                    )
                    session.add(self._record(key, old, value, actor))
                    try:
                        await session.commit()
                    except BaseException as exc:
                        await self._after_failed_commit(exc, key=key)
                        raise
                    committed = True
            finally:
                if committed:
                    self._apply_entry(entry, value, stored=True)
            return True

    async def clear_entry(self, key: str, actor: str, *, expected: Any = ANY) -> bool:
        """Back to the default: the row deleted with its record in one transaction, then the default applied. False (and
        no record) when the owner had set nothing; 503 while the saved settings could not be read."""
        entry = self._entry(key)
        self._require_loaded()
        return await asyncio.shield(self._clear_entry(entry, actor, expected))

    async def _clear_entry(self, entry: Entry, actor: str, expected: Any) -> bool:
        key = entry.key
        if self.uses_models_page(key):
            raise AutonomyRefused(409, "Use the Models page to change this model.")
        async with self._lock:
            self._require_loaded()
            committed = False
            try:
                async with self._db.session() as session:
                    old = await self._locked_row(session, key)
                    await self._require_newest(session, key, expected)
                    if old is None:
                        await session.rollback()
                        return False
                    await session.execute(
                        delete(AutonomySetting).where(
                            AutonomySetting.agent_id == self._agent_id, AutonomySetting.key == key
                        )
                    )
                    session.add(self._record(key, old, None, actor))
                    try:
                        await session.commit()
                    except BaseException as exc:
                        await self._after_failed_commit(exc, key=key)
                        raise
                    committed = True
            finally:
                if committed:
                    self._apply_entry(entry, None, stored=False)
            return True

    async def _after_failed_commit(
        self, exc: BaseException, *, key: str | None = None, tool: str | None = None
    ) -> None:
        """A commit that raised may or may not have been saved: apply what the database holds for ``key`` (a limit or
        an entry) or ``tool``, checked as ``load`` checks it. When that read fails too, the store is not loaded until
        the background read succeeds. One log line either way."""
        what = key if key is not None else f"the tool {tool}"
        matched = False
        try:
            async with self._db.session() as session:
                if key is not None:
                    stored = (
                        await session.execute(
                            select(AutonomySetting.value).where(
                                AutonomySetting.agent_id == self._agent_id, AutonomySetting.key == key
                            )
                        )
                    ).scalar_one_or_none()
                    if setting_by_key(key) is not None and stored is not None:
                        # a row without its matching record (or ignored) is never applied; the value now applied stays
                        ignored = self._settings.settings_overrides_ignored
                        matched = key in await stored_settings(
                            session, self._agent_id, [(key, stored)], ignored=ignored
                        )
                else:
                    stored = (
                        await session.execute(
                            select(ToolGuardRow.setting).where(
                                ToolGuardRow.agent_id == self._agent_id,
                                ToolGuardRow.scope == BACKGROUND,
                                ToolGuardRow.tool == tool,
                            )
                        )
                    ).scalar_one_or_none()
        except Exception as read_exc:
            # The classes only: an error's text can repeat what it was given.
            logger.error(
                "F115: saving %s raised (%s) and it could not be read back (%s); the saved settings are read again in "
                "the background, and tools are held until then",
                what,
                type(exc).__name__,
                type(read_exc).__name__,
            )
            self._apply([], [], loaded=False)
            if self._retry is None or self._retry.done():
                self._retry = asyncio.create_task(self._read_again(), name="autonomy-settings-read")
            return
        entry = entry_by_key(key) if key is not None else None
        setting = setting_by_key(key) if key is not None else None
        if entry is not None:
            self._apply_entry(entry, stored, stored=stored is not None)
        elif setting is not None:
            if stored is None:
                self.saved.pop(key, None)
            else:
                self.saved[key] = stored
            others = {k: v for k, v in self._owner_now().items() if k != key}
            if stored is None:
                self._apply_settings(others)
            elif matched:
                self._apply_settings({**others, key: stored})
        elif key is not None:
            limit = by_key(key)
            fits = (
                stored is not None
                and limit is not None
                and range_problem(limit, stored) is None
                and ceiling_problem(limit, stored, self.ceilings.get(key)) is None
            )
            if fits:
                self._set(key, stored)
                self.owner[key] = stored
            else:
                self._set(key, self.baseline[key])
                self.owner.pop(key, None)
        else:
            if stored in TOOL_SETTINGS:
                self.tools[tool] = stored
            else:
                self.tools.pop(tool, None)
            self._install_guard()
        logger.error(
            "F115: saving %s raised (%s); what the database holds for it now applies", what, type(exc).__name__
        )

    async def _locked_row(self, session: Any, key: str) -> Any:
        """The stored value of ``key``, its row locked for this transaction; None when there is none."""
        return (
            await session.execute(
                select(AutonomySetting.value)
                .where(AutonomySetting.agent_id == self._agent_id, AutonomySetting.key == key)
                .with_for_update()
            )
        ).scalar_one_or_none()

    def _record(self, key: str, old: Any, new: Any, actor: str) -> AutonomySettingLog:
        return AutonomySettingLog(agent_id=self._agent_id, key=key, old_value=old, new_value=new, actor=actor)

    # ---- tools ------------------------------------------------------------------------------------------------

    def _tool_refusal(self, tool: str) -> None:
        if tool in HARNESS_TOOLS:
            raise AutonomyRefused(400, f"{tool} is part of how a turn ends and cannot be switched off.")
        if tool in self.locked:
            raise AutonomyRefused(409, f"{tool} is locked by the server and cannot be changed here.")

    @staticmethod
    def _scope_refusal(scope: str, destructive_guard: Any = None) -> None:
        if scope == GOAL_SESSION:
            raise AutonomyRefused(400, SCOPE_NOT_AVAILABLE)
        if scope != BACKGROUND:
            raise AutonomyRefused(400, SCOPE_UNKNOWN)
        if destructive_guard is not None:
            raise AutonomyRefused(400, GUARD_NOT_AVAILABLE)

    async def set_tool(
        self,
        tool: str,
        setting: str,
        actor: str,
        *,
        scope: str = BACKGROUND,
        destructive_guard: Any = None,
        expected: Any = ANY,
    ) -> bool:
        """The owner's setting of ``tool`` for background work: ``allowed`` or ``denied``, written with its record in
        one transaction, then the guard's snapshot replaced. 400 with a fixed sentence for another scope, a destructive
        guard, ``ask`` or another word (not available yet); 409 for a tool the host locked; 503 while the saved
        settings could not be read. False, and nothing written, when it is the setting already saved."""
        self._scope_refusal(scope, destructive_guard)
        if setting not in TOOL_SETTINGS:
            raise AutonomyRefused(400, ASK_NOT_AVAILABLE if setting == "ask" else SETTING_NOT_AVAILABLE)
        self._tool_refusal(tool)
        self._require_loaded()
        return await asyncio.shield(self._set_tool(tool, setting, actor, expected))

    async def _set_tool(self, tool: str, setting: str, actor: str, expected: Any) -> bool:
        async with self._lock:
            self._require_loaded()
            committed = False
            try:
                async with self._db.session() as session:
                    old = await self._locked_tool(session, tool)
                    await self._require_newest(session, tool_key(tool), expected)
                    if old == setting and self.tools.get(tool) == setting:
                        await session.rollback()
                        return False
                    await session.execute(
                        pg_insert(ToolGuardRow)
                        .values(agent_id=self._agent_id, scope=BACKGROUND, tool=tool, setting=setting, updated_by=actor)
                        .on_conflict_do_update(
                            index_elements=[ToolGuardRow.agent_id, ToolGuardRow.scope, ToolGuardRow.tool],
                            set_={"setting": setting, "updated_by": actor, "updated_at": func.now()},
                        )
                    )
                    session.add(self._record(tool_key(tool), old, setting, actor))
                    try:
                        await session.commit()
                    except BaseException as exc:
                        await self._after_failed_commit(exc, tool=tool)
                        raise
                    committed = True
            finally:
                if committed:
                    self.tools[tool] = setting
                    self._install_guard()
            return True

    async def clear_tool(
        self,
        tool: str,
        actor: str,
        *,
        scope: str = BACKGROUND,
        destructive_guard: Any = None,
        expected: Any = ANY,
    ) -> bool:
        """Back to the default (allowed): the row deleted with its record, then the snapshot replaced. False (and no
        record) when the owner had set nothing. 400 with a fixed sentence for another scope or a destructive guard
        (not available yet); 503 while the saved settings could not be read."""
        self._scope_refusal(scope, destructive_guard)
        self._tool_refusal(tool)
        self._require_loaded()
        return await asyncio.shield(self._clear_tool(tool, actor, expected))

    async def _clear_tool(self, tool: str, actor: str, expected: Any) -> bool:
        async with self._lock:
            self._require_loaded()
            committed = False
            try:
                async with self._db.session() as session:
                    old = await self._locked_tool(session, tool)
                    await self._require_newest(session, tool_key(tool), expected)
                    if old is None:
                        await session.rollback()
                        return False
                    await session.execute(
                        delete(ToolGuardRow).where(
                            ToolGuardRow.agent_id == self._agent_id,
                            ToolGuardRow.scope == BACKGROUND,
                            ToolGuardRow.tool == tool,
                        )
                    )
                    session.add(self._record(tool_key(tool), old, None, actor))
                    try:
                        await session.commit()
                    except BaseException as exc:
                        await self._after_failed_commit(exc, tool=tool)
                        raise
                    committed = True
            finally:
                if committed:
                    self.tools.pop(tool, None)
                    self._install_guard()
            return True

    async def _locked_tool(self, session: Any, tool: str) -> str | None:
        return (
            await session.execute(
                select(ToolGuardRow.setting)
                .where(
                    ToolGuardRow.agent_id == self._agent_id,
                    ToolGuardRow.scope == BACKGROUND,
                    ToolGuardRow.tool == tool,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()

    # ---- settings ----------------------------------------------------------------------------------------------

    def _candidate(self, overrides: Mapping[str, Any]) -> Any:
        """A candidate ``Settings`` with the owner's ``overrides``; 400 with each error's place and words (never its
        input or context, so no value of another field) when it does not validate."""
        config_log = logging.getLogger("nous.config")
        was, config_log.disabled = config_log.disabled, True  # its start warnings, not news on every save
        try:
            return self.make_candidate({_init_name(key): value for key, value in overrides.items()})
        except ValidationError as exc:
            raise AutonomyRefused(400, _errors_text(exc)) from None
        finally:
            config_log.disabled = was

    def _apply_settings(self, stored: Mapping[str, Any]) -> None:
        """Apply ``stored`` (checked by ``stored_settings``) as one candidate, each key back to the server's value that
        is no longer stored. When the candidate does not validate, the keys are tried one at a time and each one that
        breaks it is skipped with a warning; so is one the candidate does not hold. When the candidate cannot be built
        at all, nothing changes. After the first load a restart setting only becomes the value saved for the next start
        (``restart_saved``), and the value running stays."""
        if not stored and not self.settings_owner and not self.restart_saved:
            return
        try:
            try:
                keep, candidate = dict(stored), self._candidate(stored)
            except AutonomyRefused:
                keep, candidate = {}, self._candidate({})
                for key, value in stored.items():
                    try:
                        candidate = self._candidate({**keep, key: value})
                        keep[key] = value
                    except AutonomyRefused:
                        logger.warning("Settings: the stored value of %s does not validate; skipped", key)
        except Exception as exc:
            # The class only: an error's text can repeat what it was given.
            logger.warning(
                "Settings: the saved settings could not be checked (%s); each keeps its value", type(exc).__name__
            )
            return
        owner: dict[str, Any] = {}
        for key, value in keep.items():
            if getattr(candidate, key) == value:
                owner[key] = getattr(candidate, key)
            else:
                logger.warning("Settings: the stored value of %s is not taken by the candidate; skipped", key)
        restart = {key: value for key, value in owner.items() if _restarts(key)}
        running: dict[str, Any] = {}
        if self.started:
            owner = {key: value for key, value in owner.items() if key not in restart}
            running = {key: value for key, value in self.settings_owner.items() if _restarts(key)}
            waiting = sorted(key for key, value in restart.items() if value != self.entry_value(key))
            if waiting:
                logger.warning("Settings: %s apply after a restart; the running values stay", ", ".join(waiting))
        self.restart_saved = restart
        for key in set(self.settings_owner) - set(owner) - set(running):
            self._set(key, self.setting_host[key])
        for key, value in owner.items():
            self._set(key, value)
        self.settings_owner = {**running, **owner}

    def _owner_now(self) -> dict[str, Any]:
        """The owner's values a candidate is built from: each live setting's value applied now and each restart
        setting's value saved for the next start."""
        live = {key: value for key, value in self.settings_owner.items() if not _restarts(key)}
        return {**live, **self.restart_saved}

    @staticmethod
    def _setting(key: str) -> Setting:
        setting = setting_by_key(key)
        if setting is None:
            raise AutonomyRefused(404, f"There is no setting named {key[:40]!r}.")
        return setting

    async def set_setting(self, key: str, value: Any, actor: str, *, expected: Any = ANY) -> bool:
        """The owner's value of the setting ``key``: refused (400) for a value of another JSON type, outside its range
        or one the candidate refuses or does not hold, (503) while the saved settings could not be read or are ignored
        (``NOUS_SETTINGS_OVERRIDES_IGNORED``), (409) when ``expected`` is not its newest change; else the candidate's
        value written with its record in one transaction, then set in place (a restart setting's only saved for the next
        start). False, and nothing written, when it is the value already saved."""
        setting = self._setting(key)
        self._require_loaded()
        if self._settings.settings_overrides_ignored:
            raise AutonomyRefused(503, IGNORED_TEXT)
        problem = setting_problem(setting, value)
        if problem is not None:
            raise AutonomyRefused(400, problem)
        if key in {"dream_model", "wide_choice_model"} and value not in self.dream_models():
            raise AutonomyRefused(400, "Choose a connected dream model.")
        return await asyncio.shield(self._write_setting(setting, value, actor, expected))

    async def clear_setting(self, key: str, actor: str, *, expected: Any = ANY) -> bool:
        """Back to the server's value: checked by a candidate without it, the row deleted with its record in one
        transaction, then the server's value set in place (a restart setting's at the next start). False (and no
        record) when nothing is saved or applied; 503 while the saved settings could not be read; 409 when ``expected``
        is not its newest change."""
        setting = self._setting(key)
        self._require_loaded()
        return await asyncio.shield(self._write_setting(setting, None, actor, expected))

    async def _write_setting(self, setting: Setting, value: Any, actor: str, expected: Any) -> bool:
        """Save (``value``) or reset (None) one setting; see ``set_setting``. A restart setting is saved for the next
        start only: nothing is set in place."""
        key = setting.key
        if self.uses_models_page(key):
            raise AutonomyRefused(409, "Use the Models page to change this model.")
        restart = setting.applies == "restart"
        async with self._lock:
            self._require_loaded()
            # read under the lock: a load or a read-back replaces these maps
            mine = self.restart_saved if restart else self.settings_owner
            overrides = {k: v for k, v in self._owner_now().items() if k != key}
            if value is not None:
                overrides[key] = value
            held = getattr(self._candidate(overrides), key)
            if value is not None:
                if held != value:
                    raise AutonomyRefused(400, f"{setting.label} cannot be set to that value on this server.")
                value = held
            committed = False
            try:
                async with self._db.session() as session:
                    old = await self._locked_row(session, key)
                    await self._require_newest(session, key, expected)
                    applied = mine.get(key)
                    if (old is None and key not in mine) if value is None else (old == value and applied == value):
                        await session.rollback()
                        return False
                    if value is None:
                        await session.execute(
                            delete(AutonomySetting).where(
                                AutonomySetting.agent_id == self._agent_id, AutonomySetting.key == key
                            )
                        )
                    else:
                        await session.execute(
                            pg_insert(AutonomySetting)
                            .values(agent_id=self._agent_id, key=key, value=value, updated_by=actor)
                            .on_conflict_do_update(
                                index_elements=[AutonomySetting.agent_id, AutonomySetting.key],
                                set_={"value": value, "updated_by": actor, "updated_at": func.now()},
                            )
                        )
                    if key in RUNTIME_CONFIG_KEYS:
                        await _write_runtime_config(session, key, value)
                    # The record's old value is the one applied, never a stored row's: a row written past the store is
                    # never applied, so undo cannot bring it back.
                    session.add(self._record(key, applied, value, actor))
                    try:
                        await session.commit()
                    except BaseException as exc:
                        await self._after_failed_commit(exc, key=key)
                        raise
                    committed = True
            finally:
                if committed:
                    if value is None:
                        if not restart:
                            self._set(key, self.setting_host[key])
                        mine.pop(key, None)
                        self.saved.pop(key, None)
                    else:
                        if not restart:
                            self._set(key, value)
                        mine[key] = value
                        self.saved[key] = value
            return True

    # ---- undo --------------------------------------------------------------------------------------------------

    async def undo(self, change_id: int, actor: str, *, confirm: bool = False) -> bool:
        """Restore the value the change ``change_id`` replaced: an ordinary change, checked, confirmed and recorded as
        one. Only the newest change of a setting can be undone (409, asked again inside the write); 404 for a change
        that is not there."""
        self._require_loaded()
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(AutonomySettingLog).where(
                        AutonomySettingLog.agent_id == self._agent_id, AutonomySettingLog.id == change_id
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            raise AutonomyRefused(404, NO_CHANGE_TEXT)
        newest = (await self.last_changes([row.key])).get(row.key)
        if newest is None or newest.id != row.id:
            raise AutonomyRefused(409, CHANGED_SINCE_TEXT)
        key, old, at = row.key, row.old_value, row.id
        prefix = tool_key("")
        if key.startswith(prefix):
            tool = key[len(prefix) :]
            if old is None:
                return await self.clear_tool(tool, actor, expected=at)
            return await self.set_tool(tool, old, actor, expected=at)
        if entry_by_key(key) is not None:
            if old is None:
                return await self.clear_entry(key, actor, expected=at)
            return await self.set_entry(key, old, actor, confirm=confirm, expected=at)
        if setting_by_key(key) is not None:
            if old is None:
                return await self.clear_setting(key, actor, expected=at)
            return await self.set_setting(key, old, actor, expected=at)
        if old is None:
            return await self.clear_limit(key, actor, expected=at)
        return await self.set_limit(key, old, actor, expected=at)

    # ---- the record --------------------------------------------------------------------------------------------

    async def changes(self, limit: int = LOG_SHOWN, kind: str = "all") -> list[Change]:
        """The newest ``limit`` changes of this agent (at most ``LOG_MAX``), newest first: every change, the limits'
        (``kind="limits"``), the tools' and the entries' about asking (``kind="tools"``), the team's entries'
        (``kind="team"``) or the settings' (``kind="settings"``)."""
        where = [AutonomySettingLog.agent_id == self._agent_id]
        entry_keys = [entry.key for entry in ENTRIES]
        setting_keys = [setting.key for setting in registry.SETTINGS] + ["models"]
        asking_keys = [entry.key for entry in ENTRIES if entry.card == ASKING]
        if kind == "limits":
            where += [
                AutonomySettingLog.key.not_like(f"{TOOL_KEY_PREFIX}%"),
                AutonomySettingLog.key.not_in([*entry_keys, *RETIRED_ENTRIES, *setting_keys]),
            ]
        elif kind == "tools":
            where.append(
                or_(AutonomySettingLog.key.like(f"{TOOL_KEY_PREFIX}%"), AutonomySettingLog.key.in_(asking_keys))
            )
        elif kind == "team":
            where.append(AutonomySettingLog.key.in_([entry.key for entry in ENTRIES if entry.card == TEAM]))
        elif kind == "settings":
            where.append(AutonomySettingLog.key.in_(setting_keys))
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(AutonomySettingLog)
                    .where(*where)
                    .order_by(AutonomySettingLog.id.desc())
                    .limit(max(1, min(limit, LOG_MAX)))
                )
            ).scalars()
            return [Change(row.key, row.old_value, row.new_value, row.actor, row.created_at, row.id) for row in rows]

    async def last_changes(self, keys: Iterable[str]) -> dict[str, Change]:
        """The newest change of each of ``keys`` that has one."""
        wanted = list(keys)
        if not wanted:
            return {}
        newest = (
            select(func.max(AutonomySettingLog.id))
            .where(AutonomySettingLog.agent_id == self._agent_id, AutonomySettingLog.key.in_(wanted))
            .group_by(AutonomySettingLog.key)
        )
        async with self._db.session() as session:
            rows = (
                await session.execute(select(AutonomySettingLog).where(AutonomySettingLog.id.in_(newest)))
            ).scalars()
            return {
                row.key: Change(row.key, row.old_value, row.new_value, row.actor, row.created_at, row.id)
                for row in rows
            }


async def _write_runtime_config(session: Any, key: str, value: Any) -> None:
    """Until Phase 2: the owner's value of a ``RUNTIME_CONFIG_KEYS`` key also in ``nous_system.config``, and no row
    there on a reset, in the caller's transaction, so an older image (a rollback) reads what the owner chose."""
    if value is None:
        await session.execute(text("DELETE FROM nous_system.config WHERE key = :key"), {"key": key})
    else:
        await session.execute(
            text(
                "INSERT INTO nous_system.config (key, value) VALUES (:key, CAST(:value AS jsonb)) "
                "ON CONFLICT (key) DO UPDATE SET value = CAST(:value AS jsonb)"
            ),
            {"key": key, "value": json.dumps(value)},
        )


async def apply_stored_settings(database: Any, agent_id: str, settings: Any) -> dict[str, Any]:
    """The evals' ``--with-stored-settings``: apply ``agent_id``'s saved ``SETTINGS`` rows to ``settings`` as the
    store's load does (the record match, the checks, the kill switch, one candidate from the environment), and nothing
    else of the store (no limit, entry or tool guard). Returns the values applied, by key."""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(AutonomySetting.key, AutonomySetting.value).where(AutonomySetting.agent_id == agent_id)
            )
        ).all()
        kept = await stored_settings(session, agent_id, rows, ignored=settings.settings_overrides_ignored)
    store = AutonomyStore(None, settings)
    store._apply_settings(kept)
    return dict(store.settings_owner)
