"""Owner-only sends, the policy side: which calls of send_file and send_email are sends to the owner alone
(``owner_send_violation``), what the owner's switch changes in ``internal_only_allowed``,
``internal_only_call_violation`` and ``evaluate``, and that a setting no environment variable can give reads as off
unless it is the word ``on``."""

from __future__ import annotations

import inspect
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from goal_grants_baseline import TOOLS, contexts

from nous.api import tool_policy
from nous.api.email_tools import _SEND_EMAIL_SCHEMA, create_send_email_tool
from nous.api.execution_context import ExecutionContext
from nous.api.telegram_tools import _SEND_FILE_SCHEMA, create_send_file_tool
from nous.config import Settings, owner_sends_on, request_checks_on

ROOT = uuid.uuid4()
OWN = ("dana@example.com", "dana.work@example.org")
EMAIL = {"to": "dana@example.com", "subject": "s", "body": "b"}


def _cont(**extra) -> ExecutionContext:
    return ExecutionContext(
        kind="continuation", authority="internal_only", intention_id=ROOT, root_intention_id=ROOT, **extra
    )


@pytest.fixture
def ws(tmp_path):
    """A workspace with a report in a folder that is not the chain's own, a hidden folder and a hidden file, and a
    file outside it."""
    root = (tmp_path / "ws").resolve()
    (root / "research" / ".drafts").mkdir(parents=True)
    (root / "research" / "report.html").write_text("r")
    (root / "research" / ".drafts" / "a.txt").write_text("a")
    (root / ".notes").write_text("n")
    (root / "top.txt").write_text("t")
    (tmp_path / "outside.txt").write_text("o")
    return SimpleNamespace(root=root, report=str(root / "research" / "report.html"), outside=tmp_path / "outside.txt")


def _verdict(ws, name, call, own=OWN):
    return tool_policy.owner_send_violation(name, call, workspace_dir=str(ws.root), owner_addresses=own)


# ---- send_email: every recipient -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"to": ["dana@example.com"]},
        {"to": "DANA@Example.COM"},
        {"to": " dana@example.com , dana.work@example.org "},
        {"to": ["dana@example.com, dana.work@example.org"]},
        {"cc": "dana.work@example.org"},
        {"cc": ["Dana.Work@example.org"]},
        {"cc": ""},
        {"cc": None},
        {"bcc": "dana@example.com"},
    ],
)
def test_mail_to_the_owners_addresses_alone_is_a_send_to_the_owner(ws, fields):
    assert _verdict(ws, "send_email", {**EMAIL, **fields}) is None


@pytest.mark.parametrize(
    "fields",
    [
        {"to": "kim@example.com"},
        {"to": ["dana@example.com", "kim@example.com"]},
        {"to": "dana@example.com, kim@example.com"},
        {"to": ["dana@example.com,kim@example.com"]},
        {"to": ""},
        {"to": []},
        {"to": None},
        {"to": " , "},
        {"to": {"dana@example.com": 1}},
        {"to": 7},
        {"to": "dana@example.com;kim@example.com"},
        {"to": "Dana <dana@example.com>"},
        {"to": "dana@example.com.example.net"},
        {"to": "dana@example.com\nkim@example.com"},
        {"cc": "kim@example.com"},
        {"cc": ["dana@example.com", "kim@example.com"]},
        {"bcc": "kim@example.com"},
        {"bcc": ["dana@example.com", "kim@example.com"]},
    ],
)
def test_mail_with_any_other_recipient_is_not(ws, fields):
    assert _verdict(ws, "send_email", {**EMAIL, **fields}) == "owner_recipient"


def test_mail_that_names_no_recipient_is_not(ws):
    assert _verdict(ws, "send_email", {"subject": "s", "body": "b"}) == "owner_recipient"


def test_with_no_address_saved_no_mail_is(ws):
    assert _verdict(ws, "send_email", EMAIL, own=()) == "owner_recipient"


def test_a_saved_address_matches_in_any_case(ws):
    assert _verdict(ws, "send_email", EMAIL, own=("Dana@Example.com",)) is None


def test_every_field_of_the_two_tools_is_judged_or_known_to_name_nobody():
    """A field added to either tool fails here until someone says whether it names a recipient."""
    mail = set(_SEND_EMAIL_SCHEMA["properties"])
    assert mail - set(tool_policy.OWNER_SEND_RECIPIENTS) == {
        "subject",
        "body",
        "html_body",
        "body_file",
        "html_body_file",
        "attachments",
        "send_label",
    }
    assert set(inspect.signature(create_send_email_tool(MagicMock())).parameters) == mail
    file = set(_SEND_FILE_SCHEMA["properties"])
    assert file == {"file_path", "caption", "chat_id", "cleanup", "send_label", "step_id"}
    # Only the dispatcher can supply the admitted reply and the copy for Updates. The model can choose neither.
    params = inspect.signature(create_send_file_tool(MagicMock(), MagicMock())).parameters
    assert set(params) == file | {"_chat_delivery", "_keep"}
    assert params["_chat_delivery"].default is None
    assert params["_keep"].default is None


# ---- the files -----------------------------------------------------------------------------------------------


def _paths(ws):
    return {
        "relative": "research/report.html",
        "outside": str(ws.outside),
        "dotdot out": f"{ws.root}/../outside.txt",
        "dotdot in": f"{ws.root}/research/../top.txt",
        "the workspace": str(ws.root),
        "a folder": str(ws.root / "research"),
        "missing": str(ws.root / "nothing.txt"),
        "a hidden file": str(ws.root / ".notes"),
        "a hidden folder": str(ws.root / "research" / ".drafts" / "a.txt"),
        "nul": ws.report + "\x00",
        "empty": "",
        "a number": 7,
        "none": None,
        "a list": [ws.report],
    }


@pytest.mark.parametrize("where", sorted(_paths(SimpleNamespace(root=Path(), report="", outside=Path()))))
def test_send_file_of_any_other_path_is_not_a_send_to_the_owner(ws, where):
    assert _verdict(ws, "send_file", {"file_path": _paths(ws)[where]}) == "owner_file"


@pytest.mark.parametrize(
    "where",
    ["relative", "outside", "dotdot out", "dotdot in", "a folder", "missing", "a hidden file", "a hidden folder"],
)
def test_an_attachment_of_any_other_path_is_not_either(ws, where):
    other = _paths(ws)[where]
    for attachments in (other, [other], [ws.report, other]):
        assert _verdict(ws, "send_email", {**EMAIL, "attachments": attachments}) == "owner_file"


@pytest.mark.parametrize("key", ["body_file", "html_body_file"])
@pytest.mark.parametrize(
    "where",
    ["relative", "outside", "dotdot out", "dotdot in", "a folder", "missing", "a hidden file", "a hidden folder",
     "a number", "a list"],
)
def test_a_body_file_of_any_other_path_is_not_either(ws, key, where):
    assert _verdict(ws, "send_email", {**EMAIL, key: _paths(ws)[where]}) == "owner_file"


@pytest.mark.parametrize("key", ["body_file", "html_body_file"])
def test_a_body_file_in_the_workspace_is(ws, key):
    for path in (ws.report, f" {ws.report} ", None, ""):
        assert _verdict(ws, "send_email", {**EMAIL, key: path}) is None


@pytest.mark.parametrize("value", [7, {"a": 1}, [7]])
def test_attachments_of_another_type_are_not(ws, value):
    assert _verdict(ws, "send_email", {**EMAIL, "attachments": value}) == "owner_file"


def test_files_anywhere_in_the_workspace_are(ws):
    top = str(ws.root / "top.txt")
    for path in (ws.report, top):
        assert _verdict(ws, "send_file", {"file_path": path, "caption": "c", "send_label": "l"}) is None
        for attachments in (path, [path], f" {path} ", [ws.report, top]):
            assert _verdict(ws, "send_email", {**EMAIL, "attachments": attachments}) is None
    for attachments in (None, "", [], [""]):
        assert _verdict(ws, "send_email", {**EMAIL, "attachments": attachments}) is None


def test_a_file_reached_through_a_link_is_not(ws):
    folder = ws.root / "linked"
    try:
        folder.symlink_to(ws.outside.parent, target_is_directory=True)
        (ws.root / "link.txt").symlink_to(ws.outside)
        (ws.root / "alias.html").symlink_to(ws.report)
    except OSError as exc:  # Windows without the right to make links
        pytest.skip(f"cannot make a symbolic link here ({type(exc).__name__})")
    for path in (folder / "outside.txt", ws.root / "link.txt", ws.root / "alias.html"):
        assert os.path.isfile(path)
        assert _verdict(ws, "send_file", {"file_path": str(path)}) == "owner_file"
        assert _verdict(ws, "send_email", {**EMAIL, "attachments": [str(path)]}) == "owner_file"


# ---- send_file: the chat and the delete option -----------------------------------------------------------------


@pytest.mark.parametrize("chat", ["4242", 4242, "@someone"])
def test_send_file_that_names_a_chat_is_not(ws, chat):
    assert _verdict(ws, "send_file", {"file_path": ws.report, "chat_id": chat}) == "owner_chat"


@pytest.mark.parametrize("chat", ["", None])
def test_an_empty_chat_is_the_configured_one(ws, chat):
    assert _verdict(ws, "send_file", {"file_path": ws.report, "chat_id": chat}) is None


@pytest.mark.parametrize("cleanup", [True, "true", "false", 1, "yes"])
def test_send_file_that_would_delete_the_file_is_not(ws, cleanup):
    assert _verdict(ws, "send_file", {"file_path": ws.report, "cleanup": cleanup}) == "owner_cleanup"


@pytest.mark.parametrize("cleanup", [False, None, 0])
def test_send_file_that_keeps_the_file_is(ws, cleanup):
    assert _verdict(ws, "send_file", {"file_path": ws.report, "cleanup": cleanup}) is None


# ---- the rule in the three policy functions ----------------------------------------------------------------------


def _call(ws, name, call, **over):
    values = {"owner_sends": True, "owner_addresses": OWN, "workspace_dir": str(ws.root), **over}
    return tool_policy.internal_only_call_violation(_cont(), name, call, **values)


def test_a_send_to_the_owner_is_allowed_only_with_the_switch(ws):
    for name, call in (("send_email", EMAIL), ("send_file", {"file_path": ws.report})):
        assert _call(ws, name, call) is None
        assert _call(ws, name, call, owner_sends=False) == "external"


def test_another_send_keeps_its_own_code_and_without_the_switch_the_old_one(ws):
    other = {**EMAIL, "cc": "kim@example.com"}
    assert _call(ws, "send_email", other) == "owner_recipient"
    assert _call(ws, "send_email", other, owner_sends=False) == "external"
    assert _call(ws, "send_file", {"file_path": ws.report, "cleanup": True}) == "owner_cleanup"


def test_a_goals_grant_still_decides_a_send_to_someone_else(ws):
    own = ws.root / "intentions" / str(ROOT)
    own.mkdir(parents=True)
    (own / "a.txt").write_text("a")
    other = {**EMAIL, "to": "kim@example.com"}
    assert _call(ws, "send_email", other, lifted=True) is None
    assert _call(ws, "send_email", {**other, "attachments": [str(own / "a.txt")]}, lifted=True) is None
    assert _call(ws, "send_email", {**other, "attachments": [ws.report]}, lifted=True) == "grant_file"
    for key in ("body_file", "html_body_file"):
        assert _call(ws, "send_email", {**other, key: str(own / "a.txt")}, lifted=True) is None
        assert _call(ws, "send_email", {**other, key: ws.report}, lifted=True) == "grant_file"
    # A send to the owner needs only the owner's rule, granted or not.
    assert _call(ws, "send_email", {**EMAIL, "attachments": [ws.report]}, lifted=True) is None
    assert _call(ws, "send_file", {"file_path": ws.report, "cleanup": True}, lifted=True) == "grant_cleanup"


def test_the_switch_offers_the_two_send_tools_and_no_other():
    changed = set()
    for name in TOOLS:
        for key, ctx in contexts(name):
            off = tool_policy.internal_only_allowed(name, ctx=ctx, lineage_shell=True)
            on = tool_policy.internal_only_allowed(name, ctx=ctx, lineage_shell=True, owner_sends=True)
            if on != off:
                assert on is True, (key, name)
                changed.add(name)
    assert changed == {"send_file", "send_email"}


def test_evaluate_skips_the_level_of_a_send_that_passed_in_an_internal_turn_only():
    ctx = _cont()
    assert tool_policy.evaluate(ctx, "send_email", EMAIL) == "level:external"
    assert tool_policy.evaluate(ctx, "send_email", EMAIL, owner_send=True) is None
    assert tool_policy.evaluate(ctx, "browser_task", {}, owner_send=True) == "level:external"
    owner_turn = ExecutionContext(kind="background", authority="owner")
    assert tool_policy.evaluate(owner_turn, "send_email", EMAIL, owner_send=True) == "level:external"
    undoable = ExecutionContext(kind="dag_node", authority="internal_only", root_intention_id=ROOT, undoable=True)
    assert tool_policy.evaluate(undoable, "send_email", EMAIL, owner_send=True) == "not_compensable"


def test_the_hints_say_what_would_be_allowed(ws):
    for code in sorted(tool_policy.OWNER_SEND_CODES):
        hint = tool_policy.owner_send_hint(_cont(), "send_file", str(ws.root), code, OWN)
        assert hint.startswith("Without asking, ") and hint.endswith("propose the call with propose_action.")
        task = ExecutionContext(kind="subtask", authority="internal_only")
        assert "propose_action" not in tool_policy.owner_send_hint(task, "send_file", str(ws.root), code, OWN)
    assert f"{ws.root}/" in tool_policy.owner_send_hint(_cont(), "send_file", str(ws.root), "owner_file", OWN)


def test_the_recipient_hint_says_when_no_address_is_saved(ws):
    task = ExecutionContext(kind="subtask", authority="internal_only")
    saved = tool_policy.owner_send_hint(task, "send_email", str(ws.root), "owner_recipient", OWN)
    assert saved == "Without asking, send_email may go only to the owner's own addresses, in every recipient field."
    none = tool_policy.owner_send_hint(task, "send_email", str(ws.root), "owner_recipient", ())
    assert none == "Without asking, send_email may send to nobody now: the owner has saved no address of theirs."
    for code in tool_policy.OWNER_SEND_CODES - {"owner_recipient"}:
        given = [tool_policy.owner_send_hint(task, "send_file", str(ws.root), code, own) for own in (OWN, ())]
        assert given[0] == given[1], code


# ---- the two settings --------------------------------------------------------------------------------------------


def test_no_environment_variable_sets_the_three_settings(monkeypatch):
    for name in ("OWNER_SENDS_MODE", "_OWNER_SENDS_MODE", "REQUEST_CHECKS_MODE", "_REQUEST_CHECKS_MODE"):
        for prefix in ("", "NOUS_", "NOUS__"):
            monkeypatch.setenv(prefix + name, "on")
    for prefix in ("", "NOUS_", "NOUS__"):
        monkeypatch.setenv(prefix + "OWNER_ADDRESSES", '["kim@example.com"]')
    settings = Settings(_env_file=None)
    assert (settings.owner_sends_mode, settings.owner_addresses) == ("off", ())
    assert settings.request_checks_mode == "off"
    assert not owner_sends_on(settings) and not request_checks_on(settings)
    assert not {"owner_sends_mode", "owner_addresses", "request_checks_mode"} & set(Settings.model_fields)
    given = Settings(
        _env_file=None,
        owner_sends_mode="on",
        _owner_sends_mode="on",
        request_checks_mode="on",
        _request_checks_mode="on",
    )
    assert (given.owner_sends_mode, given.request_checks_mode) == ("off", "off")


SWITCHES = [(owner_sends_on, "owner_sends_mode"), (request_checks_on, "request_checks_mode")]


@pytest.mark.parametrize("value", ["off", "ON", "yes", True, 1, None, MagicMock()])
@pytest.mark.parametrize(("is_on", "field"), SWITCHES)
def test_anything_but_the_word_on_is_off(is_on, field, value):
    assert is_on(SimpleNamespace(**{field: value})) is False


@pytest.mark.parametrize(("is_on", "field"), SWITCHES)
def test_a_settings_stand_in_without_the_field_is_off_and_each_switch_reads_its_own(is_on, field):
    assert is_on(SimpleNamespace()) is False and is_on(None) is False and is_on(MagicMock()) is False
    assert is_on(SimpleNamespace(**{field: "on"})) is True
    others = {name: "on" for _is_on, name in SWITCHES if name != field}
    assert is_on(SimpleNamespace(**others)) is False
