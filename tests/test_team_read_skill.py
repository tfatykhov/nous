"""Team permissions PR 2 (B1): every member of a team may read the skills Nous has (``read_skill``), and the owner's
private skills stay closed to members and unnamed to the coordinator."""

from __future__ import annotations

import uuid

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from test_box_tools import ROOT_ID, boxed, given, member
from test_goal_teams_assign import FOUND, OUT, PRIVATE, Client, assign, rows, runs, tools, world
from test_goal_teams_tools import MAKE, MAKES, allowed, registry  # noqa: F401

from nous import team_task, worker_options
from nous.api import tool_policy
from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import BOX_TOOLS, MEMBER_ONLY_TOOLS, READ_GOAL_FILE, READ_SKILL, tool_class
from nous.api.tool_data import OPEN
from nous.api.tools import ToolDispatcher
from nous.autonomy import offered
from nous.autonomy.team import private_skill
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.goals import team_tools
from nous.goals.team_work import SKILL_CHARS, SKILLS_LISTED, SKILLS_SHOWN, register_skill_tool
from nous.handlers import continuation_runner
from nous.heart.schemas import ProcedureInput
from nous.storage.models import Procedure

pg = pytest.mark.postgres_only
COORDINATOR = ExecutionContext(
    kind="continuation",
    authority=AUTHORITY_INTERNAL,
    intention_id=ROOT_ID,
    root_intention_id=ROOT_ID,
    coordinator=True,
)
NOT_FOUND = "is not a skill members may read"


async def skill(w, name: str, *, tags=("skill",), active=True, kind=None, about=None, notes=()) -> None:
    async with w.db.session() as s:
        s.add(
            Procedure(
                agent_id=w.agent,
                name=name,
                description=about if about is not None else f"How to {name.lower()}.",
                core_patterns=["Step one"],
                implementation_notes=list(notes) or None,
                tags=list(tags),
                active=active,
                kind=kind,
            )
        )
        await s.commit()


def reader(w):
    dispatcher = ToolDispatcher()
    register_skill_tool(dispatcher, w.env.settings, w.db)
    ctx = member((READ_SKILL,), team_task.TeamTask(uuid.uuid4(), ROOT_ID, 1, 1000))

    async def read(name: str | None = None) -> tuple[str, bool]:
        return await dispatcher.dispatch(READ_SKILL, {} if name is None else {"name": name}, context=ctx)

    return read


# ---- the tool's class and where it is offered ----------------------------------------------------------------------


def test_reading_a_skill_reads_nothing_private_and_sends_nothing_out():
    assert worker_options.reach(READ_SKILL) == (False, False)  # so no run is marked as having read private things
    assert tool_class(READ_SKILL).side_effect == "none" and not tool_class(READ_SKILL).spawns


def test_member_only_tools_are_one_set():
    assert MEMBER_ONLY_TOOLS == {READ_GOAL_FILE, READ_SKILL}
    assert worker_options._member_tools() == BOX_TOOLS | MEMBER_ONLY_TOOLS
    assert READ_SKILL in worker_options.TEAM_TOOLS


@pytest.mark.parametrize("tools_", [("web_search", "web_fetch"), ("read_file", "write_file"), ("box_run",)])
def test_a_list_of_any_side_may_hold_it(tools_):
    assert worker_options.list_problem((*tools_, READ_SKILL)) is None
    assert team_tools.side_of((READ_SKILL,)) == "neither"


def test_it_is_offered_to_a_team_tasks_run_only():
    ctx = member((READ_SKILL,))
    assert tool_policy.internal_only_allowed(READ_SKILL, ctx=ctx)
    assert not tool_policy.internal_only_allowed(READ_SKILL, ctx=member((READ_SKILL,), task=None))
    assert not tool_policy.internal_only_allowed(READ_SKILL, ctx=COORDINATOR)


def test_a_spawned_task_cannot_name_it():
    with pytest.raises(worker_options.WorkerOptionsError, match="only a member of a team gets it"):
        worker_options.resolve_tools([READ_SKILL], {})


def test_the_explanations_and_proposals_name_it_a_members_tool():
    for tool in MEMBER_ONLY_TOOLS:
        why = offered.why_not_offered(offered.PLACES[0], tool, lineage_shell=False)
        assert why == "Only a team member's run gets it."
    source = continuation_runner.__file__
    assert "in MEMBER_ONLY_TOOLS" in open(source, encoding="utf-8").read()


@pg
async def test_a_member_is_offered_it_and_no_other_turn(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    register_skill_tool(w.env.dispatcher, w.env.settings, w.db)
    runner = w.env.runner
    names = frozenset({READ_SKILL})
    own = member((READ_SKILL, "web_search"), team_task.TeamTask(uuid.uuid4(), ROOT_ID, 1, 1))
    got = runner._offered_tools(own, "task", is_subtask=False, tool_filter=None, refuse_active=False)
    assert READ_SKILL in {tool["name"] for tool in got}
    assert runner._authorize_tool_call(own, READ_SKILL, names, "s", {}) is None
    for ctx in (
        ExecutionContext(kind="interactive"),
        COORDINATOR,
        member((READ_SKILL, "web_search"), task=None),  # a spawned task with a list
    ):
        got = runner._offered_tools(ctx, "task", is_subtask=False, tool_filter=None, refuse_active=False)
        assert READ_SKILL not in {tool["name"] for tool in got}
        refusal = runner._authorize_tool_call(ctx, READ_SKILL, names, "s", {})
        assert refusal is not None and "not available" in refusal.text


# ---- every member gets it --------------------------------------------------------------------------------------------


async def _stamped(w) -> frozenset[str]:
    run = (await runs(w))[-1]
    return ExecutionContext.for_subtask(run, "subtask-1").worker_tools


@pg
@pytest.mark.parametrize("base", [OUT, PRIVATE], ids=["online", "private"])
async def test_an_online_and_a_private_member_get_it(runner_env, tmp_path, base):  # noqa: F811
    w = await world(runner_env, tmp_path)
    text, error = await assign(w, base)
    assert not error, text
    [row] = await rows(w)
    assert row.tools == sorted({*base["tools"], READ_SKILL})
    assert row.side == ("out" if base is OUT else "private")
    assert READ_SKILL in await _stamped(w)


@pg
async def test_every_member_gets_it_even_with_a_saved_type(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    w.env.settings._worker_member_types = {"researcher": {"about": "Reads the web.", "tools": ["web_search"]}}
    text, error = await assign(w, {k: v for k, v in OUT.items() if k != "tools"}, type="researcher")
    assert not error, text
    assert (await rows(w))[0].tools == [READ_SKILL, "web_search"]


@pg
async def test_a_sandbox_member_gets_it(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    try:
        row, _stamp = await given(w)
    finally:
        team_task.set_box_start(None)
    assert row.tools == sorted({*worker_options.DEFAULT_SETS["box"], READ_SKILL})
    assert team_tools.beside_relay(row.tools) and READ_SKILL in await _stamped(w)


@pg
async def test_a_connected_service_member_gets_it_and_starts_on_the_owners_yes(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    turn = tools(w, client=Client(FOUND))
    args = {**MAKES, "brief": OUT["brief"]}  # the brief holds what the check finds
    assert "was not started" in (await assign(w, args, on=turn))[0]
    await assign(w, args, on=turn, task=1, justify="The size is needed.")
    [row] = await rows(w)
    assert row.not_started == "found_twice" and row.tools == [MAKE, READ_SKILL]
    text, started = await tools(w, arrival_n=3).start_asked({"task": 1, "text_hash": row.text_hash})
    assert started, text
    assert READ_SKILL in await _stamped(w)


@pg
async def test_a_task_given_out_before_it_existed_still_starts_on_the_owners_yes(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    turn = tools(w, client=Client(FOUND))
    monkeypatch.setattr(team_tools, "READ_SKILL", "web_search")  # as the code gave out tasks before
    assert "was not started" in (await assign(w, OUT, on=turn))[0]
    await assign(w, OUT, on=turn, task=1, justify="The size is needed.")
    monkeypatch.undo()
    [row] = await rows(w)
    assert READ_SKILL not in row.tools
    text, started = await tools(w, arrival_n=3).start_asked({"task": 1, "text_hash": row.text_hash})
    assert started, text  # its tools are those it was checked with


# ---- what it reads ---------------------------------------------------------------------------------------------------


@pg
async def test_reads_an_active_skill_tagged_procedure_as_data(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await skill(w, "Price reader", notes=["Compare them with care."])
    text, error = await reader(w)("  price READER ")
    assert not error, text
    assert OPEN in text and "Compare them with care." in text and "How to price reader." in text


@pg
async def test_refuses_job_lesson_strategy_card_tool_notes_and_untagged_and_inactive(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await skill(w, "Lesson", kind="job_lesson")
    await skill(w, "Card", kind="strategy")
    await skill(w, "Tool notes", tags=("skill", "tool_notes"))
    await skill(w, "Untagged", tags=("local",))
    await skill(w, "Retired", active=False)
    await skill(w, "Learned", tags=("skill", "auto:episode_lesson"))  # the learner's model may write the tag
    read = reader(w)
    for name in ("Lesson", "Card", "Tool notes", "Untagged", "Retired", "Learned", "Nothing"):
        text, error = await read(name)
        assert error and NOT_FOUND in text and "Step one" not in text, (name, text)
    text, error = await read()
    assert not error and "No skill" in text, text


@pg
async def test_refuses_a_skill_on_the_owners_private_list_as_not_found(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await skill(w, "Price reader")
    await skill(w, "Draft writer")
    read = reader(w)
    open_text, _ = await read("Draft writer")
    w.env.settings._team_private_skills = (" price Reader",)  # live: the next read
    text, error = await read("Price reader")
    missing, _ = await read("Nothing")
    assert error and text.replace("Price reader", "X") == missing.replace("Nothing", "X"), (text, missing)
    listed, _ = await read()
    assert "Price reader" not in listed and "Draft writer" in listed
    assert (await read("Draft writer"))[0] == open_text


@pg
async def test_refuses_a_skill_with_a_key_in_it_and_names_the_kind(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    secret = "AKIA" + "IOSFODNN7EXAMPLE"
    await skill(w, "Keyed", notes=[f"Use {secret} to sign in."])
    await skill(w, "Keyed list", about=f"Sign in with {secret}.")
    await skill(w, "Plain")
    read = reader(w)
    text, error = await read("Keyed")
    assert error and secret not in text and "looks like a password or a key" in text and "character value" in text
    listed, error = await read()
    assert not error and secret not in listed and "Plain" in listed and "Keyed list" not in listed


@pg
async def test_long_skill_is_cut_at_12000_with_a_marker(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await skill(w, "Long", notes=["word " * 3000])
    text, error = await reader(w)("Long")
    assert not error and f"the first {SKILL_CHARS:,} are shown" in text
    assert text.count("word") < SKILL_CHARS // 5 + 10


async def many(w, count: int) -> None:
    async with w.db.session() as s:
        for n in range(count):
            s.add(
                Procedure(
                    agent_id=w.agent,
                    name=f"Skill {n:03d}",
                    description=f"Line {n}\n" + "x" * 200,
                    core_patterns=["Step one"],
                    tags=["skill"],
                    active=True,
                )
            )
        await s.commit()


@pg
async def test_the_list_is_names_with_one_line_and_at_most_200(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await many(w, SKILLS_LISTED + 2)
    text, error = await reader(w)()
    assert not error and OPEN in text
    assert f"- Skill 000: Line 0 {'x' * 93}" in text and "x" * 94 not in text
    assert "Skill 075" in text  # past team_status's 60: prod has 75
    assert "Skill 199" in text and "Skill 200" not in text and "and 2 more" in text


# ---- team_status -----------------------------------------------------------------------------------------------------


@pg
async def test_team_status_lists_skill_names_with_one_line_not_private_ones(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await skill(w, "Price reader", about="Reads prices\nand compares them.")
    await skill(w, "Draft writer")
    await skill(w, "Lesson", kind="job_lesson")
    w.env.settings._team_private_skills = ("DRAFT WRITER",)
    text, _error = await tools(w).team_status()
    head = "Skills every member can read, by name (each: its name, then what it is for)."
    assert head in text and "| - Price reader: Reads prices and compares them." in text, text
    assert "Draft writer" not in text and "Lesson" not in text


@pg
async def test_team_status_never_names_a_private_skill_that_is_a_role(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await skill(w, "Price reader")
    async with w.db.session() as s:
        from sqlalchemy import select

        row = (await s.execute(select(Procedure).where(Procedure.agent_id == w.agent))).scalar_one()
    w.env.settings._worker_personas = {str(row.id): row.version}
    assert "Price reader" in (await tools(w).team_status())[0]
    w.env.settings._team_private_skills = ("Price reader",)
    assert "Price reader" not in (await tools(w).team_status())[0]


@pg
async def test_team_status_caps_the_list_at_60_and_says_how_many_more(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await many(w, SKILLS_SHOWN + 3)
    text, _error = await tools(w).team_status()
    assert "Skill 059" in text and "Skill 060" not in text
    assert "...and 3 more; a member can list them all." in text, text


@pg
async def test_a_private_skill_is_no_role_for_a_member_by_persona_or_by_type(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    row = await w.env.heart.store_procedure(
        ProcedureInput(name="Price reader", description="Reads prices.", core_patterns=["Read"], tags=["skill"])
    )
    w.env.settings._worker_personas = {str(row.id): row.version}
    reader_type = {"about": "Reads.", "tools": ["read_file"], "role": "Price reader"}
    w.env.settings._worker_member_types = {"reader": reader_type}
    w.env.settings._team_private_skills = ("price reader",)
    missing, error = await assign(w, persona="Nothing", member="Ann")
    assert error, missing
    text, error = await assign(w, persona="Price reader", member="Ann")
    assert error and text.replace("Price reader", "Nothing") == missing, (text, missing)
    untyped = {k: v for k, v in PRIVATE.items() if k not in ("tools", "member")}
    text, error = await assign(w, untyped, type="reader")
    assert error and "no active skill has this name" in text, text
    w.env.settings._team_private_skills = ()
    assert not (await assign(w, persona="Price reader", member="Ann"))[1]  # a role while the owner keeps it open


@pg
async def test_a_stored_task_whose_role_became_private_is_refused_as_an_unknown_role(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    stored = await w.env.heart.store_procedure(
        ProcedureInput(name="Price reader", description="Reads prices.", core_patterns=["Read"], tags=["skill"])
    )
    w.env.settings._worker_personas = {str(stored.id): stored.version}
    on = tools(w, client=Client(FOUND))
    await assign(w, OUT, on=on, persona="Price reader")
    await assign(w, OUT, on=on, persona="Price reader", task=1, justify="The size is needed.")
    [task] = await rows(w)
    arguments = {"task": 1, "text_hash": task.text_hash}
    missing, error = await assign(w, persona="Nothing", member="Ann")
    assert error, missing
    w.env.settings._team_private_skills = ("price  READER",)  # listed after the task was given out
    text, started = await tools(w, arrival_n=3).start_asked(arguments)
    assert not started and await runs(w) == [], text
    said = missing[missing.index("persona 'Nothing'") :].replace("Nothing", "Price reader")
    assert said.split(".")[0] in text, (text, missing)
    w.env.settings._team_private_skills = ()
    text, started = await tools(w, arrival_n=4).start_asked(arguments)
    assert started, text
    [queued] = await runs(w)
    assert "Price reader" in await worker_options.worker_block(w.env.heart, w.env.settings, queued)
    w.env.settings._team_private_skills = ("Price Reader",)  # listed while the run waits in the queue
    with pytest.raises(worker_options.WorkerOptionsError, match="persona 'Price reader': no active skill"):
        await worker_options.worker_block(w.env.heart, w.env.settings, queued)


@pytest.mark.parametrize(
    "listed", ["price  reader", "Price\treader", "ＰＲＩＣＥ ＲＥＡＤＥＲ", " PRICE READER ", "price reader"]
)
def test_a_private_name_matches_in_any_spelling(listed):
    assert private_skill("Price Reader", [listed])
    assert private_skill(listed, ["Price Reader"])
    assert not private_skill("Price Readers", [listed])
