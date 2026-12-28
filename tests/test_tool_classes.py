"""Harness Phase 2a: a tool's class is declared once, and every registration has one."""

import ast
from pathlib import Path

import pytest

from nous.api.tool_classes import TOOL_CLASSES, code_reaches_network, refuse_denylist, tool_class
from nous.cognitive import execution_ledger as el
from nous.cognitive.bash_side_effect import classify_bash_command


def _registered_names() -> set[str]:
    """Every literal tool name passed to ``dispatcher.register(...)`` in production code."""
    names: set[str] = set()
    for path in Path("nous").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "register"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "dispatcher"):
                first = node.args[0] if node.args else None
                assert isinstance(first, ast.Constant) and isinstance(first.value, str), (
                    f"{path}:{node.lineno}: register() must take a literal name")
                names.add(first.value)
    return names


def test_every_registered_tool_is_classified():
    missing = _registered_names() - set(TOOL_CLASSES)
    assert not missing, f"registered without a class in nous/api/tool_classes.py: {sorted(missing)}"


def test_the_drift_scan_sees_the_known_registrations():
    assert {"bash", "send_email", "dag_create", "compose_surface", "store_identity"} <= _registered_names()


def test_injected_extra_tools_are_classified():
    assert tool_class("submit_final_report").side_effect == "none"


def test_ledger_sets_are_derived_from_the_table():
    for name, cls in TOOL_CLASSES.items():
        if name in ("bash", "run_python"):
            continue
        expected = {"none": el.READ_TOOLS, "write": el.WRITE_TOOLS,
                    "external": el.EXTERNAL_TOOLS, "irreversible": el.IRREVERSIBLE_TOOLS}[cls.side_effect]
        assert name in expected, name


def test_previously_unclassified_tools_are_writes_now():
    for name in ("ingest_document", "resolve_decisions", "spawn_sync",
                 "dag_create", "dag_manage", "push_surface", "compose_surface"):
        assert el.classify_side_effect(name, {}) == "write", name


def test_bash_is_still_classified_per_command():
    assert el.classify_side_effect("bash", {"command": "ls"}) == "none"
    assert el.classify_side_effect("bash", {"command": "curl https://x"}) == "external"


def test_a_script_that_reaches_the_network_is_external():
    assert el.classify_side_effect("run_python", {"code": "import smtplib\nsmtplib.SMTP('h')"}) == "external"
    assert el.classify_side_effect("run_python", {"code": "import requests\nrequests.get(u)"}) == "external"
    assert el.classify_side_effect("run_python", {"code": "print(1 + 1)"}) == "write"
    assert classify_bash_command("python3 -c \"import smtplib; smtplib.SMTP('h')\"") == "external"
    assert classify_bash_command("python3 -c 'print(1)'") == "write"
    assert classify_bash_command("python3.12 -c \"import smtplib\"") == "external"


def test_the_session_ledger_classifies_the_same_way():
    ledger = el.ExecutionLedger(session_id="s")
    assert ledger._classify_side_effect("run_python", {"code": "import httpx"}) == "external"
    assert ledger._classify_side_effect("dag_create", {}) == "write"
    assert ledger._classify_side_effect("bash", {"command": "ls"}) == "none"


def test_network_detector():
    assert code_reaches_network("from urllib.request import urlopen")
    assert code_reaches_network("httpx.post('https://api.telegram.org/bot')")
    assert not code_reaches_network("import json\njson.loads(s)")


def test_spawn_flags():
    assert {n for n, c in TOOL_CLASSES.items() if c.spawns} == {
        "spawn_task", "spawn_sync", "schedule_task", "heartbeat_check_create", "dag_create", "task_assign", "ask_nous"}


# --- outside-content tagging: which tools bring in outside content ---------------


def test_every_tool_has_an_ingress_value():
    for name, cls in TOOL_CLASSES.items():
        assert cls.ingress in ("none", "outside"), name


def test_the_outside_tools_are_exactly_these():
    # A parent that spawned work receives what it found, web-derived results included.
    assert {n for n, c in TOOL_CLASSES.items() if c.ingress == "outside"} == {
        "read_email", "web_fetch", "web_search", "browser_task", "ingest_document", "cache_retrieve", "learn_skill",
        "spawn_task", "spawn_sync", "dag_create", "box_run", "box_keep", "read_goal_file", "message_nous"}
    for name in ("recall_deep", "read_file", "db_query"):
        assert tool_class(name).ingress == "none", name


def test_ingress_changes_no_other_field():
    assert tool_class("web_fetch").side_effect == "none"
    assert tool_class("browser_task").side_effect == "external"
    assert tool_class("ingest_document").side_effect == "write"
    assert tool_class("learn_skill").side_effect == "write"
    assert tool_class("spawn_task").spawns and not tool_class("spawn_task").compensable


# --- Task 2: the refuse denylist ------------------------------------------------


def test_refuse_strips_every_non_read_tool():
    denied = refuse_denylist()
    assert {"dag_create", "push_surface", "compose_surface", "ingest_document",
            "resolve_decisions", "spawn_sync", "send_email", "bash"} <= denied
    assert not denied & {"recall_deep", "read_file", "submit_final_report"}


# --- after the verify-by-execution review ----------------------------------------


@pytest.mark.parametrize("command, level", [
    ("python3 -c\"import smtplib; smtplib.SMTP('h')\"", "external"),      # code attached to the flag
    ("python3 -Ic 'import smtplib'", "external"),                          # combined short flags
    ("python3 -uc 'import requests'", "external"),
    ("python3 -c 'print(1)'", "write"),
    ("python3 - <<'PY'\nimport smtplib\nsmtplib.SMTP('h')\nPY", "external"),  # fed on stdin by a heredoc
    ("python3 <<'PY'\nprint(1)\nPY", "write"),
    ("python3 <<< 'import httpx'", "external"),                            # a here-string
    ("echo 'import smtplib' | python3", "write"),                          # a pipe: not readable
    ("python3 send.py", "write"),                                          # a script file: not inspectable
    ("uv run python -c 'import smtplib'", "write"),                        # not unwrapped (plan)
    ("python3 -m smtplib", "write"),
])
def test_python_code_is_read_however_it_is_handed_over(command, level):
    assert classify_bash_command(command) == level


@pytest.mark.parametrize("code", [
    "import urllib3",
    "from http import client",
    "import imaplib",
    "import poplib",
    "import websockets",
    "asyncio.open_connection('h', 25)",
    "os.system('curl -d x api.telegram.org/bot/sendMessage')",
    "subprocess.run(['curl', 'x'])",
    "subprocess.run(['ssh', 'prod', 'uptime'])",
    "requests.get(u)",
    "s = socket.socket()",
    "# see https://example.com",          # a URL literal anywhere: documented over-classification
])
def test_network_detector_sees_every_route_out(code):
    assert code_reaches_network(code)


@pytest.mark.parametrize("code", [
    "learn_fact('User requests a daily digest', 'preference')",   # prose, not the module
    "x = 'socket wrench'",
    "print('the requests were urgent')",
    "import json\njson.loads(s)",
    "sockets = 3",
])
def test_network_detector_does_not_fire_on_prose(code):
    assert not code_reaches_network(code)
