"""F123 worker options from a call to a finished row: the resolver, ``spawn_task``, the executor and the worker."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import worker_options_baseline as baseline
from f099_support import RecordingBus, env_factory  # noqa: F401
from sqlalchemy import func, select

from nous import worker_options
from nous.api.tools import ToolDispatcher, register_subtask_tools
from nous.handlers.subtask_executor import execute_hardened
from nous.handlers.tool_notes import TOOL_NOTES_PROCEDURE, TOOL_NOTES_TAG
from nous.heart.schemas import JOB_LESSON_KIND, STRATEGY_CARD_KIND, ProcedureInput
from nous.storage.models import Subtask
from nous.worker_options import WorkerOptionsError

HARD = {"subtask_hardening_enabled": True, "subtask_payload_schema_enabled": True}
TOOLS = ["web_search", "cache_retrieve"]
REPORT = {"summary": "Both reports say forty centimetres fell overnight (https://example.com).", "confidence": 0.9}


async def _on(env_factory, **over):  # noqa: F811
    env = await env_factory(**{**HARD, **over})
    baseline.options_on(env.settings)
    return env


def _approve(env, skill, version=None):
    env.settings._worker_personas = {**env.settings.worker_personas, str(skill.id): version or skill.version}


async def _role(env, name="Snow reader", **over):
    skill = await _skill(env, name, **over)
    _approve(env, skill)
    return skill


async def _skill(env, name="Snow reader", **over):
    fields = {
        "name": name,
        "description": "Reads snow reports.",
        "core_patterns": ["Read two reports"],
        "implementation_notes": ["source:local", "Compare them with care."],
        "tags": ["skill", "local"],
    }
    return await env.heart.store_procedure(ProcedureInput(**{**fields, **over}))


async def _edit(env, skill, **over):
    fields = {
        "name": skill.name,
        "description": skill.description,
        "core_patterns": skill.core_patterns,
        "implementation_notes": ["A later text."],
        "tags": skill.tags,
        "active": True,
    }
    return await env.heart.update_procedure_body(skill.id, ProcedureInput(**{**fields, **over}))


class FakeRunner:
    """Plays the model: each turn sends the next report (None: none at all) and keeps the turn's arguments."""

    def __init__(self, *reports) -> None:
        self.reports = list(reports) or [REPORT]
        self.turns: list[dict] = []
        self.end_conversation = AsyncMock()

    async def run_turn(self, **kwargs):
        self.turns.append(kwargs)
        report = self.reports[min(len(self.turns), len(self.reports)) - 1]
        if report is not None:
            _schema, executor = kwargs["extra_tools"]["submit_final_report"]
            await executor(**report)
        return "text", None, {"input_tokens": 1, "output_tokens": 1, "tool_calls": 1}

    def session_evidence(self, session_id):
        return []


def _dispatch(env, runner=None):
    dispatcher = ToolDispatcher()
    register_subtask_tools(dispatcher, env.heart, env.settings, runner=runner, bus=env.bus)
    return dispatcher


async def _rows(env) -> list[Subtask]:
    async with env.db.session() as session:
        return list((await session.execute(select(Subtask).where(Subtask.agent_id == env.agent))).scalars())


async def _count(env) -> int:
    async with env.db.session() as session:
        return await session.scalar(select(func.count()).select_from(Subtask).where(Subtask.agent_id == env.agent))


async def _spawned(env, **args) -> Subtask:
    text, is_error = await _dispatch(env).dispatch("spawn_task", {"task": "Compare two snow reports", **args})
    assert not is_error, text
    [row] = await _rows(env)
    return row


# ---- the persona resolver ---------------------------------------------------------------------------------------


async def test_a_persona_is_the_text_of_the_version_the_owner_approved(env_factory):  # noqa: F811
    env = await _on(env_factory)
    skill = await _role(env)
    persona = await worker_options.resolve_persona(env.heart, env.settings, "snow READER")  # as get_procedure: any case
    assert (persona.id, persona.name, persona.version) == (skill.id, "Snow reader", 1)
    assert persona.body == (
        "Reads snow reports.\n\nCore patterns:\n- Read two reports\n\n"
        "Implementation notes:\nsource:local\nCompare them with care."
    )


async def test_an_edit_changes_nothing_until_the_owner_approves_it(env_factory):  # noqa: F811
    env = await _on(env_factory)
    skill = await _role(env)
    edited = await _edit(env, skill, name="Snow critic")
    before = await worker_options.resolve_persona(env.heart, env.settings, "Snow critic")
    assert (before.name, before.version) == ("Snow reader", 1) and "A later text." not in before.body
    _approve(env, edited)
    after = await worker_options.resolve_persona(env.heart, env.settings, "Snow critic")
    assert (after.name, after.version) == ("Snow critic", 2) and "A later text." in after.body


async def test_a_skill_the_owner_did_not_approve_is_no_persona(env_factory):  # noqa: F811
    env = await _on(env_factory)
    await _skill(env)
    with pytest.raises(WorkerOptionsError, match="the owner has not approved"):
        await worker_options.resolve_persona(env.heart, env.settings, "Snow reader")
    text, is_error = await _dispatch(env).dispatch("spawn_task", {"task": "t", "persona": "Snow reader"})
    assert is_error and "Cannot spawn subtask: persona" in text and await _count(env) == 0


async def test_another_skill_that_takes_the_name_is_not_the_role(env_factory):  # noqa: F811
    """A role is the skill's id, not its name."""
    env = await _on(env_factory)
    role = await _role(env)
    await env.heart.retire_procedure(role.id)
    await _skill(env, description="Another skill of the same name.", implementation_notes=["Do something else."])
    with pytest.raises(WorkerOptionsError, match="the owner has not approved"):
        await worker_options.resolve_persona(env.heart, env.settings, "Snow reader")


@pytest.mark.parametrize(
    "over",
    [
        {"active": False},
        {"kind": STRATEGY_CARD_KIND},
        {"kind": JOB_LESSON_KIND, "goals": ["cue"]},
        {"tags": ["auto:learned"]},
        {"tags": []},
        {"implementation_notes": ["x" * worker_options.PERSONA_MAX_CHARS]},
        {"description": None, "core_patterns": [], "implementation_notes": []},
        {"name": TOOL_NOTES_PROCEDURE, "tags": [TOOL_NOTES_TAG, "skill"]},
    ],
    ids=["inactive", "strategy", "job_lesson", "learned", "no_tag", "too_long", "no_text", "tool_notes"],
)
async def test_what_is_not_a_written_skill_is_no_persona(env_factory, over):  # noqa: F811
    """Even with its id among the approved roles."""
    env = await _on(env_factory)
    skill = await _role(env, **over)
    with pytest.raises(WorkerOptionsError):
        await worker_options.resolve_persona(env.heart, env.settings, skill.name)
    text, is_error = await _dispatch(env).dispatch("spawn_task", {"task": "t", "persona": skill.name})
    assert is_error and "Cannot spawn subtask: persona" in text and await _count(env) == 0


async def test_an_approved_version_that_is_not_stored_is_no_persona(env_factory):  # noqa: F811
    env = await _on(env_factory)
    _approve(env, await _skill(env), version=7)
    with pytest.raises(WorkerOptionsError, match="version 7"):
        await worker_options.resolve_persona(env.heart, env.settings, "Snow reader")


async def test_another_agents_skill_and_version_are_not_read(env_factory):  # noqa: F811
    env, other = await _on(env_factory), await _on(env_factory)
    skill = await _role(other)
    _approve(env, skill)
    with pytest.raises(WorkerOptionsError):
        await worker_options.resolve_persona(env.heart, env.settings, "Snow reader")
    assert await other.heart.get_procedure_version(skill.id, 1) is not None
    assert await env.heart.get_procedure_version(skill.id, 1) is None


# ---- spawn_task -------------------------------------------------------------------------------------------------


async def test_the_options_are_recorded_on_the_row(env_factory):  # noqa: F811
    env = await _on(env_factory)
    skill = await _role(env)
    row = await _spawned(env, persona="Snow reader", only_tools=TOOLS, model="model-b")
    assert row.metadata_["worker"] == {
        "persona": {"name": "Snow reader", "id": str(skill.id), "version": 1},
        "tools": ["cache_retrieve", "web_search"],
    }
    assert row.model == "model-b"


@pytest.mark.parametrize(
    "args", [{}, {"persona": None, "only_tools": None}, {"persona": "  "}], ids=["none", "nulls", "blank"]
)
async def test_a_spawn_with_no_options_has_no_stamp(env_factory, args):  # noqa: F811
    env = await _on(env_factory)
    row = await _spawned(env, **args)
    assert "worker" not in (row.metadata_ or {}) and row.model == env.settings.background_model


@pytest.mark.parametrize(
    "args",
    [
        {"only_tools": []},
        {"only_tools": ["bash"]},
        {"only_tools": ["recall_deep", "web_search"]},
        {"only_tools": ["set:research", "set:memory"]},
        {"only_tools": ["set:none"]},
        {"only_tools": "set:research"},
        {"model": "model-z"},
        {"persona": "Nobody"},
    ],
)
async def test_a_spawn_that_cannot_be_honoured_makes_no_row(env_factory, args):  # noqa: F811
    env = await _on(env_factory)
    _text, is_error = await _dispatch(env).dispatch("spawn_task", {"task": "t", **args})
    assert is_error and await _count(env) == 0


OFF = [{"switch": "off"}, {"hardening": False}, {"switch": "off", "hardening": False}]


def _turn_off(settings, *, switch="on", hardening=True):
    settings._worker_options_mode = switch
    settings.subtask_hardening_enabled = hardening
    return settings


@pytest.mark.parametrize("off", OFF)
@pytest.mark.parametrize(
    "args", [{"persona": "Snow reader"}, {"only_tools": TOOLS}, {"persona": ""}, {"only_tools": []}]
)
async def test_off_the_two_options_are_refused_and_make_no_row(env_factory, off, args):  # noqa: F811
    env = await _on(env_factory)
    await _role(env)
    _turn_off(env.settings, **off)
    text, is_error = await _dispatch(env).dispatch("spawn_task", {"task": "t", **args})
    assert is_error and "are off" in text and await _count(env) == 0
    if "only_tools" in args and off.get("hardening", True):
        text, is_error = await _dispatch(env, FakeRunner()).dispatch(
            "spawn_sync", {"task": "t", "only_tools": args["only_tools"]}
        )
        assert is_error and "are off" in text and await _count(env) == 0


async def test_off_any_model_is_taken(env_factory):  # noqa: F811
    env = await env_factory(**HARD)
    assert (await _spawned(env, model="model-z")).model == "model-z"


async def test_a_frames_own_model_is_not_checked(env_factory):  # noqa: F811
    env = await _on(env_factory, frame_default_models={"research": "model-z"})
    assert (await _spawned(env, frame_type="research")).model == "model-z"


async def test_the_result_says_which_tools_a_persona_names_and_the_task_will_not_have(env_factory):  # noqa: F811
    env = await _on(env_factory)
    await _role(env, implementation_notes=["Save the result with write_file."])
    tools = _dispatch(env)
    for args, noted in (({"only_tools": TOOLS}, True), ({}, False)):
        text, is_error = await tools.dispatch("spawn_task", {"task": "t", "persona": "Snow reader", **args})
        assert not is_error
        assert ("Note: persona 'Snow reader' names tools this task will not have: write_file." in text) is noted


async def test_the_unwired_fields_of_the_other_spawn_tools_are_errors(env_factory):  # noqa: F811
    env = await _on(env_factory)
    tools = _dispatch(env, runner=FakeRunner())
    unwired = [
        ("spawn_sync", {"task": "t", "persona": "Snow reader"}),
        ("schedule_task", {"task": "t", "when": "in 2 hours", "persona": "Snow reader"}),
        ("schedule_task", {"task": "t", "when": "in 2 hours", "only_tools": TOOLS}),
    ]
    for name, args in unwired:
        _text, is_error = await tools.dispatch(name, args)
        assert is_error, (name, args)
    assert await _count(env) == 0 and await env.heart.schedules.list() == []


async def test_spawn_sync_takes_a_tool_list(env_factory):  # noqa: F811
    env = await _on(env_factory)
    runner = FakeRunner()
    text, is_error = await _dispatch(env, runner).dispatch("spawn_sync", {"task": "t", "only_tools": ["set:memory"]})
    assert not is_error, text
    [turn] = runner.turns
    assert turn["context"].worker_tools == {"list_decisions", "read_file", "recall_deep"}
    _text, is_error = await _dispatch(env, runner).dispatch("spawn_sync", {"task": "t", "only_tools": ["bash"]})
    assert is_error and await _count(env) == 1


async def test_a_later_change_of_a_set_does_not_change_a_task_already_made(env_factory):  # noqa: F811
    env = await _on(env_factory)
    row = await _spawned(env, only_tools=["set:writing"])
    env.settings._worker_tool_sets = {"writing": ("read_file",)}
    runner = FakeRunner()
    await _execute(env, row, runner)
    assert runner.turns[0]["context"].worker_tools == {"cache_retrieve", "read_file", "write_file"}


async def test_spawn_sync_and_schedule_task_check_the_model(env_factory):  # noqa: F811
    env = await _on(env_factory)
    tools = _dispatch(env, runner=FakeRunner())
    for name, args in (
        ("spawn_sync", {}),
        ("schedule_task", {"every": "daily at 8am"}),
        ("schedule_task", {"when": "in 2 hours"}),
    ):
        text, is_error = await tools.dispatch(name, {"task": "t", "model": "model-z", **args})
        assert is_error and "not on the owner's model list" in text, name
    assert await _count(env) == 0 and await env.heart.schedules.list() == []
    text, is_error = await tools.dispatch("schedule_task", {"task": "t", "every": "daily at 8am", "model": "model-a"})
    assert not is_error, text


async def test_an_inline_spawn_runs_with_the_options(env_factory):  # noqa: F811
    env = await _on(env_factory)
    await _role(env, implementation_notes=["Save with write_file."])
    runner = FakeRunner()
    text, is_error = await _dispatch(env, runner).dispatch(
        "spawn_task", {"task": "t", "await_result": True, "persona": "Snow reader", "only_tools": TOOLS}
    )
    assert not is_error and "forty centimetres" in text and "will not have: write_file" in text
    [turn] = runner.turns
    assert turn["context"].worker_tools == set(TOOLS) and "## Persona: Snow reader" in turn["system_prompt_prefix"]


# ---- the executor -----------------------------------------------------------------------------------------------


async def _execute(env, row, runner, **settings):
    emitted = []

    async def emit(subtask, result, payload, **kwargs):
        emitted.append((result.outcome, kwargs["attempts"]))

    cfg = _turn_off(env.settings.model_copy(), **settings) if settings else env.settings
    text, result = await execute_hardened(
        row, f"subtask-{row.id.hex[:8]}", runner=runner, heart=env.heart, settings=cfg, emit_event=emit
    )
    return text, result, await env.heart.subtasks.get(row.id), emitted


async def test_the_block_stands_between_the_brief_and_the_rest_of_the_prompt(env_factory):  # noqa: F811
    env = await _on(env_factory)
    await _role(env)
    row = await _spawned(env, persona="Snow reader", only_tools=TOOLS)
    runner = FakeRunner()
    _text, result, done, _emitted = await _execute(env, row, runner)
    assert result.ok and done.status == "completed"
    [turn] = runner.turns
    prefix = turn["system_prompt_prefix"]
    assert prefix.startswith("You are a Nous subtask agent.")
    persona = await worker_options.resolve_persona(env.heart, env.settings, "Snow reader")
    assert prefix.endswith("specific blocked_reason.\n\n" + worker_options.render_block(persona, TOOLS))
    assert turn["context"].worker_tools == set(TOOLS)


async def test_every_attempt_runs_the_recorded_version(env_factory):  # noqa: F811
    env = await _on(env_factory)
    skill = await _role(env)
    row = await _spawned(env, persona="Snow reader")
    edited = await _edit(env, skill, name="Snow critic")
    assert edited.version == 2
    runner = FakeRunner(None, REPORT)
    _text, result, _done, _emitted = await _execute(env, row, runner)
    assert result.ok and len(runner.turns) == 2
    for turn in runner.turns:
        assert "## Persona: Snow reader (version 1)" in turn["system_prompt_prefix"]
        assert "Compare them with care." in turn["system_prompt_prefix"]
        assert "A later text." not in turn["system_prompt_prefix"]


async def _retire(env, skill):
    await env.heart.retire_procedure(skill.id)


async def _untag(env, skill):
    await _edit(env, skill, tags=["local"])


async def _gone(env, skill):
    from sqlalchemy import delete

    from nous.storage.models import Procedure

    async with env.db.session() as session:
        await session.execute(delete(Procedure).where(Procedure.id == skill.id))
        await session.commit()


async def _no_version(env, skill):
    from sqlalchemy import delete

    from nous.storage.models import ProcedureVersion

    async with env.db.session() as session:
        await session.execute(delete(ProcedureVersion).where(ProcedureVersion.procedure_id == skill.id))
        await session.commit()


@pytest.mark.parametrize(
    ("change", "reason"),
    [(_retire, "is not active"), (_untag, "'skill' tag"), (_gone, "is gone"), (_no_version, "version 1")],
)
async def test_a_persona_that_is_no_longer_one_ends_the_row_without_a_model_call(env_factory, change, reason):  # noqa: F811
    env = await _on(env_factory)
    skill = await _role(env)
    row = await _spawned(env, persona="Snow reader")
    await change(env, skill)
    runner = FakeRunner()
    _text, result, done, emitted = await _execute(env, row, runner)
    assert runner.turns == [] and result.outcome == "errored"
    assert (done.status, done.final_outcome) == ("failed", "errored")
    assert done.error.startswith("persona: ") and reason in done.error
    assert emitted == [("errored", 1)]


@pytest.mark.parametrize("worker", [None, {"tools": "all"}, {"persona": "Snow reader"}, {}])
async def test_options_that_cannot_be_read_end_the_row_without_a_model_call(env_factory, worker):  # noqa: F811
    env = await _on(env_factory)
    row = await env.heart.subtasks.create(task="t", metadata={"worker": worker})
    runner = FakeRunner()
    _text, _result, done, _emitted = await _execute(env, row, runner)
    assert runner.turns == [] and done.final_outcome == "errored" and "could not be read" in done.error


@pytest.mark.parametrize("off", OFF)
async def test_the_executor_does_not_run_options_while_they_are_off(env_factory, off):  # noqa: F811
    env = await _on(env_factory)
    row = await _spawned(env, only_tools=TOOLS)
    runner = FakeRunner()
    _text, _result, done, _emitted = await _execute(env, row, runner, **off)
    assert runner.turns == [] and done.final_outcome == "errored"
    assert done.error.startswith("worker options: not run")


# ---- the worker -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("off", OFF)
async def test_a_stamped_row_is_not_run_while_options_are_off(env_factory, off):  # noqa: F811
    env = await _on(env_factory)
    row = await _spawned(env, only_tools=TOOLS)
    from nous.handlers.subtask_worker import SubtaskWorkerPool

    runner, bus = AsyncMock(), RecordingBus()
    pool = SubtaskWorkerPool(runner, env.heart, _turn_off(env.settings.model_copy(), **off), bus=bus)
    await pool._execute_subtask(row)
    runner.run_turn.assert_not_awaited()
    runner.end_conversation.assert_awaited_once()
    done = await env.heart.subtasks.get(row.id)
    assert (done.status, done.final_outcome) == ("failed", "errored")
    assert done.error.startswith("worker options: not run")
    outcomes = [event.data for event in bus.events if event.type == "subtask_outcome"]
    assert [(o["final_outcome"], o["validator_reason"]) for o in outcomes] == [("errored", done.error)]
    assert [event.type for event in bus.events if event.type.startswith("subtask_")].count("subtask_failed") == 1
    assert not [event for event in bus.events if event.type == "subtask_completed"]


@pytest.mark.parametrize("hardening", [True, False])
async def test_a_row_without_a_stamp_runs_as_before_whatever_the_switch(env_factory, hardening):  # noqa: F811
    for mode in ("off", "on"):
        env = await _on(env_factory)
        _turn_off(env.settings, switch=mode, hardening=hardening)
        row = await _spawned(env)
        from nous.handlers.subtask_worker import SubtaskWorkerPool

        runner = FakeRunner()
        if not hardening:
            runner = SimpleNamespace(
                run_turn=AsyncMock(return_value=("prose", MagicMock(), {})), end_conversation=AsyncMock()
            )
        await SubtaskWorkerPool(runner, env.heart, env.settings)._execute_subtask(row)
        assert (await env.heart.subtasks.get(row.id)).status == "completed"


async def test_a_listed_task_returns_its_result_as_any_task_does(env_factory):  # noqa: F811
    """The stored result, the notice of its end and the parent's undelivered results: none of them is a tool call."""
    from nous.handlers.subtask_worker import SubtaskWorkerPool

    seen = []
    for tools in (None, TOOLS, ["set:memory"]):
        env = await _on(env_factory, telegram_bot_token="t", telegram_chat_id="1")
        args = {"notify": True, **({} if tools is None else {"only_tools": tools})}
        row = await _spawned(env, **args)
        pool = SubtaskWorkerPool(FakeRunner(), env.heart, env.settings, http_client=env.http)
        await pool._execute_subtask(row)
        done = await env.heart.subtasks.get(row.id)
        [call] = env.http.post.call_args_list
        seen.append((done.status, done.final_outcome, done.result, done.delivered, call.kwargs["json"]["text"]))
        assert "forty centimetres" in done.result and "forty centimetres" in seen[-1][-1]
    assert seen[0] == seen[1] == seen[2]


async def test_the_worker_passes_a_stamped_row_to_the_executor(env_factory):  # noqa: F811
    env = await _on(env_factory)
    row = await _spawned(env, only_tools=TOOLS)
    from nous.handlers.subtask_worker import SubtaskWorkerPool

    runner = FakeRunner()
    await SubtaskWorkerPool(runner, env.heart, env.settings)._execute_subtask(row)
    assert [turn["context"].worker_tools for turn in runner.turns] == [set(TOOLS)]
    assert (await env.heart.subtasks.get(row.id)).status == "completed"


def test_a_row_id_is_not_needed_to_say_why_a_row_may_not_run():
    row = SimpleNamespace(id=uuid.uuid4(), metadata_=None)
    off = SimpleNamespace(worker_options_mode="off", subtask_hardening_enabled=True)
    assert worker_options.run_problem(off, row) is None
    row.metadata_ = {"worker": None}
    assert worker_options.run_problem(off, row) is not None
