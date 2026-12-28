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


@pytest.fixture
def keyed(monkeypatch):
    from nous.api.builtin_tools import register_builtin_tools
    from nous.api.execution_context import ExecutionContext
    from nous.api.tools import ToolDispatcher, register_programmatic_tools
    from nous.config import Settings
    from nous.integrations.command_accounts import command_keys_isolated

    monkeypatch.setenv("NOUS_COMMAND_USER", USER)
    assert command_keys_isolated()
    workspace = Path(tempfile.mkdtemp())
    os.chown(workspace, 0, _user().pw_gid)
    workspace.chmod(0o2770)
    settings = Settings(_env_file=None, workspace_dir=str(workspace), programmatic_tools_enabled=True)
    dispatcher = ToolDispatcher()
    register_builtin_tools(dispatcher, settings)
    register_programmatic_tools(dispatcher, AsyncMock(), AsyncMock(), settings)
    dispatcher.command_keys = SimpleNamespace(take=AsyncMock(return_value={"SAMPLE_ACCESS": "invented-only"}))

    async def run(tool, **args):
        return await dispatcher.dispatch(
            tool, {**args, "keys": ["SAMPLE_ACCESS"]}, context=ExecutionContext(kind="interactive", session_id="local")
        )

    return workspace, run


def _gone(pid):
    try:
        return any(s.startswith("State:") and s.split()[1] == "Z"
                   for s in Path(f"/proc/{pid}/status").read_text().splitlines())
    except FileNotFoundError:
        return True


@pytest.mark.parametrize("tool", ["bash", "run_python"])
async def test_keyed_commands_do_not_share_process_access(tool, keyed):
    """Test permissions against our synthetic child only. Never inspect its contents."""
    import asyncio
    import pwd

    from nous.integrations.command_accounts import command_account
    from nous.utils import command_start

    workspace, run = keyed
    marker = workspace / "ready"
    if tool == "bash":
        job = run(tool, command='test -n "$SAMPLE_ACCESS" && echo $$ > ready && sleep 20')
    else:
        job = run(tool, code="""import os,time
assert os.environ['SAMPLE_ACCESS']
open('ready','w').write(str(os.getpid()))
time.sleep(20)""")
    task = asyncio.create_task(job)
    try:
        async with asyncio.timeout(10):
            while not marker.exists() or not marker.stat().st_size:
                if task.done():
                    pytest.fail(f"Fixture stopped before launch: {task.result()}")
                await asyncio.sleep(0.02)
        pid = int(marker.read_text())
        first = marker.stat().st_uid
        assert first in range(1020, 1028)
        runner = pwd.getpwnam("claude-runner")
        with command_account():
            for opts in (command_start({}), command_start({}, keyed_workspace=str(workspace)),
                         dict(user=runner.pw_uid, group=runner.pw_gid, extra_groups=[], env={})):
                assert opts["user"] != first
                # mem and syscall check PTRACE_MODE_ATTACH. Test that permission without tracing the fixture.
                probe = subprocess.run(
                    [sys.executable, "-I", "-c", """
import os, sys
for resource in ("environ", "mem", "syscall"):
    try:
        fd = os.open(f"/proc/{sys.argv[1]}/{resource}", os.O_RDONLY)
        try:
            if resource == "syscall":
                os.read(fd, 1)
        finally:
            os.close(fd)
    except PermissionError:
        continue
    sys.exit(1)
""", str(pid)],
                    **opts,
                )
                assert probe.returncode == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert _gone(pid)


async def test_python_detached_child_stops_before_the_account_is_free(keyed):
    workspace, run = keyed
    output, error = await run("run_python", code="""
import getpass, os, subprocess
assert getpass.getuser() == os.environ['USER']
child = subprocess.Popen(
    ['sleep', '30'], start_new_session=True, stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
with open('python-child', 'w') as f:
    f.write(str(child.pid))
""")
    assert not error, output
    assert _gone(int((workspace / "python-child").read_text()))


async def test_keyed_accounts_busy_then_reusable_with_git_and_workspace(keyed):
    from contextlib import ExitStack

    from nous.integrations.command_accounts import command_account
    from nous.utils import command_start

    workspace, run = keyed
    with ExitStack() as stack:
        assert len({stack.enter_context(command_account()).pw_uid for _ in range(8)}) == 8
        message, error = await run("bash", command="touch should-not-run")
        assert error and "try again" in message.lower()
        assert not (workspace / "should-not-run").exists()

    ordinary = command_start({"PATH": "/usr/bin:/bin"})
    assert "GIT_CONFIG_COUNT" not in ordinary["env"]
    subprocess.run(["git", "init", "-q", "repo"], cwd=workspace, check=True, **ordinary)
    subprocess.run(["mkdir", "-m", "700", "secrets"], cwd=workspace, check=True, **ordinary)
    text, error = await run("bash", command="""
set -e
test "$(whoami)" = "$USER"
test "$HOME" = "/home/$USER"
test "$(stat -c %a "$HOME")" = 700
test ! -x secrets
git -C repo status --porcelain
echo hi > repo/file
""")
    assert not error and "Exit code: 0" in text, text
    subprocess.run(["sh", "-c", "echo more >> repo/file"], cwd=workspace, check=True, **ordinary)
    assert (workspace / "repo/file").read_text().splitlines() == ["hi", "more"]


@pytest.mark.parametrize("end", ["exit 0", "exit 1", "sleep 20", "cancel"])
async def test_detached_children_stop_before_reuse(keyed, end):
    import asyncio

    workspace, run = keyed
    command = """setsid sh -c 'echo $$ > leftover; exec sleep 30' </dev/null >/dev/null 2>&1 &
while [ ! -s leftover ]; do sleep 0.01; done
"""
    job = asyncio.create_task(run("bash", command=command + ("sleep 20" if end == "cancel" else end), timeout=2))
    marker = workspace / "leftover"
    if end == "cancel":
        async with asyncio.timeout(3):
            while not marker.exists() or not marker.stat().st_size:
                await asyncio.sleep(0.02)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    else:
        output, _ = await job
        if end == "sleep 20":
            assert "timed out" in output and "nohup" not in output
    assert _gone(int(marker.read_text()))
    _, error = await run("bash", command="touch next")
    assert not error and marker.stat().st_uid == (workspace / "next").stat().st_uid
