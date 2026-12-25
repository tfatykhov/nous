"""send_file and send_email take their files from the workspace (``builtin_tools.open_workspace_file``)."""

from __future__ import annotations

import os
import sys
from email.message import Message
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from nous.api import builtin_tools, email_tools
from nous.api.email_tools import register_email_tools
from nous.api.telegram_tools import register_telegram_tools
from nous.api.tools import ToolDispatcher
from nous.config import Settings

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="links and folder handles")
TOOLS = pytest.mark.parametrize("tool", ["send_file", "send_email"])
INSIDE = "must be inside the workspace"


class Sender:
    """Both tools behind a dispatcher; ``sent`` collects the bytes that would have left."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.workspace = tmp_path / "ws"
        self.outside = tmp_path / "outside.txt"
        self.received = tmp_path / "received"
        self.workspace.mkdir()
        self.received.mkdir()
        self.outside.write_bytes(b"outside")
        self.sent: list[bytes] = []
        settings = Settings(
            _env_file=None, workspace_dir=str(self.workspace), attachments_dir=str(self.received),
            telegram_bot_token="made-up", telegram_chat_id="1", email_user="nous@example.com", email_password="made-up",
            email_allowlist="owner@example.com", email_content_gate="off", email_max_attachment_mb=1,
        )  # fmt: skip
        answer = MagicMock(status_code=200)
        answer.json.return_value = {"ok": True, "result": {"message_id": 1}}

        async def post(url: str, *, files: dict, data: dict) -> MagicMock:
            self.sent.extend(content for _, content in files.values())
            return answer

        def smtp(_settings: Settings, _to: list[str], msg: Message) -> dict:
            self.sent.extend(part.get_payload(decode=True) for part in msg.walk() if part.get_filename())
            return {}

        monkeypatch.setattr(email_tools, "_send_email_sync", smtp)
        self.settings = settings
        self.dispatcher = ToolDispatcher()
        register_telegram_tools(self.dispatcher, settings, AsyncMock(post=post))
        register_email_tools(self.dispatcher, settings)

    def args(self, tool: str, path: object) -> dict:
        if tool == "send_file":
            return {"file_path": str(path)}
        return {"to": "owner@example.com", "subject": "s", "body": "b", "attachments": [str(path)]}

    async def __call__(self, tool: str, path: object, **more: object) -> tuple[str, bool]:
        return await self.dispatcher.dispatch(tool, {**self.args(tool, path), **more})


@pytest.fixture
def send(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Sender:
    return Sender(tmp_path, monkeypatch)


@TOOLS
async def test_a_file_of_the_workspace_is_sent_by_its_full_or_its_relative_path(send, tool):
    (send.workspace / "made").mkdir()
    file = send.workspace / "made" / "report.txt"
    file.write_bytes(b"report")
    for path in (file, "made/report.txt"):
        text, is_error = await send(tool, path)
        assert not is_error, text
    assert send.sent == [b"report", b"report"]


@TOOLS
async def test_a_file_of_the_attachments_folder_is_sent(send, tool):
    (send.received / "photo.txt").write_bytes(b"received")
    text, is_error = await send(tool, send.received / "photo.txt")
    assert not is_error, text
    assert send.sent == [b"received"]
    # The body files stay with the workspace.
    text, is_error = await send.dispatcher.dispatch(
        "send_email", {"to": "owner@example.com", "subject": "s", "body_file": str(send.received / "photo.txt")}
    )
    assert is_error and INSIDE in text


@linux_only
@TOOLS
async def test_an_attachments_folder_in_the_workspace_that_is_a_link_opens_nothing_outside(send, tool):
    link = send.workspace / "attachments"
    link.symlink_to(send.outside.parent)
    for setting in ("", str(link)):
        object.__setattr__(send.settings, "attachments_dir", setting)
        text, is_error = await send(tool, link / "outside.txt")
        assert is_error and INSIDE in text
    assert send.sent == []


@TOOLS
async def test_a_path_outside_is_refused_with_what_to_do(send, tool):
    for path in (send.outside, "../outside.txt"):
        text, is_error = await send(tool, path)
        assert is_error and INSIDE in text and "copy or write it there first" in text
        assert INSIDE in send.dispatcher._dry_checks[tool](send.args(tool, path))
    assert send.sent == []


@TOOLS
async def test_a_folder_and_a_file_named_like_one_are_refused(send, tool):
    (send.workspace / "report.txt").write_bytes(b"report")
    for path in (send.workspace, "report.txt/", "report.txt/."):
        text, is_error = await send(tool, path)
        assert is_error and "is not a regular file" in text


@linux_only
@TOOLS
async def test_a_link_is_followed_only_inside_the_workspace(send, tool):
    (send.workspace / "real.txt").write_bytes(b"real")
    (send.workspace / "inner.txt").symlink_to("real.txt")
    (send.workspace / "outer.txt").symlink_to(send.outside)
    (send.workspace / "folder").symlink_to(send.outside.parent)
    assert not (await send(tool, "inner.txt"))[1]
    for path in ("outer.txt", "folder/outside.txt"):
        text, is_error = await send(tool, path)
        assert is_error and INSIDE in text
    assert send.sent == [b"real"]


@linux_only
@TOOLS
@pytest.mark.parametrize("swapped", ["file", "folder"])
async def test_a_path_that_becomes_a_link_after_the_check_is_refused(send, tool, swapped, monkeypatch):
    folder = send.workspace / "made"
    folder.mkdir()
    (folder / "outside.txt").write_bytes(b"mine")
    check = builtin_tools._in_workspace

    def then_swap(*args: object) -> tuple[Path, Path]:
        found = check(*args)
        if swapped == "file":
            (folder / "outside.txt").unlink()
            (folder / "outside.txt").symlink_to(send.outside)
        else:
            folder.rename(send.workspace / "away")
            folder.symlink_to(send.outside.parent)
        return found

    monkeypatch.setattr(builtin_tools, "_in_workspace", then_swap)
    text, is_error = await send(tool, "made/outside.txt")
    assert is_error and "is not a regular file" in text and send.sent == []


@linux_only
@TOOLS
async def test_a_file_with_a_second_name_is_sent_and_a_pipe_is_refused(send, tool):
    (send.workspace / "one.txt").write_bytes(b"one")
    os.link(send.workspace / "one.txt", send.workspace / "two.txt")
    os.mkfifo(send.workspace / "pipe")
    assert not (await send(tool, "two.txt"))[1]
    text, is_error = await send(tool, "pipe")
    assert is_error and "is not a regular file" in text


async def test_a_file_over_the_limit_is_refused_unread(send):
    with open(send.workspace / "big.bin", "wb") as f:
        f.truncate(50 * 1024 * 1024 + 1)
    for tool, limit in (("send_file", "The limit is 50MB"), ("send_email", "exceed the 1MB total limit")):
        text, is_error = await send(tool, "big.bin")
        assert is_error and limit in text
    assert send.sent == []


async def test_cleanup_deletes_the_file_that_was_sent_and_nothing_after_a_refusal(send):
    (send.workspace / "chart.txt").write_bytes(b"chart")
    assert not (await send("send_file", "chart.txt", cleanup=True))[1]
    assert not (send.workspace / "chart.txt").exists()
    assert (await send("send_file", send.outside, cleanup=True))[1]
    assert send.outside.exists()


@linux_only
async def test_cleanup_deletes_a_link_not_the_file_it_names(send):
    (send.workspace / "real.txt").write_bytes(b"real")
    (send.workspace / "link.txt").symlink_to("real.txt")
    assert not (await send("send_file", "link.txt", cleanup=True))[1]
    assert (send.workspace / "real.txt").exists() and not (send.workspace / "link.txt").is_symlink()
