"""F125: the owner's settings of the separate box (docs/reference/sandbox.md): what each may hold, what a change of one
asks to confirm, and the goals it can be given to.

The box has one goal at a time, and its work folder belongs to the first one that was picked. A goal is named as the
owner reads it (``G-0012``) and, in the files the box's programs share, by its ``folder_name`` (``g12``).
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select

from nous.storage.models import Goal

MODE_LABEL = "Use the sandbox"
GOAL_LABEL = "Goal"
HOME_LABEL = "Home network"
REPOSITORIES_LABEL = "Repositories"
MODE_VALUES = ("off", "on")
HOME_VALUES = ("open", "closed")
MAX_REPOSITORIES = 200
# A goal a command may run for: the goals screen's draft and active ones. A paused goal keeps the setting.
PICKABLE = ("draft", "active")
FINISHED = ("done", "failed", "cancelled")

_GOAL = re.compile(r"G-([0-9]{4,18})")
_FOLDER = re.compile(r"g([1-9][0-9]{0,17})")
# The relay's own pattern (box/relay.py): one row it does not take closes it for all.
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[A-Za-z0-9_.-]{1,100}")


def mode_problem(value: Any) -> str | None:
    """Why ``value`` is not a word of the switch, or None."""
    return None if value in MODE_VALUES else f"{MODE_LABEL} must be on or off."


def mode_loosens(old: Any, new: Any) -> str | None:
    """Commands may run once it is on."""
    if old == new or new != "on":
        return None
    return (
        "The team of the goal you pick may then run any command in the sandbox without asking you. A command reaches "
        "the internet and, while the home network is open, the devices in it."
    )


def home_problem(value: Any) -> str | None:
    """Why ``value`` is not a word of the home switch, or None."""
    return None if value in HOME_VALUES else f"{HOME_LABEL} must be open or closed."


def goal_number(ref: Any) -> int | None:
    """The number of a goal named as the owner reads it (``G-0012``), in its one form."""
    match = _GOAL.fullmatch(ref) if isinstance(ref, str) else None
    number = int(match.group(1)) if match else 0
    return number if number > 0 and ref == goal_ref(number) else None


def goal_ref(number: int) -> str:
    """The goal as the owner reads it, in the form of ``nous/goals/store.py``: ``G-0012``."""
    return f"G-{number:04d}"


def folder_name(ref: str) -> str:
    """The name the box's programs know the goal by (``g12``); empty for no goal."""
    number = goal_number(ref)
    return f"g{number}" if number is not None else ""


def folder_ref(name: Any) -> str | None:
    """The goal a ``folder_name`` stands for, as the owner reads it, or None."""
    match = _FOLDER.fullmatch(name) if isinstance(name, str) else None
    return goal_ref(int(match.group(1))) if match else None


def goal_problem(value: Any) -> str | None:
    """Why ``value`` names no goal, or None. Empty: no goal."""
    return None if value == "" or goal_number(value) is not None else f"{GOAL_LABEL} must be a goal, such as G-0012."


def fixed_problem(folder: str | None, new: str) -> str | None:
    """Why the box cannot be given to ``new`` while its folder belongs to the goal ``folder``, or None."""
    if folder is None or new in ("", folder):
        return None
    return f"The folder belongs to {folder}. Moving it comes later."


async def goal_stored_problem(session: Any, agent_id: str, old: Any, new: Any) -> str | None:
    """Why the goal ``new`` cannot have the box, or None: it is one of this agent's, it can work, and it has a team
    whose members do not mix private things and the web."""
    from nous.autonomy import sandbox_files

    number = goal_number(new)
    if number is None:
        return None
    problem = fixed_problem(await sandbox_files.folder_goal(), new)
    if problem is not None:
        return problem
    goal = (
        await session.execute(select(Goal).where(Goal.agent_id == agent_id, Goal.short_id == number))
    ).scalar_one_or_none()
    if goal is None:
        return f"There is no goal {new}."
    if goal.state in FINISHED:
        return f"{new} is finished."
    if goal.state not in PICKABLE:
        return f"{new} is {goal.state}. Pick a goal that is a draft or active."
    if not goal.team:
        return f"{new} has no team. Only a goal with a team can have the sandbox."
    if goal.mix_private_web:
        return f"The members of {new} may read private things and go online. Such a team cannot have the sandbox."
    return None


async def goal_rows(session: Any, agent_id: str) -> list[dict[str, Any]]:
    """The goals the sandbox can be given to, the newest first."""
    rows = await session.execute(
        select(Goal.short_id, Goal.title, Goal.state)
        .where(
            Goal.agent_id == agent_id,
            Goal.state.in_(PICKABLE),
            Goal.team == True,  # noqa: E712
            Goal.mix_private_web == False,  # noqa: E712
        )
        .order_by(Goal.short_id.desc())
        .limit(100)
    )
    return [{"ref": goal_ref(row.short_id), "title": row.title, "state": row.state} for row in rows.all()]


async def goal_state(session: Any, agent_id: str, ref: str) -> str | None:
    """The state of the goal ``ref`` now; None when there is none."""
    number = goal_number(ref)
    if number is None:
        return None
    return await session.scalar(select(Goal.state).where(Goal.agent_id == agent_id, Goal.short_id == number))


OFF = "the owner has the sandbox off"


def goal_refusal(settings: Any, goal: Any) -> str | None:
    """Why the team of ``goal`` (its row) may not use the sandbox as things are now, or None."""
    if settings.box_mode != "on":
        return OFF
    if settings.box_goal != goal_ref(goal.short_id):
        return "the sandbox is not this goal's"
    if goal.state != "active":
        return f"the goal is {goal.state}"
    if not goal.team or goal.mix_private_web:
        return "this goal's team cannot use the sandbox"
    return None


def is_repository(name: Any) -> bool:
    """Whether the relay takes ``name`` (``owner/name``)."""
    if not isinstance(name, str) or not _REPOSITORY.fullmatch(name):
        return False
    last = name.partition("/")[2]
    return last not in (".", "..") and not last.endswith(".git")


def repositories_problem(value: Any) -> str | None:
    """Why ``value`` is not a list the relay takes, or None."""
    if not isinstance(value, (list, tuple)):
        return f"{REPOSITORIES_LABEL} must be a list of repositories."
    if len(value) > MAX_REPOSITORIES:
        return f"{REPOSITORIES_LABEL} can hold at most {MAX_REPOSITORIES} repositories."
    if not all(is_repository(item) for item in value):
        return "Write each repository as owner/name, spelled as its host spells it and without .git."
    if len({item.lower() for item in value}) != len(value):
        return "That repository is already in the list."
    return None


def repositories_loosen(old: Any, new: Any) -> str | None:
    """A repository that is added may be read and pushed to."""
    added = [item for item in new if item not in old]
    if not added:
        return None
    return (
        f"Commands may then read {', '.join(added)} and push to it. A push can only make a new branch under nous-box/. "
        "It is public at once where the repository is, and a text in it such as owner/name#12 makes a reference there. "
        "Make sure that nothing is published or deployed when it receives a push."
    )
