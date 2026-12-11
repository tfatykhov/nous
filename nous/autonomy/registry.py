"""F115: the limits of background work the owner may change on the dashboard.

Each entry names a ``Settings`` field that every reader looks up when it uses the value, so a change set in place on
the shared ``Settings`` is what the next use resolves, with no restart. The range is the hard bound of an owner's
value; the host may set a lower ceiling per key in ``NOUS_AUTONOMY_CEILINGS`` (``key=value`` entries separated by
commas). A value the host set in the environment is never range-checked here: with no stored value the setting stays
what the host started with.

``ENTRIES`` are the owner's settings of other kinds than a number (``Entry``): a ``switch``, a ``list``, a ``choice``
(a list picked from known values), ``sets`` (names to lists) or ``roles`` (a skill's id to its approved version). Each
is set on the shared ``Settings`` as its private attribute ``_<key>``, so no environment variable sets one, and its
default holds while the store is off, not loaded, or holds no valid value.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from nous import worker_options
from nous.autonomy import sandbox
from nous.autonomy.tool_labels import tool_label

logger = logging.getLogger(__name__)

__all__ = [
    "ASKING",
    "ENTRIES",
    "LIMITS",
    "MAX_ADDRESSES",
    "NEVER_REGISTER",
    "RUNTIME_CONFIG_KEYS",
    "SANDBOX",
    "SETTINGS",
    "TEAM",
    "Entry",
    "Limit",
    "Setting",
    "by_key",
    "ceiling_problem",
    "cross_problem",
    "entry_by_key",
    "parse_ceilings",
    "range_problem",
    "setting_by_key",
    "whole_number",
]


@dataclass(frozen=True)
class Limit:
    """One limit: the ``Settings`` field it sets (``key``), its words on the screen (``label``, ``unit``, and
    ``description``, one plain sentence of what it limits), its hard range and when a change takes effect
    (``applies``)."""

    key: str
    label: str
    unit: str
    low: int
    high: int
    description: str
    applies: str


# F111: the owner's switch for the promise watcher's wake-ups (an entry below; the limit of them is in LIMITS).
_WAKE_LABEL = "Act on overdue promises"
# A chain: a background task, what Nous decides when it finishes, and the follow-up tasks that decision starts.
_CHAIN = "A chain is a background task, what Nous decides when it finishes, and the follow-up tasks it starts."
_CHAIN_NOW = "At once. A chain that is already running and is above the new value stops at its next step."
# Of the two limits of goals that may run any command: the switch is the server's (NOUS_GOAL_COMMANDS_ENABLED).
_COMMANDS_ON = "It matters only while the server allows running any command."
_STOPS = "Nous then stops the chain and reports to you."
_NEW_TEAMS = "At once, for goals made after the change. A goal keeps the values it was made with."

LIMITS: tuple[Limit, ...] = (
    Limit(
        "max_turns",
        "Rounds of tool use per turn",
        "rounds",
        5,
        1000,
        "How many rounds of tool calls one turn may take before Nous must answer, in chat and in background work "
        "alike.",
        "From the next turn.",
    ),
    Limit(
        "subtask_tool_call_limit",
        "Tool calls per background task",
        "tool calls",
        1,
        200,
        "How many tool calls one run of a background task may make: a spawned task, a workflow step, a scheduled "
        "task, a companion action, or one decision in a chain. Heartbeat triage, heartbeat checks and their callbacks "
        "and workflow summaries are not limited by it.",
        "From the next task that starts.",
    ),
    Limit(
        "continuation_max_turns_per_root",
        "Decisions per chain",
        "decisions",
        1,
        20,
        f"{_CHAIN} This is how many times Nous may decide what to do next in one chain. {_STOPS}",
        _CHAIN_NOW,
    ),
    Limit(
        "continuation_max_spawns_per_root",
        "Follow-up tasks per chain",
        "tasks",
        1,
        30,
        f"How many follow-up tasks one chain may start in all. {_STOPS}",
        _CHAIN_NOW,
    ),
    Limit(
        "continuation_max_depth",
        "Levels of follow-up per chain",
        "levels",
        1,
        6,
        f"How deep a chain may go: a task that starts a task that starts a task is three levels. {_STOPS}",
        _CHAIN_NOW,
    ),
    Limit(
        "continuation_max_tokens_per_root",
        "Tokens per chain",
        "tokens",
        10_000,
        3_000_000,
        f"How many model tokens one chain may spend in all, its tasks and its decisions together. {_STOPS}",
        _CHAIN_NOW,
    ),
    Limit(
        "continuation_stall_limit",
        "Decisions in a row without progress",
        "decisions",
        1,
        5,
        f"How many decisions in a row of one chain may report no progress. {_STOPS}",
        _CHAIN_NOW,
    ),
    Limit(
        "intention_root_ttl_hours",
        "Lifetime of a chain",
        "hours",
        1,
        168,
        "How long a chain may run, counted from its first task, before it ends.",
        "For chains that start after the change. A running chain keeps the end it was given, and a task it starts "
        "after the change ends no later than the new value after its start.",
    ),
    Limit(
        "intention_proposal_ttl_hours",
        "Time to answer a question or proposal",
        "hours",
        1,
        72,
        "How long a question Nous asks you, or an action it proposes, waits for your answer before it lapses.",
        "For proposals made after the change: a proposal already waiting keeps its deadline. A proposal you "
        "approved that has not run yet is still run only if you approved it within the new value. A question already "
        "waiting is judged by the new value at once: lowering it can close the question, and raising it can reopen "
        "one that had lapsed.",
    ),
    Limit(
        "subtask_default_timeout",
        "Time limit of a spawned task that names none",
        "seconds",
        60,
        6000,
        "How long a task spawned to run in the background, a scheduled task or the first task of a goal session may "
        "run when it gives no time limit of its own. A task the turn waits for has its own, shorter default.",
        "For tasks and schedules created after the change. A task or schedule already made keeps the time limit it "
        "was given.",
    ),
    Limit(
        "subtask_max_timeout",
        "Longest time limit of a spawned task",
        "seconds",
        60,
        10_000,
        "The longest a spawned task or the first task of a goal session may run, whatever time limit it asks for. A "
        "tool call left unfinished is not marked unknown before this limit plus 10 minutes have passed.",
        "When a task starts: a spawned task or the first task of a goal session that is still waiting runs no longer "
        "than the new value. A running task keeps the time limit it started with, and a raised value never lengthens "
        "a task already made. A workflow step, a scheduled task and a companion action keep their own time limit.",
    ),
    Limit(
        "goal_commands_max_goals",
        "Goals that may run any command at a time",
        "goals",
        1,
        20,
        f"How many goals may be allowed to run any command at the same time, paused ones included. {_COMMANDS_ON}",
        "At once, for the next goal you approve or allow. Lowering it ends no goal: one already allowed runs on to its "
        "end, and no other is allowed until enough have ended.",
    ),
    Limit(
        "goal_commands_max_hours",
        "Longest time a goal may run any command",
        "hours",
        1,
        2160,
        "The most hours you can allow a goal to run any command, from its approval or from when you allow it, and "
        f"never past its deadline. {_COMMANDS_ON}",
        "At once, for the next goal you create, allow or approve: a draft's hours are cut to it when you approve the "
        "draft. Lowering it ends no goal: one already allowed keeps its end until Nous next restarts. An end that is "
        "then further away than the new value is moved to it.",
    ),
    Limit(
        "brief_checks_per_day",
        "Checks of team briefs a day",
        "checks",
        1,
        1000,
        "How many requests the check of the briefs of members that can go online may make in one UTC day. At the limit "
        "no such member is started until the next day.",
        "At once, for the next check.",
    ),
    Limit(
        "promise_wake_max_per_day",
        "Promise wake-ups a day",
        "wake-ups",
        0,
        20,
        f'How many overdue promises a day Nous may start work on by itself, while "{_WAKE_LABEL}" is on. Past the '
        "limit an overdue promise is only reported to you.",
        "At once, for the next overdue promise. The day is counted in UTC.",
    ),
    Limit(
        "team_size_default",
        "Members of a team",
        "members",
        1,
        6,
        "Starting value for new goals with a team. How many members a team has, and how many of its tasks "
        "can be open at once.",
        _NEW_TEAMS,
    ),
    Limit(
        "team_tasks_default",
        "Tasks in one session of a team",
        "tasks",
        1,
        24,
        "Starting value for new goals with a team. How many tasks a team's coordinator can give out in one "
        "session, the ones that were not started included.",
        _NEW_TEAMS,
    ),
    Limit(
        "team_rounds_default",
        "Planning rounds in one session of a team",
        "rounds",
        2,
        40,
        "Starting value for new goals with a team. How many times a team's coordinator can decide what comes "
        "next in one session.",
        _NEW_TEAMS,
    ),
    Limit(
        "team_session_budget_default",
        "Tokens in one session of a team",
        "tokens",
        100_000,
        5_000_000,
        "Starting value for new goals with a team. New input (with what is written to the prompt cache) and output "
        "of the coordinator and the members together in one session. What is read from the cache is not counted.",
        _NEW_TEAMS,
    ),
    Limit(
        "team_task_cap_default",
        "Tokens of one task of a team",
        "tokens",
        20_000,
        500_000,
        "Starting value for new goals with a team. New input (with cache writes) and output of one member's task. At the limit "
        "it is asked for its report.",
        _NEW_TEAMS,
    ),
    Limit(
        "goal_attachment_max_mb",
        "Size of one file attached to a goal",
        "MB",
        1,
        32,
        "How large one image or file you attach to a goal may be.",
        "From the next file attached.",
    ),
    Limit(
        "goal_attachments_total_mb",
        "Size of all files of one goal",
        "MB",
        1,
        200,
        "How much the files attached to one goal may hold together. Files already attached stay.",
        "From the next file attached.",
    ),
)


# The card of the screen an entry is on.
ASKING = "asking"
TEAM = "team"
SANDBOX = "sandbox"


@dataclass(frozen=True)
class Entry:
    """One setting of another kind than a number: its key, its words on the screen, its ``kind`` (``switch`` with its
    ``values``, ``list``, ``choice``, ``sets``, ``roles`` or ``types``), the value it has when the owner set none
    (``default``), when a change takes effect, why a value cannot be saved (``check``, else None), and the sentence the
    owner confirms when a change loosens a protection (``loosens(old, new)``, else None). A list and a choice are saved
    as a JSON list and set as a tuple; sets, roles and types are saved as a JSON object.

    ``card`` is the card of the screen it is on. ``choices(settings)`` are the values a choice may hold when it is
    saved, or the words of a switch whose values are not fixed. ``stored(session, settings, old, new)`` is a check
    against the database and the other settings when it is saved. ``salvage(value)`` are the parts of a saved value
    that may stand now, and the others by name with why not."""

    key: str
    label: str
    description: str
    kind: str
    default: Any
    applies: str
    check: Callable[[Any], str | None]
    loosens: Callable[[Any, Any], str | None]
    values: tuple[str, ...] = ()
    card: str = ASKING
    choices: Callable[[Any], Mapping[str, str]] | None = None
    stored: Callable[[Any, Any, Any, Any], Awaitable[str | None]] | None = None
    salvage: Callable[[Any], tuple[Any, dict[str, str]]] | None = None


MAX_ADDRESSES = 10
_ADDRESS = re.compile(
    r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
_OWNER_SENDS_LABEL = "Send files and mail to me without asking"


_REQUEST_CHECKS_LABEL = "Check that a request can run before asking me"
_SWITCH = ("off", "on")


def _wake_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_WAKE_LABEL} must be on or off."


def _wake_loosens(old: Any, new: Any) -> str | None:
    if old == new or new != "on":
        return None
    return (
        "When a promise Nous made is overdue, Nous may then start background work on it by itself, up to the "
        "wake-ups a day you set. Anything that would send or change something outside still asks you."
    )


def _sends_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_OWNER_SENDS_LABEL} must be on or off."


def _checks_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_REQUEST_CHECKS_LABEL} must be on or off."


_JUDGE_REPORTS_LABEL = "Tell me when the outside judge finds a task's report not backed"
_JUDGE_DECISIONS_LABEL = "Grade decisions by the outside judge in calibration"


def _judge_reports_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_JUDGE_REPORTS_LABEL} must be on or off."


def _judge_decisions_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_JUDGE_DECISIONS_LABEL} must be on or off."


def _checks_loosens(old: Any, new: Any) -> str | None:
    return None  # the owner is asked the same things either way: nothing runs that they did not approve


def _judge_reports_loosens(old: Any, new: Any) -> str | None:
    if old != new and new == "off":
        return "A goal with a team may then finish on a member's report the outside judge finds not backed."
    return None


def _sends_loosens(old: Any, new: Any) -> str | None:
    if old == new or new != "on":
        return None
    return "Background work may then send files to your chat and mail to your own addresses without asking you first."


def _addresses_problem(value: Any) -> str | None:
    """Each address is compared as it is stored, so only the one form is accepted: lowercase, with no spaces."""
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        return "My addresses must be a list of addresses."
    if len(value) > MAX_ADDRESSES:
        return f"My addresses can hold at most {MAX_ADDRESSES} addresses."
    if not all(len(item) <= 254 and _ADDRESS.fullmatch(item) for item in value):
        return "Each entry of My addresses must be one email address, such as name@example.com."
    if len(set(value)) != len(value):
        return "That address is already in the list."
    return None


def _addresses_loosens(old: Any, new: Any) -> str | None:
    added = [item for item in new if item not in old]
    if not added:
        return None
    return (
        f"Background work may then send mail to {', '.join(added)} without asking you first, while "
        f'"{_OWNER_SENDS_LABEL}" is on.'
    )


_WORKER_OPTIONS_LABEL = "Give each task a role, a model and its own tools"
_NEW_TASKS = "At once, for tasks made after the change. A task already made keeps what it was given."


def _options_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_WORKER_OPTIONS_LABEL} must be on or off."


def _loosens_nothing(old: Any, new: Any) -> str | None:
    return None  # a task with none of them has every tool its turn has today: these only narrow


def _roles_loosen(old: Any, new: Any) -> str | None:
    changed = [skill_id for skill_id, version in new.items() if old.get(skill_id) != version]
    if not changed:
        return None
    what = "this skill as its role" if len(changed) == 1 else f"one of these {len(changed)} skills as its role"
    return f"A task may then be given {what}: the version you approve becomes its instructions."


async def _roles_stored(session: Any, settings: Any, old: Any, new: Any) -> str | None:
    from nous.autonomy.team import roles_stored_problem

    return await roles_stored_problem(session, settings.agent_id, old, new)


async def _types_stored(session: Any, settings: Any, old: Any, new: Any) -> str | None:
    from nous.autonomy.team import types_stored_problem

    return await types_stored_problem(session, settings, old, new)


_COORDINATOR_LABEL = "Use a coordinator and a team for goals"
_CHECK_LABEL = "Before a member that can go online gets its task"
_CHECK_MODEL_LABEL = "Model of the check"
_CHECK_VALUES = ("refuse", "check", "skip")


def _coordinator_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_COORDINATOR_LABEL} must be on or off."


def _coordinator_loosens(old: Any, new: Any) -> str | None:
    if old == new or new != "on":
        return None
    return "A goal may then be worked on by several members at the same time, within its budget, without asking you."


def _formation_problem(value: Any) -> str | None:
    return None if value in _SWITCH else "Automatic team formation must be on or off."


def _formation_loosens(old: Any, new: Any) -> str | None:
    if old != new and new == "on":
        return "Nous may give an eligible solo goal a team at its next session, within the goal's existing budget."
    return None


_AUTO_FINISH_LABEL = "Finish a team's goal when a check confirms it is done"


def _auto_finish_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_AUTO_FINISH_LABEL} must be on or off."


def _auto_finish_loosens(old: Any, new: Any) -> str | None:
    if old != new and new == "on":
        return "A goal with a team may then finish without your confirmation when the check confirms its done-when."
    return None


_MAKE_LABEL = "Let teams make repositories"


def _make_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_MAKE_LABEL} must be on or off."


def _make_loosens(old: Any, new: Any) -> str | None:
    if old != new and new == "on":
        return f"For each goal that says nothing of its own: {sandbox.MAKE_SENTENCE}"
    return None


def _resource_problem(value: Any) -> str | None:
    return None if value in _SWITCH else "Goal resource access must be on or off."


def _resource_loosens(old: Any, new: Any) -> str | None:
    if old != new and new == "on":
        return (
            "Owner requests on Telegram may start goals. Enrolled goals may use enabled sandbox relays and "
            "background tools, including tools that send data or change external services."
        )
    return None


def _check_problem(value: Any) -> str | None:
    return None if value in _CHECK_VALUES else f"{_CHECK_LABEL} must be one of the three choices."


def _check_loosens(old: Any, new: Any) -> str | None:
    if old == new or new != "skip":
        return None
    return "What the coordinator writes in a brief may then go online unchecked."


def _check_model_problem(value: Any) -> str | None:
    ok = isinstance(value, str) and value.startswith("claude-") and len(value) <= 80
    return None if ok else f"{_CHECK_MODEL_LABEL} must be a Claude model."


_SHARED_OUT_LABEL = "Let online members share a folder"
_READ_ONLY_LABEL = "Connected tools that only read"


def _shared_out_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_SHARED_OUT_LABEL} must be on or off."


def _shared_out_loosens(old: Any, new: Any) -> str | None:
    if old != new and new == "on":
        return (
            "A member that can go online may then write files in a folder of its session that the other online members "
            "of the session read, and the coordinator may give them as input files to tasks that go online."
        )
    return None


def _read_only_loosens(old: Any, new: Any) -> str | None:
    added = [name for name in new if name not in old]
    if not added:
        return None
    return f"A call of {', '.join(added)} then goes ahead while a plan step waits, as it is a read."


def _new_in(new: Any, old: Any, fold: Any = str) -> list[str]:
    """The entries of ``new`` that ``old`` does not hold, compared as ``fold`` makes them."""
    had = {fold(item) for item in old}
    return [item for item in new if fold(item) not in had]


def _private_skills_loosen(old: Any, new: Any) -> str | None:
    opened = _new_in(old, new, str.casefold)
    if not opened:
        return None
    return f"Members may then read {', '.join(opened)}, and a member that can go online may carry its text there."


def _public_facts_loosen(old: Any, new: Any) -> str | None:
    added = _new_in(new, old, str.casefold)
    if not added:
        return None
    return f"A brief that names {', '.join(added)} may then go online without the check stopping it."


def _folders_loosen(old: Any, new: Any) -> str | None:
    added = [
        "every folder that is not closed" if item == worker_options.ALL_FOLDERS else item for item in _new_in(new, old)
    ]
    if not added:
        return None
    return f"The files under {', '.join(added)} may then be given to members that can go online, and so reach the web."


async def _folders_stored(_session: Any, settings: Any, old: Any, new: Any) -> str | None:
    for folder in _new_in(new, old):
        if (closed := worker_options.closed_under(folder.split("/"), settings.team_closed_folders)) is not None:
            return f"{folder} cannot be listed: it is under {closed}, a folder closed to members that go online."
    return None


def _closed_folders_loosen(old: Any, new: Any) -> str | None:
    opened = _new_in(old, new, str.casefold)
    if not opened:
        return None
    return f"Members that can go online may then be given and read the files under {', '.join(opened)}, if listed."


_FILE_MODEL_LABEL = "Model that reads files"


def _file_model_problem(value: Any) -> str | None:
    ok = isinstance(value, str) and value.startswith("claude-") and len(value) <= 80
    return None if ok else f"{_FILE_MODEL_LABEL} must be a Claude model."


def _claude_models(settings: Any) -> dict[str, str]:
    return {name: note for name, note in worker_options.model_choices(settings).items() if name.startswith("claude-")}


ENTRIES: tuple[Entry, ...] = (
    Entry(
        "owner_sends_mode",
        _OWNER_SENDS_LABEL,
        "Background work sends a file from its workspace to your chat, or mail to your own addresses, without a "
        "proposal to approve. Anything to anyone else still asks.",
        "switch",
        "off",
        "At once, for the next call.",
        _sends_problem,
        _sends_loosens,
        values=_SWITCH,
    ),
    Entry(
        "owner_addresses",
        "My addresses",
        "The only addresses background work may mail without asking. With none, mail still asks.",
        "list",
        (),
        "At once, for the next call.",
        _addresses_problem,
        _addresses_loosens,
    ),
    Entry(
        "request_checks_mode",
        _REQUEST_CHECKS_LABEL,
        "A proposed call that could not run goes back to Nous instead of to you: an argument the tool does not take, a "
        "time it cannot read, a file that is not there. A proposed schedule also says what its runs may do.",
        "switch",
        "off",
        "At once, for the next proposal.",
        _checks_problem,
        _checks_loosens,
        values=_SWITCH,
    ),
    Entry(
        "promise_wake_mode",
        _WAKE_LABEL,
        "When a promise Nous made is overdue and nothing was done about it, Nous starts background work that checks "
        "whether it was done, does it, or asks you. Off: you are only told about it. It matters only while the "
        "server runs the promise watcher.",
        "switch",
        "off",
        "At once, for the next overdue promise.",
        _wake_problem,
        _wake_loosens,
        values=_SWITCH,
    ),
    Entry(
        "outside_judge_reports_mode",
        _JUDGE_REPORTS_LABEL,
        "When the outside judge is sure (90 in 100 or more) that a background task's report is not backed by what the "
        "task ran, because a call it depends on failed or a file it names is not shown, the report's finish check is "
        "marked flagged and you get one message. The task is not reopened or stopped, but a goal with a team waits for "
        "you instead of finishing on that report. Off: the verdicts are only recorded. It matters only while the "
        "server has the outside judge on for task reports.",
        "switch",
        "off",
        "At once, for the next report the judge finds not backed.",
        _judge_reports_problem,
        _judge_reports_loosens,
        values=_SWITCH,
    ),
    Entry(
        "outside_judge_decisions_mode",
        _JUDGE_DECISIONS_LABEL,
        "Nous's calibration (how well its stated confidence matches what happened) reads the outside judge's grade of "
        "a decision in place of Nous's own, when the judge is sure (70 in 100 or more) and saw the result. Otherwise "
        "Nous's own grade counts. Nothing else changes. It matters only while the server has the outside judge on.",
        "switch",
        "off",
        "At once, for the next calibration read.",
        _judge_decisions_problem,
        _checks_loosens,
        values=_SWITCH,
    ),
    Entry(
        "worker_options_mode",
        _WORKER_OPTIONS_LABEL,
        "A task may be given a skill as its role, a model of your list, and a list of the only tools it gets. A task "
        "given none of them runs as before.",
        "switch",
        "off",
        "At once, for the next task. While it is off, a task that was given a role or a tool list is not run.",
        _options_problem,
        _loosens_nothing,
        values=_SWITCH,
        card=TEAM,
    ),
    Entry(
        "worker_models",
        "Models for tasks",
        "The models a task may ask for. A task that names none uses the server's model for background work.",
        "choice",
        (),
        _NEW_TASKS,
        worker_options.models_problem,
        _loosens_nothing,
        card=TEAM,
        choices=worker_options.model_choices,
    ),
    Entry(
        "worker_tool_sets",
        "Tool sets",
        "Named lists of tools a task can be given. One list cannot both read private things (memory, files) and send "
        "things out (the web). A tool that does both, such as sending mail or a file, is in no list: a task's result "
        "reaches you as before.",
        "sets",
        worker_options.DEFAULT_SETS,
        _NEW_TASKS,
        lambda value: worker_options.sets_problem(value, tool_label),
        _loosens_nothing,
        card=TEAM,
        salvage=lambda value: worker_options.usable_sets(value, tool_label),
    ),
    Entry(
        "worker_personas",
        "Roles",
        "The skills a task can be given as its role, each at the version you approved. A changed skill keeps the "
        "approved version until you approve the new one. A task already made keeps the version it was given, also "
        "after you stop using the role.",
        "roles",
        {},
        _NEW_TASKS,
        worker_options.roles_problem,
        _roles_loosen,
        card=TEAM,
        stored=_roles_stored,
    ),
    Entry(
        "worker_member_types",
        "Member types",
        "Kinds of team member the coordinator can give a task to, each with one plain sentence on what it is for, its "
        "tools, and if you like a role and a model. Five are built in: researcher, builder, analyst, writer and "
        "data-worker. A type you save under the name of a built-in one replaces it, a removed built-in type stays "
        "hidden, and a type built in by a later version appears by itself. Its tools follow the rule of one list. A "
        "type with the sandbox's tools is only for goals that have the sandbox.",
        "types",
        {},
        _NEW_TASKS,
        lambda value: worker_options.types_problem(value, tool_label),
        _loosens_nothing,
        card=TEAM,
        stored=_types_stored,
        salvage=lambda value: worker_options.usable_types(value, tool_label),
    ),
    Entry(
        "coordinator_mode",
        _COORDINATOR_LABEL,
        "A goal made with a team has a coordinator, which plans, gives each member a task of its own and reads what "
        "they report. Off: no new team starts. A team that is working finishes.",
        "switch",
        "off",
        "At once, for the next session of a goal. A session that is open goes on as it started.",
        _coordinator_problem,
        _coordinator_loosens,
        values=_SWITCH,
        card=TEAM,
    ),
    Entry(
        "goal_resource_mode",
        "Let goals use configured resources",
        "New owner goals can use the sandbox, its enabled relays, and tools allowed for background work. "
        "You can also start a goal by messaging Nous in your private Telegram chat.",
        "switch",
        "off",
        "Turn off to withdraw standing access from enrolled goals.",
        _resource_problem,
        _resource_loosens,
        values=_SWITCH,
        card=TEAM,
    ),
    Entry(
        "team_formation_mode",
        "Let Nous form a team for a goal",
        "New goals with no fixed team choice can request a team. Goals explicitly made solo stay solo.",
        "switch",
        "off",
        "Checked when a goal is created, when it requests a team, and before its next session starts.",
        _formation_problem,
        _formation_loosens,
        values=_SWITCH,
        card=TEAM,
    ),
    Entry(
        "brief_check_mode",
        _CHECK_LABEL,
        "A member that can go online could carry there what its task tells it. The check is one more model call that "
        "looks for details in the brief that the task does not need.",
        "switch",
        "refuse",
        "At once, for the next task the coordinator gives out.",
        _check_problem,
        _check_loosens,
        values=_CHECK_VALUES,
        card=TEAM,
    ),
    Entry(
        "brief_check_model",
        _CHECK_MODEL_LABEL,
        "Claude models only: a brief is never sent to another company to be checked.",
        "switch",
        "claude-haiku-5-5",
        "At once, for the next check.",
        _check_model_problem,
        _loosens_nothing,
        card=TEAM,
        choices=_claude_models,
    ),
    Entry(
        "team_online_shared_mode",
        _SHARED_OUT_LABEL,
        "Members of the private side always share a folder of their session. On: members that can go online share one "
        "too, which their read_goal_file reads, and its files may be given to tasks that go online. A member with the "
        "sandbox or a connected service gets none.",
        "switch",
        "off",
        "For writes, at once for tasks given out after the change: a task already given out keeps what it was given. "
        "For reads, at the next read.",
        _shared_out_problem,
        _shared_out_loosens,
        values=_SWITCH,
        card=TEAM,
    ),
    Entry(
        "team_read_only_tools",
        _READ_ONLY_LABEL,
        "While a step of a team's plan waits for another, a call of a connected service is held, reads included. The "
        "tools of this list only read, by your word: their calls go ahead. Nous does not check what a listed tool "
        "does, so list only tools that read. Nous's own mail and file sends are always held.",
        "list",
        (),
        "At once, for the next call.",
        worker_options.read_only_tools_problem,
        _read_only_loosens,
        card=TEAM,
    ),
    Entry(
        "team_private_skills",
        "Skills members may not read",
        "Members of a team may read the skills Nous was taught, and a member that can go online may carry what it "
        "read there. A skill of this list stays closed to them, and the coordinator is not told its name. Write each "
        "name as Roles lists it. The list is matched by name, so renaming a skill opens it again.",
        "list",
        (),
        "At once, for the next read.",
        worker_options.private_skills_problem,
        _private_skills_loosen,
        card=TEAM,
    ),
    Entry(
        "team_public_facts",
        "Your public facts",
        "Before a member that can go online starts, a check looks for private details in its brief. What you list "
        "here is public, such as your name, your work email, your handles and the links of your profiles: a brief "
        "that names it is not stopped for it. List only what you would put on a public profile.",
        "list",
        (),
        "At once, for the next check.",
        worker_options.public_facts_problem,
        _public_facts_loosen,
        card=TEAM,
    ),
    Entry(
        "team_shareable_folders",
        "Folders online members may read",
        "Besides the files of its own task, a member that can go online may be given, and read, the files under "
        "these folders of the workspace. List only folders whose files may go online. * stands for every folder, the "
        "loose files at the top of the workspace included, except the closed ones. Nous's own folders, such as goals "
        "and intentions, and secrets, health, health-data and identity, cannot be listed.",
        "list",
        (),
        "At once, for the next task given out and the next read.",
        worker_options.folders_problem,
        _folders_loosen,
        card=TEAM,
        stored=_folders_stored,
    ),
    Entry(
        "team_closed_folders",
        "Folders closed to online members",
        "A member that can go online is never given, and never reads, a file under these folders of the workspace, "
        "even when the folders online members may read hold * or a folder above them. Nous's own folders, such as "
        "goals and intentions, and secrets, health, health-data and identity are always closed and need no entry.",
        "list",
        (),
        "At once, for the next task given out and the next read.",
        worker_options.closed_folders_problem,
        _closed_folders_loosen,
        card=TEAM,
    ),
    Entry(
        "file_analysis_model",
        _FILE_MODEL_LABEL,
        "When Nous asks a question about a file in its workspace (an image, a PDF, a long text), this model reads the "
        "file and answers, so the file does not fill Nous's own context. Nous may name another model of your list for "
        "one file. Claude models only.",
        "switch",
        "claude-haiku-5-5",
        "At once, for the next file.",
        _file_model_problem,
        _loosens_nothing,
        card=TEAM,
        choices=_claude_models,
    ),
    Entry(
        "goal_auto_finish_mode",
        _AUTO_FINISH_LABEL,
        "When the coordinator says a goal with a team is done, one more model call checks what the members reported "
        "and what was sent against the goal's done-when. Confirmed: the goal finishes and you are told. Not confirmed, "
        "or no answer: the goal waits for you, as when this is off. A goal that runs every day, or one with a Telegram "
        "delivery, keeps its own rules.",
        "switch",
        "on",
        "At once, for the next claim that a goal is done.",
        _auto_finish_problem,
        _auto_finish_loosens,
        values=_SWITCH,
        card=TEAM,
    ),
    Entry(
        sandbox.MAKE_KEY,
        _MAKE_LABEL,
        "The team of a goal that may use the sandbox may make up to 3 private repositories under the relay's account, "
        "push to them and merge in them with no person's step, and deploy what it merged. Nothing is ever deleted or "
        "renamed. A goal's own switch, on its page, says otherwise for that goal.",
        "switch",
        "on",
        "At once, for the next session of a goal.",
        _make_problem,
        _make_loosens,
        values=_SWITCH,
        card=TEAM,
    ),
    Entry(
        "box_mode",
        sandbox.MODE_LABEL,
        "Separate containers in which the teams of the goals you allow run commands, each goal with a folder of its "
        "own. They hold none of Nous's files, data or keys, but for the input files a task is given.",
        "switch",
        "off",
        "Within a minute.",
        sandbox.mode_problem,
        sandbox.mode_loosens,
        values=sandbox.MODE_VALUES,
        card=SANDBOX,
    ),
    Entry(
        "box_home_mode",
        sandbox.HOME_LABEL,
        "Open: a command reaches the devices of your home network, unless it is closed for its goal. Closed: for every "
        "goal. The server itself and its other networks are always closed.",
        "switch",
        "open",
        "Within a minute.",
        sandbox.home_problem,
        _loosens_nothing,
        values=sandbox.HOME_VALUES,
        card=SANDBOX,
        # A saved word this version does not know may have been a closed one.
        salvage=lambda value: ("closed", {}),
    ),
)

# Entries of an earlier version: their rows stay in the record and are not read.
RETIRED_ENTRIES = ("box_goal", "box_repositories")


@dataclass(frozen=True)
class Setting:
    """A ``Settings`` field the owner may set on the dashboard (settings to UI): its words on the screen (``label``,
    at most six words, and ``unit``) and, for a number, the range an owner's value must fall in (``low``/``high``,
    inside the field's own bounds). ``applies`` is ``restart`` for a field some component copies at start, else how a
    change reaches the readers (``at_once``, ...). The type, default and help text come from the field itself.
    ``tests/test_settings_gate.py`` checks every key put in it."""

    key: str
    label: str = ""
    unit: str = ""
    low: float | None = None
    high: float | None = None
    applies: str = "at_once"


# Recall tuning (settings to UI, batch 1a): every reader looks the value up at each use.
SETTINGS: tuple[Setting, ...] = (
    Setting("cross_encoder_max_candidates", "Results the reranker reorders", "results", 1, 200),
    Setting("cross_encoder_order_only", "Reranker only reorders, never drops"),
    Setting("mmr_enabled", "Spread out similar results"),
    Setting("relevance_floor_enabled", "Cut results after a sharp drop"),
    Setting("relevance_drop_ratio", "Score drop that cuts the rest", "", 0.0, 1.0),
    Setting("staleness_penalty_enabled", "Rank older facts lower"),
    Setting("staleness_half_life_days", "Age when a fact counts half", "days", 1, 3650),
    Setting("confidence_calibration_factor", "Scale on recorded decision confidence", "", 0.1, 2.0),
    Setting("fact_format_max_chars", "Longest fact shown before cutting", "characters", 50, 5000),
    Setting("fact_format_full_top_n", "Top facts shown uncut", "facts", 0, 50),
    Setting("fact_pin_top_k", "Top facts always kept", "facts", 0, 20),
    Setting("candidate_facts_stable_limit", "Undated facts kept per episode", "facts", 1, 100),
    Setting("context_episode_untagged_diversity_cap", "Untagged episodes shown per turn", "episodes", 0, 20),
    Setting("proc_catalog_enabled", "List the known skills each turn"),
    Setting("proc_recommended_body_max_chars", "Longest skill text shown", "characters", 200, 20000),
    Setting("episode_chunk_recall_limit", "Conversation pieces recalled per search", "pieces", 1, 100),
    Setting("episode_summary_max_chunks", "Pieces summarized per conversation", "pieces", 0, 50),
    Setting("transcript_max_chars", "Size of one summarized piece", "characters", 1000, 200000),
    Setting("profile_card_enabled", "Show the profile card"),
    Setting("profile_recency_enabled", "Prefer newer profile facts"),
    Setting("profile_core_enabled", "Show only the core profile"),
    Setting("profile_intent_leg_enabled", "Add profile facts fitting the request"),
    Setting("date_leg_enabled", "Search facts by date"),
    Setting("date_leg_inline_rrf", "Blend date search into fact search"),
    Setting("keyed_fact_leg_enabled", "Search facts by exact name"),
    Setting("recall_backstop_enabled", "Say so when nothing is recalled"),
    Setting("recall_include_parent_episodes", "Add the conversations facts came from"),
    Setting("recall_merge_history_enabled", "Show where merged facts came from"),
    Setting("chunk_hybrid_search_enabled", "Search conversation pieces by words too"),
    Setting("graph_adjacency_boost_enabled", "Boost results linked to each other"),
    Setting("graph_inferred_edge_penalty", "Weight of guessed links", "", 0.0, 1.0),
    Setting("graph_associative_edge_multiplier", "Weight of associative links", "", 0.01, 1.0),
    Setting("sleep_timeout", "Idle time before Nous sleeps", "seconds", 60, 604800),
    Setting("frame_context_enabled", "Read requests with the previous reply"),
    Setting("frame_carry_enabled", "Keep a short reply's frame"),
    # Phase 1b: the RuntimeConfig keys (also written to nous_system.config, RUNTIME_CONFIG_KEYS) and the heartbeat's
    # PUT /heartbeat/config fields. The two check intervals reach the running checks through an on_apply hook.
    Setting("vector_weight", "Share of meaning-based search", "", 0.0, 1.0),
    Setting("rrf_k", "Blend constant of the two searches", "", 1, 1000),
    Setting("cross_encoder_enabled", "Rerank results with the cross-encoder"),
    Setting("temporal_said_date_enabled", "Show the day facts were said"),
    Setting("heartbeat_tick_interval", "Time between heartbeat rounds", "seconds", 5, 3600),
    Setting("heartbeat_quiet_start", "Quiet hours start", "hour (UTC)", 0, 23),
    Setting("heartbeat_quiet_end", "Quiet hours end", "hour (UTC)", 0, 23),
    Setting("heartbeat_daily_token_budget", "Heartbeat tokens per day", "tokens", 0, 10_000_000),
    Setting("heartbeat_health_interval", "Time between health checks", "seconds", 60, 604800),
    Setting("heartbeat_self_initiated_interval", "Time between due-work checks", "seconds", 60, 604800),
)

# The SETTINGS keys RuntimeConfig kept in nous_system.config before Phase 1b: the store copies in a value there that its
# saved row lacks or differs from and, until Phase 2, also writes each save there, so an older image still reads it.
RUNTIME_CONFIG_KEYS: tuple[str, ...] = ("vector_weight", "rrf_k", "cross_encoder_enabled", "temporal_said_date_enabled")

# Never registered, whatever the scan says: the host's own controls, read inside the store's build and load, and the
# continuation switches, whose rollback runs before the store load. The last two host controls are not fields yet.
# The socket keep-alive fields are set on the HTTP transport once, when the API client is built, through a helper
# (anthropic_client._build_socket_options) that the scan does not follow.
NEVER_REGISTER: frozenset[str] = frozenset(
    {
        "autonomy_settings_enabled",
        "autonomy_ceilings",
        "autonomy_locked_tools",
        "tool_guard_enabled",
        "settings_locked",
        "settings_overrides_ignored",
        "continuation_enabled",
        "result_inbox_enabled",
        "api_socket_keepalive_enabled",
        "api_socket_keepalive_idle",
        "api_socket_keepalive_count",
        "api_socket_keepalive_interval",
    }
)

_ENTRY_BY_KEY: dict[str, Entry] = {entry.key: entry for entry in ENTRIES}
_BY_KEY: dict[str, Limit] = {limit.key: limit for limit in LIMITS}
# The cross rule: (lower, upper) pairs that must hold as lower <= upper after any change.
_ORDERED: tuple[tuple[str, str], ...] = (("subtask_default_timeout", "subtask_max_timeout"),)


def by_key(key: str) -> Limit | None:
    """The registry entry of ``key``, or None for a key the owner may not change."""
    return _BY_KEY.get(key)


def entry_by_key(key: str) -> Entry | None:
    """The entry of ``key``, or None."""
    return _ENTRY_BY_KEY.get(key)


def setting_by_key(key: str) -> Setting | None:
    """The ``SETTINGS`` row of ``key``, or None. Read at each call, so a test can put keys in ``SETTINGS``."""
    return next((setting for setting in SETTINGS if setting.key == key), None)


def whole_number(value: Any) -> bool:
    """Whether ``value`` is a whole number: an ``int`` and not a ``bool`` (a float, even ``50.0``, is not)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _n(value: float) -> str:
    return f"{value:,}" if float(value).is_integer() else f"{value:,.2f}"


def range_problem(limit: Limit, value: Any) -> str | None:
    """Why ``value`` cannot be the owner's value of ``limit`` (a whole number inside the range), else None."""
    if whole_number(value) and limit.low <= value <= limit.high:
        return None
    return f"{limit.label} must be a whole number from {_n(limit.low)} to {_n(limit.high)} ({limit.unit})."


def ceiling_problem(limit: Limit, value: int, ceiling: int | None) -> str | None:
    """Why ``value`` is above the host's ceiling for ``limit``, else None."""
    if ceiling is None or value <= ceiling:
        return None
    return f"The server allows at most {_n(ceiling)} for {limit.label.lower()}."


def cross_problem(values: Mapping[str, float], changed: Iterable[str] | None = None) -> str | None:
    """Why the effective values in ``values`` break the cross rule (a default subtask time limit above the largest),
    else None. A pair with either key missing is not checked, and with ``changed`` given, neither is a pair that
    holds none of those keys (the host's own values are the host's)."""
    keys = None if changed is None else set(changed)
    for lower, upper in _ORDERED:
        if keys is not None and not keys & {lower, upper}:
            continue
        if lower in values and upper in values and values[lower] > values[upper]:
            return (
                f"{_BY_KEY[lower].label} ({_n(values[lower])} {_BY_KEY[lower].unit}) cannot be above "
                f"{_BY_KEY[upper].label.lower()} ({_n(values[upper])} {_BY_KEY[upper].unit})."
            )
    return None


def parse_ceilings(raw: str) -> dict[str, int]:
    """``NOUS_AUTONOMY_CEILINGS`` as ``{key: ceiling}``. An entry that is not ``key=whole number`` for a registry key
    with the number inside the key's range is dropped, and one warning names the key of each dropped entry (never its
    number). A later entry for the same key replaces an earlier one. Empty: no ceiling."""
    ceilings: dict[str, int] = {}
    dropped: list[str] = []
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        key, sep, number = (part.strip() for part in entry.partition("="))
        limit = _BY_KEY.get(key)
        if not sep or limit is None or not number.isascii() or not number.isdigit():
            dropped.append(key[:40])
            continue
        value = int(number)
        if range_problem(limit, value) is not None:
            dropped.append(key)
            continue
        ceilings[key] = value
    if dropped:
        logger.warning(
            "NOUS_AUTONOMY_CEILINGS: the entries for %s were dropped (each must be key=whole number for a limit the "
            "owner may change, inside that limit's range)",
            ", ".join(dropped),
        )
    return ceilings
