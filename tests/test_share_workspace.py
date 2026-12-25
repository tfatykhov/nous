"""The workspace is shared by group: the script that gives the files of an existing volume the group's rights."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ops" / "share_workspace.sh"

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX modes; CI runs them")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix
def test_the_script_gives_the_group_the_owners_rights(tmp_path: Path) -> None:
    workspace = tmp_path / "a workspace"
    modes = {
        "folder": 0o755,
        "folder/file": 0o644,
        "folder/run.sh": 0o755,
        "folder/object": 0o444,
        "folder/own": 0o600,
        "closed": 0o700,
        "closed/file": 0o644,
        "claude-jobs": 0o777,
        "claude-jobs/runner.sh": 0o757,
        "claude-jobs/a-job": 0o755,
        "claude-jobs/.claude-home": 0o755,
        "claude-jobs/.claude-home/settings.json": 0o644,
        "goals": 0o2775,
        "goals/a-goal": 0o2775,
        "goals/a-goal/file": 0o664,
    }
    folders = {"folder", "closed", "claude-jobs", "claude-jobs/a-job", "claude-jobs/.claude-home"}
    folders |= {"goals", "goals/a-goal"}
    workspace.mkdir()
    workspace.chmod(0o757)
    if os.getuid() == 0:
        os.chown(workspace, 1234, -1)
    for name in modes:
        (workspace / name).mkdir() if name in folders else (workspace / name).write_text("x")
    outside = tmp_path / "outside"
    outside.write_text("x")
    outside.chmod(0o644)
    (workspace / "link").symlink_to(outside)
    for name, mode in modes.items():
        (workspace / name).chmod(mode)

    for _ in range(2):  # a second run changes nothing
        done = subprocess.run(
            ["bash", "-s", f"{workspace}/", str(os.getgid())], input=SCRIPT.read_text(), text=True, capture_output=True
        )
        assert done.returncode == 0, done.stderr
        assert done.stdout.strip().endswith("left as they are: 3")
        assert _mode(workspace) == 0o3777 and workspace.stat().st_uid == os.getuid()
        assert _mode(workspace / "attachments") == _mode(workspace / "browser-task") == 0o755
        assert {name: oct(_mode(workspace / name)) for name in modes} == {
            "folder": "0o2775",
            "folder/file": "0o664",
            "folder/run.sh": "0o775",
            "folder/object": "0o444",
            "folder/own": "0o600",
            "closed": "0o700",
            "closed/file": "0o644",
            "claude-jobs": "0o2775",
            "claude-jobs/runner.sh": "0o755",
            "claude-jobs/a-job": "0o2775",
            "claude-jobs/.claude-home": "0o700",
            "claude-jobs/.claude-home/settings.json": "0o644",
            "goals": "0o755",
            "goals/a-goal": "0o755",
            "goals/a-goal/file": "0o644",
        }
        assert _mode(outside) == 0o644


@posix
@pytest.mark.parametrize("name", ["claude-jobs", "goals"])
def test_the_script_refuses_a_folder_that_is_a_link(tmp_path: Path, name: str) -> None:
    workspace, outside = tmp_path / "workspace", tmp_path / "outside"
    workspace.mkdir()
    (outside / ".claude-home").mkdir(parents=True)
    (outside / ".claude-home").chmod(0o755)
    (workspace / name).symlink_to(outside)
    done = subprocess.run(
        ["bash", "-s", str(workspace), str(os.getgid())], input=SCRIPT.read_text(), text=True, capture_output=True
    )
    assert done.returncode == 1
    assert _mode(outside / ".claude-home") == 0o755


@posix
@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_the_script_refuses_a_link_in_the_applications_own_folders(tmp_path: Path, link) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "goals").mkdir(parents=True)
    workspace.chmod(0o755)
    shared = workspace / "shared"
    shared.write_text("x")
    shared.chmod(0o644)
    link(shared, workspace / "goals" / "linked")
    done = subprocess.run(
        ["bash", "-s", str(workspace), str(os.getgid())], input=SCRIPT.read_text(), text=True, capture_output=True
    )
    assert done.returncode == 1 and str(workspace / "goals" / "linked") in done.stderr
    assert _mode(shared) == 0o644 and _mode(workspace) == 0o755
