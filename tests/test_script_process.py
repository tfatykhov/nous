"""A run_python script runs in a process of its own (nous/api/script_process.py)."""

from __future__ import annotations

import asyncio
import importlib.metadata
import os
import select
import sys
import time
from datetime import date
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from nous.api import tools as T
from nous.config import Settings


def _tools(heart: object | None = None, timeout: int = 20) -> dict:
    settings = Settings(
        _env_file=None, programmatic_tools_enabled=True, programmatic_tools_timeout=timeout, NOUS_TOOL_TIMEOUT=60
    )
    return T.create_programmatic_tools(AsyncMock(), heart or AsyncMock(), settings)


def _text(answer: dict) -> str:
    return answer["content"][0]["text"]


def _alive(pid: int) -> bool:
    """Whether the process still runs (a killed one nobody has collected yet does not)."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:
            return stat.read().rpartition(b")")[2].split()[0] != b"Z"
    except OSError:
        return False


def _ended(pid: int) -> bool:
    """Whether the process is gone, or goes now: a killed one is still there for the moment until the kernel ends it."""
    try:
        process = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    try:
        end = select.poll()
        end.register(process, select.POLLIN)  # readable once the process has ended
        return bool(end.poll(10_000))
    finally:
        os.close(process)


async def test_a_script_gets_the_environment_of_the_agents_commands(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PASSWORD", "app-db-password")
    monkeypatch.setenv("NOUS_WORKSPACE_DIR", str(tmp_path))
    answer = await _tools()["run_python"](
        "import os\nprint(os.environ.get('DB_PASSWORD'), os.environ['NOUS_WORKSPACE_DIR'], os.getpid())"
    )
    password, workspace, pid = _text(answer).split()
    assert (password, workspace) == ("None", str(tmp_path)) and int(pid) != os.getpid()


@pytest.mark.parametrize("code", ["import os\nos.environ['DB_PASSWORD']", "import asyncpg_not_here, nous"])
async def test_an_error_after_looking_for_the_programs_own_things_names_the_other_tools(monkeypatch, code):
    monkeypatch.setenv("DB_PASSWORD", "app-db-password")
    answer = await _tools()["run_python"](code)
    assert answer["is_error"] and "db_query" in _text(answer) and "psql" in _text(answer)


async def test_an_ordinary_error_names_no_other_tool():
    assert _text(await _tools()["run_python"]("1 / 0")) == "Error: ZeroDivisionError: division by zero"


async def test_memory_results_keep_their_types():
    row = {"id": uuid4(), "day": date(2026, 1, 2)}
    heart = AsyncMock()
    heart.list_episodes.return_value = [MagicMock(model_dump=lambda: row)]
    answer = await _tools(heart)["run_python"]("e = recall_recent()[0]\nprint(e['id'].hex, e['day'].year)")
    assert _text(answer).split() == [row["id"].hex, "2026"]


async def test_memory_calls_of_several_threads_run_at_the_same_time():
    both = asyncio.Barrier(2)

    async def episodes(limit: int, hours: int) -> list[dict]:
        await both.wait()
        return [{"limit": limit}]

    heart = AsyncMock()
    heart.list_episodes = episodes
    answer = await _tools(heart)["run_python"](
        "from concurrent.futures import ThreadPoolExecutor\n"
        "with ThreadPoolExecutor(2) as pool:\n"
        "    print([e[0]['limit'] for e in pool.map(lambda n: recall_recent(limit=n), (1, 2))])"
    )
    assert _text(answer).strip() == "[1, 2]"


async def test_an_error_of_a_memory_function_reaches_the_script_with_its_type():
    heart = AsyncMock()
    heart.list_episodes.side_effect = [ValueError("bad hours"), type("Odd", (Exception,), {})("strange")]
    answer = await _tools(heart)["run_python"](
        "for _ in range(2):\n"
        "    try:\n"
        "        recall_recent()\n"
        "    except Exception as e:\n"
        "        print(type(e).__name__, e)"
    )
    assert _text(answer).splitlines() == ["ValueError bad hours", "RuntimeError Odd: strange"]


async def test_what_a_script_writes_past_print_does_not_mix_with_the_answer():
    answer = await _tools()["run_python"](
        "import subprocess, sys\n"
        "sys.stdout.write('direct')\n"
        "subprocess.run([sys.executable, '-c', 'print(input() if False else 1)'], check=True)\n"
        "result = sys.stdin.read()"
    )
    assert _text(answer) == ""


async def test_a_script_that_ends_its_process_is_an_error():
    answer = await _tools()["run_python"]("import os\nos._exit(7)")
    assert answer["is_error"] and "exit code 7" in _text(answer)


async def test_a_result_that_is_too_long_is_refused_by_nous():
    answer = await _tools()["run_script_structured"]("result = 'x' * 100", max_result_chars=50)
    assert not answer["ok"] and "102 chars" in answer["error"]


async def test_a_memory_call_still_running_at_the_limit_is_cancelled():
    ended: list[str] = []

    async def episodes(**_kwargs: object) -> list:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise
        return []

    heart = AsyncMock()
    heart.list_episodes = episodes
    answer = await _tools(heart, timeout=2)["run_python"]("recall_recent()")
    assert "timed out" in _text(answer) and ended == ["cancelled"] and T.run_python_active_runs() == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process groups and /proc")
@pytest.mark.parametrize("stop", ["limit", "cancel"])
async def test_the_script_and_what_it_started_are_stopped(tmp_path, stop):
    pids = tmp_path / "pids"
    code = (
        "import os, subprocess\n"
        "child = subprocess.Popen(['sh', '-c', 'sleep 60 & wait'])\n"
        f"open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}\\n')\n"
        "child.wait()"
    )
    call = asyncio.create_task(_tools(timeout=3 if stop == "limit" else 20)["run_python"](code))
    until = time.monotonic() + 10
    while not (pids.exists() and pids.read_text().endswith("\n")) and time.monotonic() < until:
        await asyncio.sleep(0.05)
    started = [int(pid) for pid in pids.read_text().split()]
    assert all(_alive(pid) for pid in started)
    if stop == "cancel":
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    else:
        assert _text(await call) == "Error: execution timed out (3s)"
    assert all(_ended(pid) for pid in started) and T.run_python_active_runs() == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
@pytest.mark.parametrize("own_session", [True, False])
async def test_after_a_normal_end_only_a_process_with_a_session_of_its_own_lives_on(own_session):
    answer = await _tools()["run_python"](
        f"import subprocess\nresult = subprocess.Popen(['sleep', '30'], start_new_session={own_session}).pid"
    )
    pid = int(_text(answer))
    if own_session:
        assert _alive(pid)
        os.kill(pid, 9)
    else:
        assert _ended(pid)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
async def test_another_process_of_the_user_cannot_open_the_pipes_of_a_script(tmp_path):
    started = tmp_path / "pid"
    code = f"import os, time\nopen({str(started)!r}, 'w').write(f'{{os.getpid()}}.')\ntime.sleep(20)"
    call = asyncio.create_task(_tools()["run_python"](code))
    until = time.monotonic() + 10
    while not (started.exists() and started.read_text().endswith(".")) and time.monotonic() < until:
        await asyncio.sleep(0.05)
    pid = started.read_text().rstrip(".")
    look = await asyncio.create_subprocess_exec(
        "sh", "-c", f"readlink /proc/$$/fd/0; for n in 0 1 2 3 4 5 6 7 8 9; do readlink /proc/{pid}/fd/$n; done",
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
    )
    seen = (await look.communicate())[0].split()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert seen == [b"/dev/null"]


async def test_a_script_works_in_the_workspace_and_sees_only_installed_modules(tmp_path):
    settings = Settings(_env_file=None, programmatic_tools_enabled=True, workspace_dir=str(tmp_path))
    (tmp_path / "beside.py").write_text("")
    run = T.create_programmatic_tools(AsyncMock(), AsyncMock(), settings)["run_python"]
    assert _text(await run("import os, sys\nprint(os.getcwd(), sys.flags.isolated)")).split() == [str(tmp_path), "1"]
    assert "works in bash" in _text(await run("import beside"))


def _installed() -> bool:
    try:
        return bool(importlib.metadata.version("nous"))
    except importlib.metadata.PackageNotFoundError:
        return False


@pytest.mark.skipif(not _installed(), reason="nous is not installed here")
async def test_a_script_can_use_the_helpers_of_the_app_sources():
    answer = await _tools()["run_python"]("from nous.a2ui.sources import to_series\nresult = callable(to_series)")
    assert _text(answer) == "True"


async def test_eight_memory_calls_of_a_script_run_at_the_same_time():
    running, most = 0, 0

    async def episodes(**_kwargs: object) -> list:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.1)
        running -= 1
        return []

    heart = AsyncMock()
    heart.list_episodes = episodes
    answer = await _tools(heart)["run_python"](
        "from concurrent.futures import ThreadPoolExecutor\n"
        "with ThreadPoolExecutor(20) as pool:\n"
        "    result = len(list(pool.map(lambda n: recall_recent(), range(20))))"
    )
    assert _text(answer) == "20" and most == 8


async def test_a_script_that_ends_while_many_memory_calls_run_is_answered_at_once():
    async def episodes(**_kwargs: object) -> list:
        await asyncio.sleep(60)
        return []

    heart = AsyncMock()
    heart.list_episodes = episodes
    answer = await _tools(heart, timeout=10)["run_python"](
        "import threading\nfor _ in range(20):\n    threading.Thread(target=recall_recent).start()\nresult = 'done'"
    )
    assert _text(answer) == "done"


@pytest.mark.parametrize("sent", ["{'error': 5}", "{'json': [1]}", "{'output': {}}", "[1]"])
async def test_an_answer_of_another_shape_is_an_error_of_the_script(sent):
    code = f"recall_recent.func.__self__.send({sent})\nimport time\ntime.sleep(20)"
    answer = await _tools()["run_script_structured"](code)
    assert not answer["ok"] and "not one" in answer["error"]


async def test_a_number_that_is_not_json_reaches_no_memory_function():
    heart = AsyncMock()
    answer = await _tools(heart)["run_python"]("recall_recent(hours=float('nan'))")
    assert answer["is_error"] and "ValueError" in _text(answer)
    heart.list_episodes.assert_not_called()


async def test_every_slot_is_free_after_scripts_that_timed_out():
    run = _tools(timeout=2)["run_python"]
    most = Settings.model_fields["programmatic_tools_max_concurrent"].default
    answers = await asyncio.gather(*(run("while True: pass") for _ in range(most)))
    assert all("timed out" in _text(a) for a in answers) and T.run_python_active_runs() == 0
    assert [_text(a) for a in await asyncio.gather(*(run("result = 1") for _ in range(most)))] == ["1"] * most


async def test_a_cancelled_memory_call_finishes_its_write_before_the_answer():
    written: list[str] = []

    async def learn(fact: object) -> object:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.1)
            written.append(fact.content)
            raise

    heart = AsyncMock()
    heart.learn = learn
    answer = await _tools(heart, timeout=2)["run_python"]("learn_fact('a made-up fact')")
    assert "timed out" in _text(answer) and written == ["a made-up fact"]


@pytest.mark.parametrize(
    ("code", "text"), [("print('seen')\nresult = 10**5000", "seen\n"), ("result = ''", ""), ("pass", "OK")]
)
async def test_what_was_printed_comes_before_the_result_and_an_empty_result_stays_empty(code, text):
    assert _text(await _tools()["run_python"](code)) == text


async def test_a_result_nous_cannot_read_is_an_error():
    answer = await _tools()["run_script_structured"]("import sys\nsys.set_int_max_str_digits(0)\nresult = [10**5000]")
    assert not answer["ok"] and "ValueError" in answer["error"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="fork")
async def test_a_copy_the_script_makes_of_itself_does_not_hold_the_answer(tmp_path):
    started = time.monotonic()
    answer = await _tools(timeout=15)["run_python"](
        "import os, time\nif os.fork() == 0:\n    os.setsid()\n    time.sleep(20)\n    os._exit(0)\nresult = 'answered'"
    )
    assert _text(answer) == "answered" and time.monotonic() - started < 8


@pytest.mark.parametrize("structured", [True, False])
async def test_memory_errors_keep_private_details_in_the_parent(monkeypatch, structured):
    monkeypatch.setenv("DB_PASSWORD", "synthetic-private")
    heart = AsyncMock()
    heart.list_episodes.side_effect = ValueError("request failed synthetic-private\n[parameters: hidden-input]")
    run = _tools(heart)["run_script_structured" if structured else "run_python"]
    answer = await run("recall_recent()")
    message = answer["error"] if structured else _text(answer)
    assert "ValueError" in message and "request failed" in message
    assert "synthetic-private" not in message and "hidden-input" not in message


async def test_a_refused_fact_names_its_fields_but_not_the_values():
    answer = await _tools()["run_python"]("learn_fact('made up', category=['hidden-input'], confidence=7)")
    message = _text(answer)
    assert "category: " in message and "confidence: " in message
    assert "hidden-input" not in message


async def test_script_diagnostics_do_not_go_to_the_application_log(capfd):
    answer = await _tools()["run_python"]("import sys\nprint('ok')\nsys.stderr.write('script-only')")
    assert _text(answer) == "ok\n"
    assert "script-only" not in capfd.readouterr().err


async def test_script_modules_get_only_this_runs_functions():
    code = """
import nous_tools
names = {name for name in vars(nous_tools) if not name.startswith('_')}
assert all(getattr(nous_tools, name) is globals()[name] for name in names)
result = sorted(names)
"""
    tools = _tools()
    result = await tools["run_python"](code)
    assert _text(result) == str(sorted(["recall_deep", "recall_recent", "list_tasks", "learn_fact", "publish_app"]))
    for writes in (False, True):
        source = await tools["run_script_structured"](code, allow_writes=writes)
        assert source["ok"] and "publish_app" not in source["result"]
        forged = await tools["run_script_structured"](
            "result = list_tasks.func('publish_app', {})", allow_writes=writes
        )
        assert not forged["ok"] and "KeyError" in forged["error"]


async def test_publish_requires_a_turn_and_plain_bounded_json():
    for value, issue in (("{}", "unavailable"), ("{'x': object()}", "JSON"), ("{'x':'a'*262144}", "256 KiB")):
        answer = await _tools()["run_python"](f"result = publish_app({value})")
        assert "'published': False" in _text(answer) and issue in _text(answer)
