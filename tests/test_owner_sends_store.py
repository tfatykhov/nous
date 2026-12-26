"""Owner-only sends, the store and its routes (real Postgres): the two entries are checked, confirmed when a change
loosens a protection, written with their record and applied at once; a bad stored value, a store that is off or not
loaded, and a cleared entry all read as off and empty. And the server's row is the dashboard's type, field by field."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from sqlalchemy import update
from test_autonomy_routes import (
    OWNER,
    PROXY,
    _app,
    _NoDatabase,
    _send,
    agent_id,  # noqa: F401
    rig,  # noqa: F401
)
from test_autonomy_routes import _settings as route_settings
from test_autonomy_store import (
    _insert,
    _log,
    _RaisesAtCommit,
    _rows,
    _settings,
    cleanup,  # noqa: F401
)

from nous.api import email_tools
from nous.api.email_tools import refused_addresses
from nous.autonomy import store as store_module
from nous.autonomy.registry import ASKING, ENTRIES, LIMITS, MAX_ADDRESSES, entry_by_key
from nous.autonomy.store import NOT_LOADED_WRITE, AutonomyRefused, AutonomyStore, NeedsConfirm
from nous.config import owner_sends_on, request_checks_on
from nous.storage.models import AutonomySetting

ROOT = Path(__file__).resolve().parents[1]
MODE, ADDRESSES, CHECKS = "owner_sends_mode", "owner_addresses", "request_checks_mode"
DANA, WORK = "dana@example.com", "dana.work@example.org"
SWITCH_SENTENCE = (
    "Background work may then send files to your chat and mail to your own addresses without asking you first."
)
pg = pytest.mark.postgres_only


# ---- the registry (no database) ----------------------------------------------------------------------------------


def test_the_entries_of_the_card_and_their_safe_defaults():
    assert [(entry.key, entry.kind, entry.default) for entry in ENTRIES if entry.card == ASKING] == [
        (MODE, "switch", "off"),
        (ADDRESSES, "list", ()),
        (CHECKS, "switch", "off"),
        ("auto_approval_mode", "switch", "off"),
        ("promise_wake_mode", "switch", "off"),
        ("promise_reports_mode", "switch", "off"),
        ("promise_tidy_mode", "switch", "off"),
        ("outside_judge_reports_mode", "switch", "off"),
        ("outside_judge_decisions_mode", "switch", "off"),
    ]
    assert entry_by_key(CHECKS).label == "Check that a request can run before asking me"
    assert entry_by_key(MODE).label == "Send files and mail to me without asking"
    assert entry_by_key(ADDRESSES).label == "My addresses"
    assert not {entry.key for entry in ENTRIES} & {limit.key for limit in LIMITS}
    for entry in ENTRIES:
        assert entry.check(entry.default) is None
        # The exceptions, by key: the owner asked on 2026-12-08 that a check finish a team's one-off goal by default,
        # and on 2026-12-09 that a team may make repositories by default. Every other switch starts at its safe value,
        # so a new default-on switch still fails here.
        if entry.key in ("goal_auto_finish_mode", "team_repositories_mode"):
            assert entry.default == "on" and entry.loosens("off", "on") is not None  # turning it on still confirms
            continue
        # Off is its safe value for tasks, yet turning it off lets a team's goal finish on a report the judge would
        # flag: that direction confirms.
        if entry.key == "outside_judge_reports_mode":
            assert entry.loosens("on", "off") is not None and entry.loosens("off", "on") is None
            continue
        # No skill, and no folder besides the built-in ones, is closed to members until the owner lists it (team
        # permissions PR 2): back to the empty default opens the listed ones, so that direction confirms.
        if entry.key in ("team_private_skills", "team_closed_folders"):
            assert entry.loosens([DANA], entry.default) is not None and entry.loosens((), [DANA]) is None
            continue
        assert entry.loosens("on", entry.default) is None and entry.loosens([DANA], entry.default) is None


@pytest.mark.parametrize("value", ["ON", "true", True, 1, None, [], {}, ""])
@pytest.mark.parametrize(
    "key",
    ["auto_approval_mode", "owner_sends_mode", "request_checks_mode",
     "outside_judge_reports_mode", "outside_judge_decisions_mode"],
)
def test_a_switch_takes_two_words_only(key, value):
    assert entry_by_key(key).check(value) == f"{entry_by_key(key).label} must be on or off."
    assert entry_by_key(key).check("on") is entry_by_key(key).check("off") is None


@pytest.mark.parametrize("value", [[], [DANA], [DANA, WORK], [f"a{n}@example.com" for n in range(MAX_ADDRESSES)]])
def test_a_list_of_addresses_is_accepted(value):
    assert entry_by_key(ADDRESSES).check(value) is None


@pytest.mark.parametrize(
    ("value", "words"),
    [
        (DANA, "must be a list"),
        ({DANA: 1}, "must be a list"),
        (None, "must be a list"),
        ([7], "must be a list"),
        ([f"a{n}@example.com" for n in range(MAX_ADDRESSES + 1)], "at most 10"),
        ([DANA, DANA], "already in the list"),
        ([""], "one email address"),
        (["dana"], "one email address"),
        (["dana@localhost"], "one email address"),
        (["@example.com"], "one email address"),
        (["dana@example.com, kim@example.com"], "one email address"),
        (["dana@example.com;kim@example.com"], "one email address"),
        (["Dana <dana@example.com>"], "one email address"),
        (["Dana@example.com"], "one email address"),
        ([" dana@example.com"], "one email address"),
        (["dana@example.com\n"], "one email address"),
        (["*@example.com."], "one email address"),
        (["dana@exämple.com"], "one email address"),
        (["d" * 250 + "@example.com"], "one email address"),
    ],
)
def test_anything_else_is_refused_and_the_sentence_never_repeats_it(value, words):
    problem = entry_by_key(ADDRESSES).check(value)
    assert words in problem and DANA not in problem


def test_what_loosens_is_turning_on_and_adding_never_the_reverse():
    mode, addresses = entry_by_key(MODE), entry_by_key(ADDRESSES)
    assert mode.loosens("off", "on") == SWITCH_SENTENCE
    assert mode.loosens("on", "off") is mode.loosens("on", "on") is mode.loosens("off", "off") is None
    checks = entry_by_key(CHECKS)  # the owner is asked either way: neither direction needs a confirmation
    assert checks.loosens("off", "on") is checks.loosens("on", "off") is None
    judge = entry_by_key("outside_judge_reports_mode")  # off lifts the hold of a team's goal on a flagged report
    assert "goal" in judge.loosens("on", "off") and judge.loosens("off", "on") is None
    assert judge.loosens("off", "off") is judge.loosens("on", "on") is None
    sentence = addresses.loosens((DANA,), [DANA, WORK])
    assert WORK in sentence and DANA not in sentence
    assert addresses.loosens((DANA, WORK), [DANA]) is None
    assert addresses.loosens((DANA, WORK), [WORK, DANA]) is None
    assert WORK in addresses.loosens((DANA,), [WORK])  # swapped: one added


def test_every_reader_of_an_entry_reads_it_from_settings_when_it_uses_it():
    """No module keeps an entry's value from start: every read is inside a function and none is kept on ``self``."""
    for entry in ENTRIES:
        word = re.compile(rf"\b{entry.key}\b")
        for path in (ROOT / "nous").rglob("*.py"):
            if path.parent.name == "autonomy" or (path.name == "config.py" and path.parent.name == "nous"):
                continue
            if path.name == "review_contract.py":  # the team review's contract names its two keys, it reads neither
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if not word.search(line) or line.lstrip().startswith("#"):
                    continue
                where = f"{path.relative_to(ROOT)}:{number}"
                assert line.startswith(" "), where
                assert not re.match(rf"\s*self\._\w+\s*[:=].*\b{entry.key}\b", line), where


def test_only_the_store_sets_the_settings():
    setters = [
        f"{path.relative_to(ROOT).as_posix()}"
        for path in (ROOT / "nous").rglob("*.py")
        if re.search(
            r"_(?:owner_sends_mode|owner_addresses|request_checks_mode)\b\s*=(?!=)"
            r"|[\"']_(?:owner_(?:sends|addr)|request_checks)",
            path.read_text("utf-8"),
        )
    ]
    assert setters == []  # the store sets them by an entry's key
    assert 'setattr(self._settings, f"_{entry.key}"' in (ROOT / "nous/autonomy/store.py").read_text(encoding="utf-8")


# ---- the store -----------------------------------------------------------------------------------------------------


async def _store(db, agent_id, **over):  # noqa: F811
    settings = _settings(agent_id, **over)
    store = AutonomyStore(db, settings)
    await store.load()
    return store, settings


@pg
async def test_auto_approval_requires_confirmation_and_survives_restart(db, agent_id, cleanup):  # noqa: F811
    store, settings = await _store(db, agent_id)
    assert settings.auto_approval_mode == "off"
    with pytest.raises(NeedsConfirm, match="pending"):
        await store.set_entry("auto_approval_mode", "on", "owner")
    assert settings.auto_approval_mode == "off"
    await store.set_entry("auto_approval_mode", "on", "owner", confirm=True)
    store, settings = await _store(db, agent_id)
    assert settings.auto_approval_mode == "on"
    await store.set_entry("auto_approval_mode", "off", "owner")
    assert settings.auto_approval_mode == "off"


@pg
async def test_a_confirmed_change_is_written_recorded_and_applied(db, agent_id, cleanup):  # noqa: F811
    store, settings = await _store(db, agent_id)
    assert (settings.owner_sends_mode, settings.owner_addresses) == ("off", ())
    for key, value, words in ((MODE, "on", SWITCH_SENTENCE), (ADDRESSES, [DANA], DANA)):
        with pytest.raises(NeedsConfirm, match=re.escape(words)) as refused:
            await store.set_entry(key, value, "owner")
        assert refused.value.status == 409
    assert await _rows(db, agent_id) == {} and await _log(db, agent_id) == []
    assert not owner_sends_on(settings) and settings.owner_addresses == ()
    assert await store.set_entry(MODE, "on", "owner", confirm=True) is True
    assert await store.set_entry(ADDRESSES, [DANA], "proxy", confirm=True) is True
    assert owner_sends_on(settings) and settings.owner_addresses == (DANA,)
    assert await _rows(db, agent_id) == {MODE: "on", ADDRESSES: [DANA]}
    assert await _log(db, agent_id) == [(MODE, None, "on", "owner"), (ADDRESSES, None, [DANA], "proxy")]
    # The same value again writes nothing and needs no confirmation.
    assert await store.set_entry(MODE, "on", "owner") is False
    assert await store.set_entry(ADDRESSES, [DANA], "owner") is False
    # Adding needs it again; taking away and turning off do not.
    with pytest.raises(NeedsConfirm):
        await store.set_entry(ADDRESSES, [DANA, WORK], "owner")
    assert await store.set_entry(ADDRESSES, [DANA, WORK], "owner", confirm=True) is True
    assert await store.set_entry(ADDRESSES, [WORK], "owner") is True
    assert await store.set_entry(MODE, "off", "owner") is True
    assert not owner_sends_on(settings) and settings.owner_addresses == (WORK,)
    assert (await _log(db, agent_id))[-1] == (MODE, "on", "off", "owner")


@pg
@pytest.mark.parametrize("sends", [False, True])
@pytest.mark.parametrize("checks", [False, True])
async def test_the_two_switches_are_saved_and_applied_apart(db, agent_id, cleanup, sends, checks):  # noqa: F811
    store, settings = await _store(db, agent_id)
    if sends:
        await store.set_entry(MODE, "on", "owner", confirm=True)
    if checks:
        assert await store.set_entry(CHECKS, "on", "owner") is True  # no confirmation asked
    _, again = await _store(db, agent_id)
    for now in (settings, again):
        assert (owner_sends_on(now), request_checks_on(now)) == (sends, checks)
    assert await _rows(db, agent_id) == ({MODE: "on"} if sends else {}) | ({CHECKS: "on"} if checks else {})
    if checks:
        assert await store.set_entry(CHECKS, "off", "owner") is True
        assert (owner_sends_on(settings), request_checks_on(settings)) == (sends, False)
        assert (await _log(db, agent_id))[-1] == (CHECKS, "on", "off", "owner")


@pg
async def test_the_outside_judge_reports_switch_is_saved_applied_at_once_and_read_again(db, agent_id, cleanup):  # noqa: F811
    """The switch of the outside judge's report verdicts is on the "Asking me" card and starts off. Turning it on asks
    nothing; turning it off is confirmed, since a team's goal may then finish on a report the judge would flag."""
    assert entry_by_key("outside_judge_reports_mode").card == ASKING
    store, settings = await _store(db, agent_id)
    assert settings.outside_judge_reports_mode == "off"
    assert await store.set_entry("outside_judge_reports_mode", "on", "owner") is True  # no confirmation asked
    assert settings.outside_judge_reports_mode == "on"
    _, again = await _store(db, agent_id)
    assert again.outside_judge_reports_mode == "on"
    with pytest.raises(NeedsConfirm, match="goal with a team"):
        await store.set_entry("outside_judge_reports_mode", "off", "owner")
    assert settings.outside_judge_reports_mode == "on"
    assert await store.set_entry("outside_judge_reports_mode", "off", "owner", confirm=True) is True
    assert settings.outside_judge_reports_mode == "off"


@pg
async def test_the_outside_judge_decisions_switch_is_applied_at_once_and_asks_nothing(db, agent_id, cleanup):  # noqa: F811
    """Calibration's switch for the outside judge's grades starts off; neither direction asks for a confirmation."""
    entry = entry_by_key("outside_judge_decisions_mode")
    assert entry.card == ASKING and entry.loosens("off", "on") is None and entry.loosens("on", "off") is None
    store, settings = await _store(db, agent_id)
    assert settings.outside_judge_decisions_mode == "off"
    assert await store.set_entry("outside_judge_decisions_mode", "on", "owner") is True
    assert settings.outside_judge_decisions_mode == "on"
    _, again = await _store(db, agent_id)
    assert again.outside_judge_decisions_mode == "on"
    assert await store.set_entry("outside_judge_decisions_mode", "off", "owner") is True
    assert settings.outside_judge_decisions_mode == "off"


@pg
async def test_a_second_store_reads_what_was_saved_and_another_agent_does_not(db, agent_id, cleanup):  # noqa: F811
    store, _ = await _store(db, agent_id)
    await store.set_entry(MODE, "on", "owner", confirm=True)
    await store.set_entry(ADDRESSES, [DANA, WORK], "owner", confirm=True)
    _, again = await _store(db, agent_id)
    assert owner_sends_on(again) and again.owner_addresses == (DANA, WORK)
    _, other = await _store(db, f"{agent_id}-other")
    assert not owner_sends_on(other) and other.owner_addresses == ()


@pg
async def test_clearing_returns_the_default_with_a_record(db, agent_id, cleanup):  # noqa: F811
    store, settings = await _store(db, agent_id)
    await store.set_entry(MODE, "on", "owner", confirm=True)
    await store.set_entry(ADDRESSES, [DANA], "owner", confirm=True)
    assert await store.clear_entry(MODE, "proxy") is True and not owner_sends_on(settings)
    assert await store.clear_entry(ADDRESSES, "proxy") is True and settings.owner_addresses == ()
    assert await store.clear_entry(MODE, "proxy") is False
    assert (await _log(db, agent_id))[2:] == [(MODE, "on", None, "proxy"), (ADDRESSES, [DANA], None, "proxy")]
    assert await _rows(db, agent_id) == {}


@pg
async def test_a_bad_value_an_unknown_key_and_a_bad_stored_row(db, agent_id, cleanup, caplog):  # noqa: F811
    store, settings = await _store(db, agent_id)
    for key, value, status in ((MODE, "yes", 400), (ADDRESSES, ["dana"], 400), ("max_turns", 20, 404), ("no", 1, 404)):
        with pytest.raises(AutonomyRefused) as refused:
            await store.set_entry(key, value, "owner", confirm=True)
        assert refused.value.status == status, key
    for key in ("max_turns", "no"):
        with pytest.raises(AutonomyRefused):
            await store.clear_entry(key, "owner")
    with pytest.raises(AutonomyRefused):
        await store.set_limit(MODE, 5, "owner")  # nor is an entry a limit
    assert await _log(db, agent_id) == []
    await _insert(db, agent_id, MODE, "ON")
    await _insert(db, agent_id, ADDRESSES, [DANA, "not an address"])
    caplog.clear()
    store, settings = await _store(db, agent_id)
    assert not owner_sends_on(settings) and settings.owner_addresses == () and store.entries == {}
    lines = [r.getMessage() for r in caplog.records if r.name == store_module.__name__]
    assert len(lines) == 2 and all(DANA not in line for line in lines)
    # Saving over the bad row is judged against the default that applies, and then holds.
    with pytest.raises(NeedsConfirm):
        await store.set_entry(MODE, "on", "owner")
    assert await store.set_entry(MODE, "on", "owner", confirm=True) is True and owner_sends_on(settings)


@pg
async def test_with_the_settings_store_off_the_saved_values_do_nothing(db, agent_id, cleanup):  # noqa: F811
    store, _ = await _store(db, agent_id)
    await store.set_entry(MODE, "on", "owner", confirm=True)
    await store.set_entry(ADDRESSES, [DANA], "owner", confirm=True)
    _, off = await _store(db, agent_id, autonomy_settings_enabled=False, tool_guard_enabled=False)
    assert not owner_sends_on(off) and off.owner_addresses == ()
    _, unguarded = await _store(db, agent_id, tool_guard_enabled=False)
    assert owner_sends_on(unguarded)


async def test_while_the_saved_settings_cannot_be_read_the_entries_are_their_defaults():
    class Down:
        def session(self):
            raise ConnectionError("down")

    settings = _settings("entries-down")
    settings._owner_sends_mode, settings._owner_addresses = "on", (DANA,)
    settings._request_checks_mode = "on"
    settings._auto_approval_mode = "on"
    store = AutonomyStore(Down(), settings)
    await store.load()
    try:
        assert store.loaded is False
        assert settings.auto_approval_mode == "off"
        assert not owner_sends_on(settings) and settings.owner_addresses == () and not request_checks_on(settings)
        for call in (store.set_entry(MODE, "on", "owner", confirm=True), store.clear_entry(MODE, "owner")):
            with pytest.raises(AutonomyRefused, match=NOT_LOADED_WRITE) as refused:
                await call
            assert refused.value.status == 503
    finally:
        await store.close()


@pg
async def test_a_lost_commit_that_cannot_be_read_back_turns_the_entries_off(
    db,
    agent_id,  # noqa: F811
    cleanup,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 3600.0)
    store, settings = await _store(db, agent_id)
    await store.set_entry(MODE, "on", "owner", confirm=True)
    store._db = _RaisesAtCommit(db, landed=True, reads=False)
    try:
        with pytest.raises(ConnectionError):
            await store.set_entry(ADDRESSES, [DANA], "owner", confirm=True)
        assert store.loaded is False and not owner_sends_on(settings) and settings.owner_addresses == ()
    finally:
        await store.close()


@pg
async def test_two_changes_at_once_are_each_judged_against_what_applies(db, agent_id, cleanup):  # noqa: F811
    store, settings = await _store(db, agent_id)
    await store.set_entry(ADDRESSES, [DANA], "owner", confirm=True)
    results = await asyncio.gather(
        store.set_entry(ADDRESSES, [], "owner"),
        store.set_entry(ADDRESSES, [DANA], "owner"),
        return_exceptions=True,
    )
    assert results[0] is True and isinstance(results[1], NeedsConfirm)
    assert settings.owner_addresses == ()


@pg
async def test_the_screens_lists_keep_an_entrys_change_with_the_tools(db, agent_id, cleanup):  # noqa: F811
    store, _ = await _store(db, agent_id)
    await store.set_limit("max_turns", 20, "owner")
    await store.set_entry(MODE, "on", "owner", confirm=True)
    await store.set_tool("web_search", "denied", "owner")
    assert [c.key for c in await store.changes(kind="limits")] == ["max_turns"]
    assert [c.key for c in await store.changes(kind="tools")] == ["tool_guard:background:web_search", MODE]
    assert len(await store.changes()) == 3


# ---- the routes ----------------------------------------------------------------------------------------------------


async def test_with_the_settings_off_the_routes_say_so():
    settings = route_settings("off", autonomy_settings_enabled=False, tool_guard_enabled=False)
    app = _app(_NoDatabase(), settings, None)
    read = await _send(app, "GET", "/autonomy/entries", headers=OWNER)
    assert (read.status_code, read.json()) == (200, {"enabled": False})
    for method, body in (("PUT", {"value": "on", "confirm": True}), ("DELETE", None)):
        answer = await _send(app, method, f"/autonomy/entries/{MODE}", headers=OWNER, json=body)
        assert answer.status_code == 503 and answer.json()["enabled"] is False


async def test_every_route_needs_the_owners_proof():
    app = _app(_NoDatabase(), route_settings("guarded"), None)
    for method, path in (
        ("GET", "/autonomy/entries"),
        ("PUT", f"/autonomy/entries/{MODE}"),
        ("DELETE", f"/autonomy/entries/{MODE}"),
    ):
        answer = await _send(app, method, path, json={"value": "on", "confirm": True} if method == "PUT" else None)
        assert answer.status_code == 403, path


@pg
async def test_the_routes_ask_for_the_confirmation_and_then_change(rig, db, agent_id):  # noqa: F811
    r = await rig()
    path = f"/autonomy/entries/{MODE}"
    asked = await _send(r.app, "PUT", path, headers=PROXY, json={"value": "on"})
    assert (asked.status_code, asked.json()) == (409, {"error": SWITCH_SENTENCE, "needs_confirm": True})
    for confirm in (False, "true", 1):
        answer = await _send(r.app, "PUT", path, headers=PROXY, json={"value": "on", "confirm": confirm})
        assert answer.status_code in (400, 409) and not owner_sends_on(r.settings), confirm
    done = await _send(r.app, "PUT", path, headers=PROXY, json={"value": "on", "confirm": True})
    body = done.json()
    assert done.status_code == 200 and body["changed"] is True and body["entry"]["value"] == "on"
    assert body["entry"]["source"] == "owner" and body["entry"]["last_change"]["actor"] == "proxy"
    assert body["entry"]["last_change"]["label"] == "Send files and mail to me without asking"
    assert owner_sends_on(r.settings)
    added = await _send(
        r.app, "PUT", f"/autonomy/entries/{ADDRESSES}", headers=OWNER, json={"value": [DANA], "confirm": True}
    )
    assert added.json()["entry"]["value"] == [DANA] and r.settings.owner_addresses == (DANA,)
    listed = (await _send(r.app, "GET", "/autonomy/entries", headers=OWNER)).json()
    assert listed["enabled"] is listed["loaded"] is True
    assert [(row["key"], row["value"]) for row in listed["entries"]] == [
        (MODE, "on"),
        (ADDRESSES, [DANA]),
        (CHECKS, "off"),
        ("auto_approval_mode", "off"),
        ("promise_wake_mode", "off"),
        ("promise_reports_mode", "off"),
        ("promise_tidy_mode", "off"),
        ("outside_judge_reports_mode", "off"),
        ("outside_judge_decisions_mode", "off"),
    ]
    back = await _send(r.app, "DELETE", path, headers=OWNER)
    assert back.json()["changed"] is True and back.json()["entry"]["value"] == "off"
    assert back.json()["entry"]["source"] == "default" and not owner_sends_on(r.settings)
    log = (await _send(r.app, "GET", "/autonomy/log?kind=tools", headers=OWNER)).json()["changes"]
    assert [(c["label"], c["tool"], c["new"]) for c in log] == [
        ("Send files and mail to me without asking", None, None),
        ("My addresses", None, [DANA]),
        ("Send files and mail to me without asking", None, "on"),
    ]


@pg
@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("PUT", MODE, {"value": "yes", "confirm": True}, 400),
        ("PUT", MODE, {"value": "on", "confirm": True, "actor": "agent"}, 400),
        ("PUT", MODE, {"confirm": True}, 400),
        ("PUT", ADDRESSES, {"value": DANA, "confirm": True}, 400),
        ("PUT", "max_turns", {"value": 20}, 404),
        ("DELETE", "max_turns", None, 404),
        ("DELETE", MODE, {"value": "on"}, 400),
    ],
)
async def test_a_refused_request_changes_nothing(rig, db, agent_id, method, path, body, status):  # noqa: F811
    r = await rig()
    answer = await _send(r.app, method, f"/autonomy/entries/{path}", headers=OWNER, json=body)
    assert answer.status_code == status and isinstance(answer.json()["error"], str)
    assert "needs_confirm" not in answer.json()
    assert not owner_sends_on(r.settings) and await _log(db, agent_id) == []


@pg
async def test_a_tools_row_says_the_sends_are_offered_to_a_chain_only_with_the_switch(rig):  # noqa: F811
    r = await rig()

    async def places():
        body = (await _send(r.app, "GET", "/autonomy/tools", headers=OWNER)).json()
        row = next(row for row in body["tools"] if row["name"] == "send_email")
        return {item["place"] for item in row["not_offered"]}

    assert {"chain_decisions", "chain_work"} <= await places()
    await r.store.set_entry(MODE, "on", "owner", confirm=True)
    assert not {"chain_decisions", "chain_work"} & await places()


@pg
async def test_a_saved_address_the_mail_tool_would_refuse_now_is_named_on_its_row(rig, tmp_path):  # noqa: F811
    listed = tmp_path / "allowlist.txt"
    listed.write_text("# mine\nKim@example.com\n", encoding="utf-8")
    r = await rig(email_allowlist="", email_allowlist_file="")

    async def refused():
        body = (await _send(r.app, "GET", "/autonomy/entries", headers=OWNER)).json()
        rows = {row["key"]: row["refused_now"] for row in body["entries"]}
        assert rows.pop(ADDRESSES) == refused_addresses(r.settings, r.settings.owner_addresses)
        assert set(map(tuple, rows.values())) == {()}
        return refused_addresses(r.settings, r.settings.owner_addresses)

    assert await refused() == []
    put = await _send(
        r.app, "PUT", f"/autonomy/entries/{ADDRESSES}", headers=OWNER, json={"value": [DANA, WORK], "confirm": True}
    )
    assert put.json()["entry"]["refused_now"] == [DANA, WORK] == await refused()  # an empty allowlist refuses all
    object.__setattr__(r.settings, "email_allowlist", f" {DANA.upper()} , other@example.com")
    assert await refused() == [WORK]
    object.__setattr__(r.settings, "email_allowlist_file", str(listed))
    assert await refused() == [WORK]
    listed.write_text(f"{WORK}\n", encoding="utf-8")  # read again at each call, no restart
    assert await refused() == []
    object.__setattr__(r.settings, "email_allowlist_file", str(tmp_path / "gone.txt"))
    assert await refused() == [WORK]
    object.__setattr__(r.settings, "email_allowlist_file", str(tmp_path))  # a folder: as a missing file
    assert await refused() == [WORK]


@pg
async def test_an_allowlist_file_that_is_not_text_marks_every_address_and_the_card_still_works(rig, tmp_path):  # noqa: F811
    listed = tmp_path / "allowlist.bin"
    listed.write_bytes(b"\xff\xfe" + DANA.encode("utf-16-le") + b"\xff")
    r = await rig(email_allowlist=DANA, email_allowlist_file="")
    path = f"/autonomy/entries/{ADDRESSES}"
    await _send(r.app, "PUT", path, headers=OWNER, json={"value": [DANA, WORK], "confirm": True})
    object.__setattr__(r.settings, "email_allowlist_file", str(listed))
    read = await _send(r.app, "GET", "/autonomy/entries", headers=OWNER)
    assert read.status_code == 200
    rows = {row["key"]: row for row in read.json()["entries"]}
    assert rows[ADDRESSES]["refused_now"] == [DANA, WORK]  # the mail tool sends nothing then either
    changed = await _send(r.app, "PUT", path, headers=OWNER, json={"value": [WORK]})
    assert changed.status_code == 200 and changed.json()["entry"]["refused_now"] == [WORK]
    assert r.settings.owner_addresses == (WORK,)
    switch = await _send(
        r.app, "PUT", f"/autonomy/entries/{MODE}", headers=OWNER, json={"value": "on", "confirm": True}
    )
    assert switch.status_code == 200 and owner_sends_on(r.settings)
    cleared = await _send(r.app, "DELETE", path, headers=OWNER)
    assert cleared.status_code == 200 and cleared.json()["entry"]["refused_now"] == []
    assert r.settings.owner_addresses == ()


@pytest.mark.parametrize("address", [DANA, WORK, "Dana@Example.com"])
@pytest.mark.parametrize("allowlist", ["", DANA, f"{WORK},{DANA}", "DANA@EXAMPLE.COM"])
async def test_the_row_and_the_mail_tool_refuse_the_same_addresses(address, allowlist, monkeypatch):
    settings = route_settings("same", email_allowlist=allowlist, email_allowlist_file="", email_tool_enabled=True)
    object.__setattr__(settings, "email_user", "nous@example.com")
    object.__setattr__(settings, "email_password", "test-only")
    monkeypatch.setattr(email_tools, "_send_email_sync", lambda *args: {})
    result = await email_tools.create_send_email_tool(settings)(to=address, subject="s", body="b")
    refused = "is not on the email allowlist" in result["content"][0]["text"]
    assert refused is (refused_addresses(settings, [address]) == [address])


@pg
async def test_an_unread_store_sends_its_sentence_and_no_row(rig, db, agent_id):  # noqa: F811
    r = await rig()
    async with db.session() as session:
        await session.execute(update(AutonomySetting).where(AutonomySetting.agent_id == agent_id).values(value=1))
    r.store.loaded = False
    body = (await _send(r.app, "GET", "/autonomy/entries", headers=OWNER)).json()
    assert body["loaded"] is False and body["message"] and "entries" not in body


# ---- one shape on both sides ---------------------------------------------------------------------------------------


@pg
async def test_an_entry_row_has_exactly_the_fields_the_screen_reads(rig):  # noqa: F811
    """The server's row and the dashboard's ``EntryRow`` name the same fields, and so do the two answers and the
    refusal that asks for a confirmation."""
    source = (ROOT / "dashboard-app/src/lib/autonomy_settings.ts").read_text(encoding="utf-8")

    def fields(name: str) -> set[str]:
        body = re.search(rf"export interface {name} \{{(.*?)\n?\}}", source, re.S).group(1)
        body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
        return set(re.findall(r"(?:^|[;\n]|\s)\s*(\w+)\??:", body))

    r = await rig()
    listed = (await _send(r.app, "GET", "/autonomy/entries", headers=OWNER)).json()
    for row in listed["entries"]:
        assert set(row) | {"models_page"} == fields("EntryRow")  # sent only for a row the Models page owns
    assert set(listed) | {"message"} == fields("EntriesAnswer")
    kinds = re.search(r"export type EntryKind = ([^;]*);", source).group(1)
    assert set(re.findall(r"'(\w+)'", kinds)) == {entry.kind for entry in ENTRIES}
    done = await _send(r.app, "PUT", f"/autonomy/entries/{MODE}", headers=OWNER, json={"value": "on", "confirm": True})
    assert set(done.json()) == fields("EntryChanged")
    asked = await _send(r.app, "PUT", f"/autonomy/entries/{ADDRESSES}", headers=OWNER, json={"value": [DANA]})
    assert set(asked.json()) == fields("ConfirmAsked")
