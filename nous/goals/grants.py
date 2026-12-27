"""F115 per-goal tools: the tools the owner allowed one goal to use without asking, as the runner reads them.

A turn may use such a tool without the class rule that keeps an internal_only turn to tools that act inside Nous
(``tool_policy.internal_only_allowed`` and the two per-call checks take ``lifted``) only when ``decide`` says so. The
first failing step wins:

0. the tool guard is installed (``tool_guard.current()``): the guard's holds are what keep a granted tool off when the
   owner switches it off for background work or the host locks it;
1. the turn is internal_only, of a kind in ``tool_policy.GRANT_KINDS`` (a chain decision, a task or a workflow step
   that runs as a task) and names a root (``ctx.root_intention_id``, set from the lineage stamp, never by the model);
2. the tool is one a goal may be given (``tool_policy.grant_refusal``);
3. the view is fresh: fully read within ``max(3 * goals_tick_seconds, MIN_FRESH_SECONDS)`` seconds of the injected
   monotonic clock;
4. the view holds a grant of the tool for the turn's root. It holds only the roots of OPEN sessions of ACTIVE goals
   as last read, so a goal paused or finished, or a session ended, gets nothing once the view has read it again: in
   the app's process right after the change commits (``GoalToolGrants``' callers), from another process at the next
   full read;
5. for an MCP client tool, the tool registered now has the identity the grant was given with (server row, URL digest
   and remote tool name).

Every other check stays where it is and does not read the lift: a cancelled root, the guard's holds, the MCP client
floor (a server not available to background work), the write_file and cancel_task rules, the undoable rule and
ActionGate. ``decide`` never raises: an error is ``Decision(False, "error")``, logged by its class.

``GoalToolGrants`` is the view: dict lookups for the runner, and refreshes that each hold one lock around their whole
read and apply, so a refresh that read before a revoke committed can never be applied after the revoke's own refresh.
A refresh that fails clears the whole view. A new session's root is added by ``publishing``, inside the transaction
that gives the session its root, before its commit lets a worker claim the session's first task. The first use of a
granted tool in a session writes one harness journal row (``note_use``).

With ``commands`` (``NOUS_GOAL_COMMANDS_ENABLED``) the view also holds, in a map of its own, the open sessions' roots
of active goals that may run any command now (``nous.goals.commands``), each with its end on the view's clock: read in
the same transaction as the grants, replaced by every refresh, cleared with them, and asked through
``commands_for``, which lifts nothing unless ``commands_fresh``: the last full read within the view's age by its
monotonic clock and by the wall clock.

The screen's words come from the tables here (``GRANT_PLACES``, ``NEVER_SENTENCE``, ``GRANT_FACTS``), which the
routes read and tests tie to the code's own tables.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from nous.api import tool_policy
from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import (
    MCP_TOOL_PREFIX,
    SANDBOX_SERVICE_PREFIX,
    McpIdentity,
    background_mcp_names,
    mcp_tool_background,
    mcp_tool_identity,
)
from nous.autonomy import tool_guard
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.autonomy import standing
from nous.goals.charter import ToolLine
from nous.goals.commands import MODE_COMMANDS, CommandsEntry, decide_commands
from nous.goals.commands import enabled as commands_enabled
from nous.goals.store import grant_identity, tool_grant_row
from nous.storage.models import Goal, GoalNeed, GoalSession, GoalToolGrant, Subtask, TeamTask

logger = logging.getLogger(__name__)

# The view is fresh this long after its last full read, at least (or three driver ticks, when longer).
MIN_FRESH_SECONDS = 180
USED_REF = "grant-used:"

# ---- the words --------------------------------------------------------------------------------------------------

# Where a grant applies: each kind of tool_policy.GRANT_KINDS, in the tool guard's words (tool_guard.KINDS).
GRANT_PLACES: Mapping[str, str] = MappingProxyType(
    {
        "continuation": "chain decisions",
        "subtask": "background tasks",
        "dag_node": "workflow steps that run as tasks",
    }
)
NEVER_SENTENCE = (
    "The shell and Python cannot be allowed here. Neither can scheduling, starting other work, or changing settings."
)
# The tools each phrase of NEVER_SENTENCE stands for (each one on the internal_only denylist or a spawn tool).
NEVER_NAMED: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "The shell": ("bash",),
        "Python": ("run_python",),
        "scheduling": ("schedule_task", "heartbeat_check_create"),
        "starting other work": ("spawn_task", "spawn_sync", "dag_create"),
        "changing settings": ("create_censor", "store_identity", "learn_skill", "heartbeat_check_manage"),
    }
)
# With NOUS_GOAL_COMMANDS_ENABLED on: the shell is not a tool a goal is given, it is a goal's mode
# (nous/goals/commands.py).
NEVER_SENTENCE_WITH_COMMANDS = (
    "Python cannot be allowed here. Neither can scheduling, starting other work, or changing settings. Running "
    "commands is a goal's mode, not a tool."
)
NEVER_NAMED_WITH_COMMANDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {words: tools for words, tools in NEVER_NAMED.items() if words != "The shell"}
)


def never_sentence(settings: Any) -> str:
    """What the tools form says can never be allowed: ``NEVER_SENTENCE``, or with goals that may run any command
    ``NEVER_SENTENCE_WITH_COMMANDS``."""
    return NEVER_SENTENCE_WITH_COMMANDS if commands_enabled(settings) else NEVER_SENTENCE


def never_named(settings: Any) -> Mapping[str, tuple[str, ...]]:
    """The tools each phrase of ``never_sentence(settings)`` stands for."""
    return NEVER_NAMED_WITH_COMMANDS if commands_enabled(settings) else NEVER_NAMED


@dataclass(frozen=True)
class GrantFact:
    """What a built-in tool does when a goal may use it without asking (``does``, a verb phrase), one more sentence
    the owner should read first (``note``), and why it cannot be allowed while the server lacks a setting
    (``ready``: None when nothing is missing)."""

    does: str
    note: str
    ready: Callable[[Any], str | None] = lambda _settings: None


def _email_ready(settings: Any) -> str | None:
    if str(getattr(settings, "email_allowlist", "") or "").strip():
        return None
    if str(getattr(settings, "email_allowlist_file", "") or "").strip():
        return None
    return "The email allowlist is empty, so send_email could send nothing."


def _file_ready(settings: Any) -> str | None:
    if str(getattr(settings, "telegram_chat_id", "") or "").strip():
        return None
    return "send_file has no Telegram chat set, so it could send to any chat a call names. Set the chat first."


# Every built-in tool a goal may be given (tool_policy.grant_refusal), with its words. A test fails while one has none.
GRANT_FACTS: Mapping[str, GrantFact] = MappingProxyType(
    {
        # The files: tool_policy.granted_call_violation holds a granted call to its session root's own directory.
        "send_email": GrantFact(
            "send email, with files this goal's work wrote, to the addresses on your email allowlist",
            "A sent email cannot be taken back.",
            _email_ready,
        ),
        "send_file": GrantFact(
            "send files this goal's work wrote to your Telegram chat", "A sent file cannot be taken back.", _file_ready
        ),
        "browser_task": GrantFact(
            "open web pages on the sites each call names, click and type",
            "It has no logins, and it stops before a step that looks like signing in, paying, accepting terms, "
            "sending a message or deleting something.",
        ),
    }
)
MCP_NOTE = "It can do whatever that tool does there, which Nous cannot check: read, change or delete things."
# The one question asked before a new goal is created with tools (the create form lists each tool's words under it).
CREATE_CONFIRM = (
    "Allow this goal to use these tools without asking you each time, from its first session after you approve it?"
)


def lead_sentence() -> str:
    """Where a goal's grants apply, from ``GRANT_PLACES``."""
    return (
        "These tools can be used without asking you, by this goal's own sessions and the work they start "
        f"({tool_guard.list_words(list(GRANT_PLACES.values()))}). A workflow's check steps are not included. "
        "Nothing else gets them."
    )


def identity_token(identity: McpIdentity) -> str:
    """An MCP client tool's identity as one opaque string: a SHA-256 of its server row id, its URL digest and its
    remote tool name (what ``McpIdentity`` compares). The screen sends back the one it was shown, so a server
    re-pointed since then is refused rather than granted. The URL is not in it."""
    return identity.token()


def words_for(tool: str, identity: McpIdentity | None) -> tuple[str, str]:
    """``(does, note)`` for ``tool``: its ``GRANT_FACTS`` entry, or for an MCP client tool the server's own name for
    it, the server and its host. A tool with neither: its name, and the MCP note."""
    if tool.startswith(MCP_TOOL_PREFIX):
        if identity is None:
            return f"use {tool}", MCP_NOTE
        if tool.startswith(SANDBOX_SERVICE_PREFIX):
            return (
                f"send input to {identity.server_name} ({identity.server_host}) and place its output in the sandbox",
                "The service can charge for a request. Each assigned run can call it once.",
            )
        return f"use {identity.remote_tool} on {identity.server_name} ({identity.server_host})", MCP_NOTE
    fact = GRANT_FACTS.get(tool)
    if fact is None:
        return f"use {tool}", ""
    return fact.does, fact.note


def not_ready(tool: str, settings: Any) -> str | None:
    """Why ``tool`` cannot be allowed while the server lacks a setting, or None."""
    fact = GRANT_FACTS.get(tool)
    return fact.ready(settings) if fact is not None else None


_SAFE_SERVER = re.compile(r"[^A-Za-z0-9_-]")


def offered_now(tool: str, *, lifted: bool) -> bool:
    """Whether a turn whose lift decision is ``lifted`` is offered ``tool``: the lift, then what the runner checks
    after it (the tool guard's hold, and for an MCP client tool its server's background switch)."""
    if not lifted:
        return False
    guard = tool_guard.current()
    if guard is None or guard.reason("continuation", None, tool) is not None:
        return False
    return not tool.startswith(MCP_TOOL_PREFIX) or mcp_tool_background(tool) is True


def lifted_for_a_new_session(goal: Any, grant: Any) -> bool:
    """``decide``'s answer for the first task of a session of ``goal`` about to start (it has no root in the view
    yet): the goal active, the guard installed, a tool a goal may be given, and an MCP tool's identity unchanged."""
    if goal.state != "active" or tool_guard.current() is None or tool_policy.grant_refusal(grant.tool) is not None:
        return False
    return not grant.tool.startswith(MCP_TOOL_PREFIX) or mcp_tool_identity(grant.tool) == grant_identity(grant)


def session_tool_lines(grants: Sequence[Any], available: Callable[[Any], bool]) -> list[ToolLine]:
    """What a goal's session is told of each grant (``charter.tools_section``): the tool's name from the grant row,
    and when ``available`` says it is, what it does in the harness's words; an MCP tool is named with its server's name
    (letters, digits, ``_`` and ``-`` only), never the server's own text."""
    lines: list[ToolLine] = []
    for grant in grants:
        if not available(grant):
            lines.append(ToolLine(grant.tool, None))
        elif grant.tool.startswith(SANDBOX_SERVICE_PREFIX):
            lines.append(ToolLine(grant.tool, "a credentialed service; assign with set:box to receive its file"))
        elif grant.tool.startswith(MCP_TOOL_PREFIX):
            server = _SAFE_SERVER.sub("", grant.server_name or "") or "unnamed"
            lines.append(ToolLine(grant.tool, f"a tool of the MCP server {server}"))
        else:
            fact = GRANT_FACTS.get(grant.tool)
            lines.append(ToolLine(grant.tool, fact.does if fact is not None else None))
    return lines


def used_ref(tool: str) -> str:
    """The evidence ref of the journal row of a session's first use of ``tool``."""
    return f"{USED_REF}{tool}"


async def standing_grants(session: AsyncSession, settings: Any, goal: Goal) -> list[GoalToolGrant]:
    """Transient grant snapshots. An explicit grant or revocation always owns its tool."""
    if not standing.enabled(settings, goal) or not getattr(settings, "goal_tool_grants_enabled", False):
        return []
    overrides = set(
        await session.scalars(
            select(GoalToolGrant.tool).where(GoalToolGrant.agent_id == goal.agent_id, GoalToolGrant.goal_id == goal.id)
        )
    )
    grants = []
    # Background sends have their own live owner and recipient policy in the runner.
    for name in sorted(set(GRANT_FACTS).union(background_mcp_names()) - overrides - tool_policy.OWNER_SEND_TOOLS):
        if tool_policy.grant_refusal(name) or not_ready(name, settings) or not offered_now(name, lifted=True):
            continue
        grants.append(tool_grant_row(goal.agent_id, goal.id, name, mcp_tool_identity(name), "standing"))
    return grants


async def connected_tokens(
    session: AsyncSession, agent_id: str, goal_id: UUID, tools: Sequence[str], settings: Any = None,
    *, task: TeamTask | None = None,
) -> dict[str, str] | None:
    """Which server each tool of a connected service in ``tools`` is, as the goal is allowed it now
    (``identity_token``); None for a list that has none."""
    names = [name for name in tools if name.startswith(MCP_TOOL_PREFIX)]
    if not names:
        return None
    rows = await session.execute(
        select(GoalToolGrant).where(
            GoalToolGrant.agent_id == agent_id,
            GoalToolGrant.goal_id == goal_id,
            GoalToolGrant.tool.in_(names),
            GoalToolGrant.revoked_at.is_(None),
        )
    )
    found = {row.tool: grant_identity(row) for row in rows.scalars()}
    if getattr(settings, "goal_resource_mode", "off") == "on":
        goal = await session.scalar(select(Goal).where(Goal.agent_id == agent_id, Goal.id == goal_id))
        if goal:
            found.update(
                {
                    row.tool: grant_identity(row)
                    for row in await standing_grants(session, settings, goal)
                    if row.tool in names
                }
            )
    tokens = {name: identity_token(identity) for name, identity in found.items() if identity is not None}
    if task and task.help_id and getattr(settings, "goal_tool_grants_enabled", False):
        item = await session.get(GoalNeed, task.help_id)
        if (item and item.agent_id == agent_id and item.goal_id == goal_id and item.session_id == task.session_id
                and item.asked and not item.standing and item.state == "started" and item.used_at is None
                and item.spec.get("tool") in names and item.spec.get("once")):
            tokens[item.spec["tool"]] = item.spec["once"]
    return tokens


# ---- the view ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Grant:
    """A grant as the view holds it for one open session's root: the goal, the session's number, the tool and, for
    an MCP client tool, the identity it was given with."""

    goal_id: UUID
    session_n: int
    tool: str
    identity: McpIdentity | None
    standing: bool = False


@dataclass(frozen=True)
class Decision:
    """Whether a turn may use a tool without the class rule (``lifted``), and the step that decided (``why``)."""

    lifted: bool
    why: str


class GoalToolGrants:
    """The grants of the open sessions of active goals, by root and tool. Built from the database by ``refresh``
    (all of it), ``refresh_root`` (one session's root) and ``refresh_goal`` (one goal's roots); each returns whether
    it read, never raises, and clears the whole view when it fails. Only ``refresh`` renews ``fresh``. With
    ``commands``, the same reads fill the map of roots that may run any command (``commands_entry``); ``run`` keeps
    refreshing the whole view every ``goals_tick_seconds``."""

    def __init__(
        self,
        database: Any,
        settings: Any,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        commands: bool = False,
    ) -> None:
        self._settings = settings
        self._db = database
        self._agent_id = settings.agent_id
        self._max_age = float(max(3 * int(settings.goals_tick_seconds), MIN_FRESH_SECONDS))
        self._tick_seconds = float(settings.goals_tick_seconds)
        self._clock = clock
        # The wall clock of the last full read: an entry's end is kept on the monotonic clock, which a suspended host
        # does not advance, so the commands hook also asks this one (``commands_fresh``).
        self._wall_clock = wall_clock
        self._wall_loaded_at: float | None = None
        # The goals' commands held until the start's reconciliation of their modes has run (``hold_commands``).
        self._commands_held = False
        self._lock = asyncio.Lock()
        self._by_root: dict[UUID, dict[str, Grant]] = {}
        self._commands_on = commands
        self._commands: dict[UUID, CommandsEntry] = {}
        self._loaded_at: float | None = None
        self._used: set[tuple[UUID, str]] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._loop_task: asyncio.Task[None] | None = None

    # ---- the runner's reads (sync, no await) ----------------------------------------------------------------

    def grant(self, root_id: UUID, tool: str) -> Grant | None:
        """The grant of ``tool`` for the session whose root is ``root_id``, or None."""
        grant = self._by_root.get(root_id, {}).get(tool)
        if (
            grant
            and grant.standing
            and (
                self._settings.goal_resource_mode != "on"
                or not_ready(tool, self._settings)
                or not offered_now(tool, lifted=True)
            )
        ):
            return None
        return grant

    def fresh(self) -> bool:
        """Whether the view was fully read within its age, by the injected clock."""
        return self._loaded_at is not None and self._clock() - self._loaded_at <= self._max_age

    def hold_commands(self) -> None:
        """Lift no command until ``release_commands``: main.py holds them when it builds the view, and the goal driver
        releases them once its start's reconciliation of the goals' modes has run (``GoalDriver._reconcile_modes``).
        Nothing is held without ``commands``."""
        self._commands_held = self._commands_on

    def release_commands(self) -> None:
        """End ``hold_commands``."""
        self._commands_held = False

    def commands_held(self) -> bool:
        """Whether ``hold_commands`` holds the goals' commands."""
        return self._commands_held

    def commands_fresh(self) -> bool:
        """``fresh``, and the last full read within the same age by the wall clock as well: after a host suspend the
        monotonic clock has not moved, and the commands map is used again only after the next full read."""
        if not self.fresh() or self._wall_loaded_at is None:
            return False
        return 0 <= self._wall_clock() - self._wall_loaded_at <= self._max_age

    def lifts(self, ctx: ExecutionContext, tool: str) -> bool:
        """``decide``'s answer, as the runner's hook takes it."""
        return decide(self, ctx, tool).lifted

    @property
    def commands_on(self) -> bool:
        """Whether the view reads which goals may run any command (built with ``commands``)."""
        return self._commands_on

    def now(self) -> float:
        """The view's clock (monotonic), which ``CommandsEntry.expires_at`` is on."""
        return self._clock()

    def wall_now(self) -> float:
        """The view's wall clock, which ``CommandsEntry.wall_expires_at`` is on."""
        return self._wall_clock()

    def commands_entry(self, root_id: UUID) -> CommandsEntry | None:
        """The entry of the open session whose root is ``root_id``, when its goal may run any command, or None."""
        return self._commands.get(root_id)

    def commands_for(self, ctx: ExecutionContext) -> CommandsEntry | None:
        """``decide_commands``'s answer, as the runner's and the dispatcher's hook take it."""
        return decide_commands(self, ctx)

    def note_used(self, ctx: ExecutionContext, tool: str) -> None:
        """The runner's hook after it authorized a call ``lifts`` allowed: ``note_use`` for the turn's root."""
        if ctx.root_intention_id is not None:
            self.note_use(ctx.root_intention_id, tool)

    def note_use(self, root_id: UUID, tool: str) -> None:
        """A granted tool was authorized in the session of ``root_id``: on the first time per (root, tool) in this
        process, write the session's journal row in a task of its own (``_journal_use``), whose failure is logged by
        its class."""
        key = (root_id, tool)
        if key in self._used:
            return
        grant = self.grant(root_id, tool)
        if grant is None:
            return
        self._used.add(key)
        try:
            task = asyncio.get_running_loop().create_task(self._journal_use(grant))
        except Exception as exc:  # no running loop: nothing is written
            self._used.discard(key)
            logger.warning("F115: a granted tool's first use was not journalled (%s)", type(exc).__name__)
            return
        self._tasks.add(task)
        task.add_done_callback(self._used_done)

    def _used_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("F115: a granted tool's first use was not journalled (%s)", type(task.exception()).__name__)

    async def _journal_use(self, grant: Grant) -> None:
        """One ``progress`` row of the harness for the session, unless the session has one for this tool already."""
        ref = json.dumps([used_ref(grant.tool)])
        body = f"Session {grant.session_n} was allowed to use {grant.tool} without asking, as you set for this goal."
        async with self._db.session() as s:
            await s.execute(
                text(
                    "INSERT INTO brain.goal_journal (agent_id, goal_id, session_n, kind, actor, text, evidence) "
                    "SELECT :agent, :goal, :n, 'progress', 'harness', :body, CAST(:ref AS JSONB) "
                    "WHERE NOT EXISTS (SELECT 1 FROM brain.goal_journal WHERE agent_id = :agent AND goal_id = :goal "
                    "AND session_n = :n AND kind = 'progress' AND actor = 'harness' "
                    "AND evidence @> CAST(:ref AS JSONB))"
                ),
                {"agent": self._agent_id, "goal": grant.goal_id, "n": grant.session_n, "body": body, "ref": ref},
            )
            await s.commit()

    # ---- refreshes -------------------------------------------------------------------------------------------

    async def refresh(self) -> bool:
        """Read every grant of an open session of an active goal; renews ``fresh``."""
        return await self._refresh()

    async def refresh_root(self, root_id: UUID) -> bool:
        """Read the grants of the session whose root is ``root_id`` again."""
        return await self._refresh(root_id=root_id)

    async def refresh_goal(self, goal_id: UUID) -> bool:
        """Read the grants of the goal's open session again."""
        return await self._refresh(goal_id=goal_id)

    async def run(self) -> None:
        """Read the whole view again every ``goals_tick_seconds``, until cancelled: the view stays fresh while a
        driver tick runs long. A read that fails clears the view, and the next one fills it again."""
        while True:
            await asyncio.sleep(self._tick_seconds)
            await self.refresh()

    def start_loop(self) -> None:
        """Start ``run`` in a task of its own (once)."""
        if self._loop_task is None:
            self._loop_task = asyncio.get_running_loop().create_task(self.run(), name="goal-tool-grants-view")

    async def stop_loop(self) -> None:
        """Cancel ``run`` and wait for it."""
        task, self._loop_task = self._loop_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @contextlib.asynccontextmanager
    async def publishing(self, session: AsyncSession, root_id: UUID) -> AsyncIterator[None]:
        """Around the commit of ``session``, the transaction that gives a new goal session its root ``root_id``
        (``GoalDriver._publish``): the root's grants, read in that transaction, are in the view before the commit
        lets a worker claim the session's first task, and the lock is held until the commit is done, so no refresh
        can read the session as it was before the commit and drop them. The read runs under a savepoint: a failed
        one clears the view (logged by its class) and the transaction goes on. When the body raises (the commit
        failed), the root's entry is taken out again. Never raises on entry. With ``commands``, the root's entry in
        the commands map is read, put in and taken out the same way."""
        async with self._lock:
            try:
                async with session.begin_nested():
                    found, commands = await self._read(root_id=root_id, goal_id=None, session=session)
            except Exception as exc:
                self._failed(exc)
            else:
                self._by_root = {**{root: tools for root, tools in self._by_root.items() if root != root_id}, **found}
                self._commands = {**{r: e for r, e in self._commands.items() if r != root_id}, **commands}
            try:
                yield
            except BaseException:
                self._by_root.pop(root_id, None)
                self._commands.pop(root_id, None)
                raise

    def _failed(self, exc: BaseException) -> None:
        """A read failed: the whole view (both maps) is cleared and stale until a full read succeeds."""
        self._by_root = {}
        self._commands = {}
        self._loaded_at = None
        self._wall_loaded_at = None
        logger.warning("F115: the goals' tool grants could not be read; none apply (%s)", type(exc).__name__)

    async def _refresh(self, *, root_id: UUID | None = None, goal_id: UUID | None = None) -> bool:
        async with self._lock:  # around the whole read and apply
            try:
                found, commands = await self._read(root_id=root_id, goal_id=goal_id)
            except Exception as exc:
                self._failed(exc)
                return False
            if root_id is None and goal_id is None:
                self._by_root = found
                self._commands = commands
                self._loaded_at = self._clock()
                self._wall_loaded_at = self._wall_clock()
                self._used = {key for key in self._used if key[0] in found}
                return True
            kept = {
                root: tools
                for root, tools in self._by_root.items()
                if root != root_id and not any(grant.goal_id == goal_id for grant in tools.values())
            }
            self._by_root = {**kept, **found}
            # Kept by each entry's own goal, not through the grants: a goal with no grant has no entry there.
            kept_commands = {r: e for r, e in self._commands.items() if r != root_id and e.goal_id != goal_id}
            self._commands = {**kept_commands, **commands}
            return True

    async def _read(
        self, *, root_id: UUID | None, goal_id: UUID | None, session: AsyncSession | None = None
    ) -> tuple[dict[UUID, dict[str, Grant]], dict[UUID, CommandsEntry]]:
        """The grants of the open sessions of active goals (of one root, or one goal), and with ``commands`` those
        sessions' roots whose goal may run any command now, read in ``session`` when given, else in a transaction of
        its own."""
        if session is not None:
            return await self._read_grants(session, root_id, goal_id), await self._read_commands(
                session, root_id, goal_id
            )
        async with self._db.session() as s:
            return await self._read_grants(s, root_id, goal_id), await self._read_commands(s, root_id, goal_id)

    async def _read_commands(
        self, session: AsyncSession, root_id: UUID | None, goal_id: UUID | None
    ) -> dict[UUID, CommandsEntry]:
        """The open sessions' roots of active goals in the mode whose end is after the database's clock, each with
        its end on the view's monotonic clock and on its wall clock: the time left, as the database measures it,
        added to each clock now. Nothing is read without ``commands``."""
        if not self._commands_on:
            return {}
        remaining = func.extract("epoch", Goal.mode_until - func.clock_timestamp())
        query = (
            select(GoalSession.root_id, GoalSession.n, Goal.id, remaining, Goal.team)
            .join(GoalSession, and_(GoalSession.goal_id == Goal.id, GoalSession.agent_id == Goal.agent_id))
            .where(
                Goal.agent_id == self._agent_id,
                Goal.state == "active",
                Goal.mode == MODE_COMMANDS,
                Goal.mode_until.is_not(None),
                Goal.mode_until > func.clock_timestamp(),
                GoalSession.ended_at.is_(None),
                GoalSession.root_id.is_not(None),
            )
        )
        if root_id is not None:
            query = query.where(GoalSession.root_id == root_id)
        if goal_id is not None:
            query = query.where(Goal.id == goal_id)
        rows = (await session.execute(query)).all()
        now, wall_now = self._clock(), self._wall_clock()
        return {
            root: CommandsEntry(goal, n, now + float(left), wall_now + float(left), team)
            for root, n, goal, left, team in rows
        }

    async def _read_grants(
        self, session: AsyncSession, root_id: UUID | None, goal_id: UUID | None
    ) -> dict[UUID, dict[str, Grant]]:
        """The grants of the open sessions of active goals (of one root, or one goal)."""
        query = (
            select(GoalSession.root_id, GoalSession.n, GoalToolGrant)
            .join(
                Goal,
                and_(Goal.id == GoalToolGrant.goal_id, Goal.agent_id == self._agent_id, Goal.state == "active"),
            )
            .join(
                GoalSession,
                and_(
                    GoalSession.goal_id == GoalToolGrant.goal_id,
                    GoalSession.agent_id == self._agent_id,
                    GoalSession.ended_at.is_(None),
                    GoalSession.root_id.is_not(None),
                ),
            )
            .where(GoalToolGrant.agent_id == self._agent_id, GoalToolGrant.revoked_at.is_(None))
        )
        if root_id is not None:
            query = query.where(GoalSession.root_id == root_id)
        if goal_id is not None:
            query = query.where(GoalToolGrant.goal_id == goal_id)
        rows = (await session.execute(query)).all()
        found: dict[UUID, dict[str, Grant]] = {}
        for root, n, row in rows:
            found.setdefault(root, {})[row.tool] = Grant(row.goal_id, n, row.tool, grant_identity(row))
        if getattr(self._settings, "goal_resource_mode", "off") == "on":
            opened = (
                select(GoalSession.root_id, GoalSession.n, Goal)
                .join_from(GoalSession, Goal, Goal.id == GoalSession.goal_id)
                .where(
                    Goal.standing_resources.is_(True),
                    Goal.state == "active",
                    Goal.agent_id == self._agent_id,
                    GoalSession.agent_id == self._agent_id,
                    GoalSession.ended_at.is_(None),
                    GoalSession.root_id.is_not(None),
                )
            )
            if root_id is not None:
                opened = opened.where(GoalSession.root_id == root_id)
            if goal_id is not None:
                opened = opened.where(Goal.id == goal_id)
            for root, n, goal in (await session.execute(opened)).all():
                for row in await standing_grants(session, self._settings, goal):
                    found.setdefault(root, {})[row.tool] = Grant(
                        goal.id, n, row.tool, grant_identity(row), standing=True
                    )
        # A once-only helper is never indexed by tool alone, even while its run is pending.
        scoped = (
            select(GoalSession, TeamTask, GoalNeed)
            .join_from(GoalSession, TeamTask, TeamTask.session_id == GoalSession.id)
            .join(GoalNeed, GoalNeed.id == TeamTask.help_id)
            .join(Goal, Goal.id == GoalSession.goal_id)
            .join(Subtask, Subtask.id == TeamTask.run_id)
            .where(GoalSession.agent_id == self._agent_id, GoalSession.ended_at.is_(None), Goal.state == "active",
                   TeamTask.agent_id == self._agent_id, TeamTask.goal_id == Goal.id,
                   TeamTask.root_id == GoalSession.root_id,
                   GoalNeed.session_id == GoalSession.id, GoalNeed.agent_id == self._agent_id,
                   GoalNeed.goal_id == Goal.id,
                   GoalNeed.state == "started", GoalNeed.used_at.is_(None), GoalNeed.asked, ~GoalNeed.standing,
                   Subtask.status.in_(("pending", "running")))
        )
        if root_id is not None:
            scoped = scoped.where(GoalSession.root_id == root_id)
        if goal_id is not None:
            scoped = scoped.where(Goal.id == goal_id)
        for row, task, need in await session.execute(scoped):
            tool, once = need.spec["tool"], need.spec.get("once")
            if not once or tool not in task.tools:
                continue
            identity = mcp_tool_identity(tool) if tool.startswith(MCP_TOOL_PREFIX) else None
            if not (tool == "browser_task" and once == "browser" or identity and identity_token(identity) == once):
                continue
            key = f"once:{task.id}:{task.run_id}:{tool}"
            found.setdefault(row.root_id, {})[key] = Grant(row.goal_id, row.n, tool, identity)
        return found


def decide(view: GoalToolGrants, ctx: ExecutionContext, tool: str) -> Decision:
    """Whether a turn of ``ctx`` may use ``tool`` without the class rule, and why (see the module's steps). Never
    raises."""
    try:
        if tool_guard.current() is None:
            return Decision(False, "no_guard")
        if ctx.authority != AUTHORITY_INTERNAL:
            return Decision(False, "authority")
        if ctx.kind not in tool_policy.GRANT_KINDS:
            return Decision(False, "kind")
        if ctx.root_intention_id is None:
            return Decision(False, "no_root")
        if tool_policy.grant_refusal(tool) is not None:
            return Decision(False, "not_grantable")
        if not view.fresh():
            return Decision(False, "stale")
        grant = view.grant(ctx.root_intention_id, tool)
        if grant is None and ctx.team_task:
            key = f"once:{ctx.team_task.task_id}:{ctx.subtask_id}:{tool}"
            grant = view.grant(ctx.root_intention_id, key)
        if grant is None:
            return Decision(False, "not_granted")
        if tool.startswith(MCP_TOOL_PREFIX) and (grant.identity is None or mcp_tool_identity(tool) != grant.identity):
            return Decision(False, "identity_changed")
        return Decision(True, "granted")
    except Exception as exc:
        logger.warning("F115: a goal tool grant could not be decided; not lifted (%s)", type(exc).__name__)
        return Decision(False, "error")
