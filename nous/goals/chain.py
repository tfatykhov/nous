"""F114: what a goal session's chain knows about its goal, and where its reports go.

A goal session's root is its first subtask's intention (``nous.goals.roots``), so a root belongs to a goal exactly
when its source is the ``first_subtask_id`` of a goal session (the key the start writes before the subtask exists,
so the lookup holds before the session's ``root_id`` is written). Two hooks use it, both bound by ``main.py`` only
with ``NOUS_GOALS_ENABLED`` on:

- ``GoalChain.turn_context`` (``ContinuationRunner.set_goal_turns``): a decision turn of such a root gets the goal
  block (``charter.render_goal_block``) and the goal tools (``nous.goals.tools``); any other root gets None;
- ``report_channel`` (``continuation.set_goal_report_channel``): a REPORT of such a root goes to the goal's channel
  (``goal:<id>``), which the driver claims into the journal, instead of the owner's chat.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID
from weakref import WeakValueDictionary

from sqlalchemy import Text, and_, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nous import team_task, worker_options
from nous.api.call_outcome import TelegramDelivery
from nous.api.execution_context import DeliveryRefused, ExecutionContext, OutsideMark
from nous.api.telegram_tools import _MAX_FILE_SIZE
from nous.autonomy import sandbox, sandbox_files, tool_guard
from nous.brain import intentions
from nous.config import owner_sends_on
from nous.goals import charter, default_prompt, evidence, spend
from nous.goals import commands as goal_commands
from nous.goals import team as goal_team
from nous.goals.store import GoalStore, moved_steps
from nous.goals.team import online_runs
from nous.goals.team_work import check_artifact_sources, goal_page
from nous.goals.team_tools import TeamTools, make_team_tools
from nous.goals.tools import Executor, GoalSessionRef, delivery_step_ids, make_goal_tools
from nous.storage.database import Database
from nous.storage.models import Goal, GoalSession, Intention, IntentionArrival, Subtask

if TYPE_CHECKING:
    from nous.goals.grants import GoalToolGrants

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GoalTurn:
    """What a decision turn of a goal session's root is given: the goal block for its prompt, and its extra tools; and
    whether it is a team's, whose decision turns are held to the coordinator's rules (``ExecutionContext.coordinator``).
    """

    block: str
    tools: dict[str, tuple[dict[str, Any], Executor]]
    team: bool = False  # the session was started with a team (its row says so, open or closed)
    # A member of the goal's was given work that goes online (``team.online_runs``). It can be set during the turn.
    outside: OutsideMark = field(default_factory=OutsideMark)
    outside_runs: frozenset[UUID] = frozenset()  # the runs of the goal's tasks whose tools go online
    team_tools: TeamTools | None = None  # whose ``ask_owner`` the runner binds to the turn's claim
    lead_model: str | None = None


def _session_of_root(agent_id: str, root_id: UUID) -> Any:
    """The goal session whose first subtask is the source of the root ``root_id`` (a root: its own root)."""
    root = Intention
    return (
        select(GoalSession)
        .join(
            root,
            and_(
                root.agent_id == agent_id,
                root.id == root_id,
                root.root_id == root.id,
                root.source_kind == intentions.SOURCE_SUBTASK,
                root.source_id == cast(GoalSession.first_subtask_id, Text),
            ),
        )
        .where(GoalSession.agent_id == agent_id)
    )


async def report_channel(session: AsyncSession, agent_id: str, root_id: UUID) -> str | None:
    """``goal:<id>`` when ``root_id`` is the root of a session of that goal, else None. One read, in the caller's
    transaction (``continuation._insert_report_row``)."""
    row = (await session.execute(_session_of_root(agent_id, root_id))).scalar_one_or_none()
    return f"goal:{row.goal_id}" if row is not None else None


class _MarkOfTheTurn(OutsideMark):
    """Sets the mark of the decision turn the root has at that moment."""

    def __init__(self, marks: Mapping[UUID, OutsideMark], root_id: UUID) -> None:
        super().__init__()
        self._marks, self._root_id = marks, root_id

    def set(self) -> None:
        super().set()
        mark = self._marks.get(self._root_id)
        if mark is not None:
            mark.set()


class GoalChain:
    """The goals' side of a decision turn (``turn_context``). ``tool_grants`` is the runner's view of the goals' tool
    grants (F115 per-goal tools, main.py with the flag on), read again for the root at the start of each of its
    decision turns. ``heart`` (main.py passes the app's) reads the censors the goal prompt is matched against; with
    none the loaded goal prompt is used as it is. ``api_client`` is the app's, for the check of a team's tasks."""

    def __init__(
        self,
        database: Database,
        settings: Any,
        store: GoalStore,
        *,
        tool_grants: GoalToolGrants | None = None,
        heart: Any = None,
        api_client: Any = None,
        dispatcher: Any = None,
    ) -> None:
        self._db = database
        self._settings = settings
        self._store = store
        self._api_client = api_client
        self._dispatcher = dispatcher
        self._agent_id = store.agent_id
        self._tool_grants = tool_grants
        self._heart = heart
        # The mark of the decision turn a root has now, for a task that is started beside it (``start_task``).
        self._marks: WeakValueDictionary[UUID, OutsideMark] = WeakValueDictionary()

    async def check_delivery(self, ctx: ExecutionContext, args: dict) -> TelegramDelivery | None:
        """Bind a configured goal to the artifact and producer behind the caller's exact path."""

        async def check():
            async with self._db.session() as s:
                query = (
                    _session_of_root(self._agent_id, ctx.root_intention_id)
                    .join(Goal, and_(Goal.id == GoalSession.goal_id, Goal.agent_id == self._agent_id))
                    .add_columns(Goal, Intention.root_cancelled_at, Intention.root_expired_at)
                )
                record = (await s.execute(query)).one_or_none()
                if record is None:
                    return None
                row, goal, cancelled, expired = record
                if not goal.delivery_rule:
                    return None
                if not owner_sends_on(self._settings):
                    raise DeliveryRefused("Enable background sends to the owner before dispatching this delivery.")
                if (
                    not row.team
                    or row.ended_at
                    or goal.state != "active"
                    or goal.pending_request in ("stop", "cancel")
                    or cancelled
                    or expired
                ):
                    raise DeliveryRefused("The designated team delivery needs an active goal and session.")
                if (
                    ctx.kind != "continuation"
                    or not ctx.coordinator
                    or ctx.team_task is not None
                    or not ctx.claim_token
                ):
                    raise DeliveryRefused("Only the team's current coordinator turn may send the designated file.")
                live = await s.scalar(
                    select(Intention.id).where(
                        Intention.agent_id == self._agent_id,
                        Intention.root_id == ctx.root_intention_id,
                        Intention.id == ctx.intention_id,
                        Intention.claim_token == ctx.claim_token,
                        Intention.state == "deciding",
                    )
                )
                if live is None:
                    raise DeliveryRefused("The coordinator turn's claim is no longer current.")
                rule = goal.delivery_rule
                step_id = rule["step_id"]
                if args.get("step_id") != step_id:
                    raise DeliveryRefused(f"The designated delivery requires step_id {step_id}.")
                chat = str(args.get("chat_id") or self._settings.telegram_chat_id)
                if chat != rule["chat_id"] or args.get("cleanup", False):
                    raise DeliveryRefused("The designated artifact must be retained and sent to the approved chat.")
                plan = {step["id"]: step for step in goal.plan or []}
                state = plan.get(step_id, {}).get("status")
                if state not in ("open", "closed"):
                    raise DeliveryRefused(f"Designated delivery step {step_id} must exist in the plan.")
                for dep in sorted(delivery_step_ids(rule, goal.plan or []) - {step_id}):
                    if plan.get(dep, {}).get("status") != "closed":
                        raise DeliveryRefused(f"Delivery step {step_id} requires closed prerequisite {dep}.")
                try:
                    workspace, parts = team_task._workspace_path(args.get("file_path"), self._settings.workspace_dir)
                    path = "/".join(parts)
                    producer, _ = team_task.artifact_owner(path)
                    if goal.daily_at_minute is not None and producer != ctx.root_intention_id:
                        raise DeliveryRefused("A goal that runs every day sends the file this session made today.")
                    absolute = str(workspace.joinpath(*parts))
                    if args["file_path"] != absolute or "/".join(parts[2:]) != rule["artifact_path"]:
                        raise DeliveryRefused("The file must be the designated artifact at its exact absolute path.")
                    await check_artifact_sources(s, self._agent_id, goal.id, [path])
                except team_task.PathRefused:
                    raise DeliveryRefused("The file must be the designated output of a task of this goal.") from None
                return goal.id, rule, producer, absolute, path, state, goal.daily_at_minute is not None

        identity = await check()
        if identity is None:
            return None
        goal_id, rule, producer, absolute, path, state, recurring = identity

        async def copy(limit, sink=None) -> str:
            return await asyncio.to_thread(team_task.copy_artifact, path, self._settings.workspace_dir, limit, sink)

        async def authorize() -> None:
            if await check() != identity:
                raise DeliveryRefused("The designated delivery changed before sending.")

        digest = await copy(_MAX_FILE_SIZE)
        return TelegramDelivery(
            agent_id=self._agent_id,
            goal_id=goal_id,
            step_id=rule["step_id"],
            path=rule["artifact_path"],
            producer_root_id=producer,
            file_path=absolute,
            chat_id=rule["chat_id"],
            sha256=digest,
            db=self._db,
            copy=copy,
            authorize=authorize,
            replay_only=state == "closed",
            recurring=recurring,
            verify=self._store.check_after_delivery_change,
            video=rule.get("video"),
        )

    async def outward_refusal(self, root_id: UUID, tool_name: str = "") -> str | None:
        """Read the current plan before the session sends mail, a file or a connected-service call ``tool_name``. A
        waiting step holds every such call but those of the owner's connected tools that only read."""
        async with self._db.session() as s:
            query = _session_of_root(self._agent_id, root_id).join(Goal, Goal.id == GoalSession.goal_id)
            record = (
                await s.execute(
                    query.where(GoalSession.team.is_(True)).with_only_columns(GoalSession.ended_at, Goal.plan)
                )
            ).one_or_none()
        if record is None:
            return None
        if record.ended_at is not None:
            return "This team session has ended; nothing was sent."
        if tool_name and tool_name in self._settings.team_read_only_tools:
            return None
        steps = {step["id"]: step for step in record.plan or []}
        for step in steps.values():
            if step.get("status") == "open":
                for dep in step.get("waits_for", []):
                    if steps.get(dep, {}).get("status") != "closed":
                        return f"Plan step {step['id']} waits for {dep} to close; nothing was sent."
        return None

    async def turn_context(self, root_id: UUID) -> GoalTurn | None:
        """None unless ``root_id`` is a goal session's root. Else the goal block, built from the goal, its plan, its
        journal tail, its spend and the evidence the session's lineage can cite, as read now; and the goal tools,
        bound to that session. A goal session's root has its tool grants read again before the turn is offered its
        tools (a failed read is logged and leaves the view empty; the turn runs)."""
        started = time.monotonic()
        async with self._db.session() as s:
            row = (await s.execute(_session_of_root(self._agent_id, root_id))).scalar_one_or_none()
            if row is None:
                return None
            goal = (
                await s.execute(select(Goal).where(Goal.id == row.goal_id, Goal.agent_id == self._agent_id))
            ).scalar_one()
            total, today = await spend.goal_spent(s, self._agent_id, goal.id)
            moved = len(await moved_steps(s, self._agent_id, goal.id))
            ref = GoalSessionRef(
                goal_id=goal.id,
                session_id=row.id,
                session_n=row.n,
                root_id=root_id,
                started_at=row.started_at,
                team=row.team,
                may_request_team=row.ended_at is None and goal_team.can_form(goal, self._settings),
                may_make_repository=row.team
                and row.ended_at is None
                and len(goal.sandbox_made or []) < sandbox.MADE_MAX
                and sandbox.may_make(self._settings, goal)
                and sandbox.goal_refusal(self._settings, goal) is None
                and await asyncio.to_thread(lambda: sandbox_files.relay_login(sandbox_files.read_parts())) is not None,
            )
            scope = evidence.Scope(
                agent_id=self._agent_id,
                root_id=root_id,
                started_at=row.started_at,
                workspace_dir=str(getattr(self._settings, "workspace_dir", "")),
                team=row.team,
            )
            refs = await evidence.citeable(s, scope, limit=charter.REFS_SHOWN)
            ended = row.ended_at is not None
            arrival_n = 0
            lead_model = None
            page = await goal_page(
                s, self._agent_id, goal.id, shared=getattr(self._settings, "team_online_shared_mode", "off") == "on",
            ) if row.team else ""
            if row.team and not ended:
                from nous.goals.team_tools import _budgets, review_reserve
                from nous.goals.team_work import tasks_of

                views = await tasks_of(s, self._agent_id, row.id)
                session_left, goal_left, today_left = await _budgets(s, row, goal, views)
                page += (
                    f"\nTokens left for the team: session {max(0, session_left):,}, today {max(0, today_left):,}, "
                    f"total {max(0, goal_left):,}. Keep {review_reserve(self._settings, goal):,} for review."
                )
                if not views and row.n > 1:
                    from nous.goals.team_work import planned_work

                    page += await planned_work(s, row)
            if row.team:  # the number this turn's arrival gets: the same on every try of it
                lead_model = await s.scalar(
                    select(Subtask.model).where(
                        Subtask.agent_id == self._agent_id, Subtask.id == row.first_subtask_id
                    )
                )
                last = select(func.max(IntentionArrival.n)).where(IntentionArrival.root_id == root_id)
                arrival_n = int(await s.scalar(last) or 0) + 1
            # Before the rows are read: a start they do not show yet finds the mark when it commits.
            outside = self._marks[root_id] = OutsideMark()
            outside_runs = await online_runs(s, self._agent_id, goal.id) if row.team else frozenset()
            if outside_runs:
                outside.set()
            now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        tools = None
        if self._tool_grants is not None:
            await self._tool_grants.refresh_root(root_id)
            tools = await self._tool_lines(goal.id, root_id, team=row.team)
        # The directory is walked after the transaction and off the event loop: nothing in it is a database row.
        refs += await asyncio.to_thread(evidence.files, scope)
        journal = await self._store.journal_tail(goal.id)
        until = goal_commands.charter_until(goal, now=now, settings=self._settings)
        owner_sends = tool_guard.owner_send_tools(self._settings, "continuation", None)

        def render(prompt: str | None) -> charter.Rendered:
            return charter.goal_block(
                goal,
                plan=list(goal.plan or []),
                journal_rows=journal,
                spent=total,
                day_spent=today,
                session_n=ref.session_n,
                session_ended=ended,
                citeable=refs,
                root_dir=scope.root_dir,
                moved=moved,
                tools=tools,
                commands_until=until,
                goal_prompt=prompt,
                owner_sends=owner_sends,
                team=row.team,
            )

        block = await self._goal_block(goal.id, render) + page
        if not ended and not row.team and team_task.box_ready() and worker_options.usable(self._settings):
            if sandbox.goal_refusal(self._settings, goal) is None:
                block += (
                    '\nYou may spawn a dedicated sandbox worker with spawn_task(only_tools=["set:box"]). '
                    "Give it a self-contained brief suitable for the public internet. It can run shell commands, "
                    "select an approved service relay, and return kept files."
                )
        if goal.targets:
            from nous.goals.assistance import Target

            block += "\nApproved destinations for this goal only. " + ". ".join(Target(**t).line() for t in goal.targets)
        if row.team and goal.delivery_rule:
            rule = goal.delivery_rule
            block += (
                f"\nOwner-designated Telegram delivery: step {rule['step_id']}, after "
                f"{', '.join(rule['required_steps']) or 'no owner-selected prerequisites'} and all plan prerequisites. "
                f"Use send_file with step_id={rule['step_id']}, the default chat (omit chat_id) and the absolute path "
                f"to {rule['artifact_path']} beneath the producing session's intentions/<root>/ folder. "
                "Retain the file. For this goal the confirmed Telegram receipt closes the delivery step "
                "and the harness finishes the goal once all remaining work is settled."
            )
        team_tools = None
        if row.team and self._heart is not None:
            team_tools = TeamTools(
                self._db,
                self._settings,
                self._heart,
                self._store,
                ref,
                arrival_n=arrival_n,
                # Counted from here, before the turn starts: never later than its real end.
                deadline=started + float(self._settings.continuation_turn_timeout_seconds),
                client=self._api_client,
                outside=outside,
            )
            from nous.goals.assistance import INSTRUCTIONS

            team_tools.dispatcher = self._dispatcher
            block += "\n" + INSTRUCTIONS
        tools_of_turn = make_goal_tools(
            self._db, self._settings, self._store, ref, tool_grants=self._tool_grants, client=self._api_client,
            correct=team_tools.correct if team_tools else None,
        )
        if team_tools is not None:
            tools_of_turn |= make_team_tools(team_tools)
            if not ended:
                block += await team_tools.start_ready()
        return GoalTurn(
            block=block,
            tools=tools_of_turn,
            team=row.team,
            outside=outside,
            outside_runs=outside_runs,
            team_tools=team_tools,
            lead_model=lead_model,
        )

    async def start_task(self, root_id: UUID, intention_id: UUID, arguments: Mapping[str, Any]) -> tuple[str, bool]:
        """Start the task of a team's session the owner was asked about (``TeamTools.start_asked``), below the intention
        that asked: what came of it, and whether it was started. A turn of the root that runs meanwhile is marked as by
        an assignment of its own."""
        async with self._db.session() as s:
            row = (await s.execute(_session_of_root(self._agent_id, root_id))).scalar_one_or_none()
        if row is None or not row.team or self._heart is None:
            return "Error: there is no session of a team to start it in. Nothing was started.", False
        ref = GoalSessionRef(row.goal_id, row.id, row.n, root_id, row.started_at, team=True)
        tools = TeamTools(
            self._db,
            self._settings,
            self._heart,
            self._store,
            ref,
            arrival_n=0,
            deadline=time.monotonic(),
            outside=_MarkOfTheTurn(self._marks, root_id),
            parent=intention_id,
        )
        tools.dispatcher = self._dispatcher
        if "help" in arguments:
            from nous.goals.assistance import authorized_start

            tools._deadline = time.monotonic() + float(self._settings.tool_timeout)
            tools._client = self._api_client
            tools.grant_view = self._tool_grants
        from nous.observability.model_calls import goal_scope

        async with goal_scope(root_id):
            if "help" in arguments:
                return await authorized_start(tools, arguments)
            return await tools.start_asked(arguments)

    async def _goal_block(self, goal_id: UUID, render: Callable[[str | None], charter.Rendered]) -> str:
        """This turn's goal block, from ``render`` with the first of ``default_prompt.rungs`` (the loaded text, the
        built-in text, none) whose block carries a goal prompt that the pattern of no censor that refuses matches
        (``default_prompt.refused``, the keyword match on the goal prompt alone), read without side effects. The
        choice is made from the goal prompt each block carries (``charter.Rendered``), never from the one it asked
        for: a block falls back to the built-in text, or none, when the text it was given does not fit. The turn's
        prompt then goes through the censor check every turn does; a refusal there (the semantic match, or a pattern
        that spans other text) is the turn's own. Neither read raises: a failed one gives the built-in text, or keeps
        the text."""
        prompts = default_prompt.rungs(await default_prompt.load(self._db, self._agent_id))
        built = render(prompts[0])
        if self._heart is None or built.goal_prompt is None:
            return built.text
        patterns = await default_prompt.refusing_patterns(self._heart)
        set_aside = False
        while built.goal_prompt is not None and default_prompt.refused(built.goal_prompt, patterns):
            set_aside = True
            built = render(prompts[prompts.index(built.goal_prompt) + 1])
        if set_aside:
            kind = "the built-in text" if built.goal_prompt is not None else "no goal prompt"
            logger.warning("Goal %s: a censor matches the goal prompt; the follow-up turn gets %s", goal_id, kind)
        return built.text

    async def _tool_lines(self, goal_id: UUID, root_id: UUID, *, team: bool) -> list[Any]:
        """F115 per-goal tools: what the turn is told of the goal's grants, each available when the runner would
        offer it to a decision turn of ``root_id`` (``grants.decide``, then the guard and the MCP floor). For a team
        each that its coordinator or a member can use (``charter.TEAM_TOOLS_RULE`` says which)."""
        from nous.api.execution_context import ExecutionContext
        from nous.api.tool_policy import TEAM_NOBODY, team_use
        from nous.brain.intentions import AUTHORITY_INTERNAL
        from nous.goals.grants import decide, offered_now, session_tool_lines

        view = self._tool_grants
        assert view is not None
        ctx = ExecutionContext(
            kind="continuation", authority=AUTHORITY_INTERNAL, intention_id=root_id, root_intention_id=root_id
        )
        grants = await self._store.tool_grants(goal_id, include_standing=True)

        def lifted(tool: str) -> bool:
            return decide(view, ctx, tool).lifted and not (team and team_use(tool) == TEAM_NOBODY)

        return session_tool_lines(grants, lambda grant: offered_now(grant.tool, lifted=lifted(grant.tool)))
