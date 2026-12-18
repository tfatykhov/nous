"""F125: the owner's settings of the sandbox (docs/reference/sandbox.md): what each may hold, what a change of one asks
to confirm, and whether a goal's team may use it.

The master switch and the home network are entries of the settings store. The rest is a goal's own (three columns of
``brain.goals``, migration 128): whether its team may use the sandbox, whether its commands reach the home network, and
its repositories; and, migration 144, those of them where its commands may open a pull request and merge it; and,
migration 148, whether its team may make private repositories (else the owner's Team-tab setting says) and those it
made. A goal
is named as the owner reads it (``G-0012``) and, in the files the sandbox's programs share, by its ``folder_name``
(``g12``).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import ColumnElement, select

from nous.autonomy import standing
from nous.storage.models import Goal, GoalSession, Intention

MODE_LABEL = "Use the sandbox"
HOME_LABEL = "Home network"
REPOSITORIES_LABEL = "Repositories"
MODE_VALUES = ("off", "on")
HOME_VALUES = ("open", "closed")
MAX_REPOSITORIES = 200
# The goals the sandbox's programs know: a goal has a user of its own there, by its number.
MAX_GOAL = 9999
LIVE = ("draft", "active", "paused")

_GOAL = re.compile(r"G-([0-9]{4,18})")
_FOLDER = re.compile(r"g([1-9][0-9]{0,3})")
# The relay's own pattern (box/relay.py): one row it does not take closes it for all.
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[A-Za-z0-9_.-]{1,100}")
# The name a team gives a repository it makes: one form, which the code host keeps as it is.
_MADE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
MADE_MAX = 3
MAKE_KEY = "team_repositories_mode"


# ---- the two entries of the store --------------------------------------------------------------------------------


def mode_problem(value: Any) -> str | None:
    """Why ``value`` is not a word of the switch, or None."""
    return None if value in MODE_VALUES else f"{MODE_LABEL} must be on or off."


def mode_loosens(old: Any, new: Any) -> str | None:
    """Commands may run once it is on."""
    if old == new or new != "on":
        return None
    return (
        "The teams of the goals you allow may then run any command in the sandbox without asking you. A command "
        "reaches the internet and, while the home network is open, the devices in it."
    )


def home_problem(value: Any) -> str | None:
    """Why ``value`` is not a word of the home switch, or None."""
    return None if value in HOME_VALUES else f"{HOME_LABEL} must be open or closed."


# ---- a goal's own ------------------------------------------------------------------------------------------------


NET_MODES = ("open", "allowlist", "off")
OFFLINE = "This goal is offline: its tasks cannot use outside services."
_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def valid_site(site: str) -> bool:
    name = site.removeprefix("*.").removesuffix(".")
    if len(name) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in name.split(".")):
        return False
    # Reject numeric address forms, including shortened, octal and hexadecimal spellings.
    return not all(re.fullmatch(r"(?:[0-9]+|0[xX][a-fA-F0-9]+)", label) for label in name.split("."))


@dataclass(frozen=True)
class GoalSandbox:
    """What a goal has of the sandbox."""

    on: bool = False
    home_open: bool = True
    repositories: tuple[str, ...] = ()
    merge: tuple[str, ...] = ()  # of ``repositories``: where its commands may open a pull request and merge it
    make: bool | None = None  # whether its team may make repositories; None: as the owner's Team tab says
    made: tuple[str, ...] = field(default=(), compare=False)  # those it made: only its team adds one
    net: str = "open"
    allow: tuple[str, ...] = ()

    @classmethod
    def of(cls, goal: Any) -> GoalSandbox:
        """What ``goal``'s row holds."""
        return cls(
            goal.sandbox,
            goal.sandbox_home,
            tuple(goal.sandbox_repositories or ()),
            tuple(goal.sandbox_merge or ()),
            goal.sandbox_make,
            tuple(goal.sandbox_made or ()),
            getattr(goal, "sandbox_net", "open"),
            tuple(getattr(goal, "sandbox_net_allow", ()) or ()),
        )

    def columns(self) -> dict[str, Any]:
        return {
            "sandbox": self.on,
            "sandbox_net": self.net,
            "sandbox_net_allow": list(self.allow),
            "sandbox_home": self.home_open,
            "sandbox_repositories": list(self.repositories),
            "sandbox_merge": list(self.merge),
            "sandbox_make": self.make,
        }


GOAL_LABEL = "Its team may use the sandbox"
ON_SENTENCE = (
    "The team may run any command in the sandbox without asking you. Its internet and home network settings "
    "control which sites and devices it can reach."
)
NO_TEAM = "Only a goal with a team can use the sandbox."
MIXED = "The members of this goal may read private things and go online. Such a team cannot use the sandbox."
MERGE_OUTSIDE = "Allow merging only in a repository of the list above."
OWN_REPOSITORY = "Nous's own repository cannot be merged to from the sandbox."
MERGE_LATER = "Allow merging on the goal's page once it is made."
MAKE_LATER = "Say whether its team may make repositories on the goal's page once it is made."
MAKE_SENTENCE = (
    "The team may then make up to 3 private repositories under the relay's account, with names it chooses, push to "
    "them and merge in them with no person's step. Nothing is ever deleted or renamed."
)


def may_make(settings: Any, goal: Any) -> bool:
    """Whether ``goal``'s team may make repositories: its own word, else the owner's Team-tab setting."""
    if getattr(goal, "sandbox_net", "open") == "off":
        return False
    own = goal.sandbox_make
    return own if own is not None else getattr(settings, MAKE_KEY, "off") == "on"


def made_name_problem(name: Any) -> str | None:
    """Why a team cannot give a repository it makes the name ``name``, or None."""
    if isinstance(name, str) and _MADE_NAME.fullmatch(name):
        return None
    return "name it with 1 to 40 lowercase letters, digits and hyphens, beginning with a letter or digit"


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


def goal_problem(new: GoalSandbox, *, team: bool, mixes: bool) -> str | None:
    """Why a goal cannot have ``new``, or None."""
    if new.net not in NET_MODES:
        return "Choose open, only these sites or off."
    if len(new.allow) > 200 or any(not isinstance(n, str) or not valid_site(n) for n in new.allow):
        return "Enter at most 200 host names or wildcard names such as *.example.org."
    if new.on and not team:
        return NO_TEAM
    if new.on and mixes:
        return MIXED
    if why := repositories_problem(new.repositories) or repositories_problem(new.merge):
        return why
    # Exact spelling, as the relay compares: an entry it does not find in the goal's list closes it for all.
    return MERGE_OUTSIDE if any(item not in new.repositories for item in new.merge) else None


def goal_loosens(old: GoalSandbox, new: GoalSandbox, *, tab: bool = False) -> str | None:
    """What the owner is asked to confirm before ``old`` becomes ``new``, or None: more commands, repositories that
    are added or may be merged to, and its team making repositories (``tab``: the Team tab lets teams make them, which a
    goal without a word of its own follows). Opening the home network is not asked about, as on the Sandbox tab, and
    nothing while it is off."""
    if not new.on:
        return None
    said = [] if old.on else [ON_SENTENCE]
    added = [item for item in new.repositories if not old.on or item not in old.repositories]
    if added:
        said.append(
            f"Commands may then read {', '.join(added)} and push to it. A push can only make a new branch under "
            "nous-box/, or change one of this goal's own there, also by force. It is public at once where the "
            "repository is, and a text in it such as owner/name#12 makes a reference there. Make sure that nothing "
            "is published or deployed when it receives a push."
        )
    merged = [item for item in new.merge if not old.on or item not in old.merge]
    if merged:
        said.append(
            f"Commands may then open a pull request in {', '.join(merged)} and merge it to its main branch with no "
            "person's step. If anything is published or deployed from that branch, it will be, at once."
        )
    # Yes holds also once the Team tab says no; following a Team tab that says yes is asked when it did not before.
    may_before = old.on and (tab if old.make is None else old.make)
    if (new.make is True and (not old.on or old.make is not True)) or (new.make is None and tab and not may_before):
        said.append(MAKE_SENTENCE)
    return " ".join(said) or None


_MAKE_WORDS = {
    True: "its team may make repositories",
    False: "its team may not make repositories",
    None: "its team makes repositories as the Team tab says",
}


def goal_words(old: GoalSandbox, new: GoalSandbox) -> str:
    """The change as the goal's journal says it, old to new."""
    said = []
    if old.on != new.on:
        said.append("its team may use it" if new.on else "its team may not use it any more")
    if (old.net, old.allow) != (new.net, new.allow):
        mode = f"only these sites ({len(new.allow)})" if new.net == "allowlist" else new.net
        said.append(f"internet: {mode}")
    if old.home_open != new.home_open:
        said.append(f"home network {'open' if new.home_open else 'closed'}")
    added = [item for item in new.repositories if item not in old.repositories]
    gone = [item for item in old.repositories if item not in new.repositories]
    said += [f"repository {item} added" for item in added] + [f"repository {item} removed" for item in gone]
    said += [f"merge allowed in {item}" for item in new.merge if item not in old.merge]
    said += [f"merge no longer allowed in {item}" for item in old.merge if item not in new.merge]
    if old.make != new.make:
        said.append(_MAKE_WORDS[new.make])
    return f"Sandbox: {', '.join(said) or 'the order of its repositories'}."


# ---- may a goal use it -------------------------------------------------------------------------------------------

OFF = "the owner has the sandbox off"


def solo_session(agent_id: str):
    """A goal's open solo session and one intention in its root, scoped to this agent."""
    return (
        select(Goal)
        .join(GoalSession, GoalSession.goal_id == Goal.id)
        .join(Intention, Intention.root_id == GoalSession.root_id)
        .where(
            Goal.agent_id == agent_id,
            GoalSession.agent_id == agent_id,
            Intention.agent_id == agent_id,
            GoalSession.ended_at.is_(None),
            GoalSession.team.is_(False),
            Goal.team.is_(False),
        )
    )


def effective(settings: Any, goal: Any) -> GoalSandbox:
    """An explicit team grant takes precedence. Standing access only reaches the public network, and the repositories
    its team made that are still listed: only while standing access lasts."""
    if not goal.sandbox and standing.enabled(settings, goal) and not getattr(goal, "standing_sandbox_denied", False):
        made = tuple(goal.sandbox_made or ())
        lower = {item.lower() for item in made}  # in any spelling, as the relay's made list is written
        repositories = tuple(item for item in goal.sandbox_repositories or () if item.lower() in lower)
        merge = tuple(item for item in goal.sandbox_merge or () if item.lower() in lower)
        return GoalSandbox(True, False, repositories, merge, goal.sandbox_make, made,
                           getattr(goal, "sandbox_net", "open"), tuple(getattr(goal, "sandbox_net_allow", ()) or ()))
    return GoalSandbox.of(goal)


def goal_refusal(settings: Any, goal: Any) -> str | None:
    """Why the team of ``goal`` (its row) may not use the sandbox as things are now, or None."""
    if settings.box_mode != "on":
        return OFF
    if not goal.sandbox and (not standing.enabled(settings, goal) or getattr(goal, "standing_sandbox_denied", False)):
        return "the owner has not allowed this goal the sandbox"
    if goal.state != "active":
        return f"the goal is {goal.state}"
    if (goal.sandbox and not goal.team) or goal.mix_private_web:
        return "this goal's team cannot use the sandbox"
    if goal.short_id > MAX_GOAL:
        return f"the sandbox takes goals up to {goal_ref(MAX_GOAL)}"
    return None


def _has_grant(settings: Any) -> ColumnElement[bool]:
    grant = Goal.sandbox.is_(True) & Goal.team.is_(True)
    if getattr(settings, "goal_resource_mode", "off") == "on":
        grant |= (
            Goal.standing_resources.is_(True) & Goal.standing_sandbox_denied.is_(False) & (Goal.mode == "contained")
        )
    return grant


def may_use(agent_id: str, settings: Any = None) -> tuple[ColumnElement[bool], ...]:
    """Goals the keeper may serve while the sandbox is on."""
    return (
        Goal.agent_id == agent_id,
        _has_grant(settings),
        Goal.state == "active",
        Goal.mix_private_web == False,  # noqa: E712
        Goal.short_id <= MAX_GOAL,
    )


async def allowed(session: Any, agent_id: str, settings: Any = None) -> dict[str, GoalSandbox]:
    """Each goal that may use the sandbox, by its name there."""
    rows = await session.execute(
        select(Goal).where(*may_use(agent_id, settings)).order_by(Goal.short_id.desc()).limit(1000)
    )
    return {folder_name(goal_ref(goal.short_id)): effective(settings, goal) for goal in rows.scalars()}


async def goal_rows(session: Any, agent_id: str, settings: Any = None) -> Sequence[Goal]:
    """The goals the owner allowed the sandbox that are not finished, the newest first, at most 100."""
    rows = await session.execute(
        select(Goal)
        .where(Goal.agent_id == agent_id, _has_grant(settings), Goal.mix_private_web.is_(False), Goal.state.in_(LIVE))
        .order_by(Goal.short_id.desc())
        .limit(100)
    )
    return rows.scalars().all()


# ---- a goal's two names ------------------------------------------------------------------------------------------


def goal_number(ref: Any) -> int | None:
    """The number of a goal named as the owner reads it (``G-0012``), in its one form."""
    match = _GOAL.fullmatch(ref) if isinstance(ref, str) else None
    number = int(match.group(1)) if match else 0
    return number if number > 0 and ref == goal_ref(number) else None


def goal_ref(number: int) -> str:
    """The goal as the owner reads it, in the form of ``nous/goals/store.py``: ``G-0012``."""
    return f"G-{number:04d}"


def folder_name(ref: str) -> str:
    """The name the sandbox's programs know the goal by (``g12``); empty for no goal."""
    number = goal_number(ref)
    return f"g{number}" if number is not None else ""


def folder_ref(name: Any) -> str | None:
    """The goal a ``folder_name`` stands for, as the owner reads it, or None."""
    match = _FOLDER.fullmatch(name) if isinstance(name, str) else None
    return goal_ref(int(match.group(1))) if match else None
