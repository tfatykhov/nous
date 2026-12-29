"""Worker options (F123): what a caller may choose for one background worker.

``spawn_task`` and a workflow's subtask nodes may name a ``persona`` (a skill the owner approved as a role, at the
version the owner approved), a ``model`` (one of the owner's list) and ``only_tools`` (a list of tool names and
``set:<name>`` entries: the worker gets those tools and its final report, nothing else). ``spawn_sync`` takes
``only_tools`` and ``model``, ``schedule_task`` takes ``model``. Work that sets none of them takes no path of this
module.

The switch, the model list, the tool sets and the roles are the owner's settings (``nous/autonomy/registry.py``, the
Team tab of the dashboard), read from the shared settings at each use and never copied. ``usable`` is the one switch:
the owner's, and ``NOUS_SUBTASK_HARDENING_ENABLED``. It decides whether options may be asked for and whether work that
carries them may run. What such a worker may call does not read it: that follows from the row's stamp alone
(``worker_tools_of``).

The stamp is ``heart.subtasks.metadata["worker"]``: ``{"persona": {"name", "id", "version"}, "tools": [names]}``, each
key only when asked, the names resolved and sorted when the row was made. A node keeps ``{"persona": name,
"only_tools": [names]}`` in ``dag_nodes.worker_options``, null for a node with none; its ``tools`` column is not read.

Standard library imports only at module level: ``nous.config`` and ``nous.api.execution_context`` import this module.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

FINAL_REPORT = "submit_final_report"
STAMP_KEY = "worker"
NODE_TYPE = "subtask"  # the one node type that takes options
SET_PREFIX = "set:"
PERSONA_TAG = "skill"
PERSONA_MAX_CHARS = 12000
# A stamp that asks for tools in a way this version cannot read: the worker may only send its final report.
LOCKED: frozenset[str] = frozenset()
_NAME_ECHO_CHARS = 80

SETS_MAX = 12
SET_TOOLS_MAX = 40
MODELS_MAX = 10
ROLES_MAX = 30
_SET_NAME = re.compile(r"[a-z][a-z0-9_-]{0,30}")
# The tools a member's task may be given: reading, the web and its own folder. Nothing that writes memory, cancels,
# sends, schedules, starts work or runs code on the server. browser_task only for a goal it is allowed to, the tools of
# the sandbox only for a goal the owner allowed it. Besides these, the tools of one connected service that the
# owner allowed to the goal, with team_tools.CONNECTED_WITH and nothing else. Every member gets read_skill.
TEAM_TOOLS: frozenset[str] = frozenset(
    {
        "box_keep",
        "box_run",
        "browser_task",
        "cache_retrieve",
        "get_procedure",
        "list_decisions",
        "read_file",
        "read_goal_file",
        "read_skill",
        "recall_deep",
        "web_fetch",
        "web_search",
        "write_file",
    }
)
TYPES_MAX = 12
TYPE_NAME_MAX = 24
TYPE_ABOUT_MAX = 200
# No underscore and short: "<Type> 1" is a member's name (``team_tools._MEMBER``).
_TYPE_NAME = re.compile(rf"[a-z][a-z0-9-]{{0,{TYPE_NAME_MAX - 1}}}")
_TYPE_KEYS = frozenset({"about", "tools", "role", "model"})
_TYPE_TEXT = re.compile(r"\S(?:[^\x00-\x1f]{0,118}\S)?")
# The member types every coordinator has with no setup. The owner's saved value is laid over them (``member_types``):
# a saved type of the same name replaces one, a saved null hides one, and one added here later appears by itself.
BUILTIN_TYPES: dict[str, dict[str, Any]] = {
    "researcher": {
        "about": "Finds and reads sources on the web.",
        "tools": ["cache_retrieve", "web_fetch", "web_search", "write_file"],
    },
    "builder": {
        "about": "Writes and runs code in the goal's sandbox, so only for a goal that has the sandbox.",
        "tools": ["box_keep", "box_run", "cache_retrieve", "read_goal_file", "web_fetch", "web_search", "write_file"],
    },
    "analyst": {
        "about": "Studies what Nous already knows (its files, memory and decisions) and never goes online.",
        "tools": ["get_procedure", "list_decisions", "read_file", "recall_deep", "write_file"],
    },
    "writer": {
        "about": "Writes documents from Nous's files and memory and never goes online.",
        "tools": ["cache_retrieve", "get_procedure", "read_file", "recall_deep", "write_file"],
    },
    "data-worker": {
        "about": "Fetches data from the web and works on it with scripts in the goal's sandbox.",
        "tools": ["box_keep", "box_run", "read_goal_file", "web_fetch", "write_file"],
    },
}
# Any model id; that it is one of the choices offered is asked when the list is saved.
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,99}")

# The tool sets until the owner changes them. box is for a team's members, while the owner has the sandbox on.
DEFAULT_SETS: dict[str, tuple[str, ...]] = {
    "research": ("cache_retrieve", "web_fetch", "web_search"),
    "memory": ("list_decisions", "read_file", "recall_deep"),
    "writing": ("cache_retrieve", "read_file", "write_file"),
    "coding": ("read_file", "write_file"),
    "box": ("box_keep", "box_run", "cache_retrieve", "read_goal_file", "web_fetch", "web_search", "write_file"),
}
# The models the owner can pick besides the two configured ones, and what each is for.
MODEL_NOTES: dict[str, str] = {
    "claude-opus-5-6": "Strongest: precise or high-stakes work, hard reasoning, audits of such work. Costliest.",
    "claude-opus-5-5": "Strong: precise or high-stakes work, hard reasoning. The generation before Opus 5.6.",
    "claude-sonnet-5-6": "Clear-spec implementation, research, integration, routine checks.",
    "claude-sonnet-5-5": "Clear-spec implementation, research, routine checks. The generation before Sonnet 5.6.",
    "claude-haiku-5-5": "Fastest and cheapest: lookups, extraction, simple summaries. Weaker on long reasoning.",
}
# A team build's difficulty, as its lead rates it, picks the member's model among these known tiers, cheapest first
# (``model_for``). DIFFICULTY_POLICY is stored with each choice: raise it when the rule changes. Each tier's older model
# comes before its newer one, so an owner's list that still names the 5.5 models keeps working and a retry moves up.
MODEL_TIERS = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-opus-5-5", "claude-opus-5-6")
DIFFICULTIES = ("simple", "standard", "hard")
DIFFICULTY_POLICY = 3
# Tools a list may not name although a task may use them: they change Nous's own rules, schedules or records, run code
# that can call any other tool, or store work that another turn takes up. A tool that starts other work and the
# harness's per-turn tools are refused too.
NOT_LISTABLE: frozenset[str] = frozenset(
    {
        "complete_initiation",
        "compose_surface",
        "publish_page",
        "create_censor",
        "dag_manage",
        "heartbeat_check_create",
        "heartbeat_check_manage",
        "learn_skill",
        "push_surface",
        "resolve_decisions",
        "run_python",
        "schedule_task",
        "spawn_sync",
        "store_identity",
    }
)


class WorkerOptionsError(ValueError):
    """Options that cannot be used; the message is the reason, for the caller."""


# ---- the switch and the model list ------------------------------------------------------------------------------


def usable(settings: Any) -> bool:
    """Whether worker options may be asked for, and work that carries them may run."""
    return (
        getattr(settings, "worker_options_mode", "off") == "on"
        and getattr(settings, "subtask_hardening_enabled", False) is True
    )


def off_reason() -> str:
    """Why options cannot be used while ``usable`` is False."""
    return (
        "a persona and a tool list for a task are off: the owner switches them on on the dashboard (Limits and tools, "
        "Team), and the server needs NOUS_SUBTASK_HARDENING_ENABLED=true"
    )


def configured_models(settings: Any) -> tuple[str, ...]:
    """A chat override must not change the list of models assigned to workers."""
    directory = getattr(settings, "_model_providers", None)
    main = settings.model
    if isinstance(getattr(directory, "revision", None), int) and directory.revision:
        main = directory.profile.default or directory.defaults["chat"]
    return tuple(dict.fromkeys([settings.background_model, main]))


def model_list(settings: Any) -> tuple[str, ...]:
    """The models a caller may name, in order: the owner's list, or the two configured models while it is empty."""
    return tuple(settings.worker_models) or configured_models(settings)


def configured(settings: Any, model: str) -> bool:
    """A name from the owner’s saved profile, or a built-in Claude id on a legacy installation."""
    directory = getattr(settings, "_model_providers", None)
    if getattr(directory, "revision", 0) and isinstance(directory.revision, int):
        return directory.profile.available(model, directory.claude)
    return model.startswith("claude-") and "/" not in model


def model_choices(settings: Any) -> dict[str, str]:
    """The models the owner can pick, in order, each with its note ("" for one without)."""
    ids = dict.fromkeys([*configured_models(settings), *MODEL_NOTES, *settings.worker_models])
    directory = getattr(settings, "_model_providers", None)
    if getattr(directory, "revision", 0) and isinstance(directory.revision, int):
        ids.update(dict.fromkeys(m.id for m in directory.profile.models if configured(settings, m.id)))
        if directory.profile.chatgpt:
            ids.update(dict.fromkeys(directory.profile._plan))
    return {model: MODEL_NOTES.get(model, "") for model in ids}


def model_for(settings: Any, difficulty: str) -> str | None:
    """The model of a team build of ``difficulty``, from the owner's list (``model_list``), Claude models only: simple
    the lowest known tier, hard the highest, standard the background model if allowed, else Sonnet, else the lowest.
    No known tier: the allowed background model, else the only allowed model. None: a model must be named."""
    allowed = [model for model in model_list(settings) if model.startswith("claude-") and configured(settings,model)]
    tiers = [model for model in MODEL_TIERS if model in allowed]
    background = settings.background_model if settings.background_model in allowed else None
    if not tiers:  # no order is guessed for models of other names
        return background or (allowed[0] if len(allowed) == 1 else None)
    if difficulty == "simple":
        return tiers[0]
    if difficulty == "hard":
        return tiers[-1]
    return background or next((model for model in reversed(tiers) if "-sonnet-" in model), tiers[0])


def retry_model(settings: Any, previous: str, picked: str) -> tuple[str, str]:
    """The model and source for a difficulty retry. Keep a stronger pick or move up one allowed tier."""
    if previous not in MODEL_TIERS:
        return picked, "difficulty"
    allowed = model_list(settings)
    higher = MODEL_TIERS[MODEL_TIERS.index(previous) + 1:]
    if picked in higher:
        return picked, "difficulty"
    for model in higher:
        if model in allowed:
            return model, "escalated"
    return (previous if previous in allowed else picked), "difficulty"


def model_problem(settings: Any, model: str | None) -> str | None:
    """Why ``model`` may not be asked for, or None. Nothing is checked while options are not usable, or for no model.
    Asked only when work is created: work that exists keeps the model it has."""
    if not model or not usable(settings):
        return None
    models = model_list(settings)
    if model in models:
        return None
    return (
        f"model {str(model)[:_NAME_ECHO_CHARS]!r} is not on the owner's model list. Use one of: {', '.join(models)}, "
        "or leave model out."
    )


def models_problem(value: Any) -> str | None:
    """Why ``value`` is not a model list the owner may save, or None. That each is a known model is ``model_choices``'
    to say."""
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        return "The models must be a list of models."
    if len(value) > MODELS_MAX:
        return f"The list can hold at most {MODELS_MAX} models."
    if len(set(value)) != len(value):
        return "That model is already in the list."
    if not all(_MODEL_ID.fullmatch(item) for item in value):
        return "Each entry must be one of the models offered."
    return None


# ---- tool lists -------------------------------------------------------------------------------------------------


def reach(name: str) -> tuple[bool, bool]:
    """``(reads private things, can send out)`` of a tool. A tool that does not state one counts as having it."""
    from nous.api.tool_classes import tool_class

    cls = tool_class(name)
    if cls is None:
        return True, True
    return cls.reads_private is not False, cls.sends_out is not False


def unlistable(name: str) -> str | None:
    """Why a tool list may not name this tool, or None."""
    from nous.api.tool_classes import TOOL_CLASSES, tool_class
    from nous.autonomy.tool_guard import HARNESS_TOOLS

    cls = tool_class(name)
    if cls is None or (name not in TOOL_CLASSES and not name.startswith("mcp__")):
        return "there is no such tool"
    if cls.spawns:
        return "it starts other work"
    if name in HARNESS_TOOLS:
        return "Nous adds it itself when it is needed"
    if name in NOT_LISTABLE:
        return "it is not available to a task with a tool list"
    if reach(name) == (True, True):
        return "it both reads private things and can send things out"
    return None


def list_problem(names: Sequence[str], words: Callable[[str], str] = str) -> str | None:
    """Why these tools may not make one list, or None: the one rule for a task's list, a node's and a saved set.
    ``words`` names a tool in the sentence."""
    if not names:
        return "a tool list needs at least one tool"
    for name in names:
        why = unlistable(name)
        if why is not None:
            return f"{words(name[:_NAME_ECHO_CHARS])} cannot be listed: {why}"
    private = [words(name) for name in names if reach(name)[0]]
    out = [words(name) for name in names if reach(name)[1]]
    if private and out:
        return f"one list cannot both read private things ({', '.join(private)}) and send things out ({', '.join(out)})"
    return None


READ_ONLY_TOOLS_MAX = 40
_CONNECTED_TOOL = re.compile(r"mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+")


def read_only_tools_problem(value: Any) -> str | None:
    """Why ``value`` is not the owner's list of connected tools that only read, or None: names of a connected
    service's tools (``mcp__<server>__<tool>``), each once. A tool of the sandbox's services is not one: how it reads is
    not known here. send_email and send_file are no such name, so a plan step that waits always holds them."""
    from nous.api.tool_classes import SANDBOX_SERVICE_PREFIX

    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        return "Connected tools that only read must be a list of tool names."
    if len(value) > READ_ONLY_TOOLS_MAX:
        return f"The list can hold at most {READ_ONLY_TOOLS_MAX} tools."
    if any(item.startswith(SANDBOX_SERVICE_PREFIX) for item in value):
        return "A tool of a sandbox service cannot be listed: how it reads is not known."
    if not all(_CONNECTED_TOOL.fullmatch(item) for item in value):
        return "Each entry must be the name of a connected service's tool, such as mcp__docs__search."
    if len(set(value)) != len(value):
        return "That tool is already in the list."
    return None


PRIVATE_SKILLS_MAX, PRIVATE_SKILL_CHARS = 60, 100
PUBLIC_FACTS_MAX, PUBLIC_FACT_CHARS = 30, 120
SHAREABLE_FOLDERS_MAX, SHAREABLE_FOLDER_PARTS, CLOSED_FOLDERS_MAX = 10, 4, 30
# Closed to members that go online whatever the owner lists, compared casefolded: the folders of Nous's own work (a
# session's notes and tasks, goals, attachments, jobs, undo copies, skill files: members read skills only by read_skill,
# which keeps the owner's private ones closed) and those of the owner's private things.
CLOSED_FOLDERS = frozenset(
    {
        "intentions",
        "goals",
        "attachments",
        "claude-jobs",
        ".nous-undo",
        "skills",
        "secrets",
        "health",
        "health-data",
        "identity",
    }
)
PUBLIC_FACT_ALNUM_MIN = 3  # a shorter fact, or a piece of a word, never clears a detail of a brief
ALL_FOLDERS = "*"  # in the shareable list: every workspace file that is not under a closed folder


def _has_control(text: str) -> bool:
    return any(char < " " or char == "\x7f" for char in text)


def _lines_problem(value: Any, what: str, most: int, chars: int) -> str | None:
    """Why ``value`` is not a list of at most ``most`` short lines, each once whatever its case, or None."""
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        return f"{what} must be a list of words."
    if len(value) > most:
        return f"The list can hold at most {most} entries."
    if not all(1 <= len(item) <= chars for item in value):
        return f"Each entry must be 1 to {chars} characters."
    if not all(item == item.strip() and not _has_control(item) for item in value):
        return "An entry cannot start or end with a space, or hold a line break or a tab."
    if len({item.casefold() for item in value}) != len(value):
        return "That entry is already in the list."
    return None


def private_skills_problem(value: Any) -> str | None:
    """Why ``value`` is not the owner's list of skills members of a team may not read, or None: skill names, each once
    whatever its case."""
    return _lines_problem(value, "Skills members may not read", PRIVATE_SKILLS_MAX, PRIVATE_SKILL_CHARS)


def public_facts_problem(value: Any) -> str | None:
    """Why ``value`` is not the owner's list of public facts about themselves, or None: short lines, each once whatever
    its case, each with at least ``PUBLIC_FACT_ALNUM_MIN`` letters or digits."""

    problem = _lines_problem(value, "Your public facts", PUBLIC_FACTS_MAX, PUBLIC_FACT_CHARS)
    if problem is None and any(sum(ch.isalnum() for ch in item) < PUBLIC_FACT_ALNUM_MIN for item in value):
        return f"Each fact must hold at least {PUBLIC_FACT_ALNUM_MIN} letters or digits."
    return problem


def folders_problem(value: Any) -> str | None:
    """Why ``value`` is not the owner's list of workspace folders whose files online members may get, or None: each a
    relative path of 1 to 4 parts joined by ``/``, none hidden or ``..``, and not under ``CLOSED_FOLDERS``; or
    ``ALL_FOLDERS``, every folder that is not closed."""
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        return "Folders online members may read must be a list of folders."
    if len(value) > SHAREABLE_FOLDERS_MAX:
        return f"The list can hold at most {SHAREABLE_FOLDERS_MAX} folders."
    for item in value:
        if problem := _folder_problem(item):
            return problem
        if (top := item.split("/")[0]).casefold() in CLOSED_FOLDERS:
            return f"{top} cannot be listed: it holds Nous's own work or private things, closed to online members."
    if len(set(value)) != len(value):
        return "That folder is already in the list."
    return None


def closed_folders_problem(value: Any) -> str | None:
    """Why ``value`` is not the owner's list of folders closed to online members besides ``CLOSED_FOLDERS``, or None:
    entries as ``folders_problem`` takes them, each once whatever its case, none closed already."""
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        return "Folders closed to online members must be a list of folders."
    if len(value) > CLOSED_FOLDERS_MAX:
        return f"The list can hold at most {CLOSED_FOLDERS_MAX} folders."
    for item in value:
        if item == ALL_FOLDERS:
            return "* cannot be closed: list the folders to close."
        if problem := _folder_problem(item):
            return problem
        if item.split("/")[0].casefold() in CLOSED_FOLDERS:
            return f"{item} is already closed: Nous's own folders and its private ones always are."
    if len({item.casefold() for item in value}) != len(value):
        return "That folder is already in the list."
    return None


def _folder_problem(item: str) -> str | None:
    if "\\" in item:
        return "Join the parts of a folder with /, not \\."
    parts = item.split("/")
    if not 1 <= len(parts) <= SHAREABLE_FOLDER_PARTS or "" in parts or _has_control(item):
        return f"Each entry must be a workspace folder, such as sites or a/b: 1 to {SHAREABLE_FOLDER_PARTS} parts."
    if any(part.startswith(".") for part in parts):
        return "A folder cannot be hidden or hold a part that starts with a dot, such as .. or .git."
    return None


def closed_under(parts: Sequence[str], closed: Sequence[str]) -> str | None:
    """The closed folder a path of ``parts`` (below the workspace) sits in, compared part by part casefolded: one of
    ``CLOSED_FOLDERS`` as ``parts`` spell it, or one of the owner's ``closed`` (``Settings.team_closed_folders``) as
    listed; None for none."""
    folded = [part.casefold() for part in parts]
    if folded[:1] and folded[0] in CLOSED_FOLDERS:
        return parts[0]
    for folder in closed:
        above = folder.casefold().split("/")
        if folded[: len(above)] == above:
            return folder
    return None


def _member_tools() -> frozenset[str]:
    from nous.api.tool_classes import BOX_TOOLS, MEMBER_ONLY_TOOLS

    return BOX_TOOLS | MEMBER_ONLY_TOOLS


def resolve_tools(entries: Any, sets: Mapping[str, Sequence[str]], *, box: bool = False) -> tuple[str, ...]:
    """The tools a list names, sorted, each once: tool names, and ``set:<name>`` for a set of ``sets``. Raises
    WorkerOptionsError for a list that may not stand. ``box``: the list may name the tools of the sandbox and
    ``MEMBER_ONLY_TOOLS``, which only a member of a team gets."""
    if not isinstance(entries, (list, tuple)) or not all(isinstance(entry, str) for entry in entries):
        raise WorkerOptionsError('only_tools must be a list of tool names and sets, such as ["set:research"]')
    names: list[str] = []
    for entry in entries:
        if not entry.startswith(SET_PREFIX):
            names.append(entry)
            continue
        if entry.removeprefix(SET_PREFIX) not in sets:
            known = ", ".join(f"{SET_PREFIX}{name}" for name in sorted(sets)) or "none"
            raise WorkerOptionsError(f"only_tools: there is no {entry[:_NAME_ECHO_CHARS]!r} (the sets: {known})")
        names += sets[entry.removeprefix(SET_PREFIX)]
    resolved = tuple(sorted(set(names)))
    problem = list_problem(resolved)
    if problem is not None:
        raise WorkerOptionsError(f"only_tools: {problem}")
    if not box and (named := _member_tools().intersection(resolved)):
        raise WorkerOptionsError(f"only_tools: {', '.join(sorted(named))}: only a member of a team gets it")
    return resolved


def _set_problem(name: Any, tools: Any, words: Callable[[str], str]) -> str | None:
    """Why one set may not stand, or None."""
    if not isinstance(name, str) or not _SET_NAME.fullmatch(name):
        return "A set's name must be lowercase letters, digits, - or _, starting with a letter."
    if not isinstance(tools, (list, tuple)) or not all(isinstance(tool, str) for tool in tools):
        return f"The set {name} must be a list of tools."
    if len(tools) > SET_TOOLS_MAX or len(set(tools)) != len(tools):
        return f"The set {name} can name at most {SET_TOOLS_MAX} tools, each once."
    problem = list_problem(tools, words)
    return None if problem is None else f"The set {name}: {problem}."


def sets_problem(value: Any, words: Callable[[str], str] = str) -> str | None:
    """Why ``value`` is not tool sets the owner may save, or None: every set obeys the rule of one list."""
    if not isinstance(value, Mapping) or not value:
        return "Keep at least one tool set."
    if len(value) > SETS_MAX:
        return f"There can be at most {SETS_MAX} tool sets."
    return next((p for name, tools in value.items() if (p := _set_problem(name, tools, words)) is not None), None)


def usable_sets(value: Any, words: Callable[[str], str] = str) -> tuple[dict[str, Any], dict[str, str]]:
    """The saved sets that may stand now, and the others by name with why not: a set saved before a tool was judged
    differently. A task that names one of the others is refused."""
    return _usable(value, lambda name, tools: _set_problem(name, tools, words))


def _usable(value: Any, problem: Callable[[Any, Any], str | None]) -> tuple[dict[str, Any], dict[str, str]]:
    if not isinstance(value, Mapping):
        return {}, {}
    problems = {str(name): problem(name, item) for name, item in value.items()}
    kept = {name: item for name, item in value.items() if problems[str(name)] is None}
    return kept, {name: why for name, why in problems.items() if why is not None}


def _type_problem(name: Any, member_type: Any, words: Callable[[str], str]) -> str | None:
    """Why one member type may not stand, or None. Its role and model are checked against the other settings when it is
    saved (``nous.autonomy.team.types_stored_problem``) and again when a task is given out."""
    if not isinstance(name, str) or not _TYPE_NAME.fullmatch(name):
        return (
            f"A type's name must be lowercase letters, digits or -, starting with a letter, at most {TYPE_NAME_MAX} "
            "characters."
        )
    if member_type is None:  # hides a built-in type
        return None if name in BUILTIN_TYPES else f"Only a built-in type can be hidden, and {name} is not one."
    if not isinstance(member_type, Mapping) or not {"about", "tools"} <= member_type.keys() <= _TYPE_KEYS:
        return f"The type {name} needs about and tools, and may have a role and a model."
    about = member_type["about"]
    if not isinstance(about, str) or not about or " ".join(about.split()) != about or len(about) > TYPE_ABOUT_MAX:
        return f"The type {name}: about must be one plain sentence of at most {TYPE_ABOUT_MAX} characters."
    for key in ("role", "model"):
        if key in member_type and not (isinstance(member_type[key], str) and _TYPE_TEXT.fullmatch(member_type[key])):
            return f"The type {name}: its {key} must be a name, or left out."
    tools = member_type["tools"]
    if not isinstance(tools, (list, tuple)) or not all(isinstance(tool, str) for tool in tools):
        return f"The type {name} must name a list of tools."
    if len(tools) > SET_TOOLS_MAX or len(set(tools)) != len(tools):
        return f"The type {name} can name at most {SET_TOOLS_MAX} tools, each once."
    problem = list_problem(tools, words)
    if problem is not None:
        return f"The type {name}: {problem}."
    if outside := [words(tool) for tool in tools if tool not in TEAM_TOOLS]:
        return f"The type {name}: {', '.join(outside)} cannot be given to a member of a team."
    return None


def types_problem(value: Any, words: Callable[[str], str] = str) -> str | None:
    """Why ``value`` is not member types the owner may save, or None: each has a sentence on what it is for and tools
    that obey the rule of one list and that a member may have, or is null to hide the built-in type of its name."""
    if not isinstance(value, Mapping):
        return "Member types must be named types."
    if len(value) > TYPES_MAX:
        return f"There can be at most {TYPES_MAX} member types."
    return next((p for name, item in value.items() if (p := _type_problem(name, item, words)) is not None), None)


def member_types(settings: Any) -> dict[str, Mapping[str, Any]]:
    """The member types a coordinator may give now: the built-in ones with the owner's saved value laid over them."""
    merged = {**BUILTIN_TYPES, **settings.worker_member_types}
    return {name: member_type for name, member_type in merged.items() if member_type is not None}


def usable_types(value: Any, words: Callable[[str], str] = str) -> tuple[dict[str, Any], dict[str, str]]:
    """The saved member types that may stand now, and the others by name with why not. A task given one of the others
    is refused as a type there is not. One of them that changed a built-in type hides it (null): the owner changed
    that type, so the built-in tools do not come back in its place."""
    kept, skipped = _usable(value, lambda name, item: _type_problem(name, item, words))
    return {**kept, **{name: None for name in skipped if name in BUILTIN_TYPES}}, skipped


def sends_out(worker_tools: frozenset[str] | None) -> bool:
    """Whether a list holds a tool that sends things out: such a task's prompt is built without stored memory."""
    return any(reach(name)[1] for name in worker_tools or ())


def frame_note(tools: Sequence[str] | None, frame_type: str | None, settings: Any) -> str | None:
    """The note on listed tools the task's frame does not offer, or None."""
    if not tools or not frame_type or getattr(settings, "stable_tool_set_enabled", False):
        return None
    from nous.api.runner import FRAME_TOOLS

    offered = FRAME_TOOLS.get(frame_type)
    if offered is None or "*" in offered:
        return None
    missing = [name for name in tools if name not in offered]
    if not missing:
        return None
    return f"the frame '{frame_type}' does not offer {', '.join(missing)}, so the task will not have it"


def may_call(worker_tools: frozenset[str], tool_name: str) -> bool:
    """Whether a turn with this ``ExecutionContext.worker_tools`` may call the tool: one of its names, or its report."""
    return tool_name in worker_tools or tool_name == FINAL_REPORT


def refusal_text(tool_name: str, worker_tools: frozenset[str]) -> str:
    """The refusal of a tool a listed worker may not call."""
    names = ", ".join(sorted(worker_tools | {FINAL_REPORT}))
    return f"Tool error: '{tool_name}' is not available in this task. The tools of this task: {names}."


def named_tools_outside(body: str, tools: Iterable[str]) -> list[str]:
    """The tools ``body`` names that a worker with this list does not have, sorted. A name without an underscore counts
    in backticks only: alone it is an ordinary word."""
    from nous.api.tool_classes import TOOL_CLASSES

    return sorted(
        name
        for name in TOOL_CLASSES.keys() - set(tools) - {FINAL_REPORT}
        if re.search(rf"\b{re.escape(name)}\b" if "_" in name else rf"`{re.escape(name)}`", body)
    )


def persona_note(persona: Persona | None, tools: Sequence[str] | None) -> str | None:
    """The note on a persona whose text names tools a listed worker will not have, or None."""
    names = named_tools_outside(persona.body, tools) if persona is not None and tools else []
    if not names:
        return None
    return f"persona '{persona.name}' names tools this task will not have: {', '.join(names)}"


# ---- what the model sees while options are on -------------------------------------------------------------------

_MODEL_TEXT = "Optional. A model id from the owner's list; an id outside it is refused with the list."
_PERSONA_TEXT = (
    "Optional. The name of a skill the owner approved as a role: its text is placed in the worker's prompt, which then "
    "works as that skill says."
)
_TOOLS_TEXT = (
    "Optional. The only tools the worker gets besides its final report: tool names, and set:<name> for one of the "
    "owner's sets (such as set:research). One list cannot both read private things (memory, files) and send things "
    "out (the web), and holds no tool that does both. Omitted: the usual tools."
)
_OFFERED = frozenset({"spawn_task", "spawn_sync", "schedule_task", "dag_create"})


def offered_copy(tool: dict[str, Any]) -> dict[str, Any]:
    """A spawn tool's definition with the options it takes: a copy, so the registered schema and its cache stay as they
    are. Any other tool's definition is returned as it is. The text is fixed, so every request carries the same bytes
    while options are on."""
    name = tool.get("name")
    if name not in _OFFERED:
        return tool
    out = copy.deepcopy(tool)
    properties = out["input_schema"]["properties"]
    only_tools = {"type": "array", "items": {"type": "string"}, "description": _TOOLS_TEXT}
    persona = {"type": "string", "description": _PERSONA_TEXT}
    lead = added = ""
    if name == "dag_create":
        node = properties["nodes"]["items"]["properties"]
        node["model"]["description"] = _MODEL_TEXT
        node["only_tools"] = {**only_tools, "description": f"(type='subtask' only) {_TOOLS_TEXT}"}
        node["persona"] = {**persona, "description": f"(type='subtask' only) {_PERSONA_TEXT}"}
        lead, added = "Run several steps ", "(each optionally with a persona, model or tool list) "
    else:
        properties["model"]["description"] = _MODEL_TEXT
        if name in ("spawn_task", "spawn_sync"):
            properties["only_tools"] = only_tools
        if name == "spawn_task":
            properties["persona"] = persona
            lead, added = "Start one-off work now as a subtask", ", optionally with a persona, model or tool list"
    if lead:
        description = out["description"].replace(lead, lead + added, 1)
        out["description"] = description
        out["input_schema"]["description"] = description
    return out


# ---- the stamp on a subtask row --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Stamp:
    """A row's options: the recorded persona (None: none) and its tools (None: the usual ones)."""

    persona_id: UUID | None = None
    persona_version: int | None = None
    tools: frozenset[str] | None = None


def build_stamp(persona: Persona | None, tools: Sequence[str] | None) -> dict[str, Any]:
    """The metadata a row with these options carries: ``{"worker": {...}}``, or ``{}`` for none."""
    stamp: dict[str, Any] = {}
    if persona is not None:
        stamp["persona"] = {"name": persona.name, "id": str(persona.id), "version": persona.version}
    if tools:
        stamp["tools"] = sorted(tools)
    return {STAMP_KEY: stamp} if stamp else {}


def _metadata(subtask: Any) -> dict[str, Any]:
    meta = getattr(subtask, "metadata_", None)
    return meta if isinstance(meta, dict) else {}


def worker_tools_of(meta: dict[str, Any]) -> frozenset[str] | None:
    """``ExecutionContext.worker_tools`` of a row's metadata: None without a stamp or when it names no tools, its tools
    when it does, ``LOCKED`` for a stamp that cannot be read."""
    if STAMP_KEY not in meta:
        return None
    stamp = meta[STAMP_KEY]
    if not isinstance(stamp, dict):
        return LOCKED
    if "tools" not in stamp:
        return None
    tools = stamp["tools"]
    if not isinstance(tools, list) or not tools or not all(isinstance(name, str) and name for name in tools):
        return LOCKED
    return frozenset(tools)


def parse_stamp(meta: dict[str, Any]) -> Stamp | None:
    """The options of a row's metadata, None for a row with no stamp. Raises WorkerOptionsError for one that cannot
    be read."""
    if STAMP_KEY not in meta:
        return None
    tools = worker_tools_of(meta)
    stamp = meta[STAMP_KEY]
    if tools == LOCKED or not stamp or not stamp.keys() <= {"persona", "tools"}:
        raise WorkerOptionsError("worker options: the options recorded on this task could not be read")
    if "persona" not in stamp:
        return Stamp(tools=tools)
    try:
        persona = stamp["persona"]
        version = persona["version"]
        if type(version) is not int:
            raise TypeError("version")
        return Stamp(UUID(persona["id"]), version, tools)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise WorkerOptionsError("worker options: the persona recorded on this task could not be read") from e


def run_problem(settings: Any, subtask: Any) -> str | None:
    """Why this row may not run as things are, or None. A row with no stamp always may."""
    if STAMP_KEY in _metadata(subtask) and not usable(settings):
        return f"worker options: not run, {off_reason()}"
    return None


async def worker_block(heart: Any, settings: Any, subtask: Any) -> str:
    """The prompt block of a row's options ("" for a row with no stamp). The persona's text is the version recorded on
    the row, so every attempt of a row reads the same. Raises WorkerOptionsError when the row may not run."""
    problem = run_problem(settings, subtask)
    if problem is not None:
        raise WorkerOptionsError(problem)
    stamp = parse_stamp(_metadata(subtask))
    if stamp is None:
        return ""
    persona = None
    if stamp.persona_id is not None and stamp.persona_version is not None:
        persona = await load_persona(heart, stamp.persona_id, stamp.persona_version)
    if persona is not None and "team" in _metadata(subtask):  # team_task.STAMP_KEY: a role the owner closed since
        from nous.autonomy.team import private_skill

        if private_skill(persona.name, settings.team_private_skills):
            raise WorkerOptionsError(f"persona {persona.name[:80]!r}: no active skill has this name")
    typed = "team_review_schema" in _metadata(subtask)  # team_task.REVIEW_SCHEMA_KEY
    return render_block(persona, stamp.tools, typed_review=typed)


def render_block(persona: Persona | None, tools: Iterable[str] | None, *, typed_review: bool = False) -> str:
    """The persona and what holds for this task, as placed in the worker's prompt. ``typed_review``: a team review
    role's run whose report is a summary and its ``review`` field only."""
    lines: list[str] = []
    if persona is not None:
        lines += [f"## Persona: {persona.name} (version {persona.version})", persona.body, ""]
    lines.append("### This task")
    if persona is not None:
        lines.append("This procedure is loaded in full above; do not call `get_procedure` for it.")
    if tools is not None:
        lines.append(
            f"Upper limit on task tools: {', '.join(sorted(tools))}. Use only tools actually offered. "
            "Instructions elsewhere in this prompt that "
            "name other tools do not apply."
            + (
                ""
                if typed_review
                else f" If you cannot finish without another tool, call {FINAL_REPORT} with incomplete=true, "
                "blocked_tool and a specific blocked_reason."
            )
        )
        if not typed_review and not {"write_file", "box_keep"}.intersection(tools):
            lines.append(
                "With these tools you cannot save files: your findings, with their sources, go in the report's "
                "`summary`."
            )
    lines.append(
        "All you find or judge goes in the report's `review` field, with its citation: what only `summary` says is not "
        "acted on."
        if typed_review
        else "Put each source (URL or id) next to the claim it supports, inside `summary`: whoever reads your report "
        "sees `summary` only."
    )
    return "\n".join(lines)


# ---- the persona ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Persona:
    """One version of a skill, as a worker reads it."""

    id: UUID
    name: str
    version: int
    body: str


def persona_problem(procedure: Any) -> str | None:
    """Why this procedure cannot be a role, or None: it is an active skill somebody wrote (the ``skill`` tag)."""
    from nous.handlers.tool_notes import is_tool_notes_procedure
    from nous.heart.schemas import is_job_lesson, is_strategy_card

    if not procedure.active:
        return "is not active"
    if is_strategy_card(procedure) or is_job_lesson(procedure) or is_tool_notes_procedure(procedure):
        return "is not a skill"
    if PERSONA_TAG not in (procedure.tags or []):
        return f"is not a skill (it has no '{PERSONA_TAG}' tag)"
    return None


def render_body(procedure: Any) -> str:
    """The parts of one recorded version of a procedure that say what to do."""
    lines: list[str] = []
    if procedure.description:
        lines.append(procedure.description)
    if procedure.core_patterns:
        lines += ["", "Core patterns:", *(f"- {pattern}" for pattern in procedure.core_patterns)]
    if procedure.implementation_notes:
        lines += ["", "Implementation notes:", *procedure.implementation_notes]
    return "\n".join(lines).strip()


def body_problem(body: str) -> str | None:
    """Why a version's text cannot be a role's, or None."""
    if not body:
        return "has no text"
    if len(body) > PERSONA_MAX_CHARS:
        return f"is too long: {len(body)} characters, at most {PERSONA_MAX_CHARS}"
    return None


def roles_problem(value: Any) -> str | None:
    """Why ``value`` is not roles the owner may save, or None: a skill's id and the approved version each."""
    if not isinstance(value, Mapping) or len(value) > ROLES_MAX:
        return f"Roles must be at most {ROLES_MAX} skills with their approved version."
    for skill_id, version in value.items():
        try:
            ok = str(UUID(skill_id)) == skill_id and type(version) is int and version >= 1
        except (TypeError, ValueError, AttributeError):
            ok = False
        if not ok:
            return "Each role must be a skill's id with its approved version."
    return None


async def resolve_persona(heart: Any, settings: Any, name: str) -> Persona:
    """The role of this name at the version the owner approved. The one resolver: ``spawn_task``, ``dag_create`` and a
    node's launch all use it. Raises WorkerOptionsError when there is none."""
    shown = f"persona {name[:_NAME_ECHO_CHARS]!r}"
    procedure = await heart.get_procedure_by_name(name)
    if procedure is None:
        raise WorkerOptionsError(f"{shown}: no active skill has this name")
    version = settings.worker_personas.get(str(procedure.id))
    if version is None:
        raise WorkerOptionsError(f"{shown}: the owner has not approved this skill as a role")
    persona = await load_persona(heart, procedure.id, version)
    problem = body_problem(persona.body)
    if problem is not None:
        raise WorkerOptionsError(f"{shown} {problem}")
    return persona


async def team_skill(heart: Any, settings: Any, name: str) -> Persona:
    """Load a harness-selected team skill at its current recorded version."""
    from nous.autonomy.team import private_skill

    procedure = await heart.get_procedure_by_name(name)
    if procedure is None or private_skill(procedure.name, settings.team_private_skills):
        raise WorkerOptionsError(f"there is no active skill named {name}")
    persona = await load_persona(heart, procedure.id, procedure.version)
    if private_skill(persona.name, settings.team_private_skills):
        raise WorkerOptionsError(f"there is no active skill named {name}")
    if (problem := body_problem(persona.body)) is not None:
        raise WorkerOptionsError(f"the skill {name} {problem}")
    return persona


async def load_persona(heart: Any, persona_id: UUID, version: int) -> Persona:
    """One recorded version of a skill, by id, while it is still one. Raises WorkerOptionsError otherwise."""
    try:
        procedure = await heart.get_procedure(persona_id)
    except ValueError as e:
        raise WorkerOptionsError("persona: the skill recorded on this task is gone") from e
    problem = persona_problem(procedure)
    if problem is not None:
        raise WorkerOptionsError(f"persona: the skill '{procedure.name}' {problem}")
    recorded = await heart.get_procedure_version(persona_id, version)
    if recorded is None:
        raise WorkerOptionsError(f"persona: version {version} of the skill '{procedure.name}' is not recorded")
    return Persona(persona_id, recorded.name, version, render_body(recorded))


# ---- a workflow node's options ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeOptions:
    """A node's options. ``bool()`` is whether it has any."""

    persona: str | None = None
    only_tools: tuple[str, ...] | None = None

    def __bool__(self) -> bool:
        return self.persona is not None or self.only_tools is not None

    def stored(self) -> dict[str, Any] | None:
        """What ``dag_nodes.worker_options`` holds: None for a node with none."""
        out: dict[str, Any] = {}
        if self.persona is not None:
            out["persona"] = self.persona
        if self.only_tools is not None:
            out["only_tools"] = list(self.only_tools)
        return out or None


def decode_node(stored: Any) -> NodeOptions:
    """The options a node's row holds; None is none. Raises WorkerOptionsError for a value it could not have stored."""
    if stored is None:
        return NodeOptions()
    unread = WorkerOptionsError("worker options: the options recorded on this node could not be read")
    if not isinstance(stored, dict) or not stored or not stored.keys() <= {"persona", "only_tools"}:
        raise unread
    persona, tools = stored.get("persona"), stored.get("only_tools")
    if "persona" in stored and (not isinstance(persona, str) or not persona):
        raise unread
    if "only_tools" in stored and (
        not isinstance(tools, list) or not tools or not all(isinstance(name, str) and name for name in tools)
    ):
        raise unread
    return NodeOptions(persona, None if tools is None else tuple(tools))


def resolve_nodes(specs: Iterable[Any], settings: Any) -> tuple[list[NodeOptions], list[str]]:
    """The options of each node spec, resolved once, and what the settings refuse, one line each: options while they are
    off, a tool list that may not stand, a model outside the list."""
    resolved: list[NodeOptions] = []
    problems: list[str] = []
    for spec in specs:
        options = NodeOptions(spec.persona)
        try:
            if (spec.persona is not None or spec.only_tools is not None) and not usable(settings):
                raise WorkerOptionsError(off_reason())
            if spec.only_tools is not None:
                options = NodeOptions(spec.persona, resolve_tools(spec.only_tools, settings.worker_tool_sets))
        except WorkerOptionsError as e:
            problems.append(f"node '{spec.name}': {e}")
        model = model_problem(settings, spec.model)
        if model is not None:
            problems.append(f"node '{spec.name}': {model}")
        resolved.append(options)
    return resolved, problems
