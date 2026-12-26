"""F123: what the Team tab lists besides its settings: the models and tools the owner can pick, and the skills that can
be a role, each with its approved version and the text of a version; who in a team uses the tools a goal may be
allowed; and what the check of team briefs did today."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select

from nous import worker_options
from nous.api.tool_classes import BOX_TOOLS, MCP_TOOL_PREFIX, TOOL_CLASSES
from nous.autonomy.tool_labels import tool_label
from nous.storage.models import Procedure, ProcedureVersion, TeamCheck, TeamTask


def model_rows(settings: Any) -> list[dict[str, Any]]:
    """The models the owner can pick, each with its note; ``configured``: one of the server's two."""
    configured = worker_options.configured_models(settings)
    return [
        {"id": model, "note": note, "configured": model in configured}
        for model, note in worker_options.model_choices(settings).items()
    ]


def tool_rows() -> list[dict[str, Any]]:
    """The tools a set can name, by label, with what the web-and-private rule reads of each, whether a member type may
    name it (``member``) and whether it needs a goal with the sandbox (``sandbox``)."""
    rows = []
    for name in TOOL_CLASSES:
        if worker_options.unlistable(name) is None:
            private, out = worker_options.reach(name)
            rows.append(
                {
                    "name": name,
                    "label": tool_label(name),
                    "reads_private": private,
                    "sends_out": out,
                    "member": name in worker_options.TEAM_TOOLS,
                    "sandbox": name in BOX_TOOLS,
                }
            )
    return sorted(rows, key=lambda row: row["label"])


def tool_use_rows() -> list[dict[str, str]]:
    """The tools a goal may be allowed, and who uses each in a team (``tool_policy.team_use``)."""
    from nous.api.tool_policy import grant_refusal, team_use

    rows = [{"label": "Tools of a connected service", "use": team_use(MCP_TOOL_PREFIX)}]
    allowed = sorted(name for name in TOOL_CLASSES if grant_refusal(name) is None)
    return rows + [{"label": tool_label(name), "use": team_use(name)} for name in allowed]


async def role_rows(session: Any, agent_id: str, approved: Mapping[str, int]) -> list[dict[str, Any]]:
    """The skills that can be a role and the ones approved as one, by name. ``approved_version`` None: not a role;
    ``problem``: why an approved one cannot be used now."""
    ids = [UUID(skill_id) for skill_id in approved]
    result = await session.execute(
        select(
            Procedure.id,
            Procedure.name,
            Procedure.description,
            Procedure.version,
            Procedure.active,
            Procedure.kind,
            Procedure.tags,
        )
        .where(Procedure.agent_id == agent_id)
        .where(
            or_(
                (Procedure.active == True) & Procedure.tags.any(worker_options.PERSONA_TAG),  # noqa: E712
                Procedure.id.in_(ids),
            )
        )
        .order_by(Procedure.name)
    )
    rows = []
    for row in result.all():
        version = approved.get(str(row.id))
        problem = worker_options.persona_problem(row)
        if problem is not None and version is None:
            continue
        if problem is None and version is not None:
            text = await role_text(session, agent_id, row.id, version)
            problem = f"has no version {version}" if text is None else worker_options.body_problem(text)
        rows.append(
            {
                "id": str(row.id),
                "name": row.name,
                "description": row.description or "",
                "version": row.version,
                "approved_version": version,
                "problem": problem,
            }
        )
    return rows


def _skill_key(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).split()).casefold()


def private_skill(name: str, private: Iterable[str]) -> bool:
    """Whether ``name`` is on the owner's list of skills members may not read, whatever its case, its width (NFKC) and
    its spaces. Matched by name: a renamed skill is open again."""
    return _skill_key(name) in {_skill_key(entry) for entry in private}


async def skill_rows(session: Any, agent_id: str, private: Iterable[str]) -> list[Any]:
    """The skills members of a team may read, by name: active, tagged ``skill``, passing ``persona_problem`` (no job
    lesson, strategy card or tool notes), not learned by the procedure learner (an ``auto:`` tag) and not on the
    owner's ``private`` list. Each row has what ``render_body``
    reads."""
    result = await session.execute(
        select(
            Procedure.name,
            Procedure.description,
            Procedure.core_patterns,
            Procedure.implementation_notes,
            Procedure.active,
            Procedure.kind,
            Procedure.tags,
        )
        .where(Procedure.agent_id == agent_id)
        .where(Procedure.active == True)  # noqa: E712
        .where(Procedure.tags.any(worker_options.PERSONA_TAG))
        .order_by(Procedure.name)
    )
    private = tuple(private)
    return [
        row
        for row in result.all()
        if worker_options.persona_problem(row) is None
        and not private_skill(row.name, private)
        # learned from episodes, private ones too: its model may write the skill tag, a person did not
        and not any(tag.startswith("auto:") for tag in row.tags or ())
    ]


async def role_text(session: Any, agent_id: str, skill_id: UUID, version: int) -> str | None:
    """The text of one stored version of this agent's skill, as a worker reads it, or None."""
    result = await session.execute(
        select(ProcedureVersion)
        .where(ProcedureVersion.procedure_id == skill_id)
        .where(ProcedureVersion.agent_id == agent_id)
        .where(ProcedureVersion.version == version)
    )
    row = result.scalars().first()
    return None if row is None else worker_options.render_body(row)


async def roles_stored_problem(
    session: Any, agent_id: str, old: Mapping[str, int], new: Mapping[str, int]
) -> str | None:
    """Why the roles ``new`` adds or changes cannot be approved, or None: each is a skill now, and the version's text
    is stored and can be a role's."""
    changed = {skill_id: version for skill_id, version in new.items() if old.get(skill_id) != version}
    rows = {row["id"]: row for row in await role_rows(session, agent_id, changed)} if changed else {}
    for skill_id in changed:
        row = rows.get(skill_id)
        if row is None:
            return "That skill is not there any more."
        if row["problem"] is not None:
            return f"{row['name']} {row['problem']}."
    return None


async def types_stored_problem(
    session: Any, settings: Any, old: Mapping[str, Any], new: Mapping[str, Any]
) -> str | None:
    """Why the member types ``new`` adds or changes cannot be saved, or None: a role must be one of the owner's roles
    that can be used now, by its name, and a model from the available models for tasks. A task given a type is asked
    the same again."""
    changed = {name: item for name, item in new.items() if old.get(name) != item}
    if not changed:
        return None
    rows = await role_rows(session, settings.agent_id, settings.worker_personas)
    roles = {row["name"] for row in rows if row["approved_version"] is not None and row["problem"] is None}
    models = worker_options.model_list(settings)
    for name, item in changed.items():
        if item is None:  # a built-in type hidden
            continue
        if "role" in item and item["role"] not in roles:
            return f"The type {name}: {item['role']} is not one of your roles that can be used now."
        if "model" in item and (item["model"] not in models or not worker_options.configured(settings, item["model"])):
            return f"The type {name}: the model must be an available model from Models for tasks."
    return None


async def check_counts(session: Any, agent_id: str) -> dict[str, int]:
    """The checks of team briefs since the start of the UTC day, by their outcome, the requests they made, and the tasks
    of today that were not started because of one. A check the day's limit stopped was never made and is in none."""
    day = func.date_trunc("day", func.timezone("UTC", func.clock_timestamp()))
    rows = await session.execute(
        select(TeamCheck.result, func.count(), func.coalesce(func.sum(TeamCheck.calls), 0))
        .where(TeamCheck.agent_id == agent_id, func.timezone("UTC", TeamCheck.at) >= day)
        .where(TeamCheck.reason.is_distinct_from("day_limit"))
        .group_by(TeamCheck.result)
    )
    counts = {result: (int(n), int(calls)) for result, n, calls in rows}
    not_started = await session.scalar(
        select(func.count()).where(
            TeamTask.agent_id == agent_id,
            TeamTask.not_started.in_(("found", "found_twice", "dropped")),
            func.timezone("UTC", TeamTask.round_at) >= day,
        )
    )
    return {
        "clean": counts.get("clean", (0, 0))[0],
        "found": counts.get("found", (0, 0))[0],
        "unavailable": counts.get("unavailable", (0, 0))[0],
        "requests": sum(calls for _n, calls in counts.values()),
        "not_started": int(not_started or 0),
    }
