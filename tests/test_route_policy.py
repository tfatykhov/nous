"""Every route of the app declares the check it applies, and each declared check is the one the route applies.

No database: the app is built by ``main.build_app`` with its components, the MCP server and the Telegram sender
replaced by stand-ins. Its lifespan runs only in the test that checks it adds no route; elsewhere it never runs, so no
handler reaches a component. A route group behind a setting
is in the app only when the setting is on: this fixture turns on ``mcp_enabled`` (the ``/mcp`` mount),
``mcp_client_enabled`` (the ``/integrations/mcp`` routes) and ``a2ui_enabled`` (the ``/a2ui`` routes, the companion
devices' among them). The ``/dashboard/v2`` mount and its redirects exist only when the dashboard build does, so the
test allows them and does not require them.
"""

from __future__ import annotations

import hashlib
import re

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount, Route

from nous import main as M
from nous.api.companion_assets import OverlayStaticFiles
from nous.api.companion_devices import NOT_VALID
from nous.config import Settings

OWNER_VALUE = "owner-only-test-value"
PROXY_VALUE = "proxy-only-test-value"
MCP_VALUE = "mcp-only-test-value"
OWNER_DIGEST = hashlib.sha256(OWNER_VALUE.encode()).hexdigest()
PROXY_DIGEST = hashlib.sha256(PROXY_VALUE.encode()).hexdigest()
MCP_DIGEST = hashlib.sha256(MCP_VALUE.encode()).hexdigest()

# The names of the checks.
OWNER = "owner"  # OwnerGuard.route: the owner's or the proxy's secret
CHAT = "chat"  # OwnerGuard.chat_route: the owner's or the proxy's secret, or the token of a phone the owner allowed
ENTRY = "entry"  # EntryGate.route: the entry gate, under NOUS_OWNER_ENTRY_MODE
OWNER_SECRET = "owner secret"  # the route's own check of the owner's secret
PROXY_SECRET = "proxy secret"  # the route's own check of the proxy's secret
# CompanionProof.needed, under companion_proof_required: the owner's or the proxy's secret, or a paired phone's token
COMPANION_PROOF = "companion proof"
PAIRING_CODE = "a pairing code, valid once, under the redeem limiter"  # nous/api/companion_devices.py
DEVICE_TOKEN = "the calling device's own token"  # nous/api/companion_devices.py
PEER = "peer credential or one-use invitation"
RULES = {PEER, OWNER, CHAT, ENTRY, OWNER_SECRET, PROXY_SECRET, COMPANION_PROOF, PAIRING_CODE, DEVICE_TOKEN}
# The rules the behavioural test checks by sending a call that carries neither secret and expecting 403.
RULES_CHECKED_BY_A_403 = {PEER, OWNER, CHAT, ENTRY, OWNER_SECRET, PROXY_SECRET, DEVICE_TOKEN, COMPANION_PROOF}

# Every route not listed in READS, by (method, path), mapped to the name of the check it applies.
ROUTE_RULE: dict[tuple[str, str], str] = {
    # Chat
    ("POST", "/chat"): ENTRY,
    ("POST", "/chat/stream"): ENTRY,
    ("DELETE", "/chat/{session_id}"): ENTRY,
    # Decisions, memory, identity
    ("POST", "/decisions/{id}/review"): OWNER,
    ("POST", "/facts/{fact_id}/core"): OWNER,
    ("DELETE", "/profile-card/entries/{entry_id}"): OWNER,
    ("POST", "/profile-card/rebuild"): OWNER,
    ("POST", "/entity-profiles/rebuild"): OWNER,
    ("DELETE", "/entity-profiles/{key}"): OWNER,
    ("POST", "/entity-profiles/{key}/restore"): OWNER,
    ("POST", "/entity-profiles/{key}/not-entity"): OWNER,
    ("DELETE", "/entity-profiles/{key}/not-entity"): OWNER,
    ("DELETE", "/entity-profiles/{key}/lines/{line_id}"): OWNER,
    ("POST", "/entity-profiles/{key}/lines/{line_id}/restore"): OWNER,
    ("PUT", "/facts/{fact_id}"): OWNER,
    ("DELETE", "/facts/{fact_id}"): OWNER,
    ("PUT", "/censors/{id}"): OWNER,
    ("PUT", "/identity/{section}"): OWNER,
    ("POST", "/reinitiate"): OWNER,
    # Subtasks and schedules
    ("DELETE", "/subtasks/{id}"): OWNER,
    ("POST", "/schedules"): OWNER,
    ("DELETE", "/schedules/{id}"): OWNER,
    ("POST", "/schedules/{id}/run"): OWNER,
    # Companion
    ("GET", "/a2ui/stream"): COMPANION_PROOF,
    ("GET", "/a2ui/pages/{surface_id}/{version:int}/shell"): COMPANION_PROOF,
    ("GET", "/a2ui/pages/{surface_id}/{version:int}"): COMPANION_PROOF,
    ("GET", "/a2ui/surfaces/{surface_id}"): COMPANION_PROOF,
    ("GET", "/a2ui/surfaces"): COMPANION_PROOF,
    ("GET", "/companion/previews/{key}"): COMPANION_PROOF,
    ("POST", "/a2ui/action"): COMPANION_PROOF,
    ("POST", "/a2ui/call"): COMPANION_PROOF,
    ("GET", "/a2ui/push/installations"): OWNER,
    ("POST", "/a2ui/push/test"): COMPANION_PROOF,
    ("DELETE", "/a2ui/push/tokens/{installation_id}"): COMPANION_PROOF,
    ("PUT", "/a2ui/push/tokens"): COMPANION_PROOF,
    ("POST", "/a2ui/devices/pairings"): OWNER,
    ("GET", "/a2ui/devices"): OWNER,
    ("DELETE", "/a2ui/devices/{id}"): OWNER,
    ("PUT", "/a2ui/devices/{id}/chat"): OWNER,  # the owner or the proxy only: a device token never sets it
    ("POST", "/a2ui/devices/redeem"): PAIRING_CODE,
    ("POST", "/a2ui/devices/unpair"): DEVICE_TOKEN,
    # Heartbeat, undo and sleep
    ("POST", "/heartbeat/trigger"): OWNER,
    ("PUT", "/heartbeat/config"): OWNER,
    ("POST", "/undo/snapshots/{id}/restore"): OWNER,
    ("POST", "/heartbeat/findings/{fingerprint}/acknowledge"): OWNER,
    ("POST", "/heartbeat/findings/{fingerprint}/resolve"): OWNER,
    ("POST", "/heartbeat/findings/{fingerprint}/dismiss"): OWNER,
    ("PUT", "/heartbeat/escalation-policy"): OWNER,
    ("POST", "/heartbeat/tune"): OWNER,
    ("POST", "/heartbeat/check/{name}/trigger"): OWNER,
    ("POST", "/heartbeat/check/{name}/reset"): OWNER,
    ("POST", "/heartbeat/checks/dynamic/{name}/trigger"): OWNER,
    ("PATCH", "/heartbeat/checks/dynamic/{name}"): OWNER,
    ("DELETE", "/heartbeat/checks/dynamic/{name}"): OWNER,
    ("POST", "/heartbeat/checks/dynamic"): OWNER,
    ("POST", "/sleep/trigger"): OWNER,
    # Admin and rubric
    ("POST", "/admin/search-weights"): OWNER,
    ("POST", "/admin/said-date"): OWNER,
    ("POST", "/rubric/propose-dimension"): OWNER,
    ("POST", "/rubric/proposals/{id}/approve"): OWNER,
    ("POST", "/rubric/rollback"): OWNER,
    ("POST", "/rubric/evolve"): OWNER,
    # Dashboard
    ("POST", "/dashboard/memory-write-health/acknowledge"): OWNER,
    ("GET", "/dashboard/about"): OWNER,
    # The stored prompt, response, message and tool-result reads
    ("GET", "/dashboard/work/sessions"): OWNER,
    ("GET", "/dashboard/work/sessions/{session_id}"): OWNER,
    ("GET", "/dashboard/work/calls/{call_id}/result"): OWNER,
    ("GET", "/dashboard/model-calls/{call_id}/blocks/{part}/{ord}"): OWNER,
    ("GET", "/dashboard/retrieval/{entry_id}/sent"): OWNER,
    ("GET", "/dashboard/night-questions"): OWNER,
    ("GET", "/dashboard/execution/{entry_id}"): OWNER,
    # F118: the outside judge's numbers, with the judge's sentence on each disagreement
    ("GET", "/dashboard/outside-judge"): OWNER,
    ("GET", "/context/log/{id}/payload"): OWNER,
    ("GET", "/context/log/{id}/sections"): OWNER,
    # Intentions and commitments
    ("POST", "/intentions/proposals/{id}/decide"): OWNER,
    ("POST", "/intentions/questions/answer"): OWNER,
    ("POST", "/intentions/questions/{id}/answer"): OWNER,
    ("POST", "/intentions/{root_id}/cancel"): OWNER,
    ("POST", "/commitments/{short_id}/{verb}"): OWNER_SECRET,
    # F127: the owner's chat (always mounted; with the switch off they answer that it is off)
    ("GET", "/updates"): CHAT,
    ("GET", "/updates/{id}"): CHAT,
    ("POST", "/updates/read"): CHAT,
    ("GET", "/conversation/files/{id}"): CHAT,
    ("GET", "/conversation/views/{run_id}/{n}"): CHAT,
    ("GET", "/companion/previews/picture-{key}"): CHAT,
    ("GET", "/conversation/earlier"): CHAT,
    ("GET", "/conversation/days"): CHAT,
    ("GET", "/conversation/messages"): CHAT,
    ("POST", "/conversation/files"): CHAT,
    ("POST", "/conversation/search"): CHAT,
    ("POST", "/conversation/messages"): CHAT,
    ("GET", "/conversation/messages/{id}/page-answer"): CHAT,
    ("POST", "/conversation/messages/{id}/stop"): CHAT,
    ("POST", "/conversation/new"): CHAT,
    ("GET", "/conversation/voice"): CHAT,
    ("POST", "/conversation/voice"): CHAT,
    ("GET", "/conversation/voice/{reply_id:int}/pieces"): CHAT,
    ("PATCH", "/settings/read-aloud"): OWNER,
    # Goals (always mounted; with NOUS_GOALS_ENABLED off they answer that goals are off)
    ("GET", "/goals"): OWNER,
    ("GET", "/goals/options"): OWNER,
    ("GET", "/goals/prompt"): OWNER,
    ("PUT", "/goals/prompt"): OWNER,
    ("DELETE", "/goals/prompt"): OWNER,
    ("GET", "/goals/{ref}"): OWNER,
    ("POST", "/goals"): OWNER,
    ("POST", "/goals/telegram-choice"): OWNER,
    ("POST", "/goals/telegram-intake"): OWNER,
    ("POST", "/goals/{ref}/approve"): OWNER,
    ("POST", "/goals/{ref}/pause"): OWNER,
    ("POST", "/goals/{ref}/resume"): OWNER,
    ("POST", "/goals/{ref}/confirm-done"): OWNER,
    ("POST", "/goals/{ref}/finish"): OWNER,
    ("POST", "/goals/{ref}/stop"): OWNER,
    ("POST", "/goals/{ref}/cancel"): OWNER,
    ("POST", "/goals/{ref}/run-now"): OWNER,
    ("POST", "/goals/{ref}/budget"): OWNER,
    ("POST", "/goals/{ref}/deadline"): OWNER,
    ("POST", "/goals/{ref}/note"): OWNER,
    # F115 per-goal tools (the read included)
    ("GET", "/goals/{ref}/tools"): OWNER,
    ("PUT", "/goals/{ref}/tools/{tool}"): OWNER,
    ("DELETE", "/goals/{ref}/tools/{tool}"): OWNER,
    # F125: what a goal has of the sandbox
    ("PUT", "/goals/{ref}/sandbox"): OWNER,
    # F114: the files the owner attaches to a goal
    ("POST", "/goals/{ref}/attachments"): OWNER,
    ("DELETE", "/goals/{ref}/attachments/{file}"): OWNER,
    # What a goal's session is doing now (with its flag off the route answers that the panel is off)
    ("GET", "/goals/{ref}/activity"): OWNER,
    ("GET", "/goals/{ref}/team"): OWNER,
    ("GET", "/teams"): OWNER,
    # A goal that may run any command: the banner's read, the change that allows it and the return to contained
    ("GET", "/goals/commands"): OWNER,
    ("POST", "/goals/{ref}/commands"): OWNER,
    ("POST", "/goals/{ref}/contained"): OWNER,
    # Goal pacing: the owner changes a goal's session settings (with the flag off the store refuses)
    ("POST", "/goals/{ref}/sessions"): OWNER,
    # The team review: the owner's restart of a held cycle's fixing
    ("POST", "/goals/{ref}/review/restart"): OWNER,
    # F115 autonomy settings: the limits, the record of changes and the tools (reads included)
    ("GET", "/commitments/status"): OWNER,
    ("GET", "/autonomy/limits"): OWNER,
    ("PUT", "/autonomy/limits/{key}"): OWNER,
    ("DELETE", "/autonomy/limits/{key}"): OWNER,
    ("GET", "/autonomy/entries"): OWNER,
    ("PUT", "/autonomy/entries/{key}"): OWNER,
    ("DELETE", "/autonomy/entries/{key}"): OWNER,
    ("GET", "/autonomy/team"): OWNER,
    ("GET", "/autonomy/team/roles/{id}"): OWNER,
    ("GET", "/autonomy/sandbox"): OWNER,
    ("GET", "/autonomy/log"): OWNER,
    ("POST", "/autonomy/log/{id}/undo"): OWNER,
    ("GET", "/autonomy/tools"): OWNER,
    ("PUT", "/autonomy/tools/{tool}"): OWNER,
    ("DELETE", "/autonomy/tools/{tool}"): OWNER,
    # Settings to UI: the settings the owner changes live (reads included)
    ("POST", "/peer/v1"): PEER,
    ("POST", "/autonomy/sharing"): OWNER,
    ("GET", "/autonomy/settings"): OWNER,
    ("PUT", "/autonomy/settings/{key}"): OWNER,
    ("DELETE", "/autonomy/settings/{key}"): OWNER,
    # F118 PR 3: the second judge's settings (reads included)
    ("GET", "/dashboard/outside-judge/second"): OWNER,
    ("PATCH", "/dashboard/outside-judge/second"): OWNER,
    ("PUT", "/dashboard/outside-judge/second/key"): OWNER,
    ("DELETE", "/dashboard/outside-judge/second/key"): OWNER,
    ("POST", "/dashboard/outside-judge/second/check"): OWNER,
    # F120: tool loading, watch only (the read included)
    ("GET", "/dashboard/tool-loading"): OWNER,
    ("PUT", "/dashboard/tool-loading"): OWNER,
    # Sandbox service definitions and their write-only credentials
    ("GET", "/settings/models"): OWNER,
    ("PUT", "/settings/models"): OWNER,
    ("GET", "/settings/models/chatgpt/helper.py"): OWNER,
    ("POST", "/settings/models/chatgpt"): OWNER,
    ("GET", "/settings/models/search"): OWNER,
    ("POST", "/settings/models/search"): OWNER,
    ("POST", "/settings/models/{name}/discover"): OWNER,
    ("GET", "/integrations/keys"): OWNER,
    ("POST", "/integrations/keys/{name}"): OWNER,
    ("PUT", "/integrations/keys/{name}"): OWNER,
    ("DELETE", "/integrations/keys/{name}"): OWNER,
    ("GET", "/integrations/services"): OWNER,
    ("PUT", "/integrations/services/{name}"): OWNER,
    ("DELETE", "/integrations/services/{name}"): OWNER,
    ("PUT", "/integrations/services/{name}/key"): OWNER,
    ("DELETE", "/integrations/services/{name}/key"): OWNER,
    # MCP client (mcp_client_enabled)
    ("GET", "/integrations/mcp/servers"): PROXY_SECRET,
    ("POST", "/integrations/mcp/servers"): PROXY_SECRET,
    ("POST", "/integrations/mcp/probe"): PROXY_SECRET,
    ("POST", "/integrations/mcp/servers/{name}/refresh"): PROXY_SECRET,
    ("PATCH", "/integrations/mcp/servers/{name}"): PROXY_SECRET,
    ("DELETE", "/integrations/mcp/servers/{name}"): PROXY_SECRET,
    ("POST", "/integrations/mcp/servers/{name}/sign-out"): PROXY_SECRET,
    ("POST", "/integrations/mcp/oauth/start"): PROXY_SECRET,
    ("GET", "/integrations/mcp/oauth/callback"): PROXY_SECRET,
    ("POST", "/integrations/mcp/oauth/complete"): PROXY_SECRET,
    ("GET", "/integrations/mcp/oauth/flows/{flow_id}"): PROXY_SECRET,
}

# GET routes that return data.
READS: set[str] = {
    "/status",
    "/decisions",
    "/decisions/unreviewed",
    "/decisions/{id}",
    "/episodes",
    "/profile/facts",
    "/profile-card",
    "/entity-profiles",
    "/entity-profiles/{key}",
    "/facts",
    "/chunks",
    "/censors",
    "/procedures",
    "/frames",
    "/calibration",
    "/identity",
    "/subtasks",
    "/subtasks/{id}",
    "/schedules",
    "/health",
    "/connect",
    "/a2ui/push/config",
    "/a2ui/catalog/{name}",
    "/events/stats",
    "/events/recent",
    "/events/trace/{trace_id}",
    "/events/recent-traces",
    "/events/modifications",
    "/heartbeat/status",
    "/undo/snapshots",
    "/heartbeat/findings",
    "/heartbeat/tuning-report",
    "/heartbeat/checks/dynamic",
    "/admin/search-weights",
    "/admin/said-date",
    "/rubric/proposals",
    "/rubric/history",
    "/rubric/signals",
    "/rubric",
    "/dashboard/graph",
    "/dashboard/graph/node/{node_id}",
    "/dashboard/calibration",
    "/dashboard/activity",
    "/dashboard/health",
    "/dashboard/rubric",
    "/dashboard/admission/rejected",
    "/dashboard/admission",
    "/dashboard/ledger",
    "/dashboard/heartbeat",
    "/dashboard/observability",
    "/dashboard/retrieval",
    "/dashboard/retrieval/{entry_id}",
    "/dashboard/cache",
    "/dashboard/work/patterns",
    "/dashboard/work/today",
    "/dashboard/model-calls",
    "/dashboard/model-calls/{call_id}",
    "/dashboard/dag",
    "/dashboard/execution",
    "/dashboard/harness",
    "/dashboard/intentions",
    "/dashboard/attention",
    "/dashboard/autonomy",
    "/dashboard/loop-numbers",
    "/dashboard/memory-write-health",
    "/dashboard/density",
    "/dashboard/consolidation/{cycle_id}",
    "/dashboard/consolidation",
    "/dashboard/subtasks",
    "/context/log",
    "/context/log/{id}",
    "/context/diff",
    "/behavior/snapshot/latest",
    "/behavior/trends",
    "/behavior/anomalies",
    "/behavior/drift-report",
    "/intentions/proposals",
    "/intentions",
    "/integrations/mcp/oauth/client-metadata.json",
}
# Redirects registered only when the dashboard build exists (static/dashboard-v2/dist).
BUILD_ONLY_READS = {"/dashboard", "/dashboard/", "/", "/companion", "/companion/", "/companion/a/{surface_id}"}
READS |= BUILD_ONLY_READS

# Mounts, by path: the check each applies. ``/dashboard/v2`` serves the dashboard build's static files.
MOUNT_RULE = {"/mcp": ENTRY, "/dashboard/v2": "static files"}
BUILD_ONLY_MOUNTS = {"/dashboard/v2"}


@pytest.fixture
def stand_ins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Components, the MCP server and the Telegram sender replaced, as in ``test_entry_gate_mcp``."""

    async def fake_create_components(settings):
        return {}

    async def fake_shutdown(components):
        return None

    def fake_create_mcp_server(**_kw):
        raise AssertionError("no request reaches the MCP server in these tests")

    monkeypatch.setattr(M, "create_components", fake_create_components)
    monkeypatch.setattr(M, "shutdown_components", fake_shutdown)
    monkeypatch.setattr(M, "start_event_loop_watchdog", lambda s: None)
    monkeypatch.setattr("nous.api.mcp.create_mcp_server", fake_create_mcp_server)
    monkeypatch.setattr(M, "_telegram_text_push", lambda settings, **kw: None)


def _app(tmp_path, *, digests: bool = True) -> Starlette:
    settings = Settings(
        _env_file=None,
        workspace_dir=str(tmp_path),
        owner_entry_mode="enforce",
        owner_route_secret_sha256=OWNER_DIGEST if digests else "",
        mcp_client_ui_secret_sha256=PROXY_DIGEST if digests else "",
        mcp_server_secret_sha256=MCP_DIGEST if digests else "",
        mcp_enabled=True,
        mcp_client_enabled=True,
        a2ui_enabled=True,
        companion_proof_required=True,
    )
    return M.build_app(settings)


def _rows(app: Starlette) -> list[tuple[str, str, Route]]:
    """Every (method, path, route) of the app's ``Route`` entries, HEAD left out (Starlette adds it to a GET)."""
    return [
        (method, route.path, route)
        for route in app.routes
        if type(route) is Route and route.methods is not None
        for method in sorted(route.methods - {"HEAD"})
    ]


def _mounts(app: Starlette) -> dict[str, Mount]:
    return {route.path: route for route in app.routes if type(route) is Mount}


def _declaration(method: str, path: str, route: Route) -> str:
    """What declares ``route`` in this file, read from the marker its builder sets: the entry to write."""
    if getattr(route.endpoint, "owner_guarded", False):
        return f'declare ("{method}", "{path}"): OWNER, in ROUTE_RULE (the route is built with OwnerGuard.route)'
    if getattr(route.endpoint, "chat_guarded", False):
        return f'declare ("{method}", "{path}"): CHAT, in ROUTE_RULE (the route is built with OwnerGuard.chat_route)'
    if getattr(route.endpoint, "entry_gated", False):
        return f'declare ("{method}", "{path}"): ENTRY, in ROUTE_RULE (the route is built with EntryGate.route)'
    if getattr(route.endpoint, "companion_proof", False):
        return f'declare ("{method}", "{path}"): COMPANION_PROOF, in ROUTE_RULE (built with CompanionProof.needed)'
    if method == "GET":
        return f'declare "{path}" in READS (a read with no check), or ("GET", "{path}"): <its check>, in ROUTE_RULE'
    return (
        f'build {method} {path} with OwnerGuard.route and declare ("{method}", "{path}"): OWNER, in ROUTE_RULE, or '
        f'declare ("{method}", "{path}"): <the check its handler applies>, naming a new kind of check in RULES '
        "with a test of it in this file"
    )


def _concrete(path: str) -> str:
    """The path with each ``{param}`` filled with a value that names nothing."""
    return re.sub(r"\{[^}]+\}", lambda m: "1" if m[0].endswith(":int}") else "x", path)


async def _send(app: Starlette, method: str, path: str, **kwargs: object) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://nous") as client:
        return await client.request(method, path, **kwargs)


def test_every_route_has_a_declared_rule(tmp_path, stand_ins) -> None:
    app = _app(tmp_path)
    for route in app.routes:
        assert type(route) in (Route, Mount), (
            f"{route!r}: a route type this test does not read; declare how it is checked"
        )
        if type(route) is Route:
            assert route.methods is not None, f"{route.path}: a route with no methods list; give it methods=[...]"
    mounts = _mounts(app)
    assert "/mcp" in mounts  # mcp_enabled is on here
    assert set(mounts) <= set(MOUNT_RULE), (
        f"declare the check each mount applies: {sorted(set(mounts) - set(MOUNT_RULE))}"
    )
    if "/dashboard/v2" in mounts:  # the dashboard build exists
        assert isinstance(mounts["/dashboard/v2"].app, OverlayStaticFiles), "/dashboard/v2 serves static files only"
    undeclared = [
        _declaration(method, path, route)
        for method, path, route in _rows(app)
        if method != "GET" and (method, path) not in ROUTE_RULE
    ]
    assert undeclared == [], "a route with no declared check, in tests/test_route_policy.py:\n" + "\n".join(undeclared)


def _table(app: Starlette) -> list[tuple[str, str, tuple[str, ...]]]:
    return [
        (type(route).__name__, getattr(route, "path", ""), tuple(sorted(getattr(route, "methods", None) or ())))
        for route in app.routes
    ]


async def test_the_lifespan_adds_no_route(tmp_path, stand_ins) -> None:
    """The other tests read the route table as built; a route the lifespan added would escape them."""
    app = _app(tmp_path)
    before = _table(app)
    async with app.router.lifespan_context(app):
        during = _table(app)
    assert during == before == _table(app)


def test_every_get_is_declared_a_read_or_has_a_rule(tmp_path, stand_ins) -> None:
    app = _app(tmp_path)
    problems = []
    for method, path, route in _rows(app):
        if method == "GET":
            declared = [path in READS, ("GET", path) in ROUTE_RULE].count(True)
            if declared == 0:
                problems.append(_declaration(method, path, route))
            elif declared == 2:
                problems.append(f"GET {path} is in READS and in ROUTE_RULE: keep one")
    assert problems == [], "declare each GET in tests/test_route_policy.py:\n" + "\n".join(problems)


def test_every_declared_rule_and_read_names_a_route(tmp_path, stand_ins) -> None:
    app = _app(tmp_path)
    rows = {(method, path) for method, path, _route in _rows(app)}
    assert set(ROUTE_RULE) - rows == set(), "ROUTE_RULE names a route the app does not have"
    assert {("GET", path) for path in READS - BUILD_ONLY_READS} - rows == set(), "READS names a GET the app lacks"
    assert set(MOUNT_RULE) - set(_mounts(app)) <= BUILD_ONLY_MOUNTS


def test_every_rule_is_one_this_file_names_and_tests() -> None:
    assert set(ROUTE_RULE.values()) <= RULES, "a new kind of check: name it in RULES and test it in this file"


async def test_the_redeem_route_refuses_a_call_without_a_valid_code(tmp_path, stand_ins) -> None:
    """The pairing code is the redeem route's check: with no pairing open, a well-formed body is refused as an invalid
    code, and a body that is not JSON before it is read. The device store is never reached (its database is a
    stand-in here, so reaching it would answer 500). The rule is declared for this route alone."""
    assert [key for key, rule in ROUTE_RULE.items() if rule == PAIRING_CODE] == [("POST", "/a2ui/devices/redeem")]
    app = _app(tmp_path)
    body = b'{"code": "ABCD-EFGH", "installation_id": "an-installation"}'
    no_code = await _send(
        app, "POST", "/a2ui/devices/redeem", content=body, headers={"content-type": "application/json"}
    )
    not_json = await _send(app, "POST", "/a2ui/devices/redeem", content=b"not json")
    with_owner = await _send(
        app,
        "POST",
        "/a2ui/devices/redeem",
        content=body,
        headers={"content-type": "application/json", "X-Nous-Owner-Secret": OWNER_VALUE},
    )
    assert (no_code.status_code, no_code.json()) == (404, NOT_VALID)
    assert not_json.status_code == 415
    assert (with_owner.status_code, with_owner.json()) == (404, NOT_VALID)  # a secret is not a code


async def test_the_unpair_route_takes_only_a_device_token(tmp_path, stand_ins) -> None:
    """The device's own token is the unpair route's check: neither the owner's nor the proxy's secret stands in. The
    rule is declared for this route alone."""
    assert [key for key, rule in ROUTE_RULE.items() if rule == DEVICE_TOKEN] == [("POST", "/a2ui/devices/unpair")]
    app = _app(tmp_path)
    answers = [
        (await _send(app, "POST", "/a2ui/devices/unpair", content=b"{}", headers=headers)).status_code
        for headers in (
            {"content-type": "application/json"},
            {"content-type": "application/json", "X-Nous-Owner-Secret": OWNER_VALUE},
            {"content-type": "application/json", "X-Nous-Proxy-Secret": PROXY_VALUE},
        )
    ]
    assert answers == [403, 403, 403]


def test_each_declared_rule_is_the_marker_the_route_carries(tmp_path, stand_ins) -> None:
    app = _app(tmp_path)
    wrong = []
    for method, path, route in _rows(app):
        rule = ROUTE_RULE.get((method, path))
        guarded = getattr(route.endpoint, "owner_guarded", False)
        gated = getattr(route.endpoint, "entry_gated", False)
        chat = getattr(route.endpoint, "chat_guarded", False)
        proven = getattr(route.endpoint, "companion_proof", False)
        marks = {OWNER: guarded, ENTRY: gated, CHAT: chat, COMPANION_PROOF: proven}
        if any(mark is not (rule == name) for name, mark in marks.items()):
            found = (
                f"{method} {path}: declared {rule!r}, owner_guarded is {guarded}, entry_gated is {gated}, "
                f"chat_guarded is {chat}, companion_proof is {proven}"
            )
            if guarded or gated or chat or proven:
                in_reads = method == "GET" and path in READS
                fix = _declaration(method, path, route) + (", and take it out of READS" if in_reads else "")
            else:
                fix = "build it with the check declared, or declare the check its handler applies"
            wrong.append(f"{found}: {fix}")
    assert wrong == [], "\n".join(wrong)
    assert getattr(_mounts(app)["/mcp"].app, "entry_gated", False) is True


async def test_each_route_whose_rule_is_checked_by_a_403_answers_403_to_a_call_carrying_neither_secret(
    tmp_path, stand_ins
) -> None:
    """Behavioural: the call carries neither secret and a body that is not JSON. A marker set by hand cannot pass
    this; the per-verb and per-function checks of the card calls are tested where they live."""
    app = _app(tmp_path)
    statuses = {}
    for method, path, _route in _rows(app):
        if ROUTE_RULE.get((method, path)) in RULES_CHECKED_BY_A_403:
            response = await _send(app, method, _concrete(path), content=b"not json")
            statuses[(method, path)] = response.status_code
    mcp = await _send(app, "POST", "/mcp/", content=b"not json")
    assert {key: status for key, status in statuses.items() if status != 403} == {}
    assert mcp.status_code == 403
    assert len(statuses) == sum(1 for rule in ROUTE_RULE.values() if rule in RULES_CHECKED_BY_A_403)


async def test_with_neither_digest_set_every_owner_route_refuses_even_with_a_header(tmp_path, stand_ins) -> None:
    app = _app(tmp_path, digests=False)
    owner_rows = [
        (method, path) for method, path, _route in _rows(app) if ROUTE_RULE.get((method, path)) in (OWNER, CHAT)
    ]
    assert owner_rows
    answers = {}
    for method, path in owner_rows:
        for name, headers in (
            ("owner", {"X-Nous-Owner-Secret": OWNER_VALUE}),
            ("proxy", {"X-Nous-Proxy-Secret": PROXY_VALUE, "content-type": "application/json"}),
        ):
            response = await _send(app, method, _concrete(path), content=b"{}", headers=headers)
            answers[(method, path, name)] = response.status_code
    assert {key: status for key, status in answers.items() if status != 403} == {}
