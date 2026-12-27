"""F114: the goal store over ``brain.goals``, ``brain.goal_sessions`` and ``brain.goal_journal`` (migration 113).

Every change of a goal is one transaction: the goal row is taken ``FOR UPDATE``, the change is a targeted UPDATE
guarded by the state it was read in (never a save of the whole row, so a concurrent pause is never overwritten), and
one ``state`` journal row naming the actor is appended. A refusal raises ``GoalRefused`` with the reason in words and
changes nothing. The journal is append-only: the store can add to it and read it, never change or remove a row.
Every query is scoped to the store's agent.

A goal's ``mode`` (``nous.goals.commands``): ``create`` and ``allow_commands`` may set ``commands`` with its hours, on
the owner's word only; ``approve`` sets its end, and for an approved goal ``allow_commands`` does;
``return_to_contained`` clears it, and so do ``stop``, ``cancel``, ``finish_goal`` and ``confirm_done`` in the same
transaction as their change. A goal that runs every day (``daily_at_minute`` set) keeps it when a day is confirmed: only
the day ends then (``_close_day_locked``).

A session's ``spent`` is the uncached input plus output tokens of its chain. Cache reads and writes, jobs launched
from the chain, embeddings and helper calls are not counted.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from nous.api import tool_policy
from nous.api.tool_classes import McpIdentity
from nous.autonomy import sandbox as goal_sandbox
from nous.autonomy import sandbox_files
from nous.autonomy.sandbox import GoalSandbox
from nous.brain import continuation, intentions
from nous.brain.continuation import owner_channel
from nous.config import DEFAULT_GITHUB_REPO, owner_sends_on
from nous.goals import commands as goal_commands
from nous.goals import server_work
from nous.goals import pacing, review_flow, spend
from nous.goals import team as goal_team
from nous.goals.commands import CONTAINED_VALUES, MODE_COMMANDS, MODE_CONTAINED, CommandsRequest, mode_refs
from nous.goals.delivery_rule import DeliveryRule, configured_chat
from nous.goals.envelope import (
    CUSTOM,
    Envelope,
    EnvelopeError,
    envelope_for,
    minute_problem,
    problems,
    stall_problem,
    validate,
)
from nous.goals.team_work import block_waiting
from nous.storage.database import Database
from nous.storage.models import (
    Goal,
    GoalJournal,
    GoalSession,
    GoalToolGrant,
    Intention,
    IntentionProposal,
    Subtask,
    TeamTask,
)

logger = logging.getLogger(__name__)
JOURNAL_MAX_CHARS = 4000
EVIDENCE_MAX_REFS = 10
EVIDENCE_REF_MAX_CHARS = 300
TAIL_CHARS = 6000
TAIL_ENTRY_CHARS = 1500
CLIP_MARKER = " [clipped]"
# Marks the chain's own words inside the harness's session-close journal row (written by the goal driver).
SESSION_NOTE_LABEL = "Note written by the session:"
# The evidence ref (+ the pause reason) of the harness row the goal driver writes with each pause it makes for a
# reason other than the owner's: the goal routes select a paused goal's row by it, and the driver restarts runs of
# outcomes after its session.
STOP_REF = "stop:"
# The evidence ref (+ the session's number) of the harness row written when a session's done claim made the goal wait
# for the owner: the goal driver leaves that session out of a run of sessions without a step.
WAITING_REF = "waiting:"
# Evidence refs of the harness row that says a session's chain is being ended (the driver's, and the store's own for a
# cancelled goal's schedules), and the cancel's (reason, actor) by why it is ended.
ENDING_REF = "ending:"  # + session id: this session's chain is being ended (a stop, a cancel, a stuck task)
REQUEST_REF = "request:"  # + kind@time: the owner's stop or cancel an ending row was written for
ENDINGS = {
    "stop": ("goal stopped by the owner", "goal:owner"),
    "cancel": ("goal cancelled by the owner", "goal:owner"),
    "finish": ("goal finished by the owner", "goal:owner"),
    "stuck": ("goal session stuck", "goal:harness"),
    "fresh": ("goal session had no room left for the owner's answer", "goal:harness"),
}
# How the owner's ``state`` row of a resume begins (``resume``): goal pacing reads when a goal was last resumed from it.
PAUSED_TEXT = "Paused."
RESUMED_TEXT = "Resumed (it was paused: "
MAX_DEADLINE_DAYS = 90
ACTORS: frozenset[str] = frozenset({"owner", "host", "chain", "harness"})
JOURNAL_KINDS: frozenset[str] = frozenset(
    {"plan", "progress", "report", "question", "answer", "owner_note", "state", "done_claim", "extension"}
)
LIVE_STATES: tuple[str, ...] = ("draft", "active", "paused")
# Who proposed a goal, and the actor its creation is journalled under.
_PROPOSER_ACTOR = {"owner": "owner", "host": "host", "agent": "chain"}
# (column, longest, words): the text bounds of brain.goals.
DONE_WHEN_MAX_CHARS = 2000
_TEXT_BOUNDS = (
    ("title", 200, "the title"),
    ("objective", 4000, "the objective"),
    ("done_when", DONE_WHEN_MAX_CHARS, "done_when"),
)
# Journal kinds the tail always keeps, however long the rest is: what the owner said.
_ALWAYS_IN_TAIL = ("owner_note", "answer")
_TAIL_OTHERS_SCANNED = 100
_NO_REQUEST = {"pending_request": None, "pending_request_at": None}
# Who may approve, resume, confirm, or change a goal's budget or deadline: the owner, or the owner's host command.
OWNER_ACTORS: frozenset[str] = frozenset({"owner", "host"})
# The most tools one goal may be allowed to use without asking at once (brain.goal_tool_grants, migration 117).
GRANTS_MAX = 20
# The session settings the owner may change on an existing goal (``change_sessions``), in the order the journal names
# them. The first four are limits of the goal's size: changing one makes the goal ``custom``.
SESSION_FIELDS: tuple[str, ...] = (
    "sessions_per_day",
    "min_interval_seconds",
    "jobs_per_day",
    "quiet_hours_ok",
    "stall_limit",
    "daily_at_minute",
    "tasks_per_session",
    "planning_rounds",
    "session_budget",
    "task_token_cap",
)
_SIZE_FIELDS = frozenset(SESSION_FIELDS[:4])
# Those only a goal with a team has, each with its range (``chk_goals_team``).
_TEAM_RANGES: dict[str, tuple[int, int]] = {
    "tasks_per_session": (1, 24),
    "planning_rounds": (2, 40),
    "session_budget": (100_000, 5_000_000),
    "task_token_cap": (20_000, 500_000),
}
_SHORT_ID_RE = re.compile(r"^(?:g-?)?0*(\d{1,12})$", re.IGNORECASE)
# The channel kinds an owner-facing row is delivered on: nous.handlers.continuation_publisher pushes rows whose
# channel is LIKE 'telegram:%', to the chat id after the colon. A goal's questions and reports go to its channel.
DELIVERED_CHANNEL_KINDS: tuple[str, ...] = ("telegram",)

GoalRef = UUID | int | str
# A plan keeps its open steps and its newest closed or dropped ones; an older one leaves the plan with one journal row
# of the chain (kind ``plan``) whose evidence is ``moved:<step id>`` and the refs the step was closed with, so one-use
# and step ids still see it. The row is known by that first ref (``moved_row``), never by its text, which a note can
# copy (``MOVED_TEXT`` only begins what a reader sees).
MOVED_TEXT = "Moved out of the plan"
MOVED_REF = "moved:"


def request_ref(kind: str, at: datetime) -> str:
    """The evidence ref of an ending row written for the owner's request ``kind`` made at ``at``."""
    return f"{REQUEST_REF}{kind}@{at.isoformat()}"


def ending_text(why: str, n: int, *, resumed: bool = False) -> str:
    """The harness's row saying it is ending a session's chain, and why."""
    if resumed:
        return f"Session {n}'s chain, resumed after the session closed, is being stopped: a task ran past its limit."
    because = {
        "stop": "the owner asked to stop it",
        "cancel": "the owner cancelled the goal",
        "finish": "the owner finished the goal",
        "stuck": "a task of its chain ran past its time limit",
        "fresh": "it has no room left for the owner's answer, so a fresh session takes it",
    }[why]
    return f"Session {n} is being stopped: {because}."


class GoalRefused(ValueError):
    """A change the store will not make. The text says why, in words the owner can act on."""


class SandboxAsks(GoalRefused):
    """A change of a goal's sandbox that the owner has to confirm: the text says what it allows."""


class FinishMoved(Exception):
    """A write made under the review's PASS (or with the review off) whose ground moved before it committed
    (``GoalStore.publish_check``): rolled back."""


async def _db_clock(s: AsyncSession) -> datetime:
    """The database's clock now (a fresh read, not the transaction's start)."""
    return (await s.execute(select(func.clock_timestamp()))).scalar_one()


def _via(proof: str | None) -> list[str]:
    """The evidence ref that names the proof the owner's route accepted."""
    return [f"{goal_commands.VIA_REF}{proof}"] if proof else []


def format_short_id(short_id: int) -> str:
    """``G-0007``: the form the owner reads and types."""
    return f"G-{short_id:04d}"


def parse_ref(ref: Any) -> UUID | int | None:
    """A goal's id (a UUID or its text) or short id (``G-0007``, ``g7``, ``"7"`` or ``7``); None for anything else."""
    if isinstance(ref, UUID):
        return ref
    if isinstance(ref, bool):
        return None
    if isinstance(ref, int):
        return ref if ref > 0 else None
    value = str(ref).strip()
    try:
        return UUID(value)
    except ValueError:
        pass
    match = _SHORT_ID_RE.match(value)
    if match is None:
        return None
    number = int(match.group(1))
    return number if number > 0 else None


def clip(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters, the marker included, when it is longer."""
    if len(text) <= limit:
        return text
    return text[: limit - len(CLIP_MARKER)] + CLIP_MARKER


def describe(goal: Goal) -> str:
    """``G-0007 paused (owner)``: the goal's label and state, in one line."""
    reason = f" ({goal.pause_reason})" if goal.pause_reason else ""
    return f"{format_short_id(goal.short_id)} {goal.state}{reason}"


def _envelope_of(goal: Goal) -> Envelope:
    return Envelope(
        total_budget=goal.total_budget,
        day_budget=goal.day_budget,
        deadline_days=goal.deadline_days,
        sessions_per_day=goal.sessions_per_day,
        min_interval_seconds=goal.min_interval_seconds,
        jobs_per_day=goal.jobs_per_day,
        quiet_hours_ok=goal.quiet_hours_ok,
    )


def _session_words(name: str, old: Any, new: Any, tz: Any) -> str:
    """One changed session setting as the journal says it, old to new."""
    if name == "quiet_hours_ok":
        return f"may start in quiet hours {'yes' if old else 'no'} -> {'yes' if new else 'no'}"
    if name == "daily_at_minute":
        before, after = (pacing.at_words(value, tz) if value is not None else "off" for value in (old, new))
        return f"once a day: {before} -> {after}"
    label, unit = {
        "sessions_per_day": ("sessions per day", ""),
        "min_interval_seconds": ("shortest gap between sessions", " seconds"),
        "jobs_per_day": ("job launches per day", ""),
        "tasks_per_session": ("tasks per session", ""),
        "planning_rounds": ("planning rounds per session", ""),
        "session_budget": ("tokens per session", ""),
        "task_token_cap": ("tokens per task", ""),
        "stall_limit": ("stall limit", ""),
    }[name]
    return f"{label} {old} -> {new}{unit}"


def _owner_only(actor: str, what: str) -> None:
    if actor not in OWNER_ACTORS:
        raise GoalRefused(f"only the owner can {what}")


def _is_recurring(goal: Goal) -> bool:
    """A goal that runs every day (its time of day set): a confirmed day closes the day; ``finish_goal`` ends it."""
    return goal.daily_at_minute is not None


async def open_next_day(s: AsyncSession, agent_id: str, goal: Goal, *, unknown_too: bool = False) -> list[str]:
    """A day of ``goal`` (one that runs every day) is over, in the caller's transaction: its Telegram receipts are used,
    whatever the schedule says later, and the owner's closed delivery steps open again for the next day's file and
    receipt. An ``unknown`` receipt stays unused (``verify_delivery`` asks the owner about it) unless ``unknown_too``:
    the owner closed the day. Returns the steps opened."""
    from nous.goals.tools import delivery_step_ids  # tools imports this module
    from nous.storage.models import TelegramDelivery

    await s.execute(
        update(TelegramDelivery)
        .where(
            TelegramDelivery.goal_id == goal.id,
            TelegramDelivery.agent_id == agent_id,
            *([] if unknown_too else [TelegramDelivery.state != "unknown"]),
        )
        .values(day_closed=True)
    )
    plan = goal.plan or []
    needed = delivery_step_ids(goal.delivery_rule, plan) if goal.delivery_rule else set()
    opened = sorted(step["id"] for step in plan if step["id"] in needed and step.get("status") == "closed")
    if opened:
        await s.execute(
            update(Goal)
            .where(Goal.id == goal.id, Goal.agent_id == agent_id)
            .values(
                plan=[
                    {**{k: v for k, v in step.items() if k != "closed_session"}, "status": "open", "evidence": []}
                    if step["id"] in opened
                    else step
                    for step in plan
                ]
            )
            .execution_options(synchronize_session=False)
        )
    return opened


def in_mode(agent_id: str, now: datetime) -> tuple[ColumnElement[bool], ...]:
    """The agent's goals that count to the limit of goals that may run any command: active or paused, in the mode,
    with an end after ``now``."""
    return (
        Goal.agent_id == agent_id,
        Goal.state.in_(("active", "paused")),
        Goal.mode == MODE_COMMANDS,
        Goal.mode_until.is_not(None),
        Goal.mode_until > now,
    )


def tool_grant_row(agent_id: str, goal_id: UUID, tool: str, identity: McpIdentity | None, proof: str) -> GoalToolGrant:
    return GoalToolGrant(
        agent_id=agent_id,
        goal_id=goal_id,
        tool=tool,
        granted_by=proof,
        server_name=identity.server_name if identity else None,
        server_host=identity.server_host if identity else None,
        server_id=identity.server_id if identity else None,
        url_sha256=identity.url_sha256 if identity else None,
        remote_tool=identity.remote_tool if identity else None,
    )


def grant_identity(grant: GoalToolGrant) -> McpIdentity | None:
    """The MCP identity a grant was given with (its server's row id, URL digest and remote tool), or None for a
    grant of any other tool."""
    if grant.server_id is None or grant.url_sha256 is None or grant.remote_tool is None:
        return None
    return McpIdentity(
        grant.server_id,
        grant.url_sha256,
        grant.remote_tool,
        server_name=grant.server_name or "",
        server_host=grant.server_host or "",
    )


def _allowed_text(tool: str, identity: McpIdentity | None, *, replaced: bool = False) -> str:
    """The owner's journal row of a grant."""
    named = f"{tool} (server {identity.server_name})" if identity else tool
    if replaced:
        return f"Allowed to use {named} without asking, from now on, in place of its earlier grant."
    return f"Allowed to use {named} without asking, from now on."


def _tools_changeable(goal: Goal) -> None:
    if goal.state not in LIVE_STATES:
        raise GoalRefused(f"{format_short_id(goal.short_id)} is finished; its tools can no longer be changed.")


def _grantable(tool: str) -> None:
    """Refused for a tool ``tool_policy.grant_refusal`` refuses (the shell, Python, the harness's own tools, a spawn
    tool, one that acts only inside Nous, one nobody classified): no caller of the store writes a grant row for one."""
    if tool_policy.grant_refusal(tool) is not None:
        raise GoalRefused(f"{tool} cannot be given to a goal.")


class GoalStore:
    """Goals of one agent. ``settings`` is read for the owner's default channel (``approve``)."""

    def __init__(self, database: Database, agent_id: str, settings: Any) -> None:
        self._db = database
        self.agent_id = agent_id
        self._settings = settings

    # ---- reads ---------------------------------------------------------------------------------------------

    async def get(self, ref: GoalRef) -> Goal | None:
        """The goal ``ref`` names (its id or short id), or None."""
        async with self._db.session() as s:
            return await self._find(s, ref)

    async def list(self, states: Iterable[str] | None = None) -> list[Goal]:
        """The agent's goals by short id, optionally only those in ``states``."""
        query = select(Goal).where(Goal.agent_id == self.agent_id).order_by(Goal.short_id)
        if states is not None:
            query = query.where(Goal.state.in_(tuple(states)))
        async with self._db.session() as s:
            return list((await s.execute(query)).scalars())

    async def sessions(self, goal_id: UUID) -> list[GoalSession]:
        """The goal's sessions, oldest first."""
        query = (
            select(GoalSession)
            .where(GoalSession.agent_id == self.agent_id, GoalSession.goal_id == goal_id)
            .order_by(GoalSession.n)
        )
        async with self._db.session() as s:
            return list((await s.execute(query)).scalars())

    async def spent(self, goal_id: UUID) -> int:
        """Tokens the goal's sessions have spent, in all."""
        async with self._db.session() as s:
            return await self._spent(s, goal_id)

    async def tool_grants(self, goal_id: UUID, *, include_standing: bool = False) -> list[GoalToolGrant]:
        """The goal's active tool grants (not revoked), oldest first."""
        query = (
            select(GoalToolGrant)
            .where(
                GoalToolGrant.agent_id == self.agent_id,
                GoalToolGrant.goal_id == goal_id,
                GoalToolGrant.revoked_at.is_(None),
            )
            .order_by(GoalToolGrant.granted_at, GoalToolGrant.tool)
        )
        async with self._db.session() as s:
            rows = list((await s.execute(query)).scalars())
            if include_standing and getattr(self._settings, "goal_resource_mode", "off") == "on":
                from nous.goals.grants import standing_grants

                goal = await s.scalar(select(Goal).where(Goal.agent_id == self.agent_id, Goal.id == goal_id))
                if goal:
                    rows.extend(await standing_grants(s, self._settings, goal))
            return rows

    async def journal(self, goal_id: UUID, *, limit: int = 10) -> list[GoalJournal]:
        """The goal's newest ``limit`` journal rows, newest first."""
        query = (
            select(GoalJournal)
            .where(GoalJournal.agent_id == self.agent_id, GoalJournal.goal_id == goal_id)
            .order_by(GoalJournal.seq.desc())
            .limit(limit)
        )
        async with self._db.session() as s:
            return list((await s.execute(query)).scalars())

    async def journal_tail(self, goal_id: UUID, *, chars: int = TAIL_CHARS) -> list[GoalJournal]:
        """The journal a session is shown, newest first: every owner note and answer, then the newest other rows
        while they fit in ``chars`` (owner rows count first). Each row's text is clipped to ``TAIL_ENTRY_CHARS``
        in the returned (detached) rows; the stored text is unchanged."""
        base = select(GoalJournal).where(GoalJournal.agent_id == self.agent_id, GoalJournal.goal_id == goal_id)
        async with self._db.session() as s:
            kept = list((await s.execute(base.where(GoalJournal.kind.in_(_ALWAYS_IN_TAIL)))).scalars())
            others = list(
                (
                    await s.execute(
                        base.where(GoalJournal.kind.not_in(_ALWAYS_IN_TAIL))
                        .order_by(GoalJournal.seq.desc())
                        .limit(_TAIL_OTHERS_SCANNED)
                    )
                ).scalars()
            )
        for row in kept + others:
            row.text = clip(row.text, TAIL_ENTRY_CHARS)
        used = sum(len(row.text) for row in kept)
        for row in others:
            if used + len(row.text) > chars:
                break
            kept.append(row)
            used += len(row.text)
        return sorted(kept, key=lambda row: row.seq, reverse=True)

    # ---- creation and the owner's changes ------------------------------------------------------------------

    def _delivery_rule(self, rule: dict, *, team: bool, actor: str, proof: str | None) -> dict:
        if not team or actor != "owner" or proof not in {"owner", "proxy"}:
            raise GoalRefused("Automatic delivery requires a team goal and owner authorization.")
        try:
            checked = DeliveryRule.model_validate(rule)
        except ValueError as exc:
            raise GoalRefused("Invalid delivery step, prerequisites, kept path or Telegram chat ID.") from exc
        if checked.chat_id != configured_chat(self._settings):
            raise GoalRefused("Delivery must use the configured Telegram chat.")
        if not owner_sends_on(self._settings):
            raise GoalRefused("Enable background sends to the owner before authorizing automatic delivery.")
        return checked.model_dump(exclude_none=True)

    async def create(
        self,
        *,
        title: str,
        objective: str,
        done_when: str,
        preset: str = "small",
        overrides: Mapping[str, Any] | None = None,
        proposed_by: str,
        origin_channel: str | None = None,
        tools: Sequence[tuple[str, McpIdentity | None]] = (),
        proof: str | None = None,
        commands: CommandsRequest | None = None,
        daily_at_minute: int | None = None,
        team: bool | None = None,
        sandbox: GoalSandbox | None = None,
        delivery_rule: dict | None = None,
        telegram_message_id: int | None = None,
        chat_offer: dict | None = None,
    ) -> Goal:
        """A new ``draft`` goal with a preset's limits, or custom ones when ``overrides`` are given. ``tools`` (F115
        per-goal tools, the owner's only): each ``(tool, identity)`` the goal may use without asking, granted in the
        same transaction as the goal, each with ``proof`` as ``granted_by`` and an owner ``state`` journal row after
        the creation's; nothing is written when one cannot be (a tool a goal may never be given among them).

        ``commands`` (the owner's only, with ``NOUS_GOAL_COMMANDS_ENABLED`` on): the goal's tasks may run any command
        for ``hours`` hours from its approval, 1 to ``max_hours`` and to the goal's deadline, when ``confirm`` is
        ``commands.confirm_sentence(hours)`` (surrounding spaces aside). Written as ``mode = 'commands'`` with its
        hours and no end yet, with an owner ``state`` row whose evidence names ``proof``, in the same transaction.

        ``daily_at_minute`` (goal pacing, with ``NOUS_GOALS_PACING_ENABLED`` on): the goal works once a day, from that
        minute of the day in the configured zone, with one more creation row saying so. Refused with pacing off.

        ``team`` (the owner's only): the goal is worked on with a team, with the starting numbers of a team
        (``goal_team.starting``). Refused while teams are off, and together with ``commands``. False fixes the
        goal as solo. An omitted choice allows later team formation when the owner has enabled it.

        ``sandbox`` (the owner's only, with ``team``): what the goal has of the sandbox from the start."""
        actor = _PROPOSER_ACTOR.get(proposed_by)
        if actor is None:
            raise GoalRefused(f"proposed_by must be one of {', '.join(_PROPOSER_ACTOR)}")
        if delivery_rule is not None:
            delivery_rule = self._delivery_rule(delivery_rule, team=bool(team), actor=actor, proof=proof)
        tz = pacing.zone(self._settings)
        if daily_at_minute is not None:
            if tz is None:
                raise GoalRefused(pacing.CREATE_OFF)
            problem = minute_problem(daily_at_minute)
            if problem is not None:
                raise GoalRefused(problem)
        if team:
            _owner_only(actor, "give a goal a team")
            if (why := goal_team.off(self._settings)) is not None:
                raise GoalRefused(why)
            if commands is not None:
                raise GoalRefused(goal_team.NO_COMMANDS)
        if sandbox is not None:
            _owner_only(actor, "let a goal use the sandbox")
            if (why := goal_sandbox.goal_problem(sandbox, team=bool(team), mixes=False)) is not None:
                raise GoalRefused(why)
            if sandbox.merge:  # it asks to be confirmed, which a new goal's form does not do
                raise GoalRefused(goal_sandbox.MERGE_LATER)
            if sandbox.make is not None:
                raise GoalRefused(goal_sandbox.MAKE_LATER)
        if commands is not None:
            if proposed_by != "owner":
                raise GoalRefused(goal_commands.PROPOSER)
            if not goal_commands.enabled(self._settings):
                raise GoalRefused(goal_commands.NOT_ALLOWED)
            if proof is None:
                raise ValueError("running any command needs the proof the owner's route accepted")
        if tools:
            _owner_only(actor, "change the tools a goal may use")
            if proof is None:
                raise ValueError("a grant needs the proof the owner's route accepted")
            if len(tools) > GRANTS_MAX:
                raise GoalRefused(f"A goal can have at most {GRANTS_MAX} tools. Remove one first.")
            names = [tool for tool, _identity in tools]
            if len(set(names)) != len(names):
                raise GoalRefused("A tool is listed twice.")
            for name in names:
                _grantable(name)
        texts = {"title": title.strip(), "objective": objective.strip(), "done_when": done_when.strip()}
        for column, longest, words in _TEXT_BOUNDS:
            if not 1 <= len(texts[column]) <= longest:
                raise GoalRefused(f"{words} must be 1 to {longest} characters long")
        try:
            preset_name, limits = envelope_for(preset, overrides)
        except EnvelopeError as exc:
            raise GoalRefused(str(exc)) from exc
        mode: dict[str, Any] = {}
        if commands is not None:
            longest = min(goal_commands.max_hours(self._settings), limits.deadline_days * 24)
            problem = goal_commands.request_problem(commands, longest)
            if problem is not None:
                raise GoalRefused(problem)
            mode = {"mode": MODE_COMMANDS, "mode_hours": commands.hours, "mode_until": None}
        channel = origin_channel.strip() if origin_channel and origin_channel.strip() else None
        if chat_offer is not None:
            if proposed_by != "agent" or telegram_message_id or team or sandbox or commands or tools:
                raise GoalRefused("A chat suggestion can only create a draft.")
            owner = str(self._settings.telegram_chat_id or "").strip()
            # A Telegram reply is matched to the actual channel and push message ID.
            channel = (f"telegram:{owner}" if owner.isdigit() and self._settings.telegram_bot_token
                       else f"owner-chat:{chat_offer['session']}")
        elif channel is not None:
            kind, colon, chat = channel.partition(":")
            if kind not in DELIVERED_CHANNEL_KINDS or not colon or not chat or any(c.isspace() for c in chat):
                raise GoalRefused(
                    f"the origin channel must be <kind>:<id> of a kind the owner is sent to "
                    f"({', '.join(f'{k}:<chat id>' for k in DELIVERED_CHANNEL_KINDS)}), not {channel!r}"
                )
        async with self._db.session() as s:
            if chat_offer is not None:
                from nous.goals.chat_drafts import previous
                old = await previous(s, self.agent_id, chat_offer)
                now = await s.scalar(select(func.clock_timestamp()))
                chat_offer = {**chat_offer, "revision": now.isoformat()}
                if old is not None:
                    return await self._apply(
                        s, old, ("draft",), dict(**texts, preset=preset_name, **asdict(limits), chat_offer=chat_offer,
                                                 origin_channel=channel), actor=actor, note="Revised the chat draft.",
                        revised_at=now,
                    )
            if telegram_message_id is not None:
                # Serialize duplicate webhook/poll deliveries before creating the goal and its journal.
                if (
                    proposed_by != "owner"
                    or proof != "telegram_owner"
                    or channel != f"telegram:{self._settings.telegram_chat_id}"
                ):
                    raise GoalRefused("Telegram intake needs the verified owner's message")
                key = func.hashtextextended(f"telegram-goal:{self.agent_id}:{channel}:{telegram_message_id}", 0)
                await s.execute(select(func.pg_advisory_xact_lock(key)))
                existing = await s.scalar(
                    select(Goal).where(
                        Goal.agent_id == self.agent_id,
                        Goal.origin_channel == channel,
                        Goal.telegram_message_id == telegram_message_id,
                    )
                )
                if existing is not None:
                    return existing
                if commands or delivery_rule:
                    raise GoalRefused("Telegram intake uses the owner's standing goal settings")
                now = await s.scalar(select(func.now()))
            goal = Goal(
                agent_id=self.agent_id,
                **texts,
                preset=preset_name,
                **asdict(limits),
                proposed_by=proposed_by,
                telegram_message_id=telegram_message_id,
                origin_channel=channel,
                delivery_rule=delivery_rule,
                **mode,
                **({"chat_offer": chat_offer, "updated_at": now} if chat_offer is not None else {}),
                daily_at_minute=daily_at_minute,
                standing_resources=(
                    actor == "owner"
                    and commands is None
                    and getattr(self._settings, "goal_resource_mode", "off") == "on"
                ),
                standing_sandbox_denied=sandbox is not None and not sandbox.on,
                team_formation="eligible"
                if team is None and commands is None and goal_team.formation_on(self._settings)
                else None,
                **({"team": True, **goal_team.starting(self._settings)} if team else {}),
                **{"sandbox_net": getattr(self._settings, "box_net_default", "open"),
                   **(sandbox.columns() if sandbox is not None else {})},
            )
            s.add(goal)
            await s.flush()
            self.add_journal_row(s, goal.id, "state", f"Created as a draft ({preset_name} limits).", actor=actor)
            if team:
                self.add_journal_row(s, goal.id, "state", "It is worked on with a team.", actor=actor)
            if delivery_rule is not None:
                self.add_journal_row(
                    s, goal.id, "state", "Owner designated a Telegram delivery rule.", actor=actor, evidence=_via(proof)
                )
            if sandbox is not None and sandbox != GoalSandbox():
                text = goal_sandbox.goal_words(GoalSandbox(), sandbox)
                self.add_journal_row(s, goal.id, "state", text, actor=actor, evidence=_via(proof))
            if daily_at_minute is not None:
                assert tz is not None
                text = f"Once a day from {pacing.at_words(daily_at_minute, tz)}."
                self.add_journal_row(s, goal.id, "state", text, actor=actor)
            for tool, identity in tools:
                assert proof is not None
                self._add_grant(s, goal.id, tool, identity, proof=proof)
                self.add_journal_row(s, goal.id, "state", _allowed_text(tool, identity), actor=actor)
            if mode:
                self.add_journal_row(
                    s,
                    goal.id,
                    "state",
                    goal_commands.armed_text(mode["mode_hours"]),
                    actor=actor,
                    evidence=mode_refs("armed", via=proof),
                )
            if telegram_message_id is not None:
                goal.state = "active"
                goal.approved_at = goal.next_wake_at = now
                goal.deadline_at = now + timedelta(days=goal.deadline_days)
                self.add_journal_row(
                    s,
                    goal.id,
                    "state",
                    "Approved from the owner's Telegram message; ready for its first session.",
                    actor="owner",
                    evidence=_via(proof),
                )
            await s.commit()
            return goal

    async def approve(
        self, ref: GoalRef, *, actor: str, proof: str | None = None, delivery_rule: dict | None = None,
        server: server_work.Request | None = None, revision: datetime | None = None,
        chat_nonce: str | None = None, chat_choices: dict | None = None,
        targets: list[dict] | None = None,
    ) -> Goal:
        """``draft`` to ``active``: the deadline runs from now and the first session may start now. Refused when
        the goal has nowhere to ask the owner (no origin channel and no default chat): its questions and reports
        would be dropped.

        A draft that may run any command gets its end in the same UPDATE: the least of its hours, its deadline and
        ``max_hours`` from now, with a second owner row (``proof`` as its ``via``, else the actor). Refused
        while as many other goals of the agent as ``commands.max_goals`` allows, active or paused, may run any command
        until a later time, counted under a transaction lock of the agent's, so two approvals at once cannot both
        pass. With ``NOUS_GOAL_COMMANDS_ENABLED`` off by now, it is approved contained, with a harness row
        saying so."""
        _owner_only(actor, "approve a goal")
        async with self._locked(ref) as (s, goal, now):
            if goal.state != "draft":
                raise GoalRefused(f"{describe(goal)}: only a draft can be approved")
            if owner_channel(self._settings, goal.origin_channel) is None:
                raise GoalRefused(
                    f"{describe(goal)} has nowhere to ask the owner: give it an origin channel or set "
                    "NOUS_TELEGRAM_CHAT_ID"
                )
            deadline = now + timedelta(days=goal.deadline_days)
            values: dict[str, Any] = {
                "state": "active",
                "approved_at": now,
                "deadline_at": deadline,
                "next_wake_at": now,
            }
            if chat_choices is not None and (not goal.chat_offer or revision != goal.updated_at):
                raise GoalRefused("Check this chat draft again before starting.")
            if goal.chat_offer and not chat_nonce and chat_choices is None:
                raise GoalRefused("Review the chat draft's settings on the goal page before starting.")
            if chat_nonce:
                from nous.goals.chat_drafts import validate
                offer = validate(goal, chat_nonce, now)
                if proof != offer["proof"]:
                    raise GoalRefused("Check this draft in its original conversation.")
                server = server_work.Request(**offer["server"]) if offer["server"] else None
                chat_choices = offer
            if chat_choices is not None:
                if chat_choices["team"]:
                    if why := goal_team.off(self._settings):
                        raise GoalRefused(why)
                    values.update(team=True, **goal_team.starting(self._settings))
                if chat_choices["sandbox"]:
                    box = GoalSandbox(on=True, home_open=False, net=chat_choices["internet"])
                    if why := goal_sandbox.goal_problem(box, team=chat_choices["team"], mixes=False):
                        raise GoalRefused(why)
                    values.update(box.columns())
                values["chat_offer"] = {**goal.chat_offer, "state": "started"}
            team = values.get("team", goal.team)
            if targets:
                from nous.goals.assistance import Target

                if not revision or proof not in {"owner","proxy","companion","telegram"}:
                    raise GoalRefused("Review the destinations before starting.")
                if chat_nonce and targets != offer.get("targets"):
                    raise GoalRefused("Check the destinations on this card.")
                values["targets"] = [Target(**t).model_dump() for t in targets]
            selected = delivery_rule if delivery_rule is not None else goal.delivery_rule
            if selected is not None:
                values["delivery_rule"] = self._delivery_rule(selected, team=team, actor=actor, proof=proof)
            note = f"Approved: active until {deadline:%Y-%m-%d %H:%M} UTC."
            then: list[tuple[str, str, list[str]]] = []
            if selected is not None:
                then.append(("owner", "Approved the goal's Telegram delivery rule.", _via(proof)))
            if revision is not None and revision != goal.updated_at:
                raise GoalRefused("This draft changed. Check it again before starting.")
            if server is not None:
                values.update(await self._server(s, goal, now, deadline, server, actor, proof, team=team))
                then.append((actor, "Allowed server work until the deadline.", mode_refs("on", via=proof)))
            elif goal.mode != MODE_CONTAINED:
                if not goal_commands.enabled(self._settings):
                    values.update(CONTAINED_VALUES)
                    then.append(("harness", goal_commands.ENDED["flag_off"], mode_refs("off", why="flag_off")))
                else:
                    await self._one_at_a_time(s, goal, now)
                    hours = min(int(goal.mode_hours or 0), goal_commands.max_hours(self._settings))
                    until = min(now + timedelta(hours=hours), deadline)
                    values["mode_until"] = until
                    then.append((actor, goal_commands.on_text(until), mode_refs("on", via=proof or actor)))
            return await self._apply(s, goal, ("draft",), {**values, **_NO_REQUEST}, actor=actor, note=note, then=then)

    async def _server(
        self, s: AsyncSession, goal: Goal, now: datetime, deadline: datetime | None, request: server_work.Request,
        actor: str, proof: str | None, *, team: bool | None = None,
    ) -> dict[str, Any]:
        if actor != "owner" or proof not in {"owner", "proxy", "companion", "telegram"}:
            raise GoalRefused("Only the owner can allow server work.")
        if not goal_commands.enabled(self._settings) or goal_commands.settings_unread():
            raise GoalRefused(goal_commands.NOT_ALLOWED)
        if goal.mode != MODE_CONTAINED or goal.pending_request or deadline is None or deadline <= now:
            raise GoalRefused("Check the goal's state and deadline before allowing server work.")
        team = goal.team if team is None else team
        lead = None
        if team and request.memories:
            lead = await s.scalar(
                select(Subtask.model).join(GoalSession, GoalSession.first_subtask_id == Subtask.id)
                .where(GoalSession.goal_id == goal.id, GoalSession.ended_at.is_(None))
            )
        try:
            access = await asyncio.to_thread(server_work.approved, request, self._settings, team=team, lead=lead)
        except ValueError as exc:
            raise GoalRefused(str(exc)) from exc
        await self._one_at_a_time(s, goal, now, server=True)
        return dict(
            mode=MODE_COMMANDS, mode_hours=goal.deadline_days * 24, mode_until=deadline, server_access=access,
            # Results in this goal's history still need protection after a revocation.
            memory_companies=access["companies"] or goal.memory_companies,
        )

    async def allow_server(
        self, ref: GoalRef, request: server_work.Request, *, actor: str, proof: str | None, revision: datetime
    ) -> Goal:
        async with self._locked(ref) as (s, goal, now):
            if goal.state not in ("active", "paused") or goal.updated_at != revision:
                raise GoalRefused("This goal changed. Check it again before allowing server work.")
            values = await self._server(s, goal, now, goal.deadline_at, request, actor, proof)
            return await self._apply(
                s, goal, (goal.state,), values, actor=actor, note="Allowed server work until the deadline.",
                evidence=mode_refs("on", via=proof),
            )

    async def _one_at_a_time(self, s: AsyncSession, goal: Goal, now: datetime, *, server: bool = False) -> None:
        """Refused while ``commands.max_goals`` other goals of the agent may run any command (``in_mode``): counted
        after a transaction lock of the agent's (held until the caller's commit)."""
        key = func.hashtextextended(f"nous-goal-commands:{self.agent_id}", 0)
        await s.execute(select(func.pg_advisory_xact_lock(key)))
        others = await s.scalar(
            select(func.count()).select_from(Goal).where(*in_mode(self.agent_id, now), Goal.id != goal.id)
        )
        if server:
            limit = self._settings.goal_server_max_goals
            if int(others or 0) >= limit:
                raise GoalRefused(f"Server work is already allowed for {limit} goals.")
        elif int(others or 0) >= goal_commands.max_goals(self._settings):
            raise GoalRefused(goal_commands.at_limit_text(self._settings))

    async def allow_commands(self, ref: GoalRef, request: CommandsRequest, *, actor: str, proof: str | None) -> Goal:
        """A draft, active or paused goal that is contained may run any command for ``request.hours`` hours, 1 to
        ``max_hours`` and to the goal's deadline, when ``request.confirm`` is the sentence for those hours. Only the
        owner (never the host command), with ``NOUS_GOAL_COMMANDS_ENABLED`` on, and never for a goal the agent proposed.

        A draft is armed as ``create`` arms one: its hours and no end yet, set by ``approve``. An active or paused goal
        gets its end in the same UPDATE, counted from now (it runs while the goal is paused), refused at the limit as
        ``approve`` is, under the same lock. One owner ``state`` row names ``proof``. A goal whose end has passed is
        still in the mode until the sweep or ``return_to_contained`` returns it (a tick of the goal driver, or longer
        while the driver does not run or its sweep fails): until then it is refused as allowed already."""
        if actor != "owner":
            raise GoalRefused(goal_commands.PROPOSER)
        if not goal_commands.enabled(self._settings):
            raise GoalRefused(goal_commands.NOT_ALLOWED)
        if proof is None:
            raise ValueError("running any command needs the proof the owner's route accepted")
        async with self._locked(ref) as (s, goal, now):
            if goal.state not in LIVE_STATES:
                raise GoalRefused(goal_commands.NOT_LIVE)
            if goal.mode != MODE_CONTAINED:
                raise GoalRefused(goal_commands.ALREADY_ON)
            refusal = goal_commands.cannot_allow(goal, now=now, settings=self._settings)
            if refusal is None:
                longest = goal_commands.hours_left(goal, now=now, settings=self._settings)
                refusal = goal_commands.request_problem(request, longest)
            if refusal is not None:
                raise GoalRefused(refusal)
            until: datetime | None = None
            change, note = "armed", goal_commands.armed_text(request.hours)
            if goal.state != "draft":
                await self._one_at_a_time(s, goal, now)
                until = now + timedelta(hours=request.hours)
                change, note = "on", goal_commands.on_text(until)
            self.add_journal_row(s, goal.id, "state", note, actor=actor, evidence=mode_refs(change, via=proof))
            result = await s.execute(
                update(Goal)
                .where(
                    Goal.id == goal.id,
                    Goal.agent_id == self.agent_id,
                    Goal.mode == MODE_CONTAINED,
                    Goal.state.in_(LIVE_STATES),
                )
                .values(
                    mode=MODE_COMMANDS,
                    server_access=None,
                    mode_hours=request.hours,
                    mode_until=until,
                    updated_at=func.clock_timestamp(),
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                raise GoalRefused(f"{describe(goal)} changed meanwhile; nothing was done")
            return await self._commit_read(s, goal)

    async def return_to_contained(self, ref: GoalRef, *, actor: str, proof: str | None = None) -> Goal:
        """The goal's tasks no longer run any command: ``mode``, its hours and its end cleared, with an owner ``state``
        row (``proof`` as its ``via``), in any live state and whatever the flag. Only the owner (never the host
        command). A contained goal is returned as it is, with nothing written. Cancels nothing: a session runs on."""
        if actor != "owner":
            raise GoalRefused("only the owner can return a goal to contained")
        async with self._locked(ref) as (s, goal, now):
            if goal.mode == MODE_CONTAINED:
                return goal
            if goal.state not in LIVE_STATES:
                raise GoalRefused(f"{describe(goal)}: only a draft, active or paused goal can return to contained")
            self.add_journal_row(
                s,
                goal.id,
                "state",
                goal_commands.ENDED["returned"],
                actor=actor,
                evidence=mode_refs("off", why="returned", via=proof or actor),
            )
            result = await s.execute(
                update(Goal)
                .where(Goal.id == goal.id, Goal.agent_id == self.agent_id, Goal.mode != MODE_CONTAINED)
                .values(**CONTAINED_VALUES, updated_at=func.clock_timestamp())
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                raise GoalRefused(f"{describe(goal)} changed meanwhile; nothing was done")
            return await self._commit_read(s, goal)

    async def pause(self, ref: GoalRef, *, actor: str) -> Goal:
        """``active`` to ``paused (owner)``: no new session starts; an open one runs to its end."""
        async with self._locked(ref) as (s, goal, now):
            if goal.state != "active":
                raise GoalRefused(f"{describe(goal)}: only an active goal can be paused")
            values = {"state": "paused", "pause_reason": "owner", "next_wake_at": None, **_NO_REQUEST}
            return await self._apply(s, goal, ("active",), values, actor=actor, note=PAUSED_TEXT, created_at=now)

    async def resume(self, ref: GoalRef, *, actor: str, pause_id: UUID | None = None) -> Goal:
        """``paused`` to ``active``, any request cleared. Refused while the reason still holds: a goal paused for
        its budget whose total is still spent (``raise_budget`` first), or for its deadline that has passed
        (``extend_deadline`` first)."""
        _owner_only(actor, "resume a goal")
        async with self._locked(ref) as (s, goal, now):
            if goal.state != "paused":
                raise GoalRefused(f"{describe(goal)}: only a paused goal can be resumed")
            if pause_id is not None:
                from nous.goals.awaiting import current_pause

                pause = await current_pause(s, goal, now)
                if pause is None or pause.id != pause_id:
                    raise GoalRefused("This pause changed. Check the goal again.")
            if goal.pause_reason == "budget":
                spent = await self._spent(s, goal.id)
                if spent >= goal.total_budget:
                    raise GoalRefused(
                        f"{describe(goal)}: the total budget is spent ({spent} of {goal.total_budget} tokens); "
                        "raise it first"
                    )
            if goal.pause_reason == "deadline" and goal.deadline_at is not None and goal.deadline_at <= now:
                raise GoalRefused(
                    f"{describe(goal)}: the deadline has passed ({goal.deadline_at:%Y-%m-%d %H:%M} UTC); "
                    "extend it first"
                )
            await self.stage_resume(s, goal, now, actor=actor)
            return await self._commit_read(s, goal)

    async def stage_resume(self, s: AsyncSession, goal: Goal, now: datetime, *, actor: str) -> None:
        """Resume a locked, checked goal in the caller's transaction, optionally alongside its owner's answer."""
        _owner_only(actor, "resume a goal")
        note = f"{RESUMED_TEXT}{goal.pause_reason})."
        changed = await s.execute(
            update(Goal)
            .where(Goal.id == goal.id, Goal.agent_id == self.agent_id, Goal.state == "paused")
            .values(
                state="active", pause_reason=None, next_wake_at=now, updated_at=func.clock_timestamp(), **_NO_REQUEST
            )
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            raise GoalRefused(f"{describe(goal)} changed meanwhile; nothing was done")
        self.add_journal_row(s, goal.id, "state", note, actor=actor)

    async def confirm_done(self, ref: GoalRef, *, actor: str) -> Goal:
        """``paused (waiting_for_owner)`` to ``done``: only the owner's confirmation finishes a goal. A goal that runs
        every day goes back to ``active`` instead, its day closed (``_close_day_locked``); ``finish_goal`` ends it."""
        _owner_only(actor, "confirm a goal done")
        key = parse_ref(ref)
        match = Goal.id == key if isinstance(key, UUID) else Goal.short_id == key
        async with self._db.session() as s:
            # The driver and goal_plan also lock the session first, then its goal.
            while True:
                row = await s.scalar(
                    select(GoalSession)
                    .join(Goal, Goal.id == GoalSession.goal_id)
                    .where(
                        Goal.agent_id == self.agent_id,
                        match,
                        GoalSession.agent_id == self.agent_id,
                        GoalSession.ended_at.is_(None),
                    )
                    .with_for_update(of=GoalSession)
                )
                goal = await self._find(s, ref, lock=True)
                if goal is None:
                    raise GoalRefused(f"no goal {ref}")
                if (goal.state, goal.pause_reason) != ("paused", "waiting_for_owner"):
                    raise GoalRefused(f"{describe(goal)}: only a goal waiting for the owner can be confirmed done")
                if await self._open_session(s, goal.id) is row:
                    break
                # A new session started and claimed done between the two selects.
                await s.rollback()
            if row is not None and not row.team and not _is_recurring(goal):
                row = None  # a one-off goal's solo session is closed by the driver, as before
            note = "Confirmed done."
            if row is not None:
                note += f" Session {row.n} and its outstanding questions and requests are closed."
            what = "day" if _is_recurring(goal) else "goal"
            return await self._finish_locked(
                s, goal, row, actor=actor, note=note,
                summary=f"The owner confirmed the {what} done and closed this session and its outstanding requests.",
            )

    async def finish_confirmed(
        self, goal_id: UUID, session_id: UUID, *, note: str, claim_seq: int | None = None
    ) -> bool:
        """A team's one-off goal that waits for the owner after a done claim of session ``session_id``, finished by the
        harness because the check confirmed the claim. False, and nothing written, when anything changed since the
        claim: another state, another open session, a request of the owner's, or outstanding work; or, with the team
        review on, its work has no current PASS, or ``claim_seq`` (the claim the check confirmed) is not the goal's
        latest claim made under it (``review_flow.finish_problem``)."""
        async with self._db.session() as s:
            # The driver and goal_plan also lock the session first, then its goal.
            row = await s.scalar(
                select(GoalSession)
                .where(
                    GoalSession.agent_id == self.agent_id,
                    GoalSession.id == session_id,
                    GoalSession.ended_at.is_(None),
                )
                .with_for_update()
            )
            goal = await self._find(s, goal_id, lock=True)
            if (
                row is None
                or goal is None
                or not row.team
                or _is_recurring(goal)
                or goal.delivery_rule
                or goal.pending_request
                or (goal.state, goal.pause_reason) != ("paused", "waiting_for_owner")
                or await self._open_session(s, goal_id) is not row
                or await self._outstanding(s, goal_id)
            ):
                return False
            off = goal.team and not review_flow.enabled(self._settings)  # the gate's own read: no await between
            if await review_flow.finish_problem(s, self._settings, goal, row, claim_seq=claim_seq) is not None:
                return False
            self.publish_needs(s, off=off, day=None)
            summary = "A check confirmed the done claim; the harness closed this session and finished the goal."
            try:
                await self._finish_locked(s, goal, row, actor="harness", note=note, summary=summary)
            except FinishMoved:
                await s.rollback()
                return False
            return True

    async def finish_goal(self, ref: GoalRef, *, actor: str) -> Goal:
        """An active or paused goal that runs every day to ``done``, by the owner only: its open session, if any, is
        closed with it. A one-off goal is refused: it finishes when the owner confirms it done."""
        _owner_only(actor, "finish a goal")
        key = parse_ref(ref)
        match = Goal.id == key if isinstance(key, UUID) else Goal.short_id == key
        async with self._db.session() as s:
            # The driver and goal_plan also lock the session first, then its goal.
            while True:
                row = await s.scalar(
                    select(GoalSession)
                    .join(Goal, Goal.id == GoalSession.goal_id)
                    .where(
                        Goal.agent_id == self.agent_id,
                        match,
                        GoalSession.agent_id == self.agent_id,
                        GoalSession.ended_at.is_(None),
                    )
                    .with_for_update(of=GoalSession)
                )
                goal = await self._find(s, ref, lock=True)
                if goal is None:
                    raise GoalRefused(f"no goal {ref}")
                if not _is_recurring(goal):
                    raise GoalRefused(f"{describe(goal)}: a one-off goal finishes when the owner confirms it done")
                if goal.state not in ("active", "paused"):
                    raise GoalRefused(f"{describe(goal)}: only an active or paused goal can be finished")
                if await self._open_session(s, goal.id) is row:
                    break
                # A session started between the two selects.
                await s.rollback()
            note = "Finished by the owner." + (f" Session {row.n} is closed." if row is not None else "")
            return await self._finish_locked(
                s, goal, row, actor=actor, note=note, summary="The owner finished the goal and closed this session.",
                end_goal=True,
            )

    async def _finish_locked(
        self,
        s: AsyncSession,
        goal: Goal,
        row: GoalSession | None,
        *,
        actor: str,
        note: str,
        summary: str,
        evidence: Sequence[str] = (),
        end_goal: bool = False,
    ) -> Goal:
        """``row`` closed and ``goal`` done. A goal that runs every day only has its day closed (``note`` unused),
        unless ``end_goal``."""
        now = await s.scalar(select(func.clock_timestamp()))
        await self._close_session_locked(s, goal, row, actor=actor, summary=summary, now=now)
        if _is_recurring(goal) and not end_goal:
            return await self._close_day_locked(s, goal, row, actor=actor, now=now, evidence=evidence)
        if end_goal:  # as a cancel: what earlier days' sessions scheduled stops with the goal
            await self._stop_schedules(s, goal.id, now, why="finish")
        ended, then = self._ending(goal, "done", actor)
        values = {"state": "done", "pause_reason": None, "finished_at": now, "next_wake_at": None, **ended}
        return await self._apply(
            s,
            goal,
            (goal.state,),
            values,
            actor=actor,
            note=note,
            session_n=row.n if row else None,
            evidence=evidence,
            then=then,
        )

    async def _close_session_locked(
        self, s: AsyncSession, goal: Goal, row: GoalSession | None, *, actor: str, summary: str, now: datetime
    ) -> None:
        """``row`` (when given) ended at ``now``: its root cancelled, its spend read again, its outcome from its plan
        steps."""
        if row is None:
            return
        if row.root_id is not None:
            try:
                await continuation.cancel_root(s, self.agent_id, row.root_id, reason=summary, actor=actor)
            except continuation.CancelRefused:
                pass  # the root already finished
            counts = await spend.session_spent(s, self.agent_id, [row.root_id])
            row.spent = max(row.spent, counts[row.root_id])
        row.steps_closed = sum(1 for step in goal.plan or [] if step.get("closed_session") == row.n)
        row.outcome = "step_closed" if row.steps_closed else "no_step"
        row.ended_at, row.summary = now, summary
        await block_waiting(s, row.id)

    async def _close_day_locked(
        self,
        s: AsyncSession,
        goal: Goal,
        row: GoalSession | None,
        *,
        actor: str,
        now: datetime,
        evidence: Sequence[str] = (),
        how: str = "confirmed",
    ) -> Goal:
        """A day of a goal that runs every day is over: the goal is ``active`` again, its mode and grants kept, woken at
        its time on the day after its session's stored day (``review_flow.applicable_day``), or after its shortest gap
        with pacing off. Its receipts are used and the owner's delivery steps open again (``open_next_day``). A
        confirmed day's review cycle is cleared (``review_flow.clear_day``); an unconfirmed one is ended by
        ``review_runs.close_day``, whichever writer comes first, with the day's one journal line and notice."""
        newest = row or await s.scalar(
            select(GoalSession)
            .where(GoalSession.agent_id == self.agent_id, GoalSession.goal_id == goal.id)
            .order_by(GoalSession.started_at.desc())
            .limit(1)
        )
        # The session's stored day (``review_flow.applicable_day``), not its start read in today's zone: a change of
        # the zone neither moves the day nor skips the next one.
        date = review_flow.applicable_day(self._settings, goal, newest, now) or pacing.session_day(self._settings, now)
        tz = pacing.zone(self._settings)
        if tz is not None:
            wake = max(now, pacing.slot(date + timedelta(days=1), goal.daily_at_minute, tz))
            when = f"{wake.astimezone(tz):%Y-%m-%d %H:%M} ({tz.key})"
        else:
            wake = now + timedelta(seconds=goal.min_interval_seconds)
            when = f"{wake:%Y-%m-%d %H:%M} UTC"
        note = f"Day {date:%Y-%m-%d} {how}. The goal runs again at {when}."
        if how == "confirmed":  # the day's own cycle, never another day's that is current now
            await review_flow.clear_day(s, goal, date, now)
        elif (cycle := await review_flow.day_cycle(s, self.agent_id, goal.id, date)) is not None:
            from nous.goals import review_runs  # it imports this module: kept local

            # The day's review cycle has its one "not confirmed" line and notice (``close_day``), now or before.
            if await review_runs.close_day(s, self._settings, self, goal, cycle, now) or cycle.state == "closed":
                note = f"The next day came: the goal runs again at {when}."
        values = {"state": "active", "pause_reason": None, "next_wake_at": wake, **_NO_REQUEST}
        if opened := await open_next_day(s, self.agent_id, goal, unknown_too=actor in OWNER_ACTORS):
            note += f" Delivery steps {', '.join(opened)} are open again."
        return await self._apply(
            s, goal, (goal.state,), values, actor=actor, note=note, session_n=row.n if row else None, evidence=evidence
        )

    async def close_unconfirmed_days(self) -> int:
        """The driver's, each tick with goal pacing on: a goal that runs every day and still waits for the owner's
        confirmation of a day before today (its newest session's stored day is before today's) has that day closed
        unconfirmed and runs again, so an unanswered day does not stop the next one. Returns the days closed."""
        from nous.storage.models import TelegramDelivery

        tz = pacing.zone(self._settings)
        if tz is None:
            return 0
        newest_day = (  # the stored day of the newest session (``review_flow.session_day``)
            select(review_flow.session_day(self._settings))
            .where(GoalSession.agent_id == self.agent_id, GoalSession.goal_id == Goal.id)
            .order_by(GoalSession.started_at.desc())
            .limit(1)
            .scalar_subquery()
        )
        newest_n = (
            select(func.max(GoalSession.n))
            .where(GoalSession.agent_id == self.agent_id, GoalSession.goal_id == Goal.id)
            .scalar_subquery()
        )
        # Only a wait for a done claim of the newest session: an unconfirmed delivery's pause stays for the owner.
        claimed = exists().where(
            GoalJournal.agent_id == self.agent_id,
            GoalJournal.goal_id == Goal.id,
            GoalJournal.kind == "state",
            GoalJournal.actor == "harness",
            GoalJournal.evidence.contains(func.jsonb_build_array(func.concat(WAITING_REF, newest_n))),
        )
        uncertain = exists().where(
            TelegramDelivery.agent_id == self.agent_id,
            TelegramDelivery.goal_id == Goal.id,
            TelegramDelivery.day_closed.is_(False),
            TelegramDelivery.state == "unknown",
        )
        waiting = (
            Goal.state == "paused",
            Goal.pause_reason == "waiting_for_owner",
            Goal.daily_at_minute.is_not(None),
            claimed,
            ~uncertain,  # an upload that may have reached Telegram is the owner's to check
        )
        async with self._db.session() as s:
            now = await s.scalar(select(func.clock_timestamp()))
            past = newest_day < pacing.local_date(now, tz)
            query = select(Goal.id).where(Goal.agent_id == self.agent_id, *waiting, past)
            ids = list(await s.scalars(query))
        closed = 0
        for goal_id in ids:
            try:
                async with self._db.session() as s:
                    # The session's lock first, then the goal's, as everywhere else.
                    row = await s.scalar(
                        select(GoalSession)
                        .where(
                            GoalSession.agent_id == self.agent_id,
                            GoalSession.goal_id == goal_id,
                            GoalSession.ended_at.is_(None),
                        )
                        .with_for_update()
                    )
                    goal = await self._find(s, goal_id, lock=True)
                    now = await s.scalar(select(func.clock_timestamp()))
                    still = await s.scalar(
                        select(Goal.id).where(Goal.id == goal_id, *waiting, newest_day < pacing.local_date(now, tz))
                    )
                    if goal is None or still is None or await self._open_session(s, goal_id) is not row:
                        continue
                    summary = "Day not confirmed; closed when the next day came."
                    await self._close_session_locked(s, goal, row, actor="harness", summary=summary, now=now)
                    await self._close_day_locked(
                        s, goal, row, actor="harness", now=now, how="not confirmed; closed when the next day came"
                    )
                    closed += 1
            except Exception:
                logger.exception("Could not close the unconfirmed day of goal %s", goal_id)
        return closed

    async def reconcile_deliveries(self) -> None:
        """Recover receipt-backed goal work, including acceptance committed just before a restart."""
        from nous.storage.models import TelegramDelivery

        async with self._db.session() as s:
            ids = list(
                await s.scalars(
                    select(Goal.id)
                    .distinct()
                    .join(TelegramDelivery, TelegramDelivery.goal_id == Goal.id)
                    .where(
                        Goal.agent_id == self.agent_id,
                        Goal.team.is_(True),
                        Goal.state == "active",
                        TelegramDelivery.agent_id == self.agent_id,
                        TelegramDelivery.day_closed.is_(False),
                        TelegramDelivery.state.in_(("sent", "unknown")),
                    )
                )
            )
        for goal_id in ids:
            await self.check_after_delivery_change(goal_id)

    async def check_after_delivery_change(self, goal_id: UUID) -> None:
        """The receipt or plan is already committed. Recovery retries verification on the next tick."""
        try:
            await self.verify_delivery(goal_id)
        except Exception:
            logger.exception("Could not reconcile Telegram delivery for goal %s", goal_id)

    async def verify_delivery(self, goal_id: UUID) -> str:
        """Evaluate persisted evidence; lock session before goal, as for plan writes and owner confirmation. A write
        whose gate's ground moved before its commit (``publish_check``) is rolled back whole and said so."""
        try:
            return await self._verify_delivery(goal_id)
        except FinishMoved as moved:  # the session's close rolled the write back
            return f"The delivery is recorded, but the goal does not finish yet: {moved}."

    async def _verify_delivery(self, goal_id: UUID) -> str:
        from nous.storage.models import TelegramDelivery

        async with self._db.session() as s:
            row = await s.scalar(
                select(GoalSession)
                .where(
                    GoalSession.agent_id == self.agent_id,
                    GoalSession.goal_id == goal_id,
                    GoalSession.ended_at.is_(None),
                )
                .with_for_update()
            )
            goal = await self._find(s, goal_id, lock=True)
            if (
                goal is None
                or not goal.team
                or not goal.delivery_rule
                or goal.state != "active"
                or goal.pending_request
            ):
                return "The goal is no longer eligible for automatic completion."
            if await self._open_session(s, goal_id) is not row:
                return "The session changed; delivery will be checked again."
            if _is_recurring(goal):  # an upload of any day that may have reached Telegram waits for the owner
                receipt = await s.scalar(
                    select(TelegramDelivery)
                    .where(
                        TelegramDelivery.goal_id == goal.id,
                        TelegramDelivery.agent_id == self.agent_id,
                        TelegramDelivery.day_closed.is_(False),
                        TelegramDelivery.state == "unknown",
                    )
                    .order_by(TelegramDelivery.updated_at)
                    .limit(1)
                )
                if receipt is not None:
                    return await self._unconfirmed(s, goal, receipt)
            if _is_recurring(goal) and row is None:  # the day is closed already: its receipt must not close the next
                return "No session of this goal is open; delivery is checked in the next one."
            receipt = await s.scalar(
                select(TelegramDelivery).where(
                    TelegramDelivery.goal_id == goal.id,
                    TelegramDelivery.agent_id == self.agent_id,
                    TelegramDelivery.day_closed.is_(False),
                    # A goal that runs every day has one receipt per day: only the open session's counts.
                    *([TelegramDelivery.producer_root_id == row.root_id] if _is_recurring(goal) else []),
                )
                .order_by(TelegramDelivery.created_at.desc())
                .limit(1)
            )
            if receipt is None or receipt.state == "refused":
                return "The designated artifact still needs a confirmed Telegram delivery."
            if receipt.state == "unknown":
                return await self._unconfirmed(s, goal, receipt)

            rule = goal.delivery_rule
            if (
                receipt.state != "sent"
                or receipt.sent_at is None
                or not receipt.message_id
                or receipt.message_id < 1
                or receipt.chat_id != rule["chat_id"]
                or receipt.path != rule["artifact_path"]
                or receipt.step_id != rule["step_id"]
                or not re.fullmatch(r"[0-9a-f]{64}", receipt.sha256 or "")
            ):
                return "The recorded delivery does not match the owner's rule."
            if rule.get("video"):
                media = receipt.media_evidence or {}
                if (media.get("method") != "sendVideo" or media.get("sha256") != receipt.sha256
                        or not media.get("file_unique_id") or not media.get("samples") or not media.get("duration_seconds")
                        or (rule["video"] == "video_with_audio" and media.get("audio_checked") is not True)):
                    return "The receipt is missing the required video verification."
            produced_in = await s.scalar(
                select(GoalSession.n).where(
                    GoalSession.agent_id == self.agent_id,
                    GoalSession.goal_id == goal_id,
                    GoalSession.root_id == receipt.producer_root_id,
                )
            )
            if produced_in is None:
                return "The receipt has no producing session for this goal."
            steps = {item["id"]: item for item in goal.plan or []}
            delivery = steps.get(rule["step_id"])
            if delivery is None or delivery["status"] not in ("open", "closed"):
                return "The designated delivery step is missing or inactive."
            if any(steps.get(dep, {}).get("status") != "closed" for dep in rule["required_steps"]):
                return "A required delivery check is still outstanding."
            off = goal.team and not review_flow.enabled(self._settings)  # the gate's own read: no await between
            if (why := await review_flow.finish_problem(s, self._settings, goal, row)) is not None:
                return f"The delivery is recorded, but the goal does not finish yet: {why}."
            day = None
            if goal.team and not off and _is_recurring(goal):  # the day of the PASS, its cycle locked by the gate
                cycle = await review_flow.current_cycle(s, self.agent_id, goal.id)
                day = cycle.sched_date if cycle is not None else None
            self.publish_needs(s, off=off, day=day)
            evidence = [f"telegram:{receipt.chat_id}/{receipt.message_id}", f"sha256:{receipt.sha256}"]
            if delivery["status"] == "open":
                closed = dict(delivery, status="closed", evidence=evidence, closed_session=produced_in)
                goal.plan = [closed if item["id"] == delivery["id"] else item for item in goal.plan]
                self.add_journal_row(
                    s,
                    goal.id,
                    "plan",
                    f"Closed {delivery['id']} with the verified Telegram receipt.",
                    actor="harness",
                    session_n=produced_in,
                    evidence=evidence,
                )
            elif delivery.get("evidence") != evidence:
                return "The closed delivery step does not cite the recorded receipt."
            if any(item.get("status") == "open" for item in goal.plan):
                await self.publish_check(s)
                await s.commit()
                return "Delivery confirmed. Other plan steps remain open."
            if await self._outstanding(s, goal_id):
                await self.publish_check(s)
                await s.commit()
                return "Delivery confirmed. A member or owner decision is still outstanding."
            note = "Completed automatically from the owner-authorized Telegram delivery receipt."
            await self._finish_locked(s, goal, row, actor="harness", note=note, summary=note, evidence=evidence)
            return note

    async def _outstanding(self, s: AsyncSession, goal_id: UUID) -> bool:
        """Whether a member task of the goal is still open (or waits in an open session), or a question or request
        of any of its sessions still waits for the owner."""
        roots = select(GoalSession.root_id).where(
            GoalSession.goal_id == goal_id, GoalSession.agent_id == self.agent_id
        )
        # A task that waits in an ended session never starts: only an open session's counts.
        open_sessions = select(GoalSession.id).where(GoalSession.goal_id == goal_id, GoalSession.ended_at.is_(None))
        pending = await s.scalar(
            select(TeamTask.id)
            .outerjoin(Subtask, Subtask.id == TeamTask.run_id)
            .where(
                TeamTask.goal_id == goal_id,
                TeamTask.agent_id == self.agent_id,
                or_(
                    Subtask.status.in_(("pending", "running")),
                    and_(TeamTask.not_started == "waiting", TeamTask.session_id.in_(open_sessions)),
                ),
            )
            .limit(1)
        )
        waiting = await s.scalar(
            select(Intention.id)
            .where(
                Intention.agent_id == self.agent_id,
                Intention.root_id.in_(roots),
                Intention.state == continuation.STATE_AWAITING_OWNER,
            )
            .limit(1)
        )
        proposal = await s.scalar(
            select(IntentionProposal.id)
            .where(
                IntentionProposal.agent_id == self.agent_id,
                IntentionProposal.root_id.in_(roots),
                IntentionProposal.state.not_in(continuation.PROPOSAL_TERMINAL),
            )
            .limit(1)
        )
        return bool(pending or waiting or proposal)

    async def _unconfirmed(self, s: AsyncSession, goal: Goal, receipt: Any) -> str:
        """An ``unknown`` receipt: past its grace period the goal is paused for the owner."""
        now = await s.scalar(select(func.clock_timestamp()))
        if receipt.updated_at < now - timedelta(seconds=max(60, self._settings.tool_timeout) + 60):
            await self._apply(
                s,
                goal,
                ("active",),
                {"state": "paused", "pause_reason": "waiting_for_owner", "next_wake_at": None},
                actor="harness",
                note="Telegram may have accepted the file. Automatic replay is blocked. "
                "Check the destination before deciding whether to confirm or cancel this goal.",
            )
        return "Delivery is unconfirmed. A second send is blocked."

    async def cancel(self, ref: GoalRef, *, actor: str) -> Goal:
        """A draft, active or paused goal to ``cancelled``. With a session open, the driver is also asked to stop
        that session (``pending_request = 'cancel'``). The schedules its sessions made are stopped with the change,
        whether or not the session that made them is still open (``_stop_schedules``)."""
        async with self._locked(ref) as (s, goal, now):
            if goal.state not in LIVE_STATES:
                raise GoalRefused(f"{describe(goal)}: only a draft, active or paused goal can be cancelled")
            session = await self._open_session(s, goal.id)
            request = {"pending_request": "cancel", "pending_request_at": now} if session else _NO_REQUEST
            ended, then = self._ending(goal, "cancelled", actor)
            values = {
                "state": "cancelled",
                "pause_reason": None,
                "next_wake_at": None,
                "finished_at": now,
                **request,
                **ended,
            }
            note = "Cancelled." + (f" Session {session.n} is open: it is to be stopped." if session else "")
            session_n = session.n if session else None
            await self._stop_schedules(s, goal.id, now)
            return await self._apply(
                s, goal, LIVE_STATES, values, actor=actor, note=note, session_n=session_n, then=then
            )

    async def stop_schedules(self, goal_id: UUID, *, at: datetime) -> None:
        """The driver's, for a cancel request (made at ``at``) that finds no open session: what the cancelled session
        made between the cancel and its close is stopped too. Nothing for a goal that is not cancelled."""
        async with self._locked(goal_id) as (s, goal, _now):
            if goal.state == "cancelled":
                await self._stop_schedules(s, goal.id, at)
                await s.commit()

    async def _stop_schedules(self, s: AsyncSession, goal_id: UUID, at: datetime, *, why: str = "cancel") -> None:
        """In the cancel's transaction: cancel the root of every session of the goal that has an open schedule
        container, as the driver cancels an open session's (``continuation.cancel_root``: the schedule is deactivated
        and the open work of the root and of the schedule's fires ends), with the driver's row for each. An open
        session's row names the request (made at ``at``), so the driver, which then ends that session, does not write
        it again."""
        root, container = aliased(Intention), aliased(Intention)
        sessions = (
            await s.execute(
                select(GoalSession.id, GoalSession.n, GoalSession.root_id, root.created_at)
                .join(root, and_(root.agent_id == self.agent_id, root.id == GoalSession.root_id))
                .where(
                    GoalSession.agent_id == self.agent_id,
                    GoalSession.goal_id == goal_id,
                    exists().where(
                        container.agent_id == self.agent_id,
                        container.root_id == root.id,
                        container.wake_policy == intentions.WAKE_CONTAINER,
                        container.state.in_(continuation.OPEN_STATES),
                    ),
                )
                .order_by(root.created_at, root.id)
            )
        ).all()
        if not sessions:
            return
        reason, actor = ENDINGS[why]
        also = [(row.created_at, row.root_id) for row in sessions[1:]]
        try:
            outcome = await continuation.cancel_root(
                s, self.agent_id, sessions[0].root_id, reason=reason, actor=actor, also=also
            )
        except continuation.CancelRefused:
            return  # every schedule ended between the read and the locks
        for row in sessions:
            if row.root_id in outcome.root_ids:
                refs = [f"{ENDING_REF}{row.id}", request_ref(why, at)]
                text = ending_text(why, row.n)
                self.add_journal_row(s, goal_id, "state", text, actor="harness", session_n=row.n, evidence=refs)

    async def stop(self, ref: GoalRef, *, actor: str) -> Goal:
        """Stop now. An active goal is paused (``owner``), as by ``pause``; a paused goal keeps its pause. With a
        session open, the driver is also asked to stop it (``pending_request = 'stop'``). A paused goal with no
        open session has nothing to stop: refused."""
        async with self._locked(ref) as (s, goal, now):
            if goal.state not in ("active", "paused"):
                raise GoalRefused(f"{describe(goal)}: only an active or paused goal can be stopped")
            session = await self._open_session(s, goal.id)
            if goal.state == "paused" and session is None:
                raise GoalRefused(f"{describe(goal)}: no session is open, so there is nothing to stop")
            request = {"pending_request": "stop", "pending_request_at": now} if session else _NO_REQUEST
            if goal.state == "active":
                values = {"state": "paused", "pause_reason": "owner", "next_wake_at": None, **request}
                note = "Paused."
            else:
                values, note = request, "Stop asked."
            if session is not None:
                note += f" Session {session.n} is open: it is to be stopped."
            ended, then = self._ending(goal, "stopped", actor)
            return await self._apply(
                s,
                goal,
                (goal.state,),
                {**values, **ended},
                actor=actor,
                note=note,
                session_n=session.n if session else None,
                then=then,
            )

    async def request_run_now(self, ref: GoalRef, *, actor: str) -> Goal:
        """Ask the driver for a session now (``pending_request = 'run_now'``): an active goal with no open session."""
        _owner_only(actor, "ask for a session now")
        async with self._locked(ref) as (s, goal, now):
            if goal.state != "active":
                raise GoalRefused(f"{describe(goal)}: only an active goal can run a session now")
            session = await self._open_session(s, goal.id)
            if session is not None:
                raise GoalRefused(f"{describe(goal)}: session {session.n} is already running")
            values = {"pending_request": "run_now", "pending_request_at": now}
            return await self._apply(s, goal, ("active",), values, actor=actor, note="Asked for a session now.")

    async def raise_budget(self, ref: GoalRef, *, total: int | None = None, day: int | None = None, actor: str) -> Goal:
        """New total and/or day budget for a draft, active or paused goal, within the table's ranges. A lowered
        total cannot go below what the goal has already spent; a raised one may stay under it (a chain can
        overshoot its goal's total)."""
        _owner_only(actor, "change a goal's budget")
        async with self._locked(ref) as (s, goal, now):
            if goal.state not in LIVE_STATES:
                raise GoalRefused(f"{describe(goal)}: only a draft, active or paused goal's budget can change")
            if total is None and day is None:
                raise GoalRefused("give a new total budget, a new day budget, or both")
            old = _envelope_of(goal)
            new = replace(
                old,
                total_budget=old.total_budget if total is None else total,
                day_budget=old.day_budget if day is None else day,
            )
            try:
                validate(new)
            except EnvelopeError as exc:
                raise GoalRefused(str(exc)) from exc
            if new.total_budget < old.total_budget:  # only a lowered total is checked: a raise moves the right way
                spent = await self._spent(s, goal.id)
                if new.total_budget < spent:
                    raise GoalRefused(
                        f"{describe(goal)}: {spent} tokens are already spent; the total cannot be lowered below that"
                    )
            values = {"total_budget": new.total_budget, "day_budget": new.day_budget}
            note = (
                f"Budget: total {old.total_budget} -> {new.total_budget} tokens, "
                f"day {old.day_budget} -> {new.day_budget} tokens."
            )
            return await self._apply(s, goal, LIVE_STATES, values, actor=actor, note=note)

    async def change_sessions(self, ref: GoalRef, *, changes: Mapping[str, Any], actor: str) -> Goal:
        """New session settings for a draft, active or paused goal (goal pacing, with ``NOUS_GOALS_PACING_ENABLED``
        on): any of ``SESSION_FIELDS``, each within its CHECK's range; ``daily_at_minute`` None makes the goal run as
        often as its limits allow. A value equal to the stored one is not a change, and a call that changes nothing
        is refused. A change of one of the first four makes the goal ``custom``. One owner ``state`` row says each
        change, old to new, in fixed words.

        Only these columns are written, and never the goal's state or its request, so a change never resumes or
        pauses anything. The wake moves only when once a day or its time changes on an active goal with no open
        session: to now, or to the end of the shortest gap after its newest session when that is later, so the driver
        decides again at its next tick (a goal that no longer waits for tomorrow's time is not left waiting for it). A
        session that is open runs on as it started; the driver reads the new values at the next start, under the goal
        row's lock, and the session's close sets the wake. A team's limits (``_TEAM_RANGES``, also with pacing off)
        are the exception: each is read when it is checked, so the open session is held to the new one from then on,
        and a limit lowered below what it has used ends it as a spent one does."""
        _owner_only(actor, "change a goal's session settings")
        tz = pacing.zone(self._settings)
        if tz is None and not (changes and changes.keys() <= _TEAM_RANGES.keys()):
            raise GoalRefused(pacing.CHANGE_OFF)
        unknown = sorted(str(name) for name in changes if name not in SESSION_FIELDS)
        if unknown:
            raise GoalRefused(
                f"not a session setting of a goal: {', '.join(unknown)} (they are {', '.join(SESSION_FIELDS)})"
            )
        if not changes:
            raise GoalRefused("give at least one session setting to change")
        async with self._locked(ref) as (s, goal, now):
            if goal.state not in LIVE_STATES:
                raise GoalRefused(
                    f"{describe(goal)}: only a draft, active or paused goal's session settings can change"
                )
            size = replace(_envelope_of(goal), **{name: changes[name] for name in _SIZE_FIELDS & set(changes)})
            found = problems(size)
            for key, (low, high) in _TEAM_RANGES.items():
                if key in changes:
                    if not goal.team:
                        raise GoalRefused("only a goal with a team has team limits")
                    if type(changes[key]) is not int or not low <= changes[key] <= high:
                        found.append(f"{key} must be a whole number between {low:,} and {high:,}")
            if "stall_limit" in changes and (problem := stall_problem(changes["stall_limit"])):
                found.append(problem)
            if problem := minute_problem(changes.get("daily_at_minute")):
                found.append(problem)
            if found:
                raise GoalRefused("; ".join(found))
            given = [name for name in SESSION_FIELDS if name in changes]
            changed = {name: changes[name] for name in given if getattr(goal, name) != changes[name]}
            if not changed:
                raise GoalRefused(f"{describe(goal)}: nothing would change")
            words = [_session_words(name, getattr(goal, name), value, tz) for name, value in changed.items()]
            values = dict(changed)
            if _SIZE_FIELDS & set(changed):
                values["preset"] = CUSTOM
            if "daily_at_minute" in changed and changed["daily_at_minute"] is None:
                # An earlier day's receipt (a late answer after its day closed) is used, so the one-delivery rule
                # neither refuses every later send nor finishes the goal with that file. The open session's receipt
                # and an unconfirmed one stay.
                from nous.storage.models import TelegramDelivery

                session = await self._open_session(s, goal.id)
                today = session.root_id if session else None
                await s.execute(
                    update(TelegramDelivery)
                    .where(
                        TelegramDelivery.goal_id == goal.id,
                        TelegramDelivery.agent_id == self.agent_id,
                        TelegramDelivery.state != "unknown",
                        *([TelegramDelivery.producer_root_id != today] if today else []),
                    )
                    .values(day_closed=True)
                )
            if "daily_at_minute" in changed and goal.state == "active" and await self._open_session(s, goal.id) is None:
                gap = changed.get("min_interval_seconds", goal.min_interval_seconds)
                values["next_wake_at"] = await self._after_gap(s, goal.id, now, gap)
            return await self._apply(
                s, goal, LIVE_STATES, values, actor=actor, note=f"Session settings: {'; '.join(words)}."
            )

    async def change_sandbox(
        self,
        ref: GoalRef,
        new: GoalSandbox,
        *,
        was: GoalSandbox,
        actor: str,
        proof: str | None = None,
        confirm: bool = False,
    ) -> Goal:
        """What a draft, active or paused goal with a team has of the sandbox. ``was``: what the owner saw; refused when
        it is something else by now, so that what is confirmed is the change that was shown. One owner ``state`` row
        says the change, with ``proof`` in its evidence. A change that lets its commands do more is refused with
        ``SandboxAsks`` unless ``confirm``. A call that changes nothing answers the goal as it is. Nothing else of the
        goal is written."""
        _owner_only(actor, "let a goal use the sandbox")
        async with self._locked(ref) as (s, goal, _now):
            if goal.state not in LIVE_STATES:
                raise GoalRefused(
                    f"{format_short_id(goal.short_id)} is finished; its sandbox can no longer be changed."
                )
            enrolled = getattr(goal, "standing_resources", False)
            if new.on and enrolled and not goal.team and self._settings.goal_resource_mode != "on":
                raise GoalRefused("Enable standing goal access in Limits > Team to allow a solo sandbox worker.")
            if new.on and enrolled and not goal.team and (new.home_open or new.repositories or new.merge):
                raise GoalRefused("A solo sandbox worker can only use the public network.")
            if (why := goal_sandbox.goal_problem(new, team=goal.team or enrolled, mixes=goal.mix_private_web)) is not None:
                raise GoalRefused(why)
            self._not_own_repository(new)
            old = goal_sandbox.effective(self._settings, goal)
            if was != old:
                raise GoalRefused("This goal's sandbox has changed since the page was read. Look at it and try again.")
            if new == old and not (enrolled and not new.on and not goal.standing_sandbox_denied):
                return goal
            # A team goal on standing access only is given a grant of its own here: weighed against what its row holds.
            base = GoalSandbox.of(goal) if new.on and goal.team and not goal.sandbox else old
            asks = goal_sandbox.goal_loosens(
                base, new, tab=getattr(self._settings, goal_sandbox.MAKE_KEY, "off") == "on"
            )
            if asks is not None and not confirm:
                raise SandboxAsks(asks)
            note = goal_sandbox.goal_words(base, new)
            values = new.columns()
            if enrolled:
                values["standing_sandbox_denied"] = not new.on
                if not goal.team:
                    values.update(sandbox=False, sandbox_home=False, sandbox_repositories=[], sandbox_merge=[])
            return await self._apply(s, goal, LIVE_STATES, values, actor=actor, note=note, evidence=_via(proof))

    async def add_made_repository(
        self, goal_id: UUID, full_name: str, *, session_id: UUID, session_n: int
    ) -> tuple[Goal, bool]:
        """A private repository the team of the open team session ``session_id`` reserves (``owner/name``): it is added
        to the goal's repositories, merge list and made list, and the relay makes it at its first use. Every rule is
        asked again under the goal's lock. A goal that uses the sandbox by standing access keeps it so: it is served
        what its team made while standing access lasts (``sandbox.effective``). ``(goal, False)``: it was reserved
        already, and nothing was written."""
        async with self._locked(goal_id) as (s, goal, _now):
            made = list(goal.sandbox_made or [])
            if full_name.lower() in (item.lower() for item in made):
                return goal, False
            open_session = await s.scalar(
                select(GoalSession.id).where(
                    GoalSession.agent_id == self.agent_id,
                    GoalSession.id == session_id,
                    GoalSession.goal_id == goal.id,
                    GoalSession.team.is_(True),
                    GoalSession.ended_at.is_(None),
                )
            )
            if open_session is None:
                raise GoalRefused("this session has ended")
            if (why := goal_sandbox.goal_refusal(self._settings, goal)) is not None:
                raise GoalRefused(f"the team cannot use the sandbox: {why}")
            if goal.sandbox_net == "off":
                raise GoalRefused(goal_sandbox.OFFLINE)
            if not goal_sandbox.may_make(self._settings, goal):
                raise GoalRefused("the owner does not let this goal's team make repositories")
            if len(made) >= goal_sandbox.MADE_MAX:
                raise GoalRefused(f"this goal's team has made {goal_sandbox.MADE_MAX} repositories, the most it may")
            repositories, merge = list(goal.sandbox_repositories or []), list(goal.sandbox_merge or [])
            if len(repositories) >= goal_sandbox.MAX_REPOSITORIES:
                raise GoalRefused("this goal's list of repositories is full")
            self._not_own_repository(GoalSandbox(merge=(full_name,)))
            # Two goals reserving the same name wait for each other here; the relay refuses one it did not make anyway.
            await s.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"made:{self.agent_id}"))))
            listed = await s.execute(
                select(Goal.sandbox_repositories, Goal.sandbox_made).where(Goal.agent_id == self.agent_id)
            )
            if any(str(item).lower() == full_name.lower() for row in listed for items in row for item in items or ()):
                raise GoalRefused(f"{full_name} is already in a goal's list of repositories: give another name")
            values: dict[str, Any] = {
                "sandbox_repositories": [*repositories, full_name],
                "sandbox_merge": [*merge, full_name],
                "sandbox_made": [*made, full_name],
            }
            note = f"The team reserved the private repository {full_name}."
            return await self._apply(s, goal, ("active",), values, actor="chain", note=note, session_n=session_n), True

    def _not_own_repository(self, sandbox: GoalSandbox) -> None:
        """Refused when ``sandbox`` may merge to Nous's own repository, in any spelling."""
        own = {DEFAULT_GITHUB_REPO.lower(), str(self._settings.github_default_repo).lower()}
        if any(item.lower() in own for item in sandbox.merge):
            raise GoalRefused(goal_sandbox.OWN_REPOSITORY)

    async def _after_gap(self, s: AsyncSession, goal_id: UUID, now: datetime, seconds: int) -> datetime:
        """``now``, or the end of a gap of ``seconds`` after the goal's newest session ended when that is later."""
        ended = await s.scalar(
            select(func.max(GoalSession.ended_at)).where(
                GoalSession.agent_id == self.agent_id, GoalSession.goal_id == goal_id
            )
        )
        return now if ended is None else max(now, ended + timedelta(seconds=seconds))

    async def extend_deadline(self, ref: GoalRef, *, days: int, actor: str) -> Goal:
        """``days`` more. A draft's length (``deadline_days``, applied at approval) grows, up to 90 days. An approved
        goal's deadline moves to ``days`` after the later of its deadline and now, and may be at most 90 days from
        now; the length it was approved with is kept."""
        _owner_only(actor, "extend a goal's deadline")
        async with self._locked(ref) as (s, goal, now):
            if goal.state not in LIVE_STATES:
                raise GoalRefused(f"{describe(goal)}: only a draft, active or paused goal's deadline can change")
            if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DEADLINE_DAYS:
                raise GoalRefused(f"the extension must be a whole number of days, 1 to {MAX_DEADLINE_DAYS}")
            values: dict[str, Any]
            if goal.deadline_at is None:
                if goal.deadline_days + days > MAX_DEADLINE_DAYS:
                    raise GoalRefused(
                        f"a goal's deadline is at most {MAX_DEADLINE_DAYS} days; {describe(goal)} has "
                        f"{goal.deadline_days} already"
                    )
                values = {"deadline_days": goal.deadline_days + days}
                note = f"Deadline extended by {days} days (to {goal.deadline_days + days} days from approval)."
            else:
                deadline = max(goal.deadline_at, now) + timedelta(days=days)
                if deadline <= now:
                    raise GoalRefused("the new deadline would not be in the future")
                if deadline > now + timedelta(days=MAX_DEADLINE_DAYS):
                    raise GoalRefused(
                        f"a goal's deadline can be at most {MAX_DEADLINE_DAYS} days from now; "
                        f"{deadline:%Y-%m-%d %H:%M} UTC is further"
                    )
                values = {"deadline_at": deadline}
                if server_work.current(goal) and goal.mode_until and goal.mode_until > now:
                    values["mode_until"] = deadline
                note = f"Deadline extended by {days} days, to {deadline:%Y-%m-%d %H:%M} UTC."
            return await self._apply(s, goal, LIVE_STATES, values, actor=actor, note=note)

    async def add_note(self, ref: GoalRef, text: str, *, actor: str) -> Goal:
        """An ``owner_note`` journal row on a draft, active or paused goal. An active goal with no open session is
        woken now so the next session reads it; a note never resumes a paused goal. Only the owner writes one."""
        _owner_only(actor, "write an owner's note")
        body = text.strip()
        if not body:
            raise GoalRefused("a note needs some text")
        async with self._locked(ref) as (s, goal, now):
            return await self._write_owner_note(s, goal, now, body, actor=actor)

    async def _write_owner_note(self, s, goal, now, body, *, actor, source=None):
        """The caller verified the owner and holds the goal lock. Replays never wake the goal twice."""
        if goal.state not in LIVE_STATES:
            raise GoalRefused(f"{describe(goal)}: a note can only be added to a draft, active or paused goal")
        if source and await s.scalar(select(GoalJournal.id).where(
            GoalJournal.agent_id == self.agent_id, GoalJournal.goal_id == goal.id,
            GoalJournal.kind == "owner_note", GoalJournal.evidence.contains([source]),
        )):
            return goal
        self.add_journal_row(s, goal.id, "owner_note", body, actor=actor, evidence=[source] if source else [])
        if goal.state == "active" and await self._open_session(s, goal.id) is None:
            await self._wake(s, goal.id, now)
        return await self._commit_read(s, goal)

    # ---- the tools a goal may use without asking -----------------------------------------------------------

    async def grant_tool(
        self, ref: GoalRef, tool: str, identity: McpIdentity | None, *, actor: str, proof: str
    ) -> bool:
        """Allow a draft, active or paused goal to use ``tool`` without asking: a ``brain.goal_tool_grants`` row
        (``granted_by`` is ``proof``, the proof the owner's route accepted) and an owner ``state`` journal row, in one
        transaction under the goal row's lock. ``identity`` is an MCP tool's identity as the owner saw it (None for any
        other tool). False, and nothing written, when the tool is granted already with the same identity; an MCP tool
        granted with another identity has that grant revoked and a new one written. Refused past ``GRANTS_MAX``
        grants, and for a tool a goal may never be given (``_grantable``). The goal's wake and request are not
        touched."""
        _owner_only(actor, "change the tools a goal may use")
        _grantable(tool)
        async with self._locked(ref) as (s, goal, now):
            _tools_changeable(goal)
            current = await self._active_grant(s, goal.id, tool)
            if current is not None and grant_identity(current) == identity:
                return False
            if current is None:
                await self._grant_room(s, goal.id)
            else:
                await self._revoke_grant(s, current.id, proof, now)
            self._add_grant(s, goal.id, tool, identity, proof=proof, at=now)
            self.add_journal_row(
                s, goal.id, "state", _allowed_text(tool, identity, replaced=current is not None), actor=actor
            )
            await s.commit()
            return True

    async def revoke_tool(self, ref: GoalRef, tool: str, *, actor: str, proof: str) -> bool:
        """No longer allow a draft, active or paused goal to use ``tool`` without asking: its active grant gets
        ``revoked_by`` (``proof``) and ``revoked_at``, with an owner ``state`` journal row, in one transaction under
        the goal row's lock. False, and nothing written, when the tool has no active grant."""
        _owner_only(actor, "change the tools a goal may use")
        async with self._locked(ref) as (s, goal, now):
            _tools_changeable(goal)
            current = await self._active_grant(s, goal.id, tool)
            if current is None:
                return False
            await self._revoke_grant(s, current.id, proof, now)
            self.add_journal_row(s, goal.id, "state", f"No longer allowed to use {tool} without asking.", actor=actor)
            await s.commit()
            return True

    async def _grant_room(self, s: AsyncSession, goal_id: UUID) -> None:
        count = await s.scalar(
            select(func.count())
            .select_from(GoalToolGrant)
            .where(GoalToolGrant.goal_id == goal_id, GoalToolGrant.revoked_at.is_(None))
        )
        if int(count or 0) >= GRANTS_MAX:
            raise GoalRefused(f"A goal can have at most {GRANTS_MAX} tools. Remove one first.")

    def _add_grant(
        self,
        s: AsyncSession,
        goal_id: UUID,
        tool: str,
        identity: McpIdentity | None,
        *,
        proof: str,
        at: datetime | None = None,
    ) -> None:
        """One grant row in the caller's transaction (``at`` None: the database's time)."""
        row = tool_grant_row(self.agent_id, goal_id, tool, identity, proof)
        if at is not None:
            row.granted_at = at
        s.add(row)

    async def _active_grant(self, s: AsyncSession, goal_id: UUID, tool: str) -> GoalToolGrant | None:
        query = select(GoalToolGrant).where(
            GoalToolGrant.agent_id == self.agent_id,
            GoalToolGrant.goal_id == goal_id,
            GoalToolGrant.tool == tool,
            GoalToolGrant.revoked_at.is_(None),
        )
        return (await s.execute(query)).scalar_one_or_none()

    async def _revoke_grant(self, s: AsyncSession, grant_id: UUID, proof: str, now: datetime) -> None:
        await s.execute(
            update(GoalToolGrant)
            .where(GoalToolGrant.id == grant_id, GoalToolGrant.revoked_at.is_(None))
            .values(revoked_by=proof, revoked_at=now)
            .execution_options(synchronize_session=False)
        )

    async def delay_wake(self, goal_id: UUID, *, seconds: int, seen: datetime | None) -> bool:
        """Move an active goal's next wake to ``seconds`` from now, never earlier than it is, only if it is still
        ``seen``: the wake the caller read before deciding to delay. A wake someone set since (``add_note`` or
        ``resume`` set it to now) is kept, and so is a goal paused or finished meanwhile. A wake already later than
        ``seconds`` from now stays where it is (a failed run-now must not bring the next timer session forward).
        True when the update matched."""
        if seconds < 0:
            raise GoalRefused("a wake can only be delayed, not moved back")
        async with self._db.session() as s:
            at = func.greatest(Goal.next_wake_at, func.clock_timestamp() + timedelta(seconds=seconds))
            changed = await self._wake(s, goal_id, at, if_seen=True, seen=seen)
            await s.commit()
            return changed

    async def append_journal(
        self,
        goal_id: UUID,
        kind: str,
        text: str,
        *,
        actor: str,
        session_n: int | None = None,
        evidence: Iterable[str] = (),
    ) -> GoalJournal:
        """Append one journal row in its own transaction: text clipped to ``JOURNAL_MAX_CHARS``, at most
        ``EVIDENCE_MAX_REFS`` evidence refs of at most ``EVIDENCE_REF_MAX_CHARS`` each. Never under the
        ``harness`` actor: the goal driver writes those rows itself, in its own transactions, and reads some of them
        back (where a run of outcomes restarts, which session's chain it is ending)."""
        if actor == "harness":
            raise GoalRefused("harness rows are written by the goal driver only")
        async with self._db.session() as s:
            owned = await s.scalar(select(Goal.id).where(Goal.id == goal_id, Goal.agent_id == self.agent_id))
            if owned is None:
                raise GoalRefused(f"no goal {goal_id}")
            row = self.add_journal_row(s, goal_id, kind, text, actor=actor, session_n=session_n, evidence=evidence)
            await s.commit()
            return row

    # ---- inside a transaction ------------------------------------------------------------------------------

    async def _find(self, s: AsyncSession, ref: GoalRef, *, lock: bool = False) -> Goal | None:
        key = parse_ref(ref)
        if key is None:
            return None
        match = Goal.id == key if isinstance(key, UUID) else Goal.short_id == key
        query = select(Goal).where(Goal.agent_id == self.agent_id, match)
        if lock:
            query = query.with_for_update()
        return (await s.execute(query)).scalar_one_or_none()

    @asynccontextmanager
    async def _locked(self, ref: GoalRef) -> AsyncIterator[tuple[AsyncSession, Goal, datetime]]:
        """A session holding the goal row ``FOR UPDATE`` until it commits or closes, and the database's clock read
        once after the lock: every time the store writes comes from it, never from this process's clock, so a
        request is never stamped earlier than a session row written before it under the same lock."""
        async with self._db.session() as s:
            goal = await self._find(s, ref, lock=True)
            if goal is None:
                raise GoalRefused(f"no goal {ref}")
            now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
            yield s, goal, now

    async def _apply(
        self,
        s: AsyncSession,
        goal: Goal,
        from_states: tuple[str, ...],
        values: Mapping[str, Any],
        *,
        actor: str,
        note: str,
        session_n: int | None = None,
        evidence: Sequence[str] = (),
        then: Sequence[tuple[str, str, Sequence[str]]] = (),
        created_at: datetime | None = None,
        revised_at: datetime | None = None,
    ) -> Goal:
        """The targeted UPDATE (guarded by ``from_states``) and its ``state`` journal row, committed together; then
        each ``(actor, text, evidence)`` of ``then`` as one more ``state`` row (a change of the goal's mode)."""
        result = await s.execute(
            update(Goal)
            .where(Goal.id == goal.id, Goal.agent_id == self.agent_id, Goal.state.in_(from_states))
            .values(**values, updated_at=revised_at or func.clock_timestamp())
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise GoalRefused(f"{describe(goal)} changed meanwhile; nothing was done")
        self.add_journal_row(
            s, goal.id, "state", note, actor=actor, session_n=session_n, evidence=evidence, created_at=created_at
        )
        for row_actor, text, refs in then:
            self.add_journal_row(s, goal.id, "state", text, actor=row_actor, session_n=session_n, evidence=refs)
        return await self._commit_read(s, goal)

    def _ending(self, goal: Goal, why: str, actor: str) -> tuple[dict[str, Any], list[tuple[str, str, list[str]]]]:
        """The values and the row that end ``goal``'s mode with the change ``why`` (nothing for a contained goal)."""
        if goal.mode == MODE_CONTAINED:
            return {}, []
        return dict(CONTAINED_VALUES), [(actor, goal_commands.ENDED[why], mode_refs("off", why=why))]

    @staticmethod
    def publish_needs(s: AsyncSession, *, off: bool, day: date | None) -> None:
        """What a write's gate relied on (an automatic finish, a done claim, a delivery task), checked again just
        before its commit (``publish_check``): ``off``, the team review was off; ``day``, the day of the PASS of a goal
        that runs every day."""
        s.info["finish_needs"] = (off, day)

    async def publish_check(self, s: AsyncSession) -> None:
        """Before a write of ``publish_needs`` commits, after its last read: the day of its PASS is still today (a fresh
        clock), and a finish made with the review off is not committed once it is on (read after the last await). Raises
        FinishMoved; the caller rolls back, and the next try runs under the rule in force then."""
        needs = s.info.pop("finish_needs", None)
        if needs is None:
            return
        off, day = needs
        if day is not None and pacing.session_day(self._settings, await _db_clock(s)) != day:
            raise FinishMoved("the day of this work is over; its review does not count for another day")
        if off and review_flow.enabled(self._settings):
            raise FinishMoved("the owner switched the team review on meanwhile")

    async def _commit_read(self, s: AsyncSession, goal: Goal) -> Goal:
        """Read ``goal`` back inside the changing transaction (its row lock still held, so the values read are the ones
        committed), then commit, and return it. Nothing is read after the commit, so a read that fails rolls the
        change back with it instead of answering a change that was made with an error."""
        await s.refresh(goal)
        await self.publish_check(s)
        await s.commit()
        sandbox_files.goals_changed()  # F125: its network closes and opens with it
        return goal

    async def _wake(
        self, s: AsyncSession, goal_id: UUID, at: Any, *, if_seen: bool = False, seen: datetime | None = None
    ) -> bool:
        """Set an active goal's next wake to ``at``; with ``if_seen``, only while it is still ``seen``."""
        guard = [Goal.id == goal_id, Goal.agent_id == self.agent_id, Goal.state == "active"]
        if if_seen:
            guard.append(Goal.next_wake_at.is_not_distinct_from(seen))
        result = await s.execute(
            update(Goal)
            .where(*guard)
            .values(next_wake_at=at, updated_at=func.clock_timestamp())
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def _open_session(self, s: AsyncSession, goal_id: UUID) -> GoalSession | None:
        query = select(GoalSession).where(
            GoalSession.agent_id == self.agent_id, GoalSession.goal_id == goal_id, GoalSession.ended_at.is_(None)
        )
        return (await s.execute(query)).scalar_one_or_none()

    async def _spent(self, s: AsyncSession, goal_id: UUID) -> int:
        query = select(func.coalesce(func.sum(GoalSession.spent), 0)).where(
            GoalSession.agent_id == self.agent_id, GoalSession.goal_id == goal_id
        )
        return int((await s.execute(query)).scalar_one())

    def add_journal_row(
        self,
        s: AsyncSession,
        goal_id: UUID,
        kind: str,
        text: str,
        *,
        actor: str,
        session_n: int | None = None,
        evidence: Iterable[str] = (),
        created_at: datetime | None = None,
    ) -> GoalJournal:
        """Append one journal row in the caller's transaction: it is added to ``s`` and neither flushed nor
        committed, so it is written with the caller's other changes or not at all (the goal driver claims a report
        and journals it this way). Same bounds as ``append_journal``. The caller has already scoped ``goal_id``
        to this store's agent: the row is not checked against it. ``created_at``: when what the row records happened
        (a question, an answer or a report the driver journals later), else now. Every reader orders the journal by
        ``seq``; only owner and harness rows are read by time, and those are never given one."""
        if kind not in JOURNAL_KINDS:
            raise ValueError(f"unknown journal kind {kind!r}")
        if actor not in ACTORS:
            raise ValueError(f"unknown actor {actor!r}")
        refs = [clip(str(ref), EVIDENCE_REF_MAX_CHARS) for ref in list(evidence)[:EVIDENCE_MAX_REFS]]
        row = GoalJournal(
            agent_id=self.agent_id,
            goal_id=goal_id,
            session_n=session_n,
            kind=kind,
            actor=actor,
            text=clip(text, JOURNAL_MAX_CHARS),
            evidence=refs,
        )
        if created_at is not None:
            row.created_at = created_at
        s.add(row)
        return row


def moved_row() -> ColumnElement[bool]:
    """A journal row that keeps a step the plan moved out: a ``plan`` row of the chain whose first evidence ref is
    ``moved:<step id>``. Only the plan tool's own code writes that ref: a ref a call sends must pass
    ``evidence.check`` (a subtask, a DAG, a recorded call or a file), and ``goal_note`` writes no evidence."""
    return and_(
        GoalJournal.kind == "plan",
        GoalJournal.actor == "chain",
        func.coalesce(GoalJournal.evidence[0].astext, "").startswith(MOVED_REF),
    )


async def moved_steps(session: AsyncSession, agent_id: str, goal_id: UUID) -> list[list[str]]:
    """The evidence of each journal row that keeps a step the goal's plan moved out (``moved_row``), oldest first:
    ``moved:<step id>`` and the refs that step was closed with."""
    query = (
        select(GoalJournal.evidence)
        .where(GoalJournal.agent_id == agent_id, GoalJournal.goal_id == goal_id, moved_row())
        .order_by(GoalJournal.seq)
    )
    return [[str(ref) for ref in evidence or []] for evidence in (await session.execute(query)).scalars()]
