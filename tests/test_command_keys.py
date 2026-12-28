"""Isolated dispatches use generated host files and synthetic process-only credentials."""

import base64
import contextlib
import hashlib
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote, quote_plus

import httpx
import pytest
from starlette.applications import Starlette

from nous.api.builtin_tools import register_builtin_tools
from nous.api.execution_context import ExecutionContext
from nous.api.owner_guard import OwnerGuard
from nous.api.service_credential_routes import build_service_credential_routes
from nous.api.tool_record import recorded
from nous.api.tools import ToolDispatcher, register_programmatic_tools
from nous.cognitive.ledger_store import LedgerStore
from nous.config import Settings
from nous.integrations.command_keys import KeyProblem, validate
from nous.integrations.service_credentials import ServiceCredentialStore
from nous.storage.models import CommandKey, ExecutionLedgerEntry
from nous.utils import AGENT_COMMAND_ENV

VALUE = "unusual /x+=?case:demo!"
NAME = "SAMPLE_ACCESS"
FIELDS = {"purpose": "Synthetic lookup", "value": VALUE}
CHAT = ExecutionContext(kind="interactive", session_id="local")
JOB = ExecutionContext(kind="scheduled", session_id="timer")


@pytest.fixture
def store(db, tmp_path):
    host = tmp_path / "invented"
    host.write_bytes(base64.b64encode(os.urandom(32)))
    return ServiceCredentialStore(db, SimpleNamespace(agent_id=str(uuid.uuid4()), mcp_client_key_file=str(host)))


@pytest.fixture
async def dispatcher(store, tmp_path, monkeypatch):
    # CI runs unprivileged. Exercise the real filter with synthetic inputs and assert both tools request
    # isolation. The throwaway-container test separately verifies the OS launch boundary.
    from nous.api import builtin_tools, tools
    from nous.integrations import command_keys
    from nous.utils import command_start

    def launch(env, *, keyed_workspace=None):
        assert bool(keyed_workspace) == (NAME in env)
        return command_start(env)

    monkeypatch.setattr(command_keys, "command_keys_isolated", lambda: True)
    monkeypatch.setattr(tools, "command_account", contextlib.nullcontext)
    monkeypatch.setattr(builtin_tools, "command_start", launch)
    monkeypatch.setattr(tools, "command_start", launch)
    settings = Settings(_env_file=None, workspace_dir=str(tmp_path / "isolated"), programmatic_tools_enabled=True)
    tools = ToolDispatcher()
    register_builtin_tools(tools, settings)
    register_programmatic_tools(tools, AsyncMock(), AsyncMock(), settings)
    tools.command_keys = store.commands
    await store.commands.change(NAME, FIELDS, "POST")
    await store.commands.listing()
    return tools


@pytest.mark.parametrize(
    "name",
    [
        *AGENT_COMMAND_ENV,
        "PGCUSTOM",
        "LD_PRELOAD",
        "DYLD_PATH",
        "PYTHONFOO",
        "NODE_OPTIONS",
        "BASH_ENV",
        "ENV",
        "IFS",
        "GIT_ANY",
        "NOUS_TEST",
        "DB_VAR",
        "lower",
        "A",
        "A" * 65,
        "A-B",
        "8VALUE",
    ],
)
def test_bad_names(name):
    with pytest.raises(KeyProblem):
        validate(name)


async def test_host_name_and_wrong_key(store, dispatcher, db, monkeypatch, tmp_path):
    monkeypatch.setenv(NAME, "preexisting")
    with pytest.raises(KeyProblem):
        await store.commands.take([NAME], CHAT)
    monkeypatch.delenv(NAME)
    for on_disk in (False, True):
        path = tmp_path / "other"
        if on_disk:
            path.write_bytes(base64.b64encode(os.urandom(32)))
        other = ServiceCredentialStore(db, SimpleNamespace(agent_id=store.agent_id, mcp_client_key_file=str(path)))
        with pytest.raises(KeyProblem):
            await other.commands.take([NAME], CHAT)
        if not on_disk:
            with pytest.raises(KeyProblem):
                await other.commands.change("ANOTHER", FIELDS, "POST")


@pytest.mark.parametrize(
    "tool,args",
    [
        ("bash", {"command": """printf %s "$SAMPLE_ACCESS"; printf %s "$SAMPLE_ACCESS" | base64"""}),
        ("bash", {"command": """printf %s "${SAMPLE_ACCESS%case:demo!}"; printf %s 'case:demo!' >&2"""}),
        (
            "run_python",
            {
                "code": """import os, base64, urllib.parse
s = os.environ['SAMPLE_ACCESS']
print(s, base64.b64encode(s.encode()).decode(), urllib.parse.quote(s), urllib.parse.quote_plus(s))"""
            },
        ),
        ("run_python", {"code": "import os; result = os.environ['SAMPLE_ACCESS']"}),
        ("run_python", {"code": "import os; raise ValueError(os.environ['SAMPLE_ACCESS'])"}),
    ],
)
async def test_command_output_is_filtered_before_observation(store, dispatcher, db, caplog, tool, args):
    inputs = {**args, "keys": [NAME]}
    result, failed = await dispatcher.dispatch(tool, inputs, context=CHAT)
    assert failed == ("raise" in str(args))
    assert "[key SAMPLE_ACCESS]" in result
    assert NAME not in os.environ
    metadata = await store.commands.listing()
    assert metadata[0]["last_used"]
    schema = store.commands.describe(dispatcher.available_tools("task"), CHAT)
    assert "Synthetic lookup" in str(schema)
    assert "Synthetic lookup" not in str(store.commands.describe(dispatcher.available_tools("task"), JOB))
    assert "Synthetic lookup" not in str(dispatcher.available_tools("task"))
    captured, output = recorded(tool, inputs, result)
    assert captured == inputs
    ledger = LedgerStore(db, store.agent_id, detail_enabled=True)
    ident = await ledger.open_entry(context=CHAT, tool_name=tool, tool_input=inputs, turn=1)
    assert ident
    await ledger.close_entry(ident, status="success", result_summary=output, output_of=tool)
    async with db.session() as s:
        row = await s.get(CommandKey, (store.agent_id, NAME))
        values = [vars(row), metadata, inputs, schema, result, captured, caplog.text, output]
        entry = await s.get(ExecutionLedgerEntry, ident)
        assert entry.key_args["keys"] == NAME
        values.append(vars(entry))
        for form in (VALUE, quote(VALUE), quote_plus(VALUE), base64.b64encode(VALUE.encode()).decode()):
            assert form not in str(values)


async def test_redacts_before_the_cut(store, dispatcher):
    from nous.api import builtin_tools

    offset = builtin_tools._MAX_OUTPUT_CHARS - 9
    out, err = await dispatcher.dispatch(
        "bash", {"command": f"""printf '%{offset}s' ' '; printf %s "$SAMPLE_ACCESS" """, "keys": [NAME]}, context=CHAT
    )
    assert not err and VALUE[:8] not in out


async def test_access_rotation_delete_unknown_and_sandbox(store, dispatcher):
    async def run(ctx=CHAT, keys=None):
        return await dispatcher.dispatch(
            "bash",
            {"command": """printf %s "${#SAMPLE_ACCESS}" """, "keys": keys if keys is not None else [NAME]},
            context=ctx,
        )

    assert (await run(JOB))[1]
    assert (await run(keys=[NAME, "UNSAVED"]))[1]
    assert (await run(keys=[]))[0].startswith("0")
    assert (await run())[0].startswith(str(len(VALUE)))
    await store.commands.change(NAME, {**FIELDS, "unattended": True, "value": "new-example"}, "PUT")
    assert (await run(JOB))[0].startswith("11")
    team = SimpleNamespace(team_task=object(), box=None)
    with pytest.raises(KeyProblem):
        await store.commands.take([NAME], team)
    await store.commands.change(NAME, {}, "DELETE")
    assert "Unknown key" in (await run())[0]


async def test_only_owner_can_manage(store):
    owner = "local-owner-proof"
    guard = OwnerGuard(SimpleNamespace(owner_route_secret_sha256=hashlib.sha256(owner.encode()).hexdigest()))
    app = Starlette(routes=build_service_credential_routes(store=store, guard=guard, on_change=AsyncMock()))
    path = "/integrations/keys"
    target = path + "/" + NAME
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        assert (await client.get(path)).status_code == 403
        assert (await client.post(target, json=FIELDS)).status_code == 403
        client.headers["X-Nous-Owner-Secret"] = owner
        assert (await client.post(target, json={**FIELDS, "value": "short"})).status_code == 400
        saved = await client.post(target, json=FIELDS)
        assert saved.status_code == 200 and VALUE not in saved.text
        assert (await client.post(target, json=FIELDS)).status_code == 400
        assert not saved.json()["keys"][0]["unattended"]
        changed = await client.put(target, json={"purpose": "New use", "unattended": True})
        assert changed.json()["keys"][0]["unattended"] and VALUE not in changed.text
        assert VALUE not in (await client.get(path)).text
        assert (await client.request("DELETE", target, json={})).json()["keys"] == []


async def test_missing_isolation_refuses_before_last_use(store, dispatcher, monkeypatch):
    from nous.integrations import command_keys

    monkeypatch.setattr(command_keys, "command_keys_isolated", lambda: False)
    for tool, args in [("bash", {"command": "true"}), ("run_python", {"code": "print(1)"})]:
        message, error = await dispatcher.dispatch(tool, {**args, "keys": [NAME]}, context=CHAT)
        assert error and "isolated" in message
    assert (await store.commands.listing())[0]["last_used"] is None


def test_keyed_launch_cannot_fall_back_to_current_user(monkeypatch):
    from nous.utils import command_start

    monkeypatch.delenv("NOUS_COMMAND_USER", raising=False)
    with pytest.raises(PermissionError):
        command_start({}, keyed_workspace="/work")


@pytest.mark.parametrize("tool,field,command", [
    ("bash", "command", 'echo "$SAMPLE_ACCESS"'),
    ("run_python", "code", "import os; print(os.environ['SAMPLE_ACCESS'])"),
])
async def test_keyed_record_keeps_the_command_and_masks_values(dispatcher, caplog, tool, field, command):
    caplog.set_level("INFO", logger="nous.api.tools")
    args = {field: f"{command}  # {VALUE}", "keys": [NAME]}
    result, error = await dispatcher.dispatch(tool, args, context=CHAT)
    assert not error
    captured, _ = recorded(tool, args, result)
    assert command in captured[field]
    assert "[key SAMPLE_ACCESS]" in captured[field]
    if tool == "run_python":
        assert command in caplog.text
    assert VALUE not in str((captured, result, caplog.text))


@pytest.mark.parametrize("missing", ["user", "root", "pool"])
def test_unavailable_accounts_never_fall_back(monkeypatch, missing):
    import sys

    if sys.platform != "linux":
        pytest.skip("Linux command accounts")
    import pwd

    from nous.integrations.command_accounts import command_account, command_keys_isolated

    monkeypatch.setenv("NOUS_COMMAND_USER", "" if missing == "user" else "nous-shell")
    monkeypatch.setattr(os, "geteuid", lambda: 1 if missing == "root" else 0)

    def lookup(name):
        if name.startswith("nous-key-"):
            raise KeyError(name)
        return SimpleNamespace(pw_uid=1010, pw_gid=1000)

    monkeypatch.setattr(pwd, "getpwnam", lookup)
    assert not command_keys_isolated()
    with pytest.raises(KeyProblem, match="isolated"):
        with command_account():
            pytest.fail("unavailable account was offered")


@pytest.mark.parametrize("source", ["mail", "gmail"])
async def test_even_an_unattended_key_is_unavailable_in_chat_about_mail(store, dispatcher, source):
    await store.commands.change(NAME, {**FIELDS, "unattended": True}, "PUT")
    ctx = ExecutionContext(kind="interactive", session_id="local")
    ctx.read_update(SimpleNamespace(source_key=f"{source}:fixture"))
    assert "Synthetic lookup" not in str(store.commands.describe(dispatcher.available_tools("task"), ctx))
    for tool, args in [("bash", {"command": "true"}), ("run_python", {"code": "print(1)"})]:
        _, failed = await dispatcher.dispatch(tool, {**args, "keys": [NAME]}, context=ctx)
        assert failed
    assert (await store.commands.listing())[0]["last_used"] is None
