"""F123 worker options: the switch, the model list, reach and tool lists, the stamp, the node entries and the text the
model sees."""

from __future__ import annotations

import ast
import copy
import inspect
import uuid
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pytest
import worker_options_baseline as baseline
from pydantic import ValidationError

from nous import worker_options
from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import TOOL_CLASSES, ToolClass, tool_class
from nous.api.tool_loading import first_sentence
from nous.autonomy.registry import ENTRIES, TEAM, entry_by_key
from nous.autonomy.tool_guard import HARNESS_TOOLS
from nous.autonomy.tool_labels import TOOL_LABELS, tool_label
from nous.cognitive.ledger_store import REFUSAL_CODES
from nous.config import Settings
from nous.dag.schemas import DAGNodeSpec
from nous.observability.tool_patterns import GUARD_CODES
from nous.worker_options import DEFAULT_SETS, NodeOptions, Persona, WorkerOptionsError

ROOT = Path(__file__).resolve().parents[1]
PERSONA = Persona(uuid.UUID("00000000-0000-0000-0000-00000000000a"), "Snow reader", 3, "Read two reports.")
TOOLS = ("read_file", "web_search")


def _settings(**over) -> Settings:
    return baseline.options_on(Settings(_env_file=None, **{"subtask_hardening_enabled": True, **over}))


# ---- the switch and the model list ------------------------------------------------------------------------------


def test_off_is_the_default_and_no_environment_variable_changes_it(monkeypatch):
    for name in ("MODE", "MODELS", "TOOL_SETS", "PERSONAS"):
        monkeypatch.setenv(f"NOUS_WORKER_{name}", "on")
    monkeypatch.setenv("NOUS_WORKER_OPTIONS_MODE", "on")
    settings = Settings(_env_file=None, subtask_hardening_enabled=True)
    assert settings.worker_options_mode == "off" and settings.worker_models == ()
    assert dict(settings.worker_tool_sets) == DEFAULT_SETS and dict(settings.worker_personas) == {}
    assert not worker_options.usable(settings)


def test_options_need_the_owners_switch_and_hardening():
    assert worker_options.usable(_settings())
    assert not worker_options.usable(_settings(subtask_hardening_enabled=False))
    settings = _settings()
    settings._worker_options_mode = "off"
    assert not worker_options.usable(settings)


def test_an_empty_list_is_the_two_configured_models_each_once():
    settings = baseline.options_on(
        Settings(_env_file=None, NOUS_BACKGROUND_MODEL="claude-sonnet-5-5", model="claude-opus-5-5"), models=()
    )
    assert worker_options.model_list(settings) == ("claude-sonnet-5-5", "claude-opus-5-5")
    settings.model = "claude-sonnet-5-5"  # read at each use, never copied
    assert worker_options.model_list(settings) == ("claude-sonnet-5-5",)


def test_model_outside_list_is_rejected_and_the_error_names_the_list():
    settings = _settings()
    assert worker_options.model_problem(settings, "model-b") is None
    assert worker_options.model_problem(settings, None) is None
    problem = worker_options.model_problem(settings, "Model-B")  # exact ids only
    assert problem is not None and "model-a, model-b" in problem
    settings._worker_options_mode = "off"
    assert worker_options.model_problem(settings, "anything") is None


def test_the_owner_picks_from_the_configured_and_the_known_models():
    settings = baseline.options_on(Settings(_env_file=None, NOUS_BACKGROUND_MODEL="claude-x"), models=("claude-y",))
    choices = worker_options.model_choices(settings)
    assert list(choices)[0] == "claude-x" and "claude-y" in choices and choices["claude-haiku-5-5"]
    for value in ([1], "claude-x", ["model x"], [""], ["claude-x", "claude-x"], [f"claude-{n}" for n in range(11)]):
        assert worker_options.models_problem(value) is not None, value
    assert worker_options.models_problem(["claude-x"]) is worker_options.models_problem([]) is None
    assert worker_options.models_problem(["my-host/model:1"]) is None  # a configured model need not be a claude one


# ---- reach ------------------------------------------------------------------------------------------------------


def test_every_tool_states_its_reach():
    for name, cls in TOOL_CLASSES.items():
        assert isinstance(cls.reads_private, bool) and isinstance(cls.sends_out, bool), name
    assert tool_class("mcp__notes__search").reads_private is tool_class("mcp__notes__search").sends_out is True


def test_a_class_that_states_no_reach_counts_as_both(monkeypatch):
    monkeypatch.setattr("nous.api.tool_classes.TOOL_CLASSES", {"quiet": ToolClass("none")})
    assert worker_options.reach("quiet") == worker_options.reach("unknown") == (True, True)


# What each handler returns and sends, held here so a change of one is a change of both.
PRIVATE = {"recall_deep", "read_file", "get_procedure", "list_tasks", "list_decisions", "db_query", "learn_fact"}
PRIVATE |= {"cancel_task", "heartbeat_check_manage", "dag_manage", "compose_surface", "publish_page"}
PRIVATE |= {"read_email", "run_python", "bash", "spawn_task", "spawn_sync", "send_file", "send_email", "message_nous"}
OUT = {"web_search", "web_fetch", "browser_task", "learn_skill", "compose_surface", "run_python", "bash", "spawn_task"}
OUT |= {"read_email", "spawn_sync", "schedule_task", "heartbeat_check_create", "dag_create", "send_file", "send_email"}
# What is put in the sandbox can be sent from there.
BOX = {"box_run", "box_keep"}
OUT |= BOX | {"message_nous", "publish_page"}


def test_the_reach_of_each_tool():
    assert {name for name in TOOL_CLASSES if worker_options.reach(name)[0]} == PRIVATE
    assert {name for name in TOOL_CLASSES if worker_options.reach(name)[1]} == OUT


# Judged from the handlers, not from the class table: the ones given the path of a file they read.
READS_A_FILE = {"read_file", "send_file", "send_email"}
# The parameters of each tool a list of the sending side can hold: a new one must be judged (does it name a file or a
# stored record?).
SENDING_SIDE = {
    "web_search": {"query", "count", "freshness"},
    "web_fetch": {"url", "max_chars"},
    "browser_task": {"goal", "allowed_domains", "start_url", "max_steps"},
    "box_run": {"command", "timeout", "cwd", "relay"},  # relay selects a public service name, never a workspace file
    "box_keep": {"path", "name"},  # a file of the sandbox
}


def test_a_tool_that_reads_a_file_it_is_given_is_private():
    assert READS_A_FILE <= {name for name in TOOL_CLASSES if worker_options.reach(name)[0]}
    for name in ("send_file", "send_email"):
        for other in ([], ["web_fetch"], ["read_file"], ["write_file"]):
            with pytest.raises(WorkerOptionsError, match=f"{name} cannot be listed: it both reads"):
                worker_options.resolve_tools([name, *other], DEFAULT_SETS)
        assert "Send" in worker_options.sets_problem({"s": [name]}, tool_label)


def test_the_parameters_of_the_tools_on_the_sending_side():
    from nous.api.box_tools import BOX_KEEP_SCHEMA, BOX_RUN_SCHEMA
    from nous.api.web_tools import _WEB_FETCH_SCHEMA, _WEB_SEARCH_SCHEMA
    from nous.browser.executor import DISABLED_MEMBERS
    from nous.browser.tools import _BROWSER_TASK_SCHEMA

    listable = {name for name in TOOL_CLASSES if worker_options.unlistable(name) is None}
    assert {name for name in listable if worker_options.reach(name)[1]} == set(SENDING_SIDE)
    schemas = {"web_search": _WEB_SEARCH_SCHEMA, "web_fetch": _WEB_FETCH_SCHEMA, "browser_task": _BROWSER_TASK_SCHEMA}
    schemas |= {"box_run": BOX_RUN_SCHEMA, "box_keep": BOX_KEEP_SCHEMA}
    assert {name: set(schema["properties"]) for name, schema in schemas.items()} == SENDING_SIDE
    assert "file_upload" in DISABLED_MEMBERS


# Judged from the handlers, not from the class table: one that runs code it is given, starts work, or stores work or
# instructions another turn takes up; and every other one. A new tool must be put on one side.
RUNS_OR_STARTS = {
    "bash",  # a command
    "run_python",  # a script
    "publish_page",  # runs the document in Chromium before publishing
    "compose_surface",  # a data source can run a script, an action stores a task
    "push_surface",  # registers findings the heartbeat follows up, a button restarts a workflow step
    "spawn_task",
    "spawn_sync",
    "schedule_task",
    "dag_create",
    "dag_manage",  # restarts a step
    "heartbeat_check_create",
    "heartbeat_check_manage",  # re-arms a check
    "learn_skill",  # instructions other turns follow
    "create_censor",  # rules other turns follow, with an action
    "store_identity",
    "complete_initiation",
    "propose_action",  # a call that runs once the owner approves
    "resolve_intention",
    "goal_note",
    "goal_plan",
    "task_assign",  # a task of a team
    "ask_nous",  # may start a helper
    "ready_for_review",  # a team's finished work, frozen for review
    "task_drop",  # the lead drops a team task that ended without its work
}
NEITHER = {
    "box_keep",  # a file of the sandbox, into the task's own folder
    "box_run",  # a command in the sandbox, never on the server
    "browser_task",
    "cache_retrieve",
    "cancel_task",
    "commit",
    "commitment_close",
    "db_query",
    "read_email",
    "get_procedure",
    "ingest_document",
    "learn_fact",
    "list_decisions",
    "list_tasks",
    "read_file",
    "read_goal_file",  # a file of a task's folder of the goal, for a team member
    "read_skill",  # a skill, for a team member
    "recall_deep",
    "record_decision",
    "resolve_decisions",
    "message_nous",
    "send_email",
    "send_file",
    "show_chart",
    "show_web_media",
    "ask_with_card",
    "submit_final_report",
    "team_status",
    "web_fetch",
    "web_search",
    "write_file",
}


def test_no_list_holds_a_tool_that_runs_code_or_starts_or_stores_work():
    assert RUNS_OR_STARTS | NEITHER == set(TOOL_CLASSES) and not RUNS_OR_STARTS & NEITHER
    for name in RUNS_OR_STARTS:
        with pytest.raises(WorkerOptionsError, match="cannot be listed"):
            worker_options.resolve_tools([name], {})
        assert worker_options.sets_problem({"s": [name]}) is not None, name


def test_every_tool_has_a_plain_label():
    assert set(TOOL_LABELS) == set(TOOL_CLASSES) and len(set(TOOL_LABELS.values())) == len(TOOL_LABELS)
    assert not [label for label in TOOL_LABELS.values() if "_" in label]
    assert tool_label("mcp__notes__search") == "mcp__notes__search"


# ---- tool lists -------------------------------------------------------------------------------------------------


def _listable() -> list[str]:
    return [name for name in TOOL_CLASSES if worker_options.unlistable(name) is None]


def test_what_a_list_may_name():
    refused = RUNS_OR_STARTS | HARNESS_TOOLS | {"resolve_decisions", "send_file", "send_email", "read_email", "message_nous"}
    assert set(_listable()) == set(TOOL_CLASSES) - refused
    for name in [*refused, "not_a_tool", "mcp__notes__search", ""]:
        with pytest.raises(WorkerOptionsError, match="cannot be listed"):
            worker_options.resolve_tools([name], {})


def test_every_pair_of_tools_that_mixes_private_and_out_is_refused_and_no_other():
    for a, b in combinations(_listable(), 2):
        mixes = {a, b} & PRIVATE and {a, b} & OUT
        problem = worker_options.list_problem([a, b])
        assert bool(problem) is bool(mixes), (a, b, problem)


def test_a_list_is_resolved_to_sorted_names_each_once():
    sets = {"research": ("web_search", "cache_retrieve")}
    assert worker_options.resolve_tools(["set:research", "web_fetch", "web_search"], sets) == (
        "cache_retrieve",
        "web_fetch",
        "web_search",
    )


def test_two_sets_that_mix_are_refused_together_and_stand_alone():
    for name in DEFAULT_SETS:
        worker_options.resolve_tools([f"set:{name}"], DEFAULT_SETS, box=name == "box")
    worker_options.resolve_tools(["set:writing", "set:memory"], DEFAULT_SETS)
    worker_options.resolve_tools(["set:research", "record_decision"], DEFAULT_SETS)
    for other in ("memory", "writing", "coding"):  # files of the workspace are private things
        with pytest.raises(WorkerOptionsError, match="read_file.*web_search"):
            worker_options.resolve_tools(["set:research", f"set:{other}"], DEFAULT_SETS)


@pytest.mark.parametrize(
    "value", [None, "read_file", {"read_file": 1}, [], [1], ["set:none"], ["set:"], [" read_file"]]
)
def test_what_is_not_a_list_of_tools_is_an_error(value):
    with pytest.raises(WorkerOptionsError):
        worker_options.resolve_tools(value, DEFAULT_SETS)


def test_the_default_sets_are_ones_the_owner_could_save():
    assert worker_options.sets_problem(DEFAULT_SETS) is None
    assert entry_by_key("worker_tool_sets").default is DEFAULT_SETS


@pytest.mark.parametrize(
    "value",
    [
        {},
        [],
        {"Research": ["read_file"]},
        {"a b": ["read_file"]},
        {"a": "read_file"},
        {"a": []},
        {"a": ["read_file", "read_file"]},
        {"a": ["set:b"]},
        {"a": ["read_file"], "b": ["recall_deep", "web_fetch"]},
        {"a": ["run_python"]},
        {f"s{n}": ["read_file"] for n in range(worker_options.SETS_MAX + 1)},
    ],
)
def test_sets_the_owner_cannot_save(value):
    assert worker_options.sets_problem(value) is not None


def test_a_set_that_mixes_is_refused_in_plain_words():
    said = entry_by_key("worker_tool_sets").check({"mixed": ["recall_deep", "web_search"]})
    assert "Read memory" in said and "Search the web" in said and "recall_deep" not in said


def test_one_set_that_may_not_stand_leaves_the_others():
    saved = {
        "notes": ["write_file"],
        "old": ["read_file", "web_search"],
        "gone": ["no_such_tool"],
        "A b": ["read_file"],
    }
    kept, bad = worker_options.usable_sets(saved, tool_label)
    assert kept == {"notes": ["write_file"]} and set(bad) == {"old", "gone", "A b"}
    assert "Read files" in bad["old"] and "Search the web" in bad["old"]
    for value in ("x", None, ["notes"], 1):
        assert worker_options.usable_sets(value) == ({}, {})


def test_a_list_that_can_send_things_out():
    assert worker_options.sends_out(frozenset({"web_search", "cache_retrieve"}))
    assert worker_options.sends_out(frozenset({"send_email"}))  # recorded on a row before it could not be listed
    for tools in (None, worker_options.LOCKED, frozenset({"recall_deep", "read_file"}), frozenset({"write_file"})):
        assert not worker_options.sends_out(tools)


def test_the_note_on_a_frame_that_does_not_offer_a_listed_tool():
    from nous.api.runner import FRAME_TOOLS

    plain = Settings(_env_file=None, NOUS_STABLE_TOOL_SET_ENABLED=False)
    tools = ("list_decisions", "read_file")
    missing = [name for name in tools if name not in FRAME_TOOLS["debug"]]
    assert missing == ["list_decisions"]
    assert worker_options.frame_note(tools, "debug", plain) == (
        "the frame 'debug' does not offer list_decisions, so the task will not have it"
    )
    for args in ((None, "debug", plain), (tools, None, plain), (tools, "task", plain), (tools, "research", plain)):
        assert worker_options.frame_note(*args) is None
    assert worker_options.frame_note(tools, "debug", Settings(_env_file=None)) is None  # one stable set for every frame


def test_the_refusal_names_the_tasks_tools_and_its_report():
    said = worker_options.refusal_text("bash", frozenset({"read_file"}))
    assert (
        said
        == "Tool error: 'bash' is not available in this task. The tools of this task: read_file, submit_final_report."
    )


def test_the_note_names_the_tools_a_listed_worker_will_not_have():
    body = "Save with write_file, then `bash`. Use web_search. A bash script is an ordinary word, so is commit."
    persona = Persona(PERSONA.id, "Snow reader", 1, body)
    assert worker_options.named_tools_outside(body, TOOLS) == ["bash", "write_file"]
    assert worker_options.persona_note(persona, TOOLS).endswith("will not have: bash, write_file")
    assert worker_options.persona_note(persona, None) is worker_options.persona_note(None, TOOLS) is None


def test_the_refusal_code_is_a_ledger_code_and_a_guard_code():
    assert "worker_tools" in REFUSAL_CODES and "worker_tools" in GUARD_CODES


# ---- the stamp --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("persona", [None, PERSONA], ids=["none", "persona"])
@pytest.mark.parametrize("tools", [None, TOOLS])
def test_a_stamp_reads_back_as_it_was_built(persona, tools):
    meta = {"plan_decision_id": "x", **worker_options.build_stamp(persona, tools)}
    stamp = worker_options.parse_stamp(meta)
    if persona is None and tools is None:
        assert meta == {"plan_decision_id": "x"} and stamp is None
        return
    assert stamp.tools == worker_options.worker_tools_of(meta) == (None if tools is None else frozenset(tools))
    assert (stamp.persona_id, stamp.persona_version) == ((PERSONA.id, 3) if persona else (None, None))
    if tools:
        assert meta["worker"]["tools"] == sorted(tools)
    if persona:
        assert meta["worker"]["persona"] == {"name": "Snow reader", "id": str(PERSONA.id), "version": 3}


DAMAGED = {
    "null": None,
    "text": "read_file",
    "list": ["read_file"],
    "tools_text": {"tools": "read_file"},
    "tools_empty": {"tools": []},
    "tools_null": {"tools": None},
    "tools_numbers": {"tools": ["read_file", 1]},
    "tools_blank": {"tools": [""]},
    "tools_object": {"tools": {"read_file": True}},
}


@pytest.mark.parametrize("worker", list(DAMAGED.values()), ids=list(DAMAGED))
def test_a_stamp_that_cannot_be_read_locks_the_turn(worker):
    row = SimpleNamespace(id=uuid.uuid4(), metadata_={"worker": worker})
    tools = ExecutionContext.for_subtask(row, "s").worker_tools
    assert tools == worker_options.LOCKED and tools is not None
    assert [name for name in TOOL_CLASSES if worker_options.may_call(tools, name)] == ["submit_final_report"]
    with pytest.raises(WorkerOptionsError):
        worker_options.parse_stamp(row.metadata_)


@pytest.mark.parametrize(
    "worker",
    [
        {},
        {"tools": ["read_file"], "more": 1},
        {"persona": "Snow reader"},
        {"persona": {"id": "x", "version": 1}},
        {"persona": {"id": str(PERSONA.id), "version": "1"}},
        {"persona": {"id": str(PERSONA.id), "version": True}},
        {"persona": {"id": 7, "version": 1}},
    ],
)
def test_options_that_cannot_be_read_are_an_error(worker):
    with pytest.raises(WorkerOptionsError):
        worker_options.parse_stamp({"worker": worker})


def test_the_context_of_a_row_carries_its_tools():
    def ctx(meta):
        return ExecutionContext.for_subtask(SimpleNamespace(id=uuid.uuid4(), metadata_=meta), "s")

    assert ctx({}).worker_tools is None and ctx(None).worker_tools is None
    assert ctx(worker_options.build_stamp(PERSONA, None)).worker_tools is None
    assert ctx(worker_options.build_stamp(None, TOOLS)).worker_tools == frozenset(TOOLS)


# ---- the prompt block -------------------------------------------------------------------------------------------


def test_the_prompt_block_of_a_persona_with_a_tool_list():
    text = worker_options.render_block(PERSONA, TOOLS)
    assert text.startswith("## Persona: Snow reader (version 3)\nRead two reports.\n\n### This task\n")
    assert "do not call `get_procedure` for it" in text
    assert "Upper limit on task tools: read_file, web_search." in text and "you cannot save files" in text
    assert "Put each source (URL or id) next to the claim it supports, inside `summary`" in text


def test_each_part_of_the_prompt_block_is_there_only_when_it_holds():
    persona = worker_options.render_block(PERSONA, None)
    assert "Tools available" not in persona and "cannot save files" not in persona and "get_procedure" in persona
    tools = worker_options.render_block(None, ("read_file", "write_file"))
    assert "Persona" not in tools and "get_procedure" not in tools and "cannot save files" not in tools


# ---- a node's options -------------------------------------------------------------------------------------------


def _node(**over) -> DAGNodeSpec:
    return DAGNodeSpec(**{"name": "n", "type": "subtask", "instructions": "x", **over})


@pytest.mark.parametrize("tools", [None, ["web_search", "set:research"]])
@pytest.mark.parametrize("persona", [None, "Snow reader", "persona: odd: name"])
def test_a_nodes_options_read_back_as_they_were_stored(tools, persona):
    [options], problems = worker_options.resolve_nodes([_node(only_tools=tools, persona=persona)], _settings())
    resolved = ("cache_retrieve", "web_fetch", "web_search") if tools else None
    assert problems == [] and options == NodeOptions(persona, resolved)
    stored = options.stored()
    assert (stored is None) is (persona is None and tools is None)
    assert worker_options.decode_node(stored) == options
    assert bool(options) is (stored is not None)


@pytest.mark.parametrize(
    "stored",
    [
        {},
        [],
        "x",
        0,
        False,
        ["read_file"],
        {"persona": ""},
        {"persona": None},
        {"persona": 1},
        {"only_tools": []},
        {"only_tools": None},
        {"only_tools": "read_file"},
        {"only_tools": ["read_file", 1]},
        {"only_tools": [""]},
        {"persona": "x", "more": 1},
    ],
)
def test_a_stored_value_it_could_not_have_written_is_an_error(stored):
    with pytest.raises(WorkerOptionsError):
        worker_options.decode_node(stored)


@pytest.mark.parametrize("kind", ["callback", "check", "gate"])
@pytest.mark.parametrize("over", [{"persona": "Snow reader"}, {"only_tools": ["read_file"]}, {"only_tools": []}])
def test_only_a_subtask_node_takes_options(kind, over):
    with pytest.raises(ValidationError, match="only on subtask nodes"):
        _node(type=kind, **over)
    with pytest.raises(ValidationError):
        _node(type="wait", instructions="", wait_for={"kind": "file", "path": "a.md"}, **over)


# What subtask nodes carry in ``tools`` today; it says nothing about the worker.
TODAYS_TOOLS = [
    ["web_search", "web_fetch", "bash", "write_file", "read_file"],
    ["read_file", "write_file", "bash"],
    ["web_search", "web_fetch", "bash", "write_file"],
    ["send_file"],
    ["send_email", "send_file", "read_file", "write_file"],
]


@pytest.mark.parametrize("tools", [*TODAYS_TOOLS, ["persona:x"], ["set:research"], ["tools:listed"], [], None])
def test_tools_is_never_read(tools):
    for kind in ("subtask", "callback", "check"):
        spec = _node(type=kind, tools=tools)
        assert spec.tools == tools
        off = _settings()
        off._worker_options_mode = "off"
        for settings in (_settings(), off):
            assert worker_options.resolve_nodes([spec], settings) == ([NodeOptions()], [])


def test_the_settings_refuse_options_while_off_a_bad_list_and_a_model_outside_the_list():
    specs = [
        _node(name="a", persona="x"),
        _node(name="b", only_tools=["set:research"]),
        _node(name="c", model="model-z"),
    ]
    off = _settings()
    off._worker_options_mode = "off"
    _options, lines = worker_options.resolve_nodes([*specs, _node(name="d", only_tools=[])], off)
    assert [line.split(":")[0] for line in lines] == ["node 'a'", "node 'b'", "node 'd'"] and "are off" in lines[0]
    _options, [model] = worker_options.resolve_nodes(specs, _settings())
    assert model.startswith("node 'c': model 'model-z'")
    _options, [mixed] = worker_options.resolve_nodes([_node(only_tools=["recall_deep", "web_search"])], _settings())
    assert "one list cannot both" in mixed
    _options, [empty] = worker_options.resolve_nodes([_node(only_tools=[])], _settings())
    assert "at least one tool" in empty


# ---- what the model sees ----------------------------------------------------------------------------------------


def _defs() -> dict[str, dict]:
    import json

    import test_f099_tool_schemas as f099

    return {d["name"]: d for d in json.loads(f099.render(f099._settings()))}


def test_the_spawn_tools_copies_say_what_they_take():
    base = _defs()
    on = {name: worker_options.offered_copy(tool) for name, tool in base.items()}
    props = {name: on[name]["input_schema"]["properties"] for name in on}
    node = props["dag_create"]["nodes"]["items"]["properties"]
    for name, properties in {**props, "node": node}.items():
        if name != "dag_create":
            assert "owner's list" in properties["model"]["description"], name
    for properties in (props["spawn_task"], props["spawn_sync"], node):
        assert properties["only_tools"]["type"] == "array" and "set:" in properties["only_tools"]["description"]
    assert "persona" in props["spawn_task"] and "persona" in node
    before = base["dag_create"]["input_schema"]["properties"]["nodes"]["items"]["properties"]
    assert node["tools"] == before["tools"] and node["type"] == before["type"]
    assert "persona" not in props["spawn_sync"]
    assert not {"persona", "only_tools"} & set(props["schedule_task"])
    for name in ("spawn_task", "dag_create"):
        line = first_sentence(on[name]["description"])
        assert "optionally with a persona, model or tool list" in line, name
        assert on[name]["description"] == on[name]["input_schema"]["description"]


def test_the_copies_change_no_registered_schema_and_no_other_tool():
    base = _defs()
    before = copy.deepcopy(base)
    for tool in base.values():
        worker_options.offered_copy(tool)
    assert base == before
    other = {"name": "read_file", "input_schema": {}}
    assert worker_options.offered_copy(other) is other


# ---- read at each use -------------------------------------------------------------------------------------------

KEYS = ("worker_options_mode", "worker_models", "worker_tool_sets", "worker_personas", "worker_member_types")


def test_no_setting_of_the_team_is_read_in_a_constructor_or_in_start_up_wiring():
    # The three of goals with a team are held to the same rule by tests/test_goal_teams_settings.py.
    teams = {
        "coordinator_mode", "team_formation_mode", "goal_resource_mode", "brief_check_mode", "brief_check_model",
        "file_analysis_model", "goal_auto_finish_mode", "team_online_shared_mode", "team_read_only_tools",
        "team_private_skills", "team_public_facts", "team_shareable_folders", "team_closed_folders",
        "team_repositories_mode", "goal_review_enabled", "goal_review_model", "team_task_extension_mode",
    }
    assert {entry.key for entry in ENTRIES if entry.card == TEAM} == set(KEYS) | teams
    readers = {*KEYS, "usable", "model_list", "model_choices"}
    for path in (ROOT / "nous").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            wiring = node.name == "__init__" or node.name.startswith("register_") or node.name == "create_components"
            if not wiring:
                continue
            inner = [
                n for n in ast.walk(node) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n is not node
            ]
            handled = {id(n) for fn in inner for n in ast.walk(fn)}
            for leaf in ast.walk(node):
                if isinstance(leaf, ast.Attribute) and id(leaf) not in handled:
                    assert leaf.attr not in readers, (path.name, node.name, leaf.attr, leaf.lineno)


def test_the_module_imports_the_standard_library_only():
    tree = ast.parse(inspect.getsource(worker_options))
    modules = {n.module for n in tree.body if isinstance(n, ast.ImportFrom)} | {
        alias.name for n in tree.body if isinstance(n, ast.Import) for alias in n.names
    }
    assert not [module for module in modules if module.startswith("nous")]


# ---- off --------------------------------------------------------------------------------------------------------


def test_work_without_options_is_as_it_was_before_them():
    """The prompt, the offered tools and every authorize answer, against a fixture of the commit before F123."""
    assert baseline.render() == baseline.SNAPSHOT.read_text(encoding="utf-8")


# ---- the owner's three lists of team permissions (PR 2): private skills, public facts, shareable folders -----------

LISTS = ("team_private_skills", "team_public_facts", "team_shareable_folders")


def test_the_three_lists_are_team_entries_with_no_environment_variable():
    settings = Settings(_env_file=None, agent_id="a")
    for key in LISTS:
        entry = entry_by_key(key)
        assert (entry.card, entry.kind, entry.default) == (TEAM, "list", ())
        assert getattr(settings, key) == () and key not in Settings.model_fields
        assert entry.check([]) is None and "a list" in entry.check("x")


@pytest.mark.parametrize(
    ("value", "words"),
    [
        (["Snow reader", "snow critic"], None),
        ([f"s{n}" for n in range(60)], None),
        (["x" * 100], None),
        ([f"s{n}" for n in range(61)], "at most 60"),
        (["x" * 101], "1 to 100"),
        ([""], "1 to 100"),
        ([" Snow reader"], "space"),
        (["Snow\nreader"], "space"),
        (["Snow reader", "SNOW READER"], "already"),
        ([5], "a list"),
    ],
)
def test_the_private_skills_list_takes_names_each_once_by_case(value, words):
    problem = worker_options.private_skills_problem(value)
    assert problem is None if words is None else words in (problem or ""), problem


@pytest.mark.parametrize(
    ("value", "words"),
    [
        (["Jane Roe", "jane@work.example", "https://example.com/in/janeroe", "Jane\u00a0Roe"], None),
        (["Jane\tRoe"], "tab"),
        ([f"fact{n}" for n in range(30)], None),
        ([f"fact{n}" for n in range(31)], "at most 30"),
        (["x" * 121], "1 to 120"),
        # A fact of one or two letters or digits would clear them in any detail.
        (["Jane Roe", "0"], "at least 3 letters or digits"),
        (["J.R"], "at least 3 letters or digits"),
        (["Roe", "+1 555"], None),
        (["jane@work.example", "Jane@Work.example"], "already"),
        (["jane "], "space"),
        ("Jane Roe", "a list"),
    ],
)
def test_the_public_facts_list_takes_short_lines_each_once(value, words):
    problem = worker_options.public_facts_problem(value)
    assert problem is None if words is None else words in (problem or ""), problem


@pytest.mark.parametrize(
    ("value", "words"),
    [
        (["sites", "premarket-reports", "a/b/c/d"], None),
        ([f"d{n}" for n in range(10)], None),
        ([f"d{n}" for n in range(11)], "at most 10"),
        (["a/b/c/d/e"], "1 to 4"),
        (["/tmp/x"], "1 to 4"),
        (["sites/"], "1 to 4"),
        (["a//b"], "1 to 4"),
        ([""], "1 to 4"),
        (["sites/../goals"], "hidden"),
        (["sites/.git"], "hidden"),
        ([".nous-undo"], "hidden"),
        (["sites\\x"], "\\"),
        (["intentions"], "Nous's own"),
        (["goals/g-1"], "Nous's own"),
        (["claude-jobs"], "Nous's own"),
        (["Goals/g-1"], "Nous's own"),
        (["INTENTIONS"], "Nous's own"),
        (["attachments"], "Nous's own"),
        (["sites", "sites"], "already"),
        ([7], "a list"),
        (["*"], None),
        (["*", "sites"], None),
        (["secrets"], "cannot be listed"),
        (["Health/2026"], "cannot be listed"),
        (["HEALTH-DATA"], "cannot be listed"),
        (["identity"], "cannot be listed"),
    ],
)
def test_the_shareable_folders_list_takes_plain_workspace_folders(value, words):
    problem = worker_options.folders_problem(value)
    assert problem is None if words is None else words in (problem or ""), problem


def test_each_list_asks_to_confirm_only_the_change_that_opens_something():
    skills, facts, folders = (entry_by_key(key).loosens for key in LISTS)
    assert "Snow reader" in skills(("Snow reader",), ()) and skills((), ("Snow reader",)) is None
    assert skills(("Snow reader",), ("snow READER",)) is None  # the same skill by case
    assert "Jane Roe" in facts((), ("Jane Roe",)) and facts(("Jane Roe",), ()) is None
    assert facts(("Jane Roe",), ("jane roe",)) is None
    assert "sites" in folders((), ("sites",)) and folders(("sites",), ()) is None


# ---- the owner's closed folders (2026-12-10): * opens every folder but the closed ones ----------------------------


@pytest.mark.parametrize(
    ("value", "words"),
    [
        (["email-drafts", "Clients/acme", "a/b/c/d"], None),
        ([f"d{n}" for n in range(30)], None),
        ([f"d{n}" for n in range(31)], "at most 30"),
        (["a/b/c/d/e"], "1 to 4"),
        ([""], "1 to 4"),
        (["drafts/../x"], "hidden"),
        ([".private"], "hidden"),
        (["drafts\\x"], "\\"),
        (["email-drafts", "Email-Drafts"], "already in the list"),
        (["*"], "cannot be closed"),
        (["secrets"], "already closed"),
        (["Health/2026"], "already closed"),
        (["intentions"], "already closed"),
        (["goals/g-1"], "already closed"),
        ("email-drafts", "a list"),
    ],
)
def test_the_closed_folders_list_takes_plain_folders_that_are_not_closed_already(value, words):
    problem = worker_options.closed_folders_problem(value)
    assert problem is None if words is None else words in (problem or ""), problem


def test_the_closed_folders_are_a_team_list_that_asks_only_when_one_is_reopened():
    entry = entry_by_key("team_closed_folders")
    assert (entry.card, entry.kind, entry.default) == (TEAM, "list", ())
    assert entry.check is worker_options.closed_folders_problem and "*" in entry.description
    settings = Settings(_env_file=None, agent_id="a")
    assert settings.team_closed_folders == () and "team_closed_folders" not in Settings.model_fields
    assert entry.loosens((), ("email-drafts",)) is None  # closing tightens
    assert "email-drafts" in entry.loosens(("email-drafts",), ())
    assert entry.loosens(("email-drafts",), ("Email-Drafts",)) is None
    assert "every" in entry_by_key("team_shareable_folders").loosens((), ("*",))


def test_a_path_is_closed_below_a_built_in_or_an_owner_folder_part_by_part_whatever_its_case():
    closed = ("email-drafts", "Clients/Acme")
    for parts, under in (
        (("secrets", "k.txt"), "secrets"),
        (("Health", "2026", "a.md"), "Health"),
        (("HEALTH-data", "a.md"), "HEALTH-data"),
        (("identity", "x"), "identity"),
        (("intentions", "r", "plan.md"), "intentions"),
        (("Email-Drafts", "a.md"), "email-drafts"),
        (("clients", "acme", "x", "a.md"), "Clients/Acme"),
        (("email-drafts-old", "a.md"), None),
        (("clients", "acmex", "a.md"), None),
        (("clients", "a.md"), None),
        (("notes.md",), None),
    ):
        assert worker_options.closed_under(parts, closed) == under, parts
