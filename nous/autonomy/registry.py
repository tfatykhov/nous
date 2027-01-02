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
from dataclasses import dataclass, replace
from typing import Any, Literal, get_origin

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
        "goal_server_max_goals",
        "Goals with server work",
        "goals",
        1,
        20,
        "How many goals may have server work at once. Paused goals and existing timed approvals count.",
        "Applies to the next server approval. Lowering the limit leaves existing approvals in place.",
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
        "Starting token cap for new team tasks. Counts new input, cache writes and output. "
        "At the cap a task may get an extension or be asked to report.",
        _NEW_TEAMS,
    ),
    Limit(
        "team_review_task_cap",
        "Tokens of one review run",
        "tokens",
        100_000,
        1_000_000,
        "The most tokens one run of a team's review (the reviewer or the critic) may use, and what must be left to "
        "start it; never more than the goal's own task cap. A hard ceiling: a review run gets no extension, so raise "
        "it if reviews of larger work stop at it.",
        "At the next review run.",
    ),
    Limit(
        "team_task_cap_ceiling_x", "Maximum task size", "times the goal's task cap", 1, 5,
        "How large a task can be at assignment or after extensions, up to two million tokens.",
        "At the next assignment or extension.",
    ),
    Limit(
        "team_task_extension_pct", "Extra tokens per extension", "percent", 10, 100,
        "How much of the task's original token cap to add each time it makes progress.",
        "At the next extension.",
    ),
    Limit(
        "team_task_max_minutes", "Longest time of a team task", "minutes", 60, 360,
        "The longest time the lead can request for a sandbox or Server task. Reviews keep their usual limit.",
        "At the next assignment. Waiting and running tasks keep their time.",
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
        "wake-ups a day you set. The usual approval settings still apply."
    )


def _reports_loosens(old: Any, new: Any) -> str | None:
    if old == new or new != "on":
        return None
    return (
        "Nous may then start background work on promises from its workflow reports, up to the wake-ups a day "
        "you set. The usual approval settings still apply."
    )


def _promise_mode_problem(value: Any) -> str | None:
    return None if value in _SWITCH else "Choose on or off."


def _sends_problem(value: Any) -> str | None:
    return None if value in _SWITCH else f"{_OWNER_SENDS_LABEL} must be on or off."


def _auto_approval_problem(value: Any) -> str | None:
    return None if value in _SWITCH else "Autonomous auto approval mode must be on or off."


def _auto_approval_loosens(old: Any, new: Any) -> str | None:
    if old != new and new == "on":
        return (
            "Nous will approve pending and new actions and workflow approvals on your behalf. "
            "It can send mail to others, change files and run commands without asking again. "
            "Tools you set to Not allowed and team tasks the brief check stopped still wait for you. "
            "Turning this off cannot undo actions already approved."
        )
    return None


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


def _model_id(value: Any) -> bool:
    # At save time the choice must also occur in the live list. Loading precedes the model directory.
    return isinstance(value, str) and (value.startswith("claude-") and len(value) <= 80 or
                                       "/" in value and worker_options.models_problem([value]) is None)


def _check_model_problem(value: Any) -> str | None:
    ok = _model_id(value)
    return None if ok else f"{_CHECK_MODEL_LABEL} must be an available model."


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
    ok = _model_id(value)
    return None if ok else f"{_FILE_MODEL_LABEL} must be an available model."


def _available_models(settings: Any) -> dict[str, str]:
    return {
        name: note for name, note in worker_options.model_choices(settings).items()
        if worker_options.configured(settings, name)
    }


# The team review's two settings, as named in nous/goals/review_contract.py: copied, not imported, so only the goal
# routes import the goal package (tests/test_goals_roots.py); tests/test_team_review_owner.py pins them equal.
_REVIEW_KEY, _REVIEW_DEFAULT = "goal_review_enabled", True
_REVIEW_MODEL_KEY, _REVIEW_AUTO = "goal_review_model", "auto"
_REVIEW_MODEL_DEFAULT = _REVIEW_AUTO
_REVIEW_LABEL = "Review a team's work before its goal is marked done"
_REVIEW_MODEL_LABEL = "Model of the review"
_REVIEW_AUTO_NOTE = "Picked for each review: Sonnet 5.6 for small work, Opus 5.6 for large work."


def _review_problem(value: Any) -> str | None:
    return None if isinstance(value, bool) else f"{_REVIEW_LABEL} must be on or off."


def _review_loosens(old: Any, new: Any) -> str | None:
    if old is True and new is False:
        return "A team's goal may then be marked done without a reviewer passing its work first."
    return None


def _review_model_problem(value: Any) -> str | None:
    ok = value == _REVIEW_AUTO or _model_id(value)
    return None if ok else f"{_REVIEW_MODEL_LABEL} must be automatic or an available model."


def _review_models(settings: Any) -> dict[str, str]:
    """Automatic, then the available models of the owner's list (``worker_options.model_list``)."""
    listed = [model for model in worker_options.model_list(settings) if worker_options.configured(settings,model)]
    return {_REVIEW_AUTO: _REVIEW_AUTO_NOTE, **{model: worker_options.MODEL_NOTES.get(model, "") for model in listed}}


ENTRIES: tuple[Entry, ...] = (
    Entry(
        "owner_sends_mode",
        _OWNER_SENDS_LABEL,
        "Background work sends a file from its workspace to your chat, or mail to your own addresses, without a "
        "proposal to approve. Other recipients still need approval, which can be automatic.",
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
        "Addresses that can receive mail without a proposal. Other mail follows your approval settings.",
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
        "auto_approval_mode",
        "Autonomous auto approval mode",
        "Approve pending and new action requests and workflow steps with one way to proceed. "
        "Questions, choices between multiple ways forward and starting draft goals still need you.",
        "switch",
        "off",
        "On the next check, including requests already waiting.",
        _auto_approval_problem,
        _auto_approval_loosens,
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
        "promise_reports_mode",
        "Follow up promises in workflow reports",
        "When a workflow finishes, Nous sends you a report. On: a promise made in that report is followed up like "
        "one made in chat. It counts toward the same daily limit. Only reports written after you switch this on "
        "are included.",
        "switch",
        "off",
        "At once, for the next check.",
        _promise_mode_problem,
        _reports_loosens,
        values=_SWITCH,
    ),
    Entry(
        "promise_tidy_mode",
        "Close leftover promises when their work ends",
        "Goals and background tasks often write down their next step as a promise. On: when that goal session or "
        "task has ended, the leftover is closed. Nothing is deleted.",
        "switch",
        "off",
        "At once, for the next check.",
        _promise_mode_problem,
        _loosens_nothing,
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
        "The models a task may ask for. A task that names none uses the server's model for background work, except "
        "a team member's task: the model its lead names, else its member type's model, else one of these picked by the "
        "difficulty its lead rates (the cheapest for simple work, the strongest for hard).",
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
        "team_task_extension_mode", "Extend tasks that make progress",
        "Allow more tokens when the task is making progress and both budgets have room.",
        "switch", "auto", "At the next task cap.",
        lambda value: None if value in ("auto", "off") else "Choose automatic or off.",
        _loosens_nothing, values=("auto", "off"), card=TEAM,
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
        "This model receives the full brief, which may contain private material.",
        "switch",
        "claude-haiku-5-5",
        "At once, for the next check.",
        _check_model_problem,
        _loosens_nothing,
        card=TEAM,
        choices=_available_models,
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
        "one file. The chosen server receives the file contents.",
        "switch",
        "claude-haiku-5-5",
        "At once, for the next file.",
        _file_model_problem,
        _loosens_nothing,
        card=TEAM,
        choices=_available_models,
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
        _REVIEW_KEY,
        _REVIEW_LABEL,
        "A reviewer that did not do the work checks what a team made against what the goal asks for, before the "
        "team's lead delivers it and says the goal is done. How it is delivered is not part of the review, and "
        "nothing the goal sends is held by it. What the reviewer finds goes back to the team to fix, and the lead "
        "asks for the review again. Two failed reviews hold the goal for you, with what was found. Off: a team's "
        "goal is marked done without a review, as before, and its journal says so.",
        "switch",
        _REVIEW_DEFAULT,
        "At once, from the next time a team's goal is about to be marked done. A goal held for you stays held.",
        _review_problem,
        _review_loosens,
        card=TEAM,
    ),
    Entry(
        _REVIEW_MODEL_KEY,
        _REVIEW_MODEL_LABEL,
        "The model that reviews a team's work: automatic, or a model from your list.",
        "switch",
        _REVIEW_MODEL_DEFAULT,
        "At once, for the next review that starts.",
        _review_model_problem,
        _loosens_nothing,
        card=TEAM,
        choices=_review_models,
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
        "box_net_default", "Internet for new goals", "Choose which sites a new goal may reach from the sandbox.",
        "switch", "open", "For goals created after this change.",
        lambda value: None if value in sandbox.NET_MODES else "Choose open, only these sites or off.",
        _loosens_nothing, values=sandbox.NET_MODES, card=SANDBOX, salvage=lambda value: ("off", {}),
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
    ``card`` and ``group`` place it on the screen (``_group`` sets them) and the order of ``SETTINGS`` is the order of
    the rows: a switch, then the knobs under it. ``depends_on`` names the switches the setting does nothing without
    (checked against the code that reads it; a switch with no row is a server setting). ``choices`` are the words of a
    ``str`` field that is really a choice (a ``Literal`` field already has its own). ``advanced`` overrides the rule of
    ``is_advanced``. ``tests/test_settings_gate.py`` checks every key put in it."""

    key: str
    label: str = ""
    unit: str = ""
    low: float | None = None
    high: float | None = None
    applies: str = "at_once"
    card: str = ""
    group: str = ""
    depends_on: tuple[str, ...] = ()
    choices: tuple[str, ...] = ()
    advanced: bool | None = None


def is_advanced(setting: Setting) -> bool:
    """Whether the screen folds ``setting`` under "advanced" in a long group: a switch or a choice with no parent
    stays in view, every number and every knob under a switch folds (``Setting.advanced`` decides when it is set)."""
    if setting.advanced is not None:
        return setting.advanced
    from nous.config import Settings

    kind = Settings.model_fields[setting.key].annotation
    is_choice = bool(setting.choices) or get_origin(kind) is Literal
    return not ((kind is bool or is_choice) and not setting.depends_on)


RECALL = "What Nous recalls"
STORES = "What Nous stores"
UPKEEP = "Sleep and memory upkeep"
TURNS = "Models, turns and tools"
BACKGROUND = "Background work and goals"
HEARTBEAT = "Heartbeat, alerts and companion"
RECORDS = "Records and server"
COMMITMENTS = "Commitments"
GUARDS = "Guards"


def _group(card: str, group: str, *rows: Setting) -> tuple[Setting, ...]:
    return tuple(replace(row, card=card, group=group) for row in rows)


# Settings the owner may change: every reader of an at_once one looks the value up at each use, and a restart one is
# applied at the next start (batches 1a, 1b, 2a and 2b).
SETTINGS: tuple[Setting, ...] = (
    *_group(
        RECALL,
        "Search basics",
        Setting(
            "query_expansion_timeout_seconds",
            "Wait for extra search wordings",
            "seconds",
            0.1,
            30.0,
            depends_on=("query_expansion_enabled",),
        ),
        Setting(
            "query_expansion_max_variants",
            "Wordings per search, original included",
            "wordings",
            2,
            10,
            depends_on=("query_expansion_enabled",),
        ),
        Setting(
            "query_expansion_min_words",
            "Fewest words to rephrase a search",
            "words",
            1,
            50,
            depends_on=("query_expansion_enabled",),
        ),
        Setting(
            "query_expansion_max_per_hour",
            "Rephrased searches per hour",
            "per hour",
            1,
            100000,
            depends_on=("query_expansion_enabled",),
        ),
        Setting(
            "query_expansion_original_weighted",
            "Count the original wording double",
            depends_on=("query_expansion_enabled",),
        ),
        Setting("vector_weight", "Share of meaning-based search", "", 0.0, 1.0, advanced=False),
        Setting("rrf_k", "Blend constant of the two searches", "", 1, 1000, advanced=False),
        Setting("chunk_hybrid_search_enabled", "Search conversation pieces by words too"),
    ),
    *_group(
        RECALL,
        "Ranking and cut-off",
        Setting("cross_encoder_enabled", "Rerank results with the cross-encoder", advanced=False),
        Setting(
            "cross_encoder_order_only", "Reranker only reorders, never drops", depends_on=("cross_encoder_enabled",)
        ),
        Setting("mmr_enabled", "Spread out similar results"),
        Setting(
            "mmr_diversity_weight", "How hard to spread similar results", "", 0.0, 1.0, depends_on=("mmr_enabled",)
        ),
        Setting("mmr_skip_after_ce", "Skip spreading after reranking", depends_on=("mmr_enabled",)),
        Setting("relevance_floor_enabled", "Cut results after a sharp drop"),
        Setting(
            "relevance_drop_ratio",
            "Score drop that cuts the rest",
            "",
            0.0,
            1.0,
            depends_on=("relevance_floor_enabled",),
        ),
        Setting("staleness_penalty_enabled", "Rank older facts lower"),
        Setting(
            "staleness_half_life_days",
            "Age when a fact counts half",
            "days",
            1,
            3650,
            depends_on=("staleness_penalty_enabled",),
        ),
        Setting("coherent_ranking_enabled", "Keep a conversation's results together"),
        Setting("cross_encoder_max_candidates", "Results the reranker reorders", "results", 1, 200),
        Setting("cross_encoder_text_limit", "Text the reranker reads per result", "characters", 50, 5000),
    ),
    *_group(
        RECALL,
        "Dates and time",
        Setting("date_leg_enabled", "Search facts by date"),
        Setting("date_leg_k", "Facts added by a date search", "facts", 1, 200, depends_on=("date_leg_enabled",)),
        Setting(
            "date_leg_pad_days", "Days added around the asked dates", "days", 0, 365, depends_on=("date_leg_enabled",)
        ),
        Setting(
            "date_leg_timeout_seconds",
            "Wait for the date reader",
            "seconds",
            0.1,
            30.0,
            depends_on=("date_leg_enabled",),
        ),
        Setting(
            "date_leg_max_per_hour", "Date readings per hour", "per hour", 0, 100000, depends_on=("date_leg_enabled",)
        ),
        Setting(
            "date_leg_cache_ttl_days", "Days a date reading is kept", "days", 0, 365, depends_on=("date_leg_enabled",)
        ),
        Setting("date_leg_inline_rrf", "Blend date search into fact search", depends_on=("date_leg_enabled",)),
        Setting("date_leg_rrf_weight", "Weight of the date search", "", 0.01, 10.0, depends_on=("date_leg_enabled",)),
        Setting("recency_resolver_enabled", "Prefer the newer of two facts"),
        Setting(
            "recency_resolver_similarity_floor",
            "How alike two facts must be",
            "",
            0.0,
            1.0,
            depends_on=("recency_resolver_enabled",),
        ),
        Setting("temporal_context_enabled", "Tell the model today's date"),
        Setting("temporal_read_intervals_enabled", "Read the dates a fact covers", depends_on=("date_leg_enabled",)),
        Setting(
            "temporal_resolver_intervals_enabled",
            "Resolve dates a fact covers",
            depends_on=("recency_resolver_enabled",),
        ),
        Setting("temporal_said_date_enabled", "Show the day facts were said", advanced=False),
        # shortcut: applies after a restart, since a prompt and the filter of one operation read it on either side of
        # an await; back to live once a per-episode policy snapshot exists (phase 2).
        Setting("temporal_exact_day_dates_enabled", "Dates only for exact days", applies="restart"),
    ),
    *_group(
        RECALL,
        "Extra search legs",
        Setting("keyed_fact_leg_enabled", "Search facts by exact name"),
        Setting(
            "keyed_fact_leg_k", "Named facts added per search", "facts", 1, 100, depends_on=("keyed_fact_leg_enabled",)
        ),
        Setting(
            "keyed_fact_leg_rare_first_enabled", "Put rare names first", depends_on=("keyed_fact_leg_enabled",)
        ),
        Setting(
            "keyed_fact_leg_common_key_limit",
            "Facts that make a name common",
            "facts",
            1,
            10000,
            depends_on=("keyed_fact_leg_enabled", "keyed_fact_leg_rare_first_enabled"),
        ),
        Setting(
            "keyed_fact_leg_score", "Score given to named facts", "", 0.0, 1.0, depends_on=("keyed_fact_leg_enabled",)
        ),
        Setting(
            "keyed_fact_leg_rounds",
            "Rounds of named-fact search",
            "rounds",
            1,
            2,
            depends_on=("keyed_fact_leg_enabled",),
        ),
        Setting(
            "keyed_fact_leg_k2",
            "Named facts added in round two",
            "facts",
            1,
            100,
            depends_on=("keyed_fact_leg_enabled",),
        ),
        Setting(
            "keyed_fact_leg_r2_max_keys",
            "Names tried in round two",
            "names",
            1,
            1000,
            depends_on=("keyed_fact_leg_enabled",),
        ),
        Setting(
            "keyed_fact_leg_r2_max_candidates",
            "Facts fetched in round two",
            "facts",
            1,
            10000,
            depends_on=("keyed_fact_leg_enabled",),
        ),
        Setting("exemplar_mode_enabled", "Search the stored examples"),
        Setting(
            "exemplar_top_k", "Examples added per search", "examples", 1, 500, depends_on=("exemplar_mode_enabled",)
        ),
        Setting("exemplar_leg_score", "Score given to examples", "", 0.0, 1.0, depends_on=("exemplar_mode_enabled",)),
        Setting(
            "exemplar_min_similarity",
            "How alike an example must be",
            "",
            0.0,
            1.0,
            depends_on=("exemplar_mode_enabled",),
        ),
        Setting(
            "exemplar_max_query_words",
            "Longest request searched for examples",
            "words",
            1,
            1000,
            depends_on=("exemplar_mode_enabled",),
        ),
        Setting("exemplar_extraction_enabled", "Store labelled examples as facts"),
        Setting(
            "exemplar_density_threshold",
            "How example-like a text must be",
            "",
            0.0,
            1.0,
            depends_on=("exemplar_extraction_enabled",),
        ),
        Setting(
            "exemplar_max_per_episode",
            "Examples kept per conversation",
            "examples",
            1,
            100000,
            depends_on=("exemplar_extraction_enabled",),
        ),
        Setting(
            "exemplar_min_content_chars",
            "Shortest example kept",
            "characters",
            0,
            500,
            depends_on=("exemplar_extraction_enabled",),
        ),
        Setting("recall_include_parent_episodes", "Add the conversations facts came from"),
        Setting(
            "recall_max_parent_episodes",
            "Conversations added per search",
            "conversations",
            0,
            20,
            depends_on=("recall_include_parent_episodes",),
        ),
        Setting("recall_merge_history_enabled", "Show where merged facts came from"),
        Setting(
            "recall_merge_history_max",
            "Merged-from facts shown",
            "facts",
            1,
            50,
            depends_on=("recall_merge_history_enabled",),
        ),
        Setting("chunk_cross_episode_live_enabled", "Link new pieces at once"),
        Setting(
            "chunk_cross_episode_live_max",
            "Most pieces linked at once",
            "pieces",
            1,
            5000,
            depends_on=("chunk_cross_episode_live_enabled",),
        ),
        Setting("recall_backstop_enabled", "Say so when nothing is recalled"),
        Setting(
            "episode_chunk_recall_limit",
            "Conversation pieces recalled per search",
            "pieces",
            1,
            100,
            depends_on=("episode_chunks_enabled",),
        ),
        Setting("recall_deep_decision_grouping_enabled", "Group near-identical decisions"),
        Setting(
            "recall_deep_decision_grouping_threshold",
            "Similarity to group decisions",
            "",
            0.8,
            0.99,
            depends_on=("recall_deep_decision_grouping_enabled",),
        ),
        Setting("recall_deep_max_items", "Most items in a deep recall", "items", 0, 1000),
        Setting(
            "recall_deep_min_facts", "Facts always kept", "facts", 0, 1000, depends_on=("recall_deep_max_items",)
        ),
        Setting(
            "recall_deep_min_chunks",
            "Conversation pieces always kept",
            "pieces",
            0,
            1000,
            depends_on=("recall_deep_max_items",),
        ),
        Setting(
            "recall_deep_min_decisions",
            "Decisions always kept",
            "decisions",
            0,
            1000,
            depends_on=("recall_deep_max_items",),
        ),
        Setting(
            "recall_deep_min_episodes",
            "Conversations always kept",
            "conversations",
            0,
            1000,
            depends_on=("recall_deep_max_items",),
        ),
        Setting("recall_deep_chunk_per_episode_enabled", "Drop repeated conversation pieces"),
        Setting(
            "recall_deep_chunk_repeat_threshold",
            "Likeness that counts as a repeat",
            "",
            0.5,
            1.0,
            depends_on=("recall_deep_chunk_per_episode_enabled",),
        ),
        Setting(
            "recall_deep_chunk_per_episode_max",
            "Most pieces per conversation",
            "pieces",
            0,
            100,
            depends_on=("recall_deep_chunk_per_episode_enabled",),
        ),
        Setting("recall_deep_source_dates_enabled", "Show conversation dates"),
        Setting("recall_deep_correction_labels_enabled", "Mark passages a newer fact replaced"),
        Setting(
            "recall_deep_correction_label_min_similarity",
            "Likeness needed to mark a passage",
            "",
            0.0,
            1.0,
            depends_on=("recall_deep_correction_labels_enabled",),
        ),
        Setting("recall_before_clarify_prompt", "Search memory before asking back"),
        Setting("chunk_cross_episode_top_k", "Linked pieces per piece", "pieces", 1, 200),
        Setting("recall_parent_episode_truncate", "Longest added conversation", "characters", 50, 20000),
    ),
    *_group(
        RECALL,
        "Spreading activation",
        Setting(
            "spreading_activation_enabled",
            "Follow links to related memories",
            choices=(
                "auto",
                "true",
                "false",
            ),
            depends_on=("graph_recall_enabled",),
        ),
        Setting(
            "spreading_activation_density_threshold",
            "Link density that turns it on",
            "",
            0.0,
            100.0,
            depends_on=("spreading_activation_enabled",),
        ),
        Setting(
            "spreading_activation_decay",
            "Strength kept per hop",
            "",
            0.01,
            1.0,
            depends_on=("spreading_activation_enabled",),
        ),
        Setting(
            "spreading_activation_max_depth",
            "Most hops followed",
            "hops",
            1,
            3,
            depends_on=("spreading_activation_enabled",),
        ),
        Setting(
            "spreading_score_depth1_parity", "Score first hops as before", depends_on=("spreading_activation_enabled",)
        ),
        Setting(
            "spreading_activation_floor",
            "Weakest result kept",
            "",
            0.0,
            1.0,
            depends_on=("spreading_activation_enabled",),
        ),
        Setting(
            "spreading_fan_normalisation_enabled", "Dampen busy memories", depends_on=("spreading_activation_enabled",)
        ),
        Setting(
            "spreading_fan_free_degree",
            "Links a memory has before damping",
            "links",
            1,
            1000,
            depends_on=("spreading_fan_normalisation_enabled",),
        ),
        Setting(
            "spreading_fan_exponent",
            "How hard busy memories are damped",
            "",
            0.01,
            2.0,
            depends_on=("spreading_fan_normalisation_enabled",),
        ),
        Setting(
            "spreading_associative_edges_enabled",
            "Follow co-mention links too",
            depends_on=("spreading_activation_enabled",),
        ),
        Setting(
            "spreading_associative_weight_mult",
            "Weight of co-mention links",
            "",
            0.01,
            1.0,
            depends_on=("spreading_associative_edges_enabled",),
        ),
        Setting(
            "spreading_associative_edges_only",
            "Follow only co-mention links",
            depends_on=("spreading_activation_enabled",),
        ),
        Setting(
            "spreading_query_gate_enabled", "Weigh results by the request", depends_on=("spreading_activation_enabled",)
        ),
        Setting(
            "spreading_query_gate_mode", "How the request weighs results", depends_on=("spreading_query_gate_enabled",)
        ),
        Setting(
            "spreading_query_gate_seed_min",
            "Smallest start score for weighing",
            "",
            0.01,
            1.0,
            depends_on=("spreading_query_gate_enabled",),
        ),
        Setting(
            "spreading_query_gate_order_only",
            "Weigh order only, drop nothing",
            depends_on=("spreading_query_gate_enabled",),
        ),
        Setting(
            "spreading_query_gate_unembedded_factor",
            "Weight of results without a vector",
            "",
            0.0,
            1.0,
            depends_on=("spreading_query_gate_enabled",),
        ),
        Setting("spreading_budget_enabled", "Cap results found by links", depends_on=("spreading_activation_enabled",)),
        Setting(
            "spreading_budget_max_rows",
            "Most link results kept",
            "results",
            0,
            20,
            depends_on=("spreading_budget_enabled",),
        ),
        Setting(
            "spreading_budget_cutline_rank",
            "Rank link results must reach",
            "rank",
            0,
            100,
            depends_on=("spreading_budget_enabled",),
        ),
        Setting("spreading_aggregation", "How several starts combine", depends_on=("spreading_activation_enabled",)),
        Setting(
            "spreading_rescore_existing_enabled",
            "Raise results that links also reach",
            depends_on=("spreading_activation_enabled",),
        ),
        Setting(
            "spreading_rescore_beta",
            "Size of that raise",
            "",
            0.01,
            1.0,
            depends_on=("spreading_rescore_existing_enabled",),
        ),
    ),
    *_group(
        RECALL,
        "Graph recall",
        Setting("graph_recall_enabled", "Add memories linked to results"),
        Setting(
            "graph_recall_max_expand",
            "Results whose links are followed",
            "results",
            0,
            100,
            depends_on=("graph_recall_enabled",),
        ),
        Setting(
            "graph_recall_max_neighbors",
            "Linked memories added per result",
            "memories",
            0,
            50,
            depends_on=("graph_recall_enabled",),
        ),
        Setting(
            "contradiction_detection",
            "Flag recalled facts that contradict",
            depends_on=("graph_recall_enabled",),
            advanced=False,
        ),
        Setting("graph_adjacency_boost_enabled", "Boost results linked to each other"),
        Setting(
            "graph_adjacency_boost_alpha",
            "Size of the linked-results boost",
            "",
            0.0,
            1.0,
            depends_on=("graph_adjacency_boost_enabled",),
        ),
        Setting(
            "graph_adjacency_boost_exclude_deterministic",
            "Ignore rule-made links in the boost",
            depends_on=("graph_adjacency_boost_enabled",),
        ),
        Setting(
            "graph_adjacency_max_per_pair_enabled",
            "Count each linked pair once",
            depends_on=("graph_adjacency_boost_enabled",),
        ),
        Setting("graph_contradiction_veto_enabled", "Keep conflicting memories apart"),
        Setting("graph_skip_inactive_walk_enabled", "Never walk through retired memories"),
        Setting("graph_hub_autosurface_enabled", "Point out new hub memories"),
        Setting(
            "graph_hub_autosurface_top_n",
            "Hub memories pointed out",
            "memories",
            1,
            50,
            depends_on=("graph_hub_autosurface_enabled",),
        ),
        Setting(
            "heart_graph_all_types_enabled", "Follow links from every memory kind", depends_on=("graph_recall_enabled",)
        ),
        Setting(
            "heart_graph_neighbors_per_seed",
            "Linked memories per starting result",
            "memories",
            1,
            50,
            depends_on=("heart_graph_all_types_enabled",),
        ),
        Setting("graph_inferred_edge_penalty", "Weight of guessed links", "", 0.0, 1.0),
        Setting("graph_hub_snapshot_retention_days", "Days a hub snapshot is kept", "days", 0, 3650),
        Setting("graph_neighbor_seed_score_enabled", "Score linked memories from their start"),
        Setting("graph_associative_query_gate_enabled", "Weigh co-mention links by the request"),
        Setting(
            "recall_deep_linked_decision_relevance_enabled",
            "Weigh linked decisions by the request",
            depends_on=("graph_recall_enabled",),
        ),
        Setting(
            "recall_deep_linked_decision_min_similarity",
            "Least closeness of a linked decision",
            "",
            0.0,
            1.0,
            depends_on=("graph_recall_enabled", "recall_deep_linked_decision_relevance_enabled"),
        ),
        Setting("graph_associative_edge_multiplier", "Weight of associative links", "", 0.01, 1.0),
        Setting("graph_recall_decay", "Score kept by a linked memory", "", 0.0, 1.0),
    ),
    *_group(
        RECALL,
        "Carry-over and memory strength",
        Setting("residual_decay_mode", "How carried-over memories fade", depends_on=("residual_activation_enabled",)),
        Setting(
            "residual_decay_per_turn",
            "Strength kept per turn",
            "",
            0.0,
            1.0,
            depends_on=("residual_activation_enabled",),
        ),
        Setting(
            "residual_power_law_alpha",
            "Fade rate of the slow curve",
            "",
            0.0,
            2.0,
            depends_on=("residual_activation_enabled",),
        ),
        Setting(
            "residual_activation_floor",
            "Weakest memory still carried",
            "",
            0.0,
            1.0,
            depends_on=("residual_activation_enabled",),
        ),
        Setting(
            "residual_top_k_carried",
            "Memories carried between turns",
            "memories",
            1,
            500,
            depends_on=("residual_activation_enabled",),
        ),
        Setting(
            "residual_boost_weight",
            "Boost for carried memories",
            "",
            0.0,
            1.0,
            depends_on=("residual_activation_enabled",),
        ),
        Setting("tinyhippo_lite_enabled", "Strengthen links that keep coming up"),
        Setting(
            "tinyhippo_prp_threshold",
            "Repeats before a link is firm",
            "repeats",
            1,
            100,
            depends_on=("tinyhippo_lite_enabled",),
        ),
        Setting("tinyhippo_recall_touch_enabled", "Count links used together", depends_on=("tinyhippo_lite_enabled",)),
        Setting(
            "tinyhippo_consolidated_boost_enabled",
            "Rank firm links higher",
            depends_on=("tinyhippo_lite_enabled", "graph_adjacency_boost_enabled"),
        ),
        Setting(
            "tinyhippo_consolidated_boost_factor",
            "Extra weight of a firm link",
            "",
            1.0,
            10.0,
            depends_on=("tinyhippo_consolidated_boost_enabled",),
        ),
        Setting("tinyhippo_downscale_enabled", "Weaken links every sleep", depends_on=("tinyhippo_lite_enabled",)),
        Setting(
            "tinyhippo_alpha",
            "How much sleep weakens links",
            "",
            0.05,
            1.0,
            depends_on=("tinyhippo_downscale_enabled",),
        ),
    ),
    *_group(
        RECALL,
        "What goes into the prompt",
        Setting(
            "strategy_cards_retrieval_enabled", "Offer strategy cards", depends_on=("proc_selection_graph_primary",)
        ),
        Setting(
            "strategy_cards_max_per_turn",
            "Strategy cards per turn",
            "cards",
            0,
            10,
            depends_on=("strategy_cards_retrieval_enabled",),
        ),
        Setting("fact_format_max_chars", "Longest fact shown before cutting", "characters", 50, 5000),
        Setting("fact_format_full_top_n", "Top facts shown uncut", "facts", 0, 50),
        Setting("fact_pin_top_k", "Top facts always kept", "facts", 0, 20),
        Setting("fact_source_marker_enabled", "Mark facts Nous wrote itself"),
        Setting("budget_scale_enabled", "Scale the prompt to the request"),
        Setting("context_episode_untagged_diversity_cap", "Untagged episodes shown per turn", "episodes", 0, 20),
        Setting("session_referent_enabled", "Show what the session is about"),
        Setting("followup_episode_budget_enabled", "Give follow-ups more conversation"),
        Setting("followup_deictic_detection_enabled", "Spot requests that point back"),
        Setting("followup_greeting_request_detection_enabled", "Spot a greeting with a request"),
        Setting("followup_first_turn_episode", "Show the last conversation first"),
        Setting("session_group_heart_section", "Group a session's memories"),
    ),
    *_group(
        RECALL,
        "Profiles of people and things",
        Setting(
            "entity_profile_min_facts",
            "Facts needed to write a profile",
            "facts",
            1,
            1000,
            depends_on=("entity_profile_writer_enabled",),
        ),
        Setting(
            "entity_profile_max_profiles",
            "Profiles considered per sleep",
            "profiles",
            1,
            5000,
            depends_on=("entity_profile_writer_enabled",),
        ),
        Setting(
            "entity_profile_max_calls_per_day",
            "Profile writings per day",
            "per day",
            1,
            10000,
            depends_on=("entity_profile_writer_enabled",),
        ),
        Setting(
            "entity_profile_source_limit",
            "Facts read for one profile",
            "facts",
            1,
            1000,
            depends_on=("entity_profile_writer_enabled",),
        ),
        Setting("profile_card_enabled", "Show the profile card"),
        Setting(
            "profile_card_max_tokens",
            "Size of the profile card",
            "tokens",
            50,
            5000,
        ),
        Setting(
            "profile_card_max_entries",
            "Lines on the profile card",
            "lines",
            1,
            200,
            depends_on=("profile_card_writer_enabled",),
        ),
        Setting(
            "profile_card_source_limit",
            "Facts read to write the card",
            "facts",
            1,
            1000,
            depends_on=("profile_card_writer_enabled",),
        ),
        Setting(
            "profile_card_episodes",
            "Conversations read to write the card",
            "conversations",
            0,
            50,
            depends_on=("profile_card_writer_enabled",),
        ),
        Setting("more_facts_mode", "Show more relevant facts"),
        Setting("later_news_mode", "Show later news beside old notes", advanced=False),
        Setting(
            "night_question_mode", "Let Nous ask you questions", depends_on=("later_news_mode",), advanced=False,
        ),
        Setting("shelf_life_mode", "Mark notes that may be outdated", advanced=False),
        Setting("dreaming_mode", "Dreaming"),
        Setting("wide_choice_mode", "Wider memory choice", depends_on=("dreaming_mode",), advanced=False),
        Setting("wide_choice_notes", "Notes to choose from", depends_on=("wide_choice_mode",), advanced=False),
        Setting("wide_choice_model", "Model that chooses", depends_on=("wide_choice_mode",), advanced=False),
        Setting("forgotten_notes_mode", "Also look in forgotten notes", depends_on=("dreaming_mode",), advanced=False),
        Setting("dream_model", "Dream model", advanced=False),
        Setting("dream_max_calls_per_day", "Most dream calls a day", "calls", 0, 60),
        Setting("profile_intent_leg_enabled", "Add profile facts fitting the request"),
        Setting(
            "profile_intent_leg_limit",
            "Facts added to fit the request",
            "facts",
            1,
            50,
            depends_on=("profile_intent_leg_enabled",),
        ),
        Setting(
            "profile_intent_leg_budget",
            "Room for those facts",
            "tokens",
            0,
            5000,
            depends_on=("profile_intent_leg_enabled",),
        ),
        Setting(
            "profile_intent_leg_min_score",
            "Lowest score to add a fact",
            "",
            0.0,
            1.0,
            depends_on=("profile_intent_leg_enabled",),
        ),
        Setting("profile_core_enabled", "Show only the core profile"),
        Setting(
            "profile_core_limit", "Facts in the core profile", "facts", 1, 100, depends_on=("profile_core_enabled",)
        ),
        Setting(
            "profile_core_probation_days",
            "Probation days for new facts",
            "days",
            0,
            365,
            depends_on=("profile_core_enabled",),
        ),
        Setting(
            "profile_identity_dedup_scope",
            "How profile repeats are found",
            choices=(
                "line",
                "blob",
            ),
        ),
        Setting("profile_fact_limit", "Facts in the user profile", "facts", 1, 200),
        Setting("profile_recency_enabled", "Prefer newer profile facts", depends_on=("recency_resolver_enabled",)),
        Setting(
            "entity_profile_use",
            "Show profiles of named things",
            choices=(
                "off",
                "trace",
                "on",
            ),
        ),
        Setting("entity_profile_max_lines", "Lines in one profile", "lines", 1, 100),
        Setting("entity_profile_max_tokens", "Size of one profile", "tokens", 50, 5000),
    ),
    *_group(
        RECALL,
        "Procedures and skills offered",
        Setting("proc_catalog_enabled", "List the known skills each turn"),
        Setting("proc_catalog_max", "Skills listed", "skills", 1, 500, depends_on=("proc_catalog_enabled",)),
        Setting(
            "proc_catalog_desc_chars",
            "Longest skill description listed",
            "characters",
            20,
            500,
            depends_on=("proc_catalog_enabled",),
        ),
        Setting(
            "proc_catalog_max_chars",
            "Size of the skill list",
            "characters",
            500,
            40000,
            depends_on=("proc_catalog_enabled",),
        ),
        Setting("proc_selection_graph_primary", "Pick skills by links first"),
        Setting(
            "proc_graph_neighbors_per_seed",
            "Linked skills per match",
            "skills",
            0,
            20,
            depends_on=("proc_selection_graph_primary",),
        ),
        Setting("procedure_score_floor", "Lowest score to show a skill", "", 0.0, 1.0),
        Setting("proc_awareness_cue", "Remind Nous it has skills"),
        Setting("proc_passive_injection_enabled", "Add fitting skills unasked"),
        Setting("proc_recommended_body_max_chars", "Longest skill text shown", "characters", 200, 20000),
        Setting("embedding_skill_slots", "Skill slots filled by meaning", "slots", 0, 20),
    ),
    *_group(
        STORES,
        "Facts: what is kept",
        Setting("candidate_facts_event_limit", "Dated facts kept per episode", "facts", 1, 500),
        Setting("extraction_coverage_broadened", "Also keep events, states and details", advanced=False),
        Setting(
            "candidate_facts_stable_limit",
            "Undated facts kept per episode",
            "facts",
            1,
            100,
            depends_on=("extraction_coverage_broadened",),
        ),
        Setting("extraction_input_hardening_enabled", "Read conversations as data only", advanced=False),
        Setting("fact_min_content_chars", "Shortest fact kept", "characters", 0, 500),
        Setting("fact_native_cosine_threshold", "Likeness that makes a duplicate", "", 0.5, 1.0),
        Setting(
            "fact_dedup_threshold",
            "Likeness of a duplicate extracted fact",
            "",
            0.5,
            1.0,
            depends_on=("fact_extraction_enabled",),
        ),
        Setting("fact_dedup_tiebreaker_enabled", "Ask a model before dropping duplicates"),
        Setting("fact_band_classification_max_per_hour", "Near-duplicate checks per hour", "per hour", 1, 100000),
        Setting("entity_keys_max_per_fact", "Search keys stored per fact", "keys", 1, 50),
        Setting("entity_key_min_chars", "Shortest search key stored", "characters", 1, 50),
        Setting(
            "knowledge_extractor_max_chars",
            "Text read before older messages compact",
            "characters",
            1000,
            200000,
            depends_on=("compaction_enabled",),
        ),
        Setting(
            "extraction_enumerative_enabled",
            "Keep each item of list-like talk",
            depends_on=("fact_extraction_enabled",),
            advanced=False,
        ),
        Setting(
            "enumerative_classifier",
            "How list-like talk is found",
            depends_on=("extraction_enumerative_enabled",),
        ),
        Setting(
            "enumerative_density_threshold",
            "Share of list lines needed",
            "",
            0.0,
            1.0,
            depends_on=("extraction_enumerative_enabled",),
        ),
        Setting(
            "enumerative_min_content_chars",
            "Shortest fact from a list",
            "characters",
            0,
            500,
            depends_on=("extraction_enumerative_enabled",),
        ),
        Setting(
            "enumerative_max_facts_per_episode",
            "Most list facts per conversation",
            "facts",
            1,
            10000,
            depends_on=("extraction_enumerative_enabled",),
        ),
        Setting(
            "enumerative_max_chunks_per_episode",
            "Most list pieces read per conversation",
            "pieces",
            1,
            2000,
            depends_on=("extraction_enumerative_enabled",),
        ),
        Setting(
            "enumerative_extraction_max_per_hour",
            "List-reading model calls per hour",
            "per hour",
            1,
            100000,
            depends_on=("extraction_enumerative_enabled",),
        ),
        Setting("correction_extraction_enabled", "Learn from the owner's corrections", applies="restart"),
        Setting(
            "correction_input_max_chars",
            "Text read to find a correction",
            "characters",
            100,
            20000,
            depends_on=("correction_extraction_enabled",),
        ),
        Setting(
            "correction_max_tokens",
            "Reply length for a correction",
            "tokens",
            256,
            8192,
            depends_on=("correction_extraction_enabled",),
        ),
        Setting(
            "correction_min_principle_chars",
            "Shortest lesson kept from a correction",
            "characters",
            0,
            500,
            depends_on=("correction_extraction_enabled",),
        ),
        Setting("admission_control_enabled", "Score facts before keeping them", applies="restart"),
        Setting(
            "admission_shadow_mode",
            "Only record scores, keep every fact",
            applies="restart",
            depends_on=("admission_control_enabled",),
            advanced=False,
        ),
        Setting(
            "admission_threshold",
            "Score needed to keep a fact",
            "",
            0.0,
            1.0,
            applies="restart",
            depends_on=("admission_control_enabled",),
        ),
        Setting(
            "admission_w_utility",
            "Weight of usefulness",
            "",
            0.0,
            1.0,
            applies="restart",
            depends_on=("admission_control_enabled",),
        ),
        Setting(
            "admission_w_confidence",
            "Weight of confidence",
            "",
            0.0,
            1.0,
            applies="restart",
            depends_on=("admission_control_enabled",),
        ),
        Setting(
            "admission_w_novelty",
            "Weight of newness",
            "",
            0.0,
            1.0,
            applies="restart",
            depends_on=("admission_control_enabled",),
        ),
        Setting(
            "admission_w_recency",
            "Weight of recency",
            "",
            0.0,
            1.0,
            applies="restart",
            depends_on=("admission_control_enabled",),
        ),
        Setting(
            "admission_w_type_prior",
            "Weight of the fact's kind",
            "",
            0.0,
            1.0,
            applies="restart",
            depends_on=("admission_control_enabled",),
        ),
    ),
    *_group(
        STORES,
        "Facts: when a new one replaces an old one",
        Setting("fact_supersession_threshold", "Likeness that replaces an older fact", "", 0.0, 1.0),
        Setting("same_slot_conflict_routing_enabled", "Judge differing values of one detail"),
        Setting("fact_replacement_mode", "Check for replacements across different subjects"),
        Setting("supersession_classifier_max_per_hour", "Replacement checks per hour", "per hour", 1, 100000),
        Setting("supersession_key_resolution_enabled", "Settle same-detail conflicts when saving"),
        Setting(
            "supersession_policy",
            "Which fact wins a conflict",
            depends_on=("supersession_key_resolution_enabled",),
        ),
        Setting(
            "supersession_key_candidates_cap",
            "Older facts compared per new fact",
            "facts",
            1,
            100,
            depends_on=("supersession_key_resolution_enabled",),
        ),
        Setting(
            "supersession_sweep_max_pairs",
            "Conflicts settled per sleep cycle",
            "pairs",
            1,
            1000,
            depends_on=("supersession_key_resolution_enabled",),
        ),
        Setting("supersession_lineage_mode", "Mark facts that replaced older ones"),
        Setting("override_prior_marking_enabled", "Mark facts against common knowledge"),
        Setting("contradiction_recheck_cooldown_days", "Wait before rechecking a judged pair", "days", 0, 365),
    ),
    *_group(
        STORES,
        "Episodes and their chunks",
        Setting("transcript_max_chars", "Size of one summarized piece", "characters", 1000, 200000),
        Setting("episode_summary_max_chunks", "Pieces summarized per conversation", "pieces", 0, 50),
        Setting("transcript_message_max_chars", "Longest message kept in a transcript", "characters", 50, 100000),
        Setting("episode_lessons_max_chars", "Longest end-of-conversation reflection", "characters", 50, 100000),
        Setting("episode_seed_summary_chars", "Opening message kept as first summary", "characters", 50, 5000),
        Setting("episode_min_content_length", "Shortest conversation kept", "characters", 0, 10000),
        Setting(
            "episode_summary_max_tokens",
            "Summary length (0 is automatic)",
            "tokens",
            0,
            16000,
            depends_on=("episode_summary_enabled",),
        ),
        Setting(
            "episode_open_threads",
            "Note unfinished items in summaries",
            depends_on=("episode_summary_enabled",),
            advanced=False,
        ),
        Setting("episode_chunk_size", "Size of a stored conversation piece", "characters", 200, 4000),
        Setting("episode_chunk_overlap", "Overlap between conversation pieces", "characters", 0, 150),
        Setting("episode_chunk_min_transcript_chars", "Shortest transcript cut into pieces", "characters", 0, 10000),
        Setting(
            "episode_chunk_turn_aware",
            "Cut transcripts at whole turns",
            depends_on=("episode_summary_enabled", "episode_chunks_enabled"),
        ),
        Setting(
            "episode_chunk_max_per_episode",
            "Most pieces stored per conversation",
            "pieces",
            0,
            10000,
            depends_on=("episode_summary_enabled", "episode_chunks_enabled"),
        ),
        Setting("episode_relink_enabled", "Link conversations the live linker missed"),
        Setting(
            "episode_relink_min_age_hours",
            "Age before a conversation is relinked",
            "hours",
            1,
            720,
            depends_on=("episode_relink_enabled",),
        ),
        Setting(
            "episode_relink_max_per_cycle",
            "Conversations relinked per sleep cycle",
            "conversations",
            1,
            1000,
            depends_on=("episode_relink_enabled",),
        ),
        Setting("abandoned_recovery_enabled", "Summarize conversations left unfinished"),
        Setting(
            "abandoned_recovery_min_age_hours",
            "Idle time before recovery",
            "hours",
            1,
            720,
            depends_on=("abandoned_recovery_enabled",),
        ),
        Setting(
            "abandoned_recovery_max_per_cycle",
            "Conversations recovered per sleep cycle",
            "conversations",
            1,
            1000,
            depends_on=("abandoned_recovery_enabled",),
        ),
        Setting(
            "abandoned_recovery_min_transcript_chars",
            "Shortest transcript worth summarizing",
            "characters",
            0,
            10000,
            depends_on=("abandoned_recovery_enabled",),
        ),
        Setting(
            "abandoned_recovery_summary_fallback_enabled",
            "Use the short summary instead",
            depends_on=("abandoned_recovery_enabled",),
        ),
        Setting(
            "abandoned_recovery_min_summary_chars",
            "Shortest short summary worth using",
            "characters",
            0,
            5000,
            depends_on=("abandoned_recovery_enabled",),
        ),
        Setting(
            "abandoned_recovery_mark_abandoned_enabled",
            "Retire conversations with nothing left",
            depends_on=("abandoned_recovery_enabled",),
        ),
        Setting(
            "abandoned_recovery_mark_age_days",
            "Age before retiring an empty one",
            "days",
            1,
            365,
            depends_on=("abandoned_recovery_mark_abandoned_enabled",),
        ),
        Setting(
            "abandoned_recovery_mark_max_per_cycle",
            "Conversations closed per sleep cycle",
            "conversations",
            1,
            10000,
            depends_on=("abandoned_recovery_enabled",),
        ),
    ),
    *_group(
        STORES,
        "Documents and attachments",
        Setting("document_ingest_enabled", "Let Nous store documents it reads"),
        Setting(
            "document_chunk_size",
            "Size of a document piece",
            "characters",
            500,
            20000,
            depends_on=("document_ingest_enabled",),
        ),
        Setting(
            "document_chunk_overlap",
            "Overlap between document pieces",
            "characters",
            0,
            400,
            depends_on=("document_ingest_enabled",),
        ),
        Setting(
            "document_chunk_min_chars",
            "Shortest document stored",
            "characters",
            10,
            10000,
            depends_on=("document_ingest_enabled",),
        ),
        Setting(
            "attachments_max_per_message",
            "Files read per message",
            "files",
            1,
            10,
            depends_on=("attachments_enabled",),
        ),
        Setting("attachments_persist", "Keep the original files", depends_on=("attachments_enabled",), advanced=False),
        Setting(
            "attachments_ingest_text_files",
            "Store text files for search",
            depends_on=("attachments_enabled", "document_ingest_enabled"),
            advanced=False,
        ),
        Setting(
            "attachments_ingest_pdfs",
            "Store PDF text for search",
            depends_on=("attachments_enabled", "document_ingest_enabled"),
            advanced=False,
        ),
        Setting(
            "attachments_pdf_max_transcription_tokens",
            "Text read from a scanned PDF",
            "tokens",
            1000,
            32000,
            depends_on=("attachments_ingest_pdfs",),
        ),
        Setting(
            "result_memory_scheduled",
            "Remember scheduled job results too",
            depends_on=("result_memory_enabled",),
            advanced=False,
        ),
        Setting(
            "result_memory_min_chars",
            "Shortest result remembered",
            "characters",
            0,
            100000,
            depends_on=("result_memory_enabled",),
        ),
        Setting(
            "result_memory_summary_chars",
            "Length of a result's summary",
            "characters",
            100,
            10000,
            depends_on=("result_memory_enabled",),
        ),
        Setting(
            "result_memory_max_chars",
            "Longest result text kept",
            "characters",
            1000,
            2000000,
            depends_on=("result_memory_enabled",),
        ),
        Setting(
            "result_memory_sweep_lookback_hours",
            "How far back results are found",
            "hours",
            1,
            720,
            depends_on=("result_memory_enabled",),
        ),
        Setting(
            "result_memory_max_attempts",
            "Tries to remember one result",
            "tries",
            1,
            10,
            depends_on=("result_memory_enabled",),
        ),
    ),
    *_group(
        STORES,
        "Working memory and decisions",
        Setting("confidence_calibration_factor", "Scale on recorded decision confidence", "", 0.1, 2.0),
        Setting("auto_link_threshold", "Likeness that links two decisions", "", 0.0, 1.0),
        Setting("auto_link_max", "Links made per new decision", "links", 0, 50),
        Setting("decision_relink_on_update_enabled", "Link a decision again when edited"),
        Setting("decision_session_id_enabled", "Record each decision's conversation"),
        Setting("outside_judge_lineage_grades_enabled", "Outside judge checks follow-up task grades"),
        Setting(
            "decision_sweep_interval",
            "Time between decision reviews",
            "seconds",
            60,
            604800,
            applies="restart",
            depends_on=("decision_review_enabled",),
            advanced=False,
        ),
        Setting("working_memory_ttl_hours", "Age when working notes are deleted", "hours", 0, 8760),
        Setting(
            "working_memory_sweep_interval_seconds",
            "Time between working-note cleanups",
            "seconds",
            60,
            86400,
        ),
        Setting("working_memory_sweep_batch_size", "Working notes deleted per batch", "notes", 100, 100000),
    ),
    # Sleep and memory upkeep (batch 3). Server settings only, each for a reason:
    # - stale_scan_excluded_categories: a list.
    # - intention_calibration_enabled: a Settings validator writes it, and its parent is an autonomy switch.
    # - consolidation_audit_enabled, _retention_days, _max_inflight: an audit trail and its retention.
    # - job_fixes_enabled: it starts fix attempts on its own (an autonomy switch).
    # - rubric_outcome_model: a model name.
    # - rubric_min_dimensions, rubric_max_dimensions: no running code reads them (rubric split and merge are never
    #   called).
    # - graph_backfill_max_chunks_cross_episode: read only by scripts/backfill_f070_chunks.py, another process.
    # - graph_threshold_chunk_fact_cross, graph_threshold_chunk_chunk_cross: their gate is on another card (the
    #   cross-conversation pass runs only under chunk_cross_episode_live_enabled, on the Recall card).
    # - procedure_embed_evidence: stored procedures keep the old text until a re-embed script runs (another process).
    *_group(
        UPKEEP,
        "Sleep cycle",
        Setting("sleep_timeout", "Idle time before Nous sleeps", "seconds", 900, 604800),
        Setting("sleep_check_interval", "How often idle time is checked", "seconds", 5, 3600),
        # At least 30 days: a low value retires memories in bulk, and there is no button to bring them back.
        Setting("stale_scan_age_days", "Unused time before a note retires", "days", 30, 3650),
        Setting("dead_edge_pruning_enabled", "Remove links to retired memories"),
        Setting(
            "dead_edge_pruning_max_per_cycle",
            "Links removed per sleep",
            "links",
            1,
            100000,
            depends_on=("dead_edge_pruning_enabled",),
        ),
        Setting(
            "graph_prune_keep_history_enabled",
            "Keep conflict and time-order links",
            depends_on=("dead_edge_pruning_enabled",),
        ),
        Setting("sleep_reflection_hours", "Hours of conversations reflected on", "hours", 1, 720),
        Setting("sleep_reflection_summary_chars", "Summary read per conversation", "characters", 50, 5000),
        Setting("sleep_contradiction_fact_chars", "Fact text shown to settle conflicts", "characters", 100, 4000),
        Setting("cluster_consolidation_min_facts", "Fewest facts in a merged group", "facts", 2, 10),
        Setting("cluster_consolidation_max_facts", "Most facts in a merged group", "facts", 10, 20),
        Setting("cluster_refusal_ttl_days", "Wait before retrying a refused merge", "days", 0, 365),
    ),
    *_group(
        UPKEEP,
        "Linking memories",
        Setting("cross_type_linking_enabled", "Link memories as they are saved", applies="restart"),
        Setting(
            "cross_type_threshold",
            "New fact to decision likeness",
            "",
            0.3,
            1.0,
            depends_on=("cross_type_linking_enabled",),
        ),
        Setting(
            "cross_type_same_threshold",
            "New fact to fact likeness",
            "",
            0.3,
            1.0,
            depends_on=("cross_type_linking_enabled",),
        ),
        Setting(
            "cross_type_link_min_content_chars",
            "Shortest text linked when saved",
            "characters",
            0,
            1000,
            depends_on=("cross_type_linking_enabled",),
        ),
        Setting(
            "graph_link_candidate_window_days",
            "How far back new links look",
            "days",
            0,
            3650,
            depends_on=("cross_type_linking_enabled",),
        ),
        Setting("graph_backfill_enabled", "Link unlinked memories during sleep", applies="restart"),
        Setting(
            "graph_backfill_max_facts",
            "Facts linked per sleep",
            "facts",
            1,
            1000,
            depends_on=("graph_backfill_enabled",),
        ),
        Setting(
            "graph_backfill_max_decisions",
            "Decisions linked per sleep",
            "decisions",
            1,
            1000,
            depends_on=("graph_backfill_enabled",),
        ),
        Setting(
            "graph_backfill_max_episodes",
            "Conversations linked per sleep",
            "conversations",
            1,
            1000,
            depends_on=("graph_backfill_enabled",),
        ),
        Setting(
            "graph_backfill_max_procedures",
            "Procedures linked per sleep",
            "procedures",
            1,
            1000,
            depends_on=("graph_backfill_enabled",),
        ),
        Setting(
            "graph_backfill_min_cosine",
            "Lowest likeness of any sleep link",
            "",
            0.0,
            1.0,
            depends_on=("graph_backfill_enabled",),
        ),
        Setting("ce_backfill_enabled", "Rerank sleep link candidates", depends_on=("graph_backfill_enabled",)),
        Setting(
            "ce_backfill_top_k",
            "Candidates kept after reranking",
            "candidates",
            1,
            10,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "ce_backfill_min_score",
            "Reranker score to keep a link",
            "",
            0.0,
            1.0,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "ce_backfill_min_content_chars",
            "Shortest memory the reranker sees",
            "characters",
            0,
            2000,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "ce_backfill_min_decision_chars",
            "Shortest decision the reranker sees",
            "characters",
            0,
            2000,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "ce_backfill_threshold_fact_fact",
            "Fact to fact likeness, reranked",
            "",
            0.2,
            1.0,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "ce_backfill_threshold_fact_decision",
            "Fact to decision likeness, reranked",
            "",
            0.2,
            1.0,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "ce_backfill_threshold_fact_episode",
            "Fact to conversation likeness, reranked",
            "",
            0.2,
            1.0,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "ce_backfill_threshold_decision_decision",
            "Decision to decision likeness, reranked",
            "",
            0.2,
            1.0,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "ce_backfill_threshold_episode_episode",
            "Conversation to conversation likeness, reranked",
            "",
            0.2,
            1.0,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "ce_backfill_threshold_procedure_any",
            "Procedure link likeness, reranked",
            "",
            0.2,
            1.0,
            depends_on=("ce_backfill_enabled",),
        ),
        Setting(
            "comention_linking_enabled",
            "Link facts naming the same thing",
            depends_on=("graph_backfill_enabled",),
        ),
        Setting(
            "comention_weight",
            "Strength of a shared-name link",
            "",
            0.0,
            1.0,
            depends_on=("comention_linking_enabled",),
        ),
        Setting(
            "comention_max_edges_per_node",
            "Shared-name links per fact",
            "links",
            1,
            50,
            depends_on=("comention_linking_enabled",),
        ),
        Setting(
            "comention_min_entity_chars",
            "Shortest name linked on",
            "characters",
            1,
            100,
            depends_on=("comention_linking_enabled",),
        ),
        Setting(
            "comention_max_degree",
            "Skip names found in more facts",
            "facts",
            2,
            100,
            depends_on=("comention_linking_enabled",),
        ),
        Setting(
            "comention_max_facts_per_cycle",
            "Facts scanned for names per sleep",
            "facts",
            1,
            200000,
            depends_on=("comention_linking_enabled",),
        ),
        Setting(
            "comention_v2_enabled",
            "Improved shared-name linking",
            depends_on=("comention_linking_enabled",),
        ),
        Setting(
            "comention_index_max_facts",
            "Facts indexed for names",
            "facts",
            100,
            200000,
            depends_on=("comention_linking_enabled", "comention_v2_enabled"),
        ),
        Setting(
            "comention_v2_max_degree",
            "Skip names in more indexed facts",
            "facts",
            2,
            1000,
            depends_on=("comention_linking_enabled", "comention_v2_enabled"),
        ),
        Setting(
            "comention_min_cosine",
            "Likeness a shared-name link needs",
            "",
            0.0,
            1.0,
            depends_on=("comention_linking_enabled", "comention_v2_enabled"),
        ),
        Setting(
            "comention_prune_max_per_cycle",
            "Shared-name links tidied per sleep",
            "links",
            0,
            100000,
            depends_on=("comention_linking_enabled", "comention_v2_enabled"),
        ),
        Setting(
            "cooccurrence_linking_enabled",
            "Link facts from one conversation",
            depends_on=("graph_backfill_enabled",),
        ),
        Setting(
            "cooccurrence_weight",
            "Strength of a same-conversation link",
            "",
            0.0,
            1.0,
            depends_on=("cooccurrence_linking_enabled",),
        ),
        Setting(
            "cooccurrence_max_episodes_per_cycle",
            "Conversations scanned per sleep",
            "conversations",
            1,
            100000,
            depends_on=("cooccurrence_linking_enabled",),
        ),
        Setting(
            "cooccurrence_max_episode_facts",
            "Skip conversations with more facts",
            "facts",
            2,
            30,
            depends_on=("cooccurrence_linking_enabled",),
        ),
        Setting(
            "cooccurrence_v2_enabled",
            "Improved same-conversation linking",
            depends_on=("cooccurrence_linking_enabled",),
        ),
        Setting(
            "cooccurrence_min_cosine",
            "Likeness a same-conversation link needs",
            "",
            0.0,
            1.0,
            depends_on=("cooccurrence_linking_enabled", "cooccurrence_v2_enabled"),
        ),
        Setting(
            "cooccurrence_ordinal_window",
            "Distance between listed facts linked",
            "positions",
            0,
            100,
            depends_on=("cooccurrence_linking_enabled", "cooccurrence_v2_enabled"),
        ),
        Setting(
            "cooccurrence_max_edges_per_fact",
            "Same-conversation links per fact",
            "links",
            1,
            200,
            depends_on=("cooccurrence_linking_enabled", "cooccurrence_v2_enabled"),
        ),
        Setting(
            "cooccurrence_prune_max_per_cycle",
            "Same-conversation links tidied per sleep",
            "links",
            0,
            100000,
            depends_on=("cooccurrence_linking_enabled", "cooccurrence_v2_enabled"),
        ),
        Setting(
            "chunk_consolidation_enabled",
            "Link conversation pieces during sleep",
            depends_on=("graph_backfill_enabled",),
        ),
        Setting(
            "graph_backfill_max_chunks",
            "Pieces linked per sleep",
            "pieces",
            1,
            1000,
            depends_on=("chunk_consolidation_enabled",),
        ),
        Setting(
            "graph_threshold_chunk_fact",
            "Piece to fact likeness",
            "",
            0.3,
            1.0,
            depends_on=("chunk_consolidation_enabled",),
        ),
        Setting(
            "graph_threshold_chunk_chunk_intra",
            "Piece to piece likeness, same conversation",
            "",
            0.3,
            1.0,
            depends_on=("chunk_consolidation_enabled",),
        ),
        Setting(
            "graph_threshold_fact_fact", "Fact to fact likeness", "", 0.3, 1.0, depends_on=("graph_backfill_enabled",)
        ),
        Setting("graph_threshold_fact_decision", "Fact to decision likeness", "", 0.3, 1.0),
        Setting("graph_threshold_fact_episode", "Fact to conversation likeness", "", 0.3, 1.0),
        Setting(
            "graph_threshold_decision_decision",
            "Decision to decision likeness",
            "",
            0.3,
            1.0,
            depends_on=("graph_backfill_enabled",),
        ),
        Setting("graph_threshold_episode_episode", "Conversation to conversation likeness", "", 0.3, 1.0),
        Setting("graph_threshold_procedure_any", "Procedure link likeness", "", 0.3, 1.0),
    ),
    *_group(
        UPKEEP,
        "Learning from experience",
        Setting("procedure_learning_enabled", "Learn procedures during sleep", applies="restart"),
        Setting(
            "procedure_cluster_min_size",
            "Similar cases needed for a procedure",
            "cases",
            2,
            50,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "procedure_similarity_threshold",
            "Likeness of decisions grouped together",
            "",
            0.5,
            1.0,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "procedure_episode_similarity",
            "Likeness of lessons grouped together",
            "",
            0.5,
            1.0,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "procedure_success_rate_min",
            "Success rate a group needs",
            "",
            0.5,
            1.0,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "procedure_recency_days",
            "Newest case must be this recent",
            "days",
            1,
            3650,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "procedure_max_per_sleep",
            "Procedures learned per sleep",
            "procedures",
            1,
            10,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "procedure_staleness_days",
            "Unused days before a review",
            "days",
            7,
            3650,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "procedure_weakness_threshold",
            "Success rate that marks one weak",
            "",
            0.0,
            0.6,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "procedure_monitor_trigger_count",
            "Recoveries before a procedure is learned",
            "recoveries",
            1,
            50,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "procedure_max_per_session",
            "Procedures learned per conversation",
            "procedures",
            0,
            5,
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "job_lessons_enabled",
            "Learn from bad background job runs",
            applies="restart",
            depends_on=("procedure_learning_enabled",),
        ),
        Setting(
            "job_lessons_per_sleep",
            "Job lessons learned per sleep",
            "lessons",
            0,
            5,
            depends_on=("job_lessons_enabled",),
        ),
        Setting("procedure_outcome_attribution_enabled", "Blame procedures for own tools only"),
        Setting("rubric_enabled", "Keep a rubric for judging answers", applies="restart"),
        Setting("rubric_evolution_enabled", "Adjust the rubric from outcomes", depends_on=("rubric_enabled",)),
        Setting(
            "rubric_min_episodes_for_correlation",
            "Outcomes needed before adjusting",
            "outcomes",
            5,
            10000,
            depends_on=("rubric_evolution_enabled",),
        ),
        Setting(
            "rubric_weight_change_cap",
            "Largest weight change per adjustment",
            "",
            0.0,
            0.3,
            depends_on=("rubric_evolution_enabled",),
        ),
        Setting(
            "rubric_max_versions_per_week",
            "Rubric changes per week",
            "changes",
            1,
            7,
            depends_on=("rubric_evolution_enabled",),
        ),
        Setting("rubric_outcome_detection_enabled", "Detect how conversations turned out", applies="restart"),
    ),
    # Batch 4: kept on the server from the cards "Models, turns and tools" and "Records and server", each with why:
    # - model, background_model, browser_task_model, api_backend: free-text model and backend names (a picker later).
    # - api_timeout_connect: only the httpx backend reads it, and the backend is a server setting.
    # - web_search_daily_limit (paid searches), browser_task_max_steps and browser_task_timeout_seconds (the budget of
    #   an autonomous browser run): raising them needs a host ceiling the store does not have yet.
    # - anti_hallucination_prompt and compaction_hallucination_guard_enabled, _max_suspect_count, _fallback_enabled:
    #   checks on what Nous claims; loosening one needs a confirm step the store does not have yet.
    # - email_*: sending mail; widening it needs that confirm step.
    # - execution_ledger_*, undo_journal_*: the record of what Nous did and how to undo it; shortening or turning it
    #   off needs that confirm step and a lock.
    # - tool_call_log_enabled, model_call_text_enabled, model_call_text_retention_days, tool_input_max_chars,
    #   tool_reason_max_chars, tool_reason_enabled, model_call_log_enabled (it gates the text log),
    #   compaction_hallucination_persist_enabled (writes the flagged names to the event log): logs that keep text,
    #   where turning on or raising a cap needs that confirm step too.
    # - f026_persistence_enabled: the record of the action and claim checks' verdicts, the same.
    # - thinking_mode, thinking_budget, max_tokens, tool_timeout, keepalive_interval, tool_soft_trim_*: read by a
    #   Settings validator; programmatic_tools_timeout: also written by one (a cascade).
    # - mcp_client_max_response_bytes: read by a fresh Settings() (the MCP seed script).
    # - frame_default_models, smart_compress_exempt_tools: dict and list types.
    # - compaction_enabled: knowledge_extractor_max_chars on the What Nous stores card depends on it, and a parent
    #   must sit on its row's card.
    # - context_log_forks_enabled: read only when the heartbeat's fork is wired at start, which the scan does not see.
    # - event_bus_enabled: builds every event handler at start; a switch that builds components stays in env.
    *_group(
        TURNS,
        "Model calls",
        Setting("api_timeout_read", "Wait for a model reply", "seconds", 60, 1800, applies="restart"),
        Setting("api_background_streaming_enabled", "Stream replies of background calls"),
        Setting(
            "api_background_timeout_read",
            "Wait for a background reply",
            "seconds",
            30,
            3600,
            depends_on=("api_background_streaming_enabled",),
        ),
    ),
    *_group(
        TURNS,
        "A turn",
        Setting("frame_context_enabled", "Read requests with the previous reply"),
        Setting("frame_carry_enabled", "Keep a short reply's frame"),
        Setting("frame_short_reply_max_words", "Most words in a short reply", "words", 1, 50),
        Setting("frame_switch_min_hits", "Keyword hits that change the frame", "hits", 1, 20),
        Setting("session_idle_timeout", "Idle time before a conversation ends", "seconds", 300, 1800),
        Setting("sse_ping_interval", "Time between keep-alive pings", "seconds", 5, 60),
    ),
    *_group(
        TURNS,
        "Long conversations",
        Setting(
            "compaction_structured_facts_enabled", "List facts when summing up", depends_on=("compaction_enabled",)
        ),
        Setting("smart_compress_enabled", "Shorten long repetitive tool output"),
        Setting(
            "smart_compress_min_chars",
            "Shortest output that is shortened",
            "characters",
            500,
            1000000,
            depends_on=("smart_compress_enabled",),
        ),
        Setting(
            "smart_compress_max_k",
            "Lines kept from shortened output",
            "lines or items",
            5,
            1000,
            depends_on=("smart_compress_enabled",),
        ),
        Setting(
            "smart_compress_elbow_threshold",
            "Score drop that ends kept lines",
            "",
            0.0,
            1.0,
            depends_on=("smart_compress_enabled",),
        ),
        Setting("tool_pruning_enabled", "Trim old tool results", applies="restart"),
        Setting(
            "keep_last_tool_results",
            "Recent tool results left whole",
            "results",
            1,
            50,
            depends_on=("tool_pruning_enabled",),
        ),
        Setting(
            "tool_bulk_result_chars",
            "Size of a bulk tool result",
            "characters",
            0,
            10000000,
            depends_on=("tool_pruning_enabled",),
        ),
    ),
    *_group(
        TURNS,
        "Tools",
        Setting("stable_tool_set_enabled", "Same tools in every frame", applies="restart"),
        Setting("mcp_client_tools_per_server", "Tools in use per MCP server", "tools", 1, 200),
        Setting("mcp_client_schema_max_chars", "MCP tool input description limit", "characters", 8000, 32000),
        Setting(
            "programmatic_tools_max_concurrent",
            "Python runs at the same time",
            "runs",
            3,
            32,
            depends_on=("programmatic_tools_enabled",),
        ),
    ),
    *_group(
        TURNS,
        "Web pages",
        Setting("web_fetch_max_chars", "Text kept from a fetched page", "characters", 1000, 200000),
    ),
    # Batch 5, Background work and goals. Left as server settings until batch 6 (confirm to weaken, ceilings):
    # - autonomy switches and their counts: subtask_workers, intentions_enabled, goals_max_active_sessions,
    #   goals_reserved_slots, goals_queue_headroom, schedule_continuation_enabled, schedule_max_continuation_turns,
    #   schedule_catch_up_cap, schedule_policies_enabled and schedule_active_run_max_age_seconds (the overlap guard of
    #   scheduled runs), work_queue_max_dags_per_tick, continuation_max_concurrent, continuation_max_attempts,
    #   dag_frame_concurrency_enabled; continuation_enabled and result_inbox_enabled are in NEVER_REGISTER;
    # - approvals and execution: dag_approval_nodes_enabled, dag_approval_proceed_default_enabled, dag_max_parked_dags,
    #   dag_callback_execution_enabled, dag_workspace_safety_enabled, goal_tool_grants_enabled, schedule_guards_enabled,
    #   dag_fix_llm_dispatch_enabled (a model rewrites a failed step's prompt and reruns it);
    # - other sends: dag_delivery_telegram_enabled, result_inbox_dag_scheduled (scheduled workflow results to Telegram),
    #   and dag_result_delivery_enabled, whose Telegram leg is on by default;
    # - watchdogs and cost caps: dag_node_reaper_enabled, dag_token_budget_enforcement_enabled;
    # - models: dag_fix_llm_model.
    # After review, also left as server settings until batch 6:
    # - the agent checks itself less: subtask_hardening_enabled, subtask_report_min_summary_chars,
    #   subtask_force_tool_on_penultimate, and subtask_payload_schema_enabled, which works only with hardening on;
    # - attempt counts of autonomous work: subtask_max_attempts;
    # - sends: dag_delivery_agent_summary_enabled and its timeout (an extra agent turn that can send),
    #   dag_delivery_max_attempts, dag_delivery_batch_size and f099_quiet_hours_active_grace_minutes;
    # - watchdogs: dag_node_timeout_grace_seconds (works with the reaper and the token budget).
    # - a record of autonomous work: subtask_outcome_persistence_enabled (turning it off drops how each task ended;
    #   deferred as unsure, close to the audit trail family).
    # Not storable as they are: goals_enabled (read by build_app before the load), intention_cards_enabled,
    # goals_pacing_enabled (written by a validator), goals_timezone, the continuation timing four, dag_node_*_timeout,
    # the stall pair and the approval waits (read by a validator), dag_tick_timeout (the scan takes the shutdown drain
    # deadline for a start copy), promise_watcher_since (may be empty), dag_global_max_concurrent_by_frame and
    # schedule_guard_commands (maps). The limits of background work are on the Limits screen.
    *_group(
        BACKGROUND,
        "Background tasks",
        Setting(
            "subtask_poll_interval",
            "Time between checks for new tasks",
            "seconds",
            0.5,
            60.0,
            depends_on=("subtask_enabled",),
        ),
        Setting(
            "subtask_cleanup_timeout_seconds",
            "Wait to close a finished task",
            "seconds",
            5,
            600,
            depends_on=("subtask_enabled",),
        ),
        Setting(
            "inline_subtask_timeout",
            "Time limit of a task awaited",
            "seconds",
            10,
            3600,
            depends_on=("subtask_enabled",),
        ),
        Setting(
            "result_inbox_max_age_hours",
            "Age when a result stops showing",
            "hours",
            1,
            720,
            depends_on=("result_inbox_enabled",),
        ),
        Setting(
            "result_inbox_max_items",
            "Results shown in one turn",
            "results",
            1,
            20,
            depends_on=("result_inbox_enabled",),
        ),
        Setting("result_inbox_body_max_chars", "Length of a result's text", "characters", 200, 8000),
        Setting("status_line_enabled", "Progress line in background calls"),
    ),
    *_group(
        BACKGROUND,
        "Schedules",
        Setting(
            "schedule_check_interval",
            "Time between schedule checks",
            "seconds",
            10,
            3600,
            depends_on=("schedule_enabled",),
        ),
    ),
    *_group(
        BACKGROUND,
        "Workflows",
        Setting(
            "dag_tick_interval",
            "Time between workflow rounds",
            "seconds",
            5,
            3600,
            depends_on=("heartbeat_enabled",),
        ),
        Setting(
            "dag_delivery_bus_enabled",
            "Announce finished workflows inside Nous",
            depends_on=("heartbeat_enabled", "dag_enabled", "dag_result_delivery_enabled"),
        ),
        Setting(
            "dag_check_reconciliation_batch_size",
            "Finished check steps tidied per round",
            "steps",
            1,
            200,
            depends_on=("heartbeat_enabled", "dag_enabled"),
        ),
        Setting(
            "dag_fix_llm_timeout_seconds",
            "Time to pick a step's fix",
            "seconds",
            1.0,
            60.0,
            depends_on=("heartbeat_enabled", "dag_enabled", "dag_fix_llm_dispatch_enabled"),
        ),
    ),
    *_group(
        BACKGROUND,
        "Goals and teams",
        Setting(
            "goal_activity_enabled",
            "Show what a goal does now",
            depends_on=("goals_enabled",),
        ),
        Setting(
            "goals_tick_seconds",
            "Time between goal checks",
            "seconds",
            5,
            3600,
            applies="restart",
            depends_on=("goals_enabled",),
        ),
    ),
    *_group(
        HEARTBEAT,
        "Heartbeat",
        Setting(
            "heartbeat_tick_interval",
            "Time between heartbeat rounds",
            "seconds",
            5,
            3600,
            depends_on=("heartbeat_enabled",),
            advanced=False,
        ),
        Setting(
            "heartbeat_quiet_start",
            "Quiet hours start",
            "hour (UTC)",
            0,
            23,
            advanced=False,
        ),
        Setting(
            "heartbeat_quiet_end",
            "Quiet hours end",
            "hour (UTC)",
            0,
            23,
            advanced=False,
        ),
        Setting(
            "heartbeat_daily_token_budget",
            "Heartbeat tokens per day",
            "tokens",
            0,
            10000000,
            depends_on=("heartbeat_enabled",),
            advanced=False,
        ),
        Setting(
            "heartbeat_health_interval",
            "Time between health checks",
            "seconds",
            60,
            604800,
            depends_on=("heartbeat_enabled",),
            advanced=False,
        ),
        Setting(
            "heartbeat_self_initiated_interval",
            "Time between due-work checks",
            "seconds",
            60,
            604800,
            depends_on=("heartbeat_enabled",),
            advanced=False,
        ),
        Setting(
            "heartbeat_dynamic_sync_ticks",
            "Rounds between reloads of added checks",
            "rounds",
            0,
            10000,
            depends_on=("heartbeat_enabled",),
        ),
    ),
    # Batch 5, Heartbeat, alerts and companion. Left as server settings until batch 6: heartbeat_enabled,
    # event_loop_watchdog_enabled and memory_write_health_enabled (watchdogs), heartbeat_tuning_enabled and its
    # interval (the heartbeat may make its own checks less sensitive), heartbeat_model and a2ui_compose_model
    # (models), a2ui_compose_max_per_hour (a cost cap), a2ui_action_rate_per_minute (the companion's guard on taps),
    # a2ui_agent_actions_enabled (execution), a2ui_push_enabled and a2ui_telegram_notify_enabled (sends). Not storable:
    # a2ui_enabled (read by build_app before the load). After review, also left as server settings until batch 6:
    # event_loop_watchdog_timeout_seconds (a watchdog); the seven fault_detector_* tunings (each can relax a fault
    # alert, for example a baseline of 500 runs needs 505 runs before the alert can fire); and
    # a2ui_agent_action_timeout_seconds (also the window that refuses a second tap).
    *_group(
        HEARTBEAT,
        "Companion app",
        Setting(
            "companion_proof_required",
            "Cards need pairing or sign-in",
            depends_on=("a2ui_enabled",),
            advanced=False,
        ),
        Setting(
            "companion_chat_enabled",
            "Chat in the companion app",
            depends_on=("a2ui_enabled",),
            advanced=False,
        ),
        Setting(
            "companion_updates_telegram",
            "Send updates to Telegram too",
            depends_on=("companion_chat_enabled",),
            advanced=False,
        ),
        Setting(
            "a2ui_compose_timeout_seconds",
            "Time to compose one app screen",
            "seconds",
            5,
            300,
            depends_on=("a2ui_enabled", "a2ui_compose_enabled"),
        ),
        Setting(
            "a2ui_app_stale_after_s",
            "When an app shows as stale",
            "seconds",
            60,
            604800,
            depends_on=("a2ui_enabled", "a2ui_compose_enabled"),
        ),
        Setting("a2ui_page_cards_enabled", "Allow offline HTML pages", depends_on=("a2ui_enabled",)),
        Setting("a2ui_page_cards_ask_first", "Ask before opening a new page", depends_on=("a2ui_page_cards_enabled",)),
        Setting(
            "a2ui_max_live_pages", "Pages kept open at once", "pages", 1, 50, depends_on=("a2ui_page_cards_enabled",),
        ),
        Setting(
            "a2ui_page_max_bytes", "Maximum page size", "bytes", 1, 5_000_000, depends_on=("a2ui_page_cards_enabled",),
        ),
        Setting(
            "a2ui_page_publish_timeout_seconds", "Time to publish a page", "seconds", 10, 900,
            depends_on=("a2ui_page_cards_enabled",),
        ),
        Setting(
            "a2ui_max_live_apps",
            "Apps kept open at once",
            "apps",
            1,
            50,
            depends_on=("a2ui_enabled", "a2ui_compose_enabled"),
        ),
        Setting(
            "a2ui_push_timeout_seconds",
            "Wait for phone notifications",
            "seconds",
            1,
            120,
            depends_on=("a2ui_enabled", "a2ui_push_enabled"),
        ),
        Setting(
            "a2ui_outbox_replay_window",
            "Updates resent when the app reconnects",
            "updates",
            1,
            10000,
            depends_on=("a2ui_enabled",),
        ),
        Setting(
            "a2ui_surface_retention_days",
            "Days a closed card is kept",
            "days",
            0,
            3650,
            depends_on=("a2ui_enabled",),
        ),
        Setting(
            "a2ui_outbox_nonlive_retention_hours",
            "Hours closed cards' updates are kept",
            "hours",
            1,
            8760,
            depends_on=("a2ui_enabled",),
        ),
    ),
    *_group(
        RECORDS,
        "What is recorded",
        Setting("loop_numbers_enabled", "Show what finished work cost"),
        Setting(
            "tool_notes_enabled",
            "Learn notes from tool mistakes",
            applies="restart",
            depends_on=("tool_call_log_enabled",),
        ),
    ),
    *_group(
        COMMITMENTS,
        "Timing and classification",
        Setting("promise_watcher_interval_seconds", "Minutes between checks", "seconds", 60, 3600,
                depends_on=("promise_watcher_enabled",)),
        Setting("promise_watcher_max_items", "Promises per check", "promises", 1, 50,
                depends_on=("promise_watcher_enabled",)),
        Setting("promise_gate_classifier_model", "Model that judges promises",
                depends_on=("promise_gate_classifier_enabled",)),
        Setting("promise_gate_default_due_minutes", "Default time to keep a promise", "minutes", 5, 10080,
                depends_on=("promise_gate_enabled",)),
        Setting("promise_gate_grace_seconds", "Grace after the due time", "seconds", 0, 86400),
    ),
    *_group(GUARDS, "Actions", Setting("action_check_mode", "Email and file deletions")),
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
