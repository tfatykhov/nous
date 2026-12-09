"""F124, team permissions PR 1, review follow-ups: read_goal_file on a binary file of shared/out, the limit
read_goal_file names, the read-only list's wording, and what a member's prompt says of the shared folders."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_box_tools import ROOT_ID, TASK

from nous import team_task
from nous.autonomy.registry import entry_by_key
from nous.config import Settings
from nous.goals.team_work import register_goal_file_tool

BASE = f"intentions/{ROOT_ID}/tasks"


class _Dispatcher:
    def register(self, name, fn, schema) -> None:
        self.fn = fn


async def test_a_sandbox_member_reading_a_binary_kept_file_of_shared_out_gets_the_plain_not_text_error(tmp_path):
    folder = tmp_path / "intentions" / str(ROOT_ID) / "tasks" / "shared" / "out"
    folder.mkdir(parents=True)
    (folder / "kept-1.bin").write_bytes(b"\x00\x01")
    dispatcher = _Dispatcher()
    settings = SimpleNamespace(team_online_shared_mode="on", workspace_dir=str(tmp_path))
    register_goal_file_tool(dispatcher, settings, None)
    result = await dispatcher.fn(f"{BASE}/shared/out/kept-1.bin", _task=TASK, _boxed=True)
    text = result["content"][0]["text"]
    assert result["is_error"] and "is a binary file (2 bytes)" in text and "box_run" not in text, text


def test_a_file_too_long_for_read_goal_file_names_its_limit(tmp_path):
    path = team_task.task_folder(ROOT_ID, TASK.n)
    target = tmp_path.joinpath(*path.parts, "long.md")
    target.parent.mkdir(parents=True)
    target.write_text("x" * 20_001)
    with pytest.raises(team_task.PathRefused, match="20,000 characters, the most read_goal_file returns") as e:
        team_task.read_task_file(f"{path.path}/long.md", str(tmp_path), ROOT_ID, TASK.n)
    assert "a member is given" not in str(e.value)


def test_an_input_too_long_still_names_what_a_member_is_given(tmp_path):
    (tmp_path / "b.md").write_text("x" * 100_001)
    settings = Settings(_env_file=None, agent_id="a", workspace_dir=str(tmp_path))
    with pytest.raises(team_task.PathRefused, match="the most a member is given of one file"):
        team_task.read_inputs(["b.md"], settings)


def test_the_read_only_list_says_nous_does_not_check_what_a_listed_tool_does():
    description = entry_by_key("team_read_only_tools").description
    assert "does not check what a listed tool does" in description
    assert "list only tools that read" in description


def test_an_online_member_with_shared_out_is_told_read_goal_file_reads_it():
    out = team_task.shared_folder(ROOT_ID, "out")
    block = team_task.render_block(TASK, ("web_search", "read_goal_file"), [], shared=out)
    assert f"also reads `{out.path}/`" in block
    assert f"`{out.path}/`" not in team_task.render_block(TASK, ("web_search", "read_goal_file"), [])


def test_a_private_member_with_read_file_and_no_write_file_is_told_it_reads_shared_private():
    private = team_task.shared_folder(ROOT_ID, "private")
    block = team_task.render_block(TASK, ("read_file",), [], shared=private)
    assert f"read_file reads `{private.path}/`" in block
    with_write = team_task.render_block(TASK, ("read_file", "write_file"), [], shared=private)
    assert "read_file reads" not in with_write
