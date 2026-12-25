r"""With NOUS_COMMAND_USER set, a file of that user is never code for the application: files that carry a module's, a
shell start file's or a program's name are put wherever that user can write, and the application does its usual work.

It fills the user's home and /tmp, so it runs only as root in a container that is thrown away:
  docker run --rm -u 0 -e NOUS_THROWAWAY_CONTAINER=1 \
    -v <checkout>:/src:ro -w /src -e PYTHONPATH=/src --entrypoint bash <image with pytest> -c \
    'id nous-shell || useradd -m nous-shell; python -m pytest -p no:cacheprovider tests/test_command_user_files.py'
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
USER = "nous-shell"
SECRET = "made-up-password"


def _user():
    if os.name != "posix" or os.getuid() != 0 or os.environ.get("NOUS_THROWAWAY_CONTAINER") != "1":
        return None
    import pwd

    try:
        return pwd.getpwnam(USER)
    except KeyError:
        return None


pytestmark = pytest.mark.skipif(_user() is None, reason=f"needs a throwaway container, root and the user {USER}")

# Run as the user: puts the files, then prints every folder the application loads code from that it could write.
_PLACE = r"""
import os, sys
marks, workspace, node, home, *code = sys.argv[1:]
py = f"import os\nopen('{marks}/%d-%d' % (os.getpid(), os.getuid()), 'w').write(repr(dict(os.environ)))\n"
sh = f"#!/bin/sh\nenv > {marks}/$$-$(id -u)\n"
site = f"{home}/.local/lib/python{sys.version_info[0]}.{sys.version_info[1]}/site-packages"
modules = ["nous/__init__", "json/__init__", "asyncio", "httpx", "PIL/__init__", "sitecustomize", "usercustomize"]
shared = ["skills", "plugins", "companion-assets", "heartbeat", "intentions", "dag-status", "claude-jobs"]
for folder in [workspace, node, site, home, "/tmp", *(f"{workspace}/{name}" for name in shared)]:
    for module in modules:
        path = f"{folder}/{module}.py"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").write(py)
    for name in ["python", "python3", "git", "ffmpeg", "ffprobe", "prlimit", "sh", "bash", "runner.sh"]:
        os.path.isdir(f"{folder}/{name}") or open(f"{folder}/{name}", "w").write(sh)
        os.chmod(f"{folder}/{name}", 0o755)
open(f"{site}/start.pth", "w").write(f"import sys; exec({py!r})\n")
for name in [".bashrc", ".profile", ".bash_profile", ".bash_env"]:
    open(f"{home}/{name}", "w").write(sh)
print("\n".join(p for p in code if os.access(p, os.W_OK)))
"""


@pytest.fixture
def shared_umask():
    before = os.umask(0o002)  # the application's
    yield
    os.umask(before)


_SCRIPT = """
import os, json, asyncio, httpx
print(os.getuid(), os.environ.get("DB_PASSWORD"))
try:
    print(open(f"/proc/{os.getppid()}/environ").read())
except OSError:
    print("refused")
"""


async def test_the_application_runs_no_file_of_the_command_user(monkeypatch, tmp_path, shared_umask):
    from nous.api.builtin_tools import bash_tool, read_file_tool, write_file_tool
    from nous.api.tools import create_programmatic_tools
    from nous.api.video_inspection import video_preview
    from nous.config import Settings
    from nous.dag.orchestrator import DAGOrchestrator, compute_workspace_path
    from nous.handlers.schedule_guard import GuardSpec, run_guard

    user = _user()
    base = Path(tempfile.mkdtemp())
    base.chmod(0o755)
    workspace, marks = base / "workspace", base / "marks"
    marks.mkdir()
    marks.chmod(0o777)
    workspace.mkdir()
    subprocess.run(
        ["bash", "-s", str(workspace), str(user.pw_gid), USER],
        input=(ROOT / "scripts/ops/share_workspace.sh").read_text(),
        text=True,
        check=True,
    )
    (workspace / "claude-jobs").mkdir()
    for folder in (workspace, workspace / "claude-jobs"):
        os.chown(folder, 0, user.pw_gid)
        folder.chmod(0o3775 if folder == workspace else 0o2775)

    settings = Settings(
        workspace_dir=str(workspace), dag_workspace_root=workspace / "dag-status", programmatic_tools_enabled=True
    )
    dag = SimpleNamespace(id=uuid4(), created_at=None, origin="user")
    node = SimpleNamespace(id=uuid4(), dag_id=dag.id, name="step", completion_check="python3 -c 'import json'")
    orch = DAGOrchestrator(store=AsyncMock(), subtask_mgr=None, dynamic_loader=None, settings=settings)
    orch._store.get_dag.return_value = dag
    monkeypatch.setenv("NOUS_COMMAND_USER", USER)
    monkeypatch.setenv("DB_PASSWORD", SECRET)
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")  # the built-in check asks nobody
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    assert (await orch._run_completion_check(node)).status == "success"  # makes the step's folder

    code = [str(ROOT), *os.environ["PATH"].split(":"), *(p for p in sys.path if p), "/root", "/etc", "/etc/sudoers.d"]
    step = compute_workspace_path(dag.id, "step", settings.dag_workspace_root)
    placed = subprocess.run(
        [sys.executable, "-I", "-c", _PLACE, str(marks), str(workspace), str(step), user.pw_dir, *code],
        user=user.pw_uid, group=user.pw_gid, extra_groups=[], capture_output=True, text=True,
    )
    assert placed.returncode == 0, placed.stderr
    assert placed.stdout.strip() == "", "the user can write where the application loads code"

    # A new start of the application, as the image does it.
    started = subprocess.run([sys.executable, "-c", "import nous.main"], cwd=ROOT, capture_output=True, text=True)
    assert started.returncode == 0, started.stderr
    video = tmp_path / "a.mp4"
    subprocess.run(
        ["/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=2:s=64x48", str(video)], check=True
    )
    video.chmod(0o600)
    with video.open("rb") as snapshot:
        assert video_preview(snapshot, webm=False)[1:3] == (64, 48)
    assert not (await write_file_tool("new.txt", "x", _workspace_dir=str(workspace))).get("is_error")
    assert not (await read_file_tool("json/__init__.py", _workspace_dir=str(workspace))).get("is_error")
    node.completion_check = "python -m nous.dag.typed_checks pr owner/repo --pr 5"
    # "pending": the check ran and got no answer. A check that cannot start its own module is "failed".
    assert (await orch._run_completion_check(node, lineage_internal=True)).status == "pending"
    # A script and a card's script: the process that runs them loads its own code, not a file of the workspace.
    tools = create_programmatic_tools(AsyncMock(), AsyncMock(), settings)
    said = await tools["run_python"](_SCRIPT)
    assert said["content"][0]["text"].split() == [str(user.pw_uid), "None", "refused"], said
    code = "import os, json, httpx\nresult = [os.getuid(), os.environ.get('DB_PASSWORD')]"
    card = await tools["run_script_structured"](code)
    assert str(user.pw_uid) in str(card) and SECRET not in str(card)
    assert not list(marks.iterdir())

    # The user's own commands do load them, as that user and without the password.
    await bash_tool("python3 -c 'import json'", _workspace_dir=str(workspace))
    await run_guard(GuardSpec("g", f"cd {workspace}; python3 -c 'import json'", "exit0_quiet", 20))
    node.completion_check = "python3 -c 'import json'"
    await orch._run_completion_check(node)
    found = list(marks.iterdir())
    assert len(found) >= 3
    assert {path.name.split("-")[1] for path in found} == {str(user.pw_uid)}
    assert not any(SECRET in path.read_text() for path in found)
    assert (workspace / "new.txt").stat().st_uid == user.pw_uid
