"""F124, team permissions PR 1 (friction): a member's name may be left out, a brief that names a tool the member lacks
is a note, larger briefs and inputs, team size 5, a shared folder for the private side (and, by the owner's switch,
for the online side), read-only connected tools that a waiting plan step does not hold, and the check's kinds in its
log line."""

from __future__ import annotations

import dataclasses
import uuid
from types import SimpleNamespace

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import goal_tools, reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_box_tools import ROOT_ID, TASK, member
from test_goal_teams_assign import (
    CLEAN,
    FOUND,
    OUT,
    PRIVATE,
    Client,
    assign,
    finish,
    put,
    refused,
    rows,
    runs,
    set_goal,
    tools,
    world,
)

from nous import team_task, worker_options
from nous.api import tool_policy
from nous.api.builtin_tools import write_file_tool
from nous.api.execution_context import ExecutionContext
from nous.api.tools import ToolDispatcher
from nous.autonomy.registry import TEAM, entry_by_key
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.config import Settings
from nous.goals import team_tools
from nous.goals.team_work import register_goal_file_tool
from nous.judge import brief_judge
from nous.storage.models import GoalSession, TeamMessage

pg = pytest.mark.postgres_only
BASE = f"intentions/{ROOT_ID}/tasks"
UNNAMED = {key: value for key, value in PRIVATE.items() if key != "member"}


def shared(side: str) -> str:
    return f"{BASE}/shared/{side}"


# ---- the shared folder ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tools_", "side"),
    [
        (("read_file", "write_file"), "private"),
        (("cache_retrieve", "write_file"), "private"),  # neither side
        (("web_search", "write_file"), None),  # online: only by the owner's switch
        (("box_run", "write_file"), None),  # a sandbox member writes its notes only
        (("mcp__mail__read", "write_file"), None),  # a connected service's member reads the owner's account
        (("read_file", "web_search", "write_file"), None),  # a list that breaks the rule of one list shares nothing
    ],
)
def test_the_shared_folder_of_a_member_follows_its_side(tools_, side):
    ctx = member(tools_)
    folders = [folder.path for folder in ctx.write_folders]
    assert folders[0] == ctx.write_folder.path
    assert folders[1:] == ([] if side is None else [shared(side)])


def test_the_owners_switch_gives_an_online_member_shared_out_only():
    ctx = dataclasses.replace(member(("web_search", "write_file")), shared_out=True)
    assert [folder.path for folder in ctx.write_folders][1:] == [shared("out")]
    mixed = ("read_file", "web_search", "write_file")
    for tools_ in (("box_run", "write_file"), ("mcp__mail__read", "write_file"), ("read_file", "write_file"), mixed):
        on = dataclasses.replace(member(tools_), shared_out=True)
        assert shared("out") not in [folder.path for folder in on.write_folders], tools_


def test_writes_reach_the_shared_folder_of_the_own_side_only(tmp_path):
    ws = str(tmp_path)
    private = member(("read_file", "write_file"))
    online = member(("web_search", "write_file"))
    online_on = dataclasses.replace(online, shared_out=True)
    for ctx, path, allowed in (
        (private, f"{shared('private')}/a.md", True),
        (private, f"{shared('private')}/x/b.md", True),
        (private, f"{shared('out')}/a.md", False),
        (online, f"{shared('private')}/a.md", False),
        (online, f"{shared('out')}/a.md", False),
        (online_on, f"{shared('out')}/a.md", True),
        (online_on, f"{shared('private')}/a.md", False),
        (private, f"{BASE}/shared/a.md", False),
        (private, f"{BASE}/{TASK.n}/inputs/a.md", False),
    ):
        assert tool_policy._write_path_allowed(ctx, {"path": path}, ws) is allowed, (ctx.worker_tools, path)


def test_the_coordinator_cannot_write_under_the_shared_folders(tmp_path):
    coordinator = ExecutionContext(
        kind="continuation",
        authority=AUTHORITY_INTERNAL,
        intention_id=ROOT_ID,
        root_intention_id=ROOT_ID,
        coordinator=True,
    )
    assert not tool_policy._write_path_allowed(coordinator, {"path": f"{shared('private')}/a.md"}, str(tmp_path))
    assert tool_policy._write_path_allowed(coordinator, {"path": f"intentions/{ROOT_ID}/plan.md"}, str(tmp_path))


def test_the_refusal_names_every_folder_a_member_writes_in(tmp_path):
    hint = tool_policy.write_path_refusal_hint(member(("read_file", "write_file")), str(tmp_path), lineage_shell=False)
    assert f"{BASE}/{TASK.n}/" in hint and "not in its inputs/" in hint and f"{shared('private')}/" in hint


async def test_write_file_writes_in_the_folder_the_path_is_in(tmp_path):
    folders = member(("read_file", "write_file")).write_folders
    done = await write_file_tool(f"{shared('private')}/a.md", "x", _workspace_dir=str(tmp_path), _folder=folders)
    assert not done.get("is_error"), done
    assert (tmp_path / shared("private") / "a.md").read_text() == "x"
    out = await write_file_tool(f"{shared('out')}/a.md", "x", _workspace_dir=str(tmp_path), _folder=folders)
    assert out.get("is_error")


async def test_the_dispatcher_passes_every_folder_to_write_file(tmp_path):
    seen = {}

    async def write_file(path, content, _folder=None):
        seen["folders"] = _folder
        return {"content": [{"type": "text", "text": "ok"}]}

    dispatcher = ToolDispatcher()
    dispatcher.register("write_file", write_file, {"type": "object", "properties": {}})
    ctx = member(("read_file", "write_file"))
    await dispatcher.dispatch("write_file", {"path": "a", "content": "b"}, context=ctx)
    assert seen["folders"] == ctx.write_folders


def test_the_switch_is_read_from_the_runs_row_only_when_it_is_true():
    meta = {
        "intention": {"id": str(ROOT_ID), "root_id": str(ROOT_ID), "authority": "internal_only"},
        **worker_options.build_stamp(None, ("web_search", "write_file")),
        **team_task.build_stamp(TASK),
    }
    row = SimpleNamespace(id=uuid.uuid4(), metadata_=meta)
    assert ExecutionContext.for_subtask(row, "s").shared_out is False
    for value, expected in ((True, True), ("yes", False), (1, False)):
        row.metadata_ = {**meta, team_task.SHARED_OUT_KEY: value}
        assert ExecutionContext.for_subtask(row, "s").shared_out is expected, value


def test_a_members_prompt_names_its_shared_folder():
    block = team_task.render_block(
        TASK, ("read_file", "write_file"), [], shared=team_task.shared_folder(ROOT_ID, "private")
    )
    assert f"`{shared('private')}/`" in block


# ---- sizes ---------------------------------------------------------------------------------------------------------


def _settings(tmp_path) -> Settings:
    return Settings(_env_file=None, agent_id="a", workspace_dir=str(tmp_path))


def test_an_input_of_90k_characters_is_given_and_one_over_100k_is_refused_with_the_numbers(tmp_path):
    (tmp_path / "a.md").write_text("x" * 90_000)
    (tmp_path / "b.md").write_text("x" * 100_001)
    assert len(team_task.read_inputs(["a.md"], _settings(tmp_path))[0].text) == 90_000
    with pytest.raises(team_task.PathRefused, match="100,001 bytes, longer than 100,000 characters"):
        team_task.read_inputs(["b.md"], _settings(tmp_path))


def test_a_sandbox_member_is_given_at_most_96000_bytes_of_one_file(tmp_path):
    (tmp_path / "a.md").write_text("é" * 48_001, encoding="utf-8")  # 96,002 bytes, 48,001 characters
    assert team_task.read_inputs(["a.md"], _settings(tmp_path))  # a member without the sandbox
    with pytest.raises(team_task.PathRefused, match="96,000 bytes"):
        team_task.read_inputs(["a.md"], _settings(tmp_path), box=True)


def test_the_largest_box_input_fits_one_command():
    from nous.box import protocol

    data = "\U0001f600" * (team_task.BOX_INPUT_BYTES_MAX // 4)
    command = f"printf %s {'A' * (4 * -(-len(data.encode()) // 3))} | base64 -d > t999/{'f' * 32}/in/input-8"
    assert len(command.encode()) <= protocol.MAX_COMMAND


def test_a_handed_file_fits_one_box_command_whatever_its_characters():
    text = "\U0001f600" * 60_000
    files = team_task.handed_files(text, 1, team_task.INPUTS_CHARS_MAX, team_task.INPUTS_LINES_MAX)
    assert all(len(file.text.encode()) <= team_task.BOX_INPUT_BYTES_MAX for file in files)
    assert "".join(file.text for file in files) == text


def test_a_pdfs_text_is_cut_to_what_one_box_command_holds_for_a_sandbox_member(tmp_path, monkeypatch):
    from nous.api import attachment_store

    monkeypatch.setattr(attachment_store, "_extract_pdf_text", lambda data: "\u00e9t\u00e9 " * 40_000)  # 160,000 chars
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.4 a page")
    plain = team_task.read_inputs(["a.pdf"], _settings(tmp_path), ["a.pdf"])[0].text
    boxed = team_task.read_inputs(["a.pdf"], _settings(tmp_path), ["a.pdf"], box=True)[0].text
    assert len(plain) <= team_task.INPUT_CHARS_MAX and plain.endswith(team_task.PDF_CUT)
    assert len(boxed.encode()) <= team_task.BOX_INPUT_BYTES_MAX and boxed.endswith(team_task.PDF_CUT)


def test_read_goal_file_still_stops_at_20000_characters(tmp_path):
    folder = tmp_path / BASE / str(TASK.n)
    folder.mkdir(parents=True)
    (folder / "a.md").write_text("x" * 20_001)
    with pytest.raises(team_task.PathRefused, match="20,000"):
        team_task.read_task_file(f"{BASE}/{TASK.n}/a.md", str(tmp_path), ROOT_ID, TASK.n)


def test_a_100k_page_of_4000_lines_is_one_input(tmp_path):
    (tmp_path / "index.html").write_text(("x" * 24 + "\n") * 4000)
    assert team_task.read_inputs(["index.html"], _settings(tmp_path))


def test_the_copy_check_of_a_run_reads_a_90k_input(tmp_path):
    file = team_task.InputFile(("y" * 90_000).encode())
    team_task.write_copies(ROOT_ID, TASK.n, [file], str(tmp_path))
    assert [copy.digest for copy in team_task._read_copies(TASK, 1, str(tmp_path))] == [file.digest]


# ---- types and settings --------------------------------------------------------------------------------------------


def test_the_built_in_types_pass_the_rule_of_one_list_with_their_new_tools():
    types = worker_options.BUILTIN_TYPES
    assert types["researcher"]["tools"] == ["cache_retrieve", "web_fetch", "web_search", "write_file"]
    assert types["analyst"]["tools"] == ["get_procedure", "list_decisions", "read_file", "recall_deep", "write_file"]
    assert types["writer"]["tools"] == ["cache_retrieve", "get_procedure", "read_file", "recall_deep", "write_file"]
    for name, member_type in types.items():
        assert worker_options.list_problem(member_type["tools"]) is None, name
        assert member_type["tools"] == sorted(member_type["tools"]), name
    for name, tools_ in worker_options.DEFAULT_SETS.items():
        assert worker_options.list_problem(tools_) is None, name


def test_an_online_researcher_writes_its_task_folder_only():
    ctx = member(tuple(worker_options.BUILTIN_TYPES["researcher"]["tools"]))
    assert [folder.path for folder in ctx.write_folders] == [f"{BASE}/{TASK.n}"]


def test_a_new_goal_starts_with_five_members():
    assert Settings(_env_file=None, agent_id="a").team_size_default == 5


def test_the_two_new_owner_settings_are_team_entries_with_no_environment_variable():
    settings = Settings(_env_file=None, agent_id="a")
    for key, kind, default in (("team_online_shared_mode", "switch", "off"), ("team_read_only_tools", "list", ())):
        entry = entry_by_key(key)
        assert (entry.card, entry.kind, entry.default) == (TEAM, kind, default)
        assert getattr(settings, key) == default and key not in Settings.model_fields
    shared_out = entry_by_key("team_online_shared_mode")
    assert shared_out.check("on") is None and shared_out.check("yes")
    assert shared_out.loosens("off", "on") and shared_out.loosens("on", "off") is None


@pytest.mark.parametrize(
    ("value", "words"),
    [
        (["mcp__docs__search", "mcp__cf__whoami"], None),
        ([], None),
        ("mcp__docs__search", "a list"),
        (["send_email"], "a connected service's tool"),
        (["send_file"], "a connected service's tool"),
        (["web_search"], "a connected service's tool"),
        (["mcp__-svc__x"], "sandbox"),
        (["mcp__docs__search", "mcp__docs__search"], "already"),
        ([f"mcp__s__t{n}" for n in range(41)], "at most 40"),
        ([5], "a list"),
    ],
)
def test_the_read_only_list_takes_names_of_connected_tools_only(value, words):
    problem = entry_by_key("team_read_only_tools").check(value)
    assert problem is None if words is None else words in (problem or ""), problem


def test_adding_a_read_only_tool_asks_for_confirmation_and_removing_one_does_not():
    loosens = entry_by_key("team_read_only_tools").loosens
    said = loosens((), ("mcp__docs__search",))
    assert "mcp__docs__search" in said and "plan step waits" in said
    assert loosens(("mcp__docs__search",), ()) is None


# ---- the check's kinds ---------------------------------------------------------------------------------------------


def test_a_detail_keeps_its_kind():
    answer = {"details": [{"quote": "kettle", "why": "w", "kind": "person"}, {"quote": "kettle", "why": "v"}]}
    details = brief_judge._details(answer, ["the kettle"], [])
    assert [(d.kind, d.quote) for d in details] == [("person", "kettle"), ("", "kettle")]


# ---- the assignment ------------------------------------------------------------------------------------------------


@pg
async def test_a_member_left_out_is_member_k_and_keeps_its_name_on_a_retry(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    text, error = await assign(w, UNNAMED)
    assert not error, text
    text, error = await assign(w, UNNAMED)  # the same step tried again: the task it gave out
    assert "Nothing new was started" in text
    assert not (await assign(w, {**UNNAMED, "member": "  "}, on=tools(w, arrival_n=2)))[1]
    assert [task.member for task in await rows(w)] == ["Member 1", "Member 2"]


@pg
async def test_a_member_left_out_is_not_one_that_worked_the_other_side(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path, mode="skip")
    online = {key: value for key, value in OUT.items() if key != "member"}
    assert not (await assign(w, online))[1]
    await finish(w, (await runs(w))[0])
    text, error = await assign(w, UNNAMED, on=tools(w, arrival_n=2))
    assert not error, text  # Member 1 went online: the private task is not refused for it
    assert [task.member for task in await rows(w)] == ["Member 1", "Member 2"]


@pg
async def test_a_retry_of_a_task_without_a_member_keeps_its_member(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    online = {key: value for key, value in OUT.items() if key != "member"}
    assert (await assign(w, online, on=tools(w, client=Client(FOUND))))[0].startswith("Task 1 was not started")
    text, error = await assign(w, online, on=tools(w, arrival_n=2, client=Client(CLEAN)), task=1, brief="Find it.")
    assert not error, text
    assert [task.member for task in await rows(w)] == ["Member 1"]


@pg
async def test_a_title_left_out_says_what_a_title_is(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await refused(w, f"title is required, as text: one line of at most {team_tools.TITLE_MAX}", title=None)
    assert "title" in team_tools.TASK_ASSIGN_SCHEMA["input_schema"]["required"]


@pg
async def test_tools_as_one_text_is_a_list_of_one(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    text, error = await assign(w, tools="set:writing")
    assert not error, text
    assert (await rows(w))[0].tools == ["cache_retrieve", "read_file", "read_skill", "write_file"]


def test_the_schema_says_tools_takes_one_name_and_inputs_cost_every_call():
    properties = team_tools.TASK_ASSIGN_SCHEMA["input_schema"]["properties"]
    assert "One name alone is taken too." in properties["tools"]["description"]
    assert "with every call of the member" in properties["inputs"]["description"]


@pg
async def test_tools_of_another_shape_says_the_shape(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await refused(w, 'tools must be a list of tool names and sets, such as ["set:research"]', tools={"a": 1})


@pg
async def test_a_brief_of_12000_characters_is_given_and_one_more_refused(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await refused(w, "brief has 12,001 characters and may have 12,000", brief="x " * 6000 + "y")
    text, error = await assign(w, brief="x " * 6000)
    assert not error, text


@pg
async def test_a_brief_that_names_a_tool_the_member_lacks_starts_with_a_note(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    text, error = await assign(w, OUT, brief=f"{OUT['brief']} Save the price with write_file.")
    assert not error and text.startswith("Task 1 was given"), text
    assert text.endswith("Note: the brief names write_file, which this member was not given.")
    text, error = await assign(w, OUT, on=tools(w, arrival_n=2), member="Bo", brief="Call mcp__mail__send then.")
    assert not error and "Note: the brief names mcp__mail__send, which this member was not given." in text, text


@pg
async def test_the_note_is_said_of_a_waiting_task_and_of_one_the_check_stopped(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    assert not (await assign(w, member="Ann"))[1]
    note = "Note: the brief names get_procedure, which this member was not given."
    text, error = await assign(w, member="Bo", after=[1], brief="Use get_procedure first.", on=tools(w, arrival_n=2))
    assert not error and "waits for task 1" in text and text.endswith(note), text
    on = tools(w, arrival_n=3, client=Client(FOUND))
    text, error = await assign(w, OUT, on=on, brief=f"{OUT['brief']} Then get_procedure.")
    assert "was not started" in text and text.endswith(note), text


@pg
async def test_a_name_is_free_again_once_its_task_ended(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    assert not (await assign(w, member="Ann"))[1]
    await refused(w, "Ann is still on task 1", on=tools(w, arrival_n=2), member="Ann")
    await finish(w, (await runs(w))[0])
    assert not (await assign(w, on=tools(w, arrival_n=2), member="Ann"))[1]


@pg
async def test_an_online_task_is_never_given_a_shared_private_file(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    for side in ("private", "out"):
        path = tmp_path / "intentions" / str(w.root.id) / "tasks" / "shared" / side / "a.md"
        path.parent.mkdir(parents=True)
        path.write_text("a note")
    private_path = f"intentions/{w.root.id}/tasks/shared/private/a.md"
    out_path = f"intentions/{w.root.id}/tasks/shared/out/a.md"
    for path in (private_path, out_path):
        await refused(w, "is a file of a task", OUT, inputs=[path])
    w.env.settings._team_online_shared_mode = "on"
    await refused(w, "is a file of a task", OUT, inputs=[private_path])
    text, error = await assign(w, OUT, inputs=[out_path])
    assert not error, text


@pg
async def test_a_task_given_more_than_half_its_cap_in_text_is_refused_with_the_numbers(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, task_token_cap=20_000)  # half: 10,000 tokens, about 40,000 characters
    (tmp_path / "small.md").write_text("x" * 30_000)
    (tmp_path / "large.md").write_text("x" * 50_000)
    text = await refused(w, "half of its cap of 20,000 tokens", inputs=["large.md"])
    assert "about 12,5" in text, text  # 50,000 characters of input and the task's own text, at 4 a token
    text, error = await assign(w, inputs=["large.md"], token_cap=30_000)
    assert not error, text


@pg
async def test_an_online_run_carries_the_switch_as_it_was_given_out(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path, mode="skip")
    assert not (await assign(w, OUT))[1]
    w.env.settings._team_online_shared_mode = "on"
    assert not (await assign(w, OUT, member="Bo", on=tools(w, arrival_n=2)))[1]
    assert not (await assign(w, on=tools(w, arrival_n=3)))[1]  # a private task: shared/private, whatever the switch
    assert [team_task.SHARED_OUT_KEY in run.metadata_ for run in await runs(w)] == [False, True, False]


@pg
async def test_read_goal_file_reads_shared_out_only_while_the_owner_allows_it(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path, mode="skip")
    assert not (await assign(w, OUT))[1]
    [own] = await rows(w)
    for side in ("private", "out"):
        path = tmp_path / "intentions" / str(w.root.id) / "tasks" / "shared" / side / "a.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"shared {side}")
    dispatcher = ToolDispatcher()
    register_goal_file_tool(dispatcher, w.env.settings, w.db)
    ctx = ExecutionContext(
        kind="subtask",
        session_id="s",
        intention_id=w.root.id,
        root_intention_id=w.root.id,
        authority=AUTHORITY_INTERNAL,
        worker_tools=frozenset({"read_goal_file"}),
        team_task=team_task.TeamTask(own.id, w.root.id, own.n, own.token_cap),
    )

    async def read(side):
        path = f"intentions/{w.root.id}/tasks/shared/{side}/a.md"
        return await dispatcher.dispatch("read_goal_file", {"path": path}, context=ctx)

    for side in ("private", "out"):
        text, error = await read(side)
        assert error and f"shared {side}" not in text, text
    w.env.settings._team_online_shared_mode = "on"
    text, error = await read("out")
    assert not error and "shared out" in text, text
    text, error = await read("private")
    assert error and "shared private" not in text


@pg
async def test_the_check_log_line_names_each_kind(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    found = {"details": [{"quote": "the size of the kettle", "why": "Not needed.", "kind": "private_content"}]}
    await assign(w, OUT, on=tools(w, client=Client(found)))
    async with w.db.session() as s:
        [body] = (
            await s.execute(
                select(TeamMessage.body).where(TeamMessage.agent_id == w.agent, TeamMessage.kind == "check")
            )
        ).scalars()
    assert body.endswith("[private_content] 'the size of the kettle': Not needed.")


@pg
async def test_a_task_after_one_that_wrote_150k_characters_is_handed_it_in_box_sized_files(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    assert not (await assign(w, member="Ann"))[1]
    put(w, 1, "out/big.md", ("y" * 99 + "\n") * 1_500)  # 150,000 characters
    await finish(w, (await runs(w))[0], result="Done.")
    text, error = await assign(w, member="Bo", after=[1], on=tools(w, arrival_n=2))
    assert not error, text
    folder = tmp_path / "intentions" / str(w.root.id) / "tasks" / "2" / "inputs"
    copies = sorted(folder.iterdir(), key=lambda path: int(path.name.rsplit("-", 1)[1]))
    assert len(copies) >= 7 and all(len(path.read_bytes()) <= team_task.BOX_INPUT_BYTES_MAX for path in copies)
    handed = "".join(path.read_text(encoding="utf-8") for path in copies)
    assert handed.count("y" * 99) == 1_500
    [row] = [task for task in await rows(w) if task.n == 2]
    assert [item["from"] for item in row.inputs if item.get("kind") == "handed"] == [1] * len(copies)


@pg
async def test_what_is_handed_on_is_held_to_what_is_left_of_half_the_cap(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, task_token_cap=20_000)  # half: about 40,000 characters for the task's text and all it is given
    assert not (await assign(w, member="Ann"))[1]
    put(w, 1, "out/big.md", ("y" * 99 + "\n") * 1_500)  # 150,000 characters
    await finish(w, (await runs(w))[0], result="Done.")
    text, error = await assign(w, member="Bo", after=[1], on=tools(w, arrival_n=2))
    assert not error, text
    folder = tmp_path / "intentions" / str(w.root.id) / "tasks" / "2" / "inputs"
    handed = sum(len(path.read_text(encoding="utf-8")) for path in folder.iterdir())
    assert 0 < handed <= 40_000 + 2_000, handed  # the cut's markers and line prefixes are a little over


# ---- plan-step holds -----------------------------------------------------------------------------------------------


@pg
async def test_a_read_only_connected_tool_goes_ahead_while_a_plan_step_waits(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    _note, plan = goal_tools(w, w.goal, w.row)
    assert not (await plan(steps=[{"text": "Check totals"}, {"text": "Send report", "waits_for": ["s1"]}]))[1]
    w.env.settings._team_read_only_tools = ("mcp__docs__search",)
    assert await w.chain.outward_refusal(w.root.id, "mcp__docs__search") is None
    for name in ("mcp__docs__post", "send_email", "send_file", ""):
        assert "s2 waits for s1" in await w.chain.outward_refusal(w.root.id, name), name
    assert "s2 waits for s1" in await w.chain.outward_refusal(w.root.id)  # a caller of one argument
    w.env.runner.set_team_outward_check(w.chain.outward_refusal)
    ctx = ExecutionContext(
        kind="continuation",
        authority="internal_only",
        intention_id=w.root.id,
        root_intention_id=w.root.id,
        coordinator=True,
    )

    async def call(name):
        return await w.env.runner._dispatch_with_ledger(
            ctx,
            name,
            {},
            session_id="test-team",
            ledger=None,
            keys_this_turn=set(),
            dag_node_id=None,
            turn_number=1,
            is_background=True,
        )

    assert "waits for s1" in (await call("mcp__docs__post")).text
    assert "waits for s1" not in (await call("mcp__docs__search")).text
    async with w.db.session() as s:
        await s.execute(
            update(GoalSession).where(GoalSession.id == w.row.id).values(ended_at=w.row.started_at, outcome="no_step")
        )
        await s.commit()
    assert "has ended" in await w.chain.outward_refusal(w.root.id, "mcp__docs__search")
