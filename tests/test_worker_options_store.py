"""F123 worker options in the owner's settings store: the model list, the tool sets and the roles are checked, written
with their record and applied in place; undo restores what a change replaced; the Team tab's routes."""

from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import delete
from test_autonomy_routes import (  # noqa: F401
    OWNER,
    _send,
    agent_id,
    rig,
)

from nous.autonomy.registry import ASKING, ENTRIES, TEAM, entry_by_key
from nous.autonomy.store import CHANGED_SINCE_TEXT, AutonomyRefused, AutonomyStore, NeedsConfirm
from nous.heart.heart import Heart
from nous.heart.schemas import ProcedureInput
from nous.storage.models import Procedure
from nous.worker_options import BUILTIN_TYPES, DEFAULT_SETS

pg = pytest.mark.postgres_only
pytestmark = pg
ROOT = Path(__file__).resolve().parents[1]
MODE, MODELS, SETS, ROLES = "worker_options_mode", "worker_models", "worker_tool_sets", "worker_personas"
TYPES = "worker_member_types"
TEAMS = (
    "coordinator_mode", "goal_resource_mode", "team_formation_mode", "team_task_extension_mode",
    "brief_check_mode", "brief_check_model",
    "team_online_shared_mode", "team_read_only_tools", "team_private_skills", "team_public_facts",
    "team_shareable_folders", "team_closed_folders", "file_analysis_model", "goal_auto_finish_mode",
    "goal_review_enabled", "goal_review_model", "team_repositories_mode",
)
HAIKU = "claude-haiku-5-5"


@pytest.fixture
async def skill(db, agent_id, mock_embeddings):  # noqa: F811
    """``await skill(name, **fields)``: a stored skill of the test's agent; ``.edit`` writes its next version."""
    from nous.config import Settings

    heart = Heart(db, Settings(_env_file=None, agent_id=agent_id), embedding_provider=mock_embeddings)

    async def build(name="Snow reader", **over):
        fields = {"name": name, "description": f"{name} reads.", "implementation_notes": ["First text."]}
        return await heart.store_procedure(ProcedureInput(**{**fields, "tags": ["skill"], **over}))

    async def edit(row, **over):
        fields = {"name": row.name, "description": row.description, "implementation_notes": ["Second text."]}
        return await heart.update_procedure_body(
            row.id, ProcedureInput(**{**fields, "tags": ["skill"], "active": True, **over})
        )

    build.edit, build.heart = edit, heart
    yield build
    async with db.session() as session:
        await session.execute(delete(Procedure).where(Procedure.agent_id == agent_id))
        await session.commit()
    await heart.close()


# ---- each kind --------------------------------------------------------------------------------------------------


async def test_the_team_entries_are_the_defaults_until_the_owner_sets_one(rig):  # noqa: F811
    r = await rig()
    assert [entry.key for entry in ENTRIES if entry.card == TEAM] == [MODE, MODELS, SETS, ROLES, TYPES, *TEAMS]
    s = r.settings
    assert (s.worker_options_mode, s.worker_models, dict(s.worker_personas)) == ("off", (), {})
    assert dict(s.worker_tool_sets) == DEFAULT_SETS


async def test_each_kind_is_applied_in_place_and_read_again_at_start(rig, db, skill):  # noqa: F811
    r = await rig()
    row = await skill()
    sets = {"reading": ["cache_retrieve", "web_fetch"], "notes": ["write_file"]}
    await r.store.set_entry(MODE, "on", "owner")
    await r.store.set_entry(MODELS, [HAIKU], "owner")
    await r.store.set_entry(SETS, sets, "owner")
    await r.store.set_entry(ROLES, {str(row.id): 1}, "owner", confirm=True)
    for settings in (r.settings, (await rig()).settings):
        assert settings.worker_options_mode == "on" and settings.worker_models == (HAIKU,)
        assert dict(settings.worker_tool_sets) == {name: tuple(tools) for name, tools in sets.items()}
        assert dict(settings.worker_personas) == {str(row.id): 1}
    with pytest.raises(TypeError):
        r.settings.worker_tool_sets["more"] = ()
    sets["reading"].append("recall_deep")  # the caller's object is not the one in use
    assert r.settings.worker_tool_sets["reading"] == ("cache_retrieve", "web_fetch")


async def test_the_two_team_permission_settings_ask_when_they_loosen_and_hold_after_a_restart(rig):  # noqa: F811
    r = await rig()
    for key, value in (("team_online_shared_mode", "on"), ("team_read_only_tools", ["mcp__docs__search"])):
        with pytest.raises(NeedsConfirm):
            await r.store.set_entry(key, value, "owner")
        await r.store.set_entry(key, value, "owner", confirm=True)
    await r.store.set_entry("team_read_only_tools", [], "owner")  # removing one asks nothing
    await r.store.set_entry("team_read_only_tools", ["mcp__docs__search", "mcp__cf__whoami"], "owner", confirm=True)
    for settings in (r.settings, (await rig()).settings):
        assert settings.team_online_shared_mode == "on"
        assert settings.team_read_only_tools == ("mcp__docs__search", "mcp__cf__whoami")
    with pytest.raises(AutonomyRefused):
        await r.store.set_entry("team_read_only_tools", ["send_email"], "owner", confirm=True)


async def test_the_three_team_lists_ask_when_they_open_something_and_hold_after_a_restart(rig):  # noqa: F811
    r = await rig()
    for key, value in (("team_public_facts", ["Jane Roe"]), ("team_shareable_folders", ["sites"])):
        with pytest.raises(NeedsConfirm):
            await r.store.set_entry(key, value, "owner")
        await r.store.set_entry(key, value, "owner", confirm=True)
    await r.store.set_entry("team_private_skills", ["Snow reader", "Snow critic"], "owner")  # adding one asks nothing
    with pytest.raises(NeedsConfirm):
        await r.store.set_entry("team_private_skills", ["Snow reader"], "owner")
    await r.store.set_entry("team_private_skills", ["Snow reader"], "owner", confirm=True)
    for settings in (r.settings, (await rig()).settings):
        assert settings.team_private_skills == ("Snow reader",)
        assert settings.team_public_facts == ("Jane Roe",)
        assert settings.team_shareable_folders == ("sites",)
    with pytest.raises(AutonomyRefused):
        await r.store.set_entry("team_shareable_folders", ["goals"], "owner", confirm=True)


async def test_closing_a_folder_asks_nothing_reopening_asks_and_a_listed_folder_below_one_is_refused(rig):  # noqa: F811
    r = await rig()
    await r.store.set_entry("team_closed_folders", ["email-drafts", "Clients"], "owner")  # closing asks nothing
    with pytest.raises(NeedsConfirm):
        await r.store.set_entry("team_closed_folders", ["email-drafts"], "owner")
    await r.store.set_entry("team_closed_folders", ["Clients"], "owner", confirm=True)
    for settings in (r.settings, (await rig()).settings):
        assert settings.team_closed_folders == ("Clients",)
    for refused in (["secrets"], ["Health"], ["*"]):
        with pytest.raises(AutonomyRefused):
            await r.store.set_entry("team_closed_folders", refused, "owner", confirm=True)
    with pytest.raises(AutonomyRefused, match="closed to members that go online"):
        await r.store.set_entry("team_shareable_folders", ["clients/acme"], "owner", confirm=True)
    await r.store.set_entry("team_shareable_folders", ["*", "sites"], "owner", confirm=True)
    assert r.settings.team_shareable_folders == ("*", "sites")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (MODE, "maybe"),
        (MODELS, ["claude-not-offered"]),
        (MODELS, [HAIKU, HAIKU]),
        (SETS, {}),
        (SETS, {"mixed": ["recall_deep", "web_search"]}),
        (SETS, {"code": ["bash"]}),
        (SETS, {"other": ["mcp__notes__search"]}),
        (ROLES, {"not-an-id": 1}),
        (ROLES, {str(uuid.UUID(int=1)): 0}),
        (ROLES, ["a"]),
    ],
)
async def test_a_value_that_may_not_stand_is_refused_and_nothing_is_written(rig, key, value):  # noqa: F811
    r = await rig()
    before = r.store.entry_value(key)
    with pytest.raises(AutonomyRefused) as refused:
        await r.store.set_entry(key, value, "owner", confirm=True)
    assert refused.value.status == 400
    assert r.store.entry_value(key) == before and await r.store.changes() == []


async def test_a_stored_set_that_may_not_stand_is_skipped_and_the_others_stay(rig, db, agent_id):  # noqa: F811
    """The owner's narrow set is never replaced by the wide starting one of its name."""
    from nous.storage.models import AutonomySetting

    saved = {"research": ["web_search"], "old": ["recall_deep", "web_search"]}
    async with db.session() as session:
        session.add(AutonomySetting(agent_id=agent_id, key=SETS, value=saved, updated_by="owner"))
        await session.commit()
    r = await rig()
    assert dict(r.settings.worker_tool_sets) == {"research": ("web_search",)}
    assert set(r.store.skipped[SETS]) == {"old"}
    body = await _get(r, "/autonomy/team")
    [row] = [entry for entry in body["entries"] if entry["key"] == SETS]
    assert row["value"] == saved and row["source"] == "owner"
    assert set(body["skipped_sets"]) == {"old"} and "Read memory" in body["skipped_sets"]["old"]
    # another set can be saved beside it, it cannot be changed to one that may not stand, and leaving it out clears it
    await r.store.set_entry(SETS, {**saved, "more": ["web_fetch"]}, "owner")
    assert dict(r.settings.worker_tool_sets) == {"research": ("web_search",), "more": ("web_fetch",)}
    assert set(r.store.skipped[SETS]) == {"old"}
    for other in ({**saved, "old": ["read_file", "web_search"]}, {"old": saved["old"]}):
        with pytest.raises(AutonomyRefused, match="The set old"):
            await r.store.set_entry(SETS, other, "owner")
    await r.store.set_entry(SETS, {"research": ["web_search"]}, "owner")
    assert r.store.skipped == {} and (await _get(r, "/autonomy/team"))["skipped_sets"] == {}


async def test_when_no_stored_set_may_stand_there_is_none(rig, db, agent_id):  # noqa: F811
    from nous.storage.models import AutonomySetting

    async with db.session() as session:
        session.add(
            AutonomySetting(agent_id=agent_id, key=SETS, value={"m": ["recall_deep", "web_search"]}, updated_by="owner")
        )
        await session.commit()
    assert dict((await rig()).settings.worker_tool_sets) == {}


async def test_a_saved_model_stays_when_the_server_no_longer_configures_it(rig):  # noqa: F811
    r = await rig(NOUS_BACKGROUND_MODEL="claude-old-1")
    await r.store.set_entry(MODELS, ["claude-old-1"], "owner")
    assert (await rig(NOUS_BACKGROUND_MODEL="claude-new-1")).settings.worker_models == ("claude-old-1",)


# ---- roles ------------------------------------------------------------------------------------------------------


async def test_marking_a_role_and_approving_a_version_are_confirmed_and_removing_one_is_not(rig, skill):  # noqa: F811
    r = await rig()
    row = await skill()
    role = str(row.id)
    with pytest.raises(NeedsConfirm):
        await r.store.set_entry(ROLES, {role: 1}, "owner")
    assert dict(r.settings.worker_personas) == {}
    await r.store.set_entry(ROLES, {role: 1}, "owner", confirm=True)
    await skill.edit(row)
    assert dict(r.settings.worker_personas) == {role: 1}  # an edit approves nothing
    with pytest.raises(NeedsConfirm):
        await r.store.set_entry(ROLES, {role: 2}, "owner")
    await r.store.set_entry(ROLES, {role: 2}, "owner", confirm=True)
    await r.store.set_entry(ROLES, {}, "owner")
    assert dict(r.settings.worker_personas) == {}


async def test_what_is_not_a_stored_version_of_a_skill_is_not_approved(rig, skill):  # noqa: F811
    r = await rig()
    row = await skill()
    lesson = await skill("Learned", tags=["auto:learned"])
    empty = await skill("Empty", description=None, implementation_notes=[])
    cases = {
        str(uuid.uuid4()): (1, "not there"),
        str(row.id): (2, "has no version 2"),
        str(lesson.id): (1, "is not a skill"),
        str(empty.id): (1, "has no text"),
    }
    for role, (version, words) in cases.items():
        with pytest.raises(AutonomyRefused, match=re.escape(words)) as refused:
            await r.store.set_entry(ROLES, {role: version}, "owner", confirm=True)
        assert refused.value.status == 409
    assert await r.store.changes() == []


async def test_a_role_whose_skill_is_gone_can_stay_while_another_is_added(rig, skill):  # noqa: F811
    r = await rig()
    first, second = await skill(), await skill("Snow critic")
    await r.store.set_entry(ROLES, {str(first.id): 1}, "owner", confirm=True)
    await skill.heart.retire_procedure(first.id)
    await r.store.set_entry(ROLES, {str(first.id): 1, str(second.id): 1}, "owner", confirm=True)
    assert set(r.settings.worker_personas) == {str(first.id), str(second.id)}


# ---- a page that was read before the setting moved ---------------------------------------------------------------


@pytest.mark.parametrize("known", ["none", "older"])
async def test_a_change_from_a_page_read_before_the_setting_moved_is_refused(rig, skill, known):  # noqa: F811
    """Two tabs: one stops a role, the other, read before, approves another and would bring it back."""
    r = await rig()
    first, second = str((await skill()).id), str((await skill("Snow critic")).id)
    if known == "older":
        await r.store.set_entry(ROLES, {first: 1}, "owner", confirm=True)
    page = (await r.store.last_changes([ROLES])).get(ROLES)
    read_at = page.id if page else None
    await r.store.set_entry(ROLES, {first: 1, second: 1} if known == "older" else {first: 1}, "owner", confirm=True)
    now = dict(r.settings.worker_personas)
    for send in (
        r.store.set_entry(ROLES, {second: 1}, "owner", confirm=True, expected=read_at),
        r.store.clear_entry(ROLES, "owner", expected=read_at),
    ):
        with pytest.raises(AutonomyRefused, match="has changed since the page was read") as refused:
            await send
        assert refused.value.status == 409
    assert dict(r.settings.worker_personas) == now
    newest = (await r.store.last_changes([ROLES]))[ROLES].id
    await r.store.set_entry(MODELS, [HAIKU], "owner")  # a change of another setting is not one of this
    await r.store.set_entry(ROLES, {second: 1}, "owner", confirm=True, expected=newest)
    assert dict(r.settings.worker_personas) == {second: 1}


async def test_the_route_takes_the_change_the_page_was_read_at(rig):  # noqa: F811
    r = await rig()
    path = f"/autonomy/entries/{SETS}"
    body = {"value": {"a": ["read_file"]}}
    first = await _send(r.app, "PUT", path, headers=OWNER, json={**body, "expected": None})
    assert first.status_code == 200
    stale = await _send(r.app, "PUT", path, headers=OWNER, json={"value": {"b": ["read_file"]}, "expected": None})
    assert stale.status_code == 409 and "needs_confirm" not in stale.json()
    at = first.json()["entry"]["last_change"]["id"]
    fresh = await _send(r.app, "PUT", path, headers=OWNER, json={"value": {"b": ["read_file"]}, "expected": at})
    assert fresh.status_code == 200
    # without the field nothing is asked, as before; what is not a number is refused
    assert (await _send(r.app, "PUT", path, headers=OWNER, json=body)).status_code == 200
    assert (await _send(r.app, "PUT", path, headers=OWNER, json={**body, "expected": "x"})).status_code == 400


# ---- undo -------------------------------------------------------------------------------------------------------


async def test_undo_restores_a_set_as_an_ordinary_change(rig):  # noqa: F811
    r = await rig()
    await r.store.set_entry(SETS, {"a": ["read_file"]}, "owner")
    await r.store.set_entry(SETS, {"a": ["web_fetch"]}, "owner")
    [second, first] = await r.store.changes()
    assert await r.store.undo(second.id, "proxy") is True
    assert dict(r.settings.worker_tool_sets) == {"a": ("read_file",)}
    newest = (await r.store.changes())[0]
    assert (newest.old, newest.new, newest.actor) == ({"a": ["web_fetch"]}, {"a": ["read_file"]}, "proxy")
    with pytest.raises(AutonomyRefused, match=CHANGED_SINCE_TEXT) as refused:
        await r.store.undo(first.id, "owner")
    assert refused.value.status == 409


async def test_undo_of_the_first_change_returns_to_the_default(rig):  # noqa: F811
    r = await rig()
    await r.store.set_entry(MODELS, [HAIKU], "owner")
    await r.store.undo((await r.store.changes())[0].id, "owner")
    assert r.settings.worker_models == () and MODELS not in r.store.entries


async def test_undo_runs_the_check_and_asks_for_the_confirmation(rig, skill, db, agent_id):  # noqa: F811
    from nous.storage.models import AutonomySettingLog

    r = await rig()
    role = str((await skill()).id)
    await r.store.set_entry(ROLES, {role: 1}, "owner", confirm=True)
    await r.store.clear_entry(ROLES, "owner")
    last = (await r.store.changes())[0]
    with pytest.raises(NeedsConfirm):
        await r.store.undo(last.id, "owner")
    await r.store.undo(last.id, "owner", confirm=True)
    assert dict(r.settings.worker_personas) == {role: 1}
    # a recorded value that may not stand now is refused, not restored
    mixed = {"m": ["recall_deep", "web_search"]}
    async with db.session() as session:
        session.add(AutonomySettingLog(agent_id=agent_id, key=SETS, old_value=mixed, new_value=None, actor="owner"))
        await session.commit()
    with pytest.raises(AutonomyRefused) as refused:
        await r.store.undo((await r.store.changes())[0].id, "owner", confirm=True)
    assert refused.value.status == 400 and dict(r.settings.worker_tool_sets) == DEFAULT_SETS


async def test_undo_covers_a_limit_a_tool_and_an_entry_about_asking(rig):  # noqa: F811
    r = await rig()
    host = r.settings.max_turns
    await r.store.set_limit("max_turns", host + 1, "owner")
    await r.store.undo((await r.store.changes())[0].id, "owner")
    assert r.settings.max_turns == host and "max_turns" not in r.store.owner
    await r.store.set_tool("web_search", "denied", "owner")
    await r.store.undo((await r.store.changes())[0].id, "owner")
    assert r.store.tools == {}
    await r.store.set_entry("owner_sends_mode", "on", "owner", confirm=True)
    await r.store.set_entry("owner_sends_mode", "off", "owner")
    off = (await r.store.changes())[0]
    with pytest.raises(NeedsConfirm):
        await r.store.undo(off.id, "owner")


@pytest.mark.parametrize("what", ["limit", "limit_back", "tool", "tool_back", "entry", "entry_back"])
async def test_a_change_made_while_an_undo_is_on_its_way_is_kept(rig, monkeypatch, what):  # noqa: F811
    """The undo read its change as the newest; another change lands before its write."""
    r = await rig()
    host = r.settings.max_turns
    kind = what.removesuffix("_back")
    steps = {
        "limit": [lambda n: r.store.set_limit("max_turns", host + n, "owner")],
        "tool": [lambda n: r.store.set_tool("web_search", "denied" if n % 2 else "allowed", "owner")],
        "entry": [lambda n: r.store.set_entry(MODELS, [HAIKU] if n % 2 else ["claude-opus-5-5"], "owner")],
    }[kind]
    for n in range(1, 2 if what.endswith("_back") else 3):
        await steps[0](n)
    change = (await r.store.changes())[0]
    real = r.store.last_changes

    async def then_another(keys):
        found = await real(keys)
        await steps[0](4 if what.endswith("_back") else 5)
        return found

    monkeypatch.setattr(r.store, "last_changes", then_another)
    with pytest.raises(AutonomyRefused, match="has changed since") as refused:
        await r.store.undo(change.id, "owner", confirm=True)
    assert refused.value.status == 409
    newest = (await r.store.changes())[0]
    assert newest.id != change.id  # the other change is the last word


async def test_another_agents_change_is_not_there(rig, db):  # noqa: F811
    from nous.config import Settings

    r = await rig()
    await r.store.set_entry(MODE, "on", "owner")
    change = (await r.store.changes())[0]
    other = AutonomyStore(
        db, Settings(_env_file=None, agent_id=f"other-{uuid.uuid4().hex}", autonomy_settings_enabled=True)
    )
    await other.load()
    with pytest.raises(AutonomyRefused) as refused:
        await other.undo(change.id, "owner")
    assert refused.value.status == 404


# ---- the routes -------------------------------------------------------------------------------------------------


async def _get(r, path):
    answer = await _send(r.app, "GET", path, headers=OWNER)
    return answer.json()


async def test_the_team_is_on_its_own_card_and_its_own_list_of_changes(rig):  # noqa: F811
    r = await rig()
    await r.store.set_entry(MODE, "on", "owner")
    await r.store.set_entry("request_checks_mode", "on", "owner")
    asking = {entry.key for entry in ENTRIES if entry.card == ASKING}
    assert {row["key"] for row in (await _get(r, "/autonomy/entries"))["entries"]} == asking
    team_keys = [MODE, MODELS, SETS, ROLES, TYPES, *TEAMS]
    assert [row["key"] for row in (await _get(r, "/autonomy/team"))["entries"]] == team_keys
    assert [c["key"] for c in (await _get(r, "/autonomy/log?kind=team"))["changes"]] == [MODE]
    assert [c["key"] for c in (await _get(r, "/autonomy/log?kind=tools"))["changes"]] == ["request_checks_mode"]
    assert (await _get(r, "/autonomy/log?kind=limits"))["changes"] == []


async def test_what_the_team_tab_offers(rig, skill):  # noqa: F811
    r = await rig(NOUS_BACKGROUND_MODEL="claude-sonnet-5-5", model="claude-opus-5-5")
    reader, critic = await skill(), await skill("Snow critic")
    await skill("Learned", tags=["auto:learned"])
    await r.store.set_entry(ROLES, {str(reader.id): 1, str(critic.id): 1}, "owner", confirm=True)
    await skill.edit(reader)
    await skill.heart.retire_procedure(critic.id)
    body = await _get(r, "/autonomy/team")
    assert body["hardening"] is r.settings.subtask_hardening_enabled
    assert [(m["id"], m["configured"]) for m in body["models"]][:2] == [
        ("claude-sonnet-5-5", True),
        ("claude-opus-5-5", True),
    ]
    tools = {tool["name"]: tool for tool in body["tools"]}
    assert tools["recall_deep"] == {
        "name": "recall_deep",
        "label": "Read memory",
        "reads_private": True,
        "sends_out": False,
        "member": True,
        "sandbox": False,
    }
    assert (tools["box_run"]["member"], tools["box_run"]["sandbox"], tools["db_query"]["member"]) == (True, True, False)
    assert body["builtin_types"] == BUILTIN_TYPES
    assert "bash" not in tools and "spawn_task" not in tools and "submit_final_report" not in tools
    rows = {row["name"]: row for row in body["roles"]}
    assert set(rows) == {"Snow reader", "Snow critic"}
    assert (rows["Snow reader"]["version"], rows["Snow reader"]["approved_version"]) == (2, 1)
    assert rows["Snow reader"]["problem"] is None and rows["Snow critic"]["problem"] == "is not active"


async def test_a_role_whose_approved_version_cannot_be_used_says_so(rig, skill):  # noqa: F811
    r = await rig()
    row = await skill()
    await r.store.set_entry(ROLES, {str(row.id): 1}, "owner", confirm=True)
    r.settings._worker_personas = {str(row.id): 9}
    [role] = (await _get(r, "/autonomy/team"))["roles"]
    assert role["problem"] == "has no version 9"


async def test_the_text_of_the_approved_and_the_current_version(rig, skill):  # noqa: F811
    r = await rig()
    row = await skill()
    path = f"/autonomy/team/roles/{row.id}"
    before = await _get(r, path)
    assert before["approved_version"] is before["approved_text"] is None and "First text." in before["text"]
    await r.store.set_entry(ROLES, {str(row.id): 1}, "owner", confirm=True)
    await skill.edit(row)
    after = await _get(r, path)
    assert (after["version"], after["approved_version"]) == (2, 1)
    assert "Second text." in after["text"] and "First text." in after["approved_text"]
    for missing in (uuid.uuid4(), "x"):
        answer = await _send(r.app, "GET", f"/autonomy/team/roles/{missing}", headers=OWNER)
        assert answer.status_code == 404


async def test_the_undo_route(rig, skill):  # noqa: F811
    r = await rig()
    await r.store.set_entry(MODE, "on", "owner")
    change = (await _get(r, "/autonomy/log?kind=team"))["changes"][0]
    done = await _send(r.app, "POST", f"/autonomy/log/{change['id']}/undo", headers=OWNER, json={})
    assert (done.status_code, done.json()) == (200, {"enabled": True, "changed": True})
    assert r.settings.worker_options_mode == "off"
    for number in ("0", "x", "9" * 30, str(change["id"] + 10**9)):
        answer = await _send(r.app, "POST", f"/autonomy/log/{number}/undo", headers=OWNER, json={})
        assert answer.status_code == 404, number
    await r.store.set_entry(ROLES, {str((await skill()).id): 1}, "owner", confirm=True)
    await r.store.clear_entry(ROLES, "owner")
    change = (await _get(r, "/autonomy/log?kind=team"))["changes"][0]
    asked = await _send(r.app, "POST", f"/autonomy/log/{change['id']}/undo", headers=OWNER, json={})
    assert asked.status_code == 409 and asked.json()["needs_confirm"] is True
    done = await _send(r.app, "POST", f"/autonomy/log/{change['id']}/undo", headers=OWNER, json={"confirm": True})
    assert done.status_code == 200


async def test_while_the_saved_settings_could_not_be_read_nothing_is_listed_or_undone(rig):  # noqa: F811
    r = await rig()
    r.store.loaded = False
    body = await _get(r, "/autonomy/team")
    assert body["loaded"] is False and body["message"] and "entries" not in body
    answer = await _send(r.app, "POST", "/autonomy/log/1/undo", headers=OWNER, json={})
    assert answer.status_code == 503


async def test_each_shape_has_exactly_the_fields_the_screen_reads(rig, skill):  # noqa: F811
    source = (ROOT / "dashboard-app/src/lib/team_settings.ts").read_text(encoding="utf-8")
    shared = (ROOT / "dashboard-app/src/lib/autonomy_settings.ts").read_text(encoding="utf-8")

    def fields(name: str, text: str = source) -> set[str]:
        body = re.search(rf"export interface {name} \{{(.*?)\n?\}}", text, re.S).group(1)
        body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
        return set(re.findall(r"(?:^|[;\n]|\s)\s*(\w+)\??:", body))

    r = await rig()
    row = await skill()
    await r.store.set_entry(MODE, "on", "owner")
    body = await _get(r, "/autonomy/team")
    assert set(body) | {"message"} == fields("TeamAnswer")
    for entry in body["entries"]:
        assert set(entry) | {"models_page"} == fields("EntryRow", shared)  # sent only for a row the Models page owns
    assert set(body["models"][0]) == fields("ModelRow")
    assert set(body["tools"][0]) == fields("ToolChoice")
    assert set(body["roles"][0]) == fields("RoleRow")
    assert set(await _get(r, f"/autonomy/team/roles/{row.id}")) == fields("RoleText")
    change = (await _get(r, "/autonomy/log?kind=team"))["changes"][0]
    assert set(change) == fields("Change", shared)
    done = await _send(r.app, "POST", f"/autonomy/log/{change['id']}/undo", headers=OWNER, json={})
    assert set(done.json()) == fields("Undone")


def test_only_entry_kinds_the_screen_knows():
    assert entry_by_key(MODELS).kind == "choice" and entry_by_key(SETS).kind == "sets"
    assert entry_by_key(ROLES).kind == "roles" and entry_by_key(MODE).kind == "switch"
