"""F092: ActionRouter — the server-side gate on renderer->agent actions.

Postgres-only: the allowlist check reads ``a2ui_surfaces.allowed_actions``
(``ARRAY(Text)``), which SQLite returns as a list of single characters, so a
403 here would prove nothing about the code. CI runs NOUS_TEST_DB=postgres.

The client is never trusted. Every test below is one link in that chain:
the allowlist, the nonce, the rate limit and the censor gate all live on the
server, and every rejection is AUDITED — a blocked action that left no trace
would be indistinguishable from one that was never attempted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text, update

from nous.a2ui.actions import OWNER_PROOF_TEXT, ActionRouter
from nous.a2ui.builders import action_review, approval_gate, heartbeat_findings
from nous.a2ui.builders.memory_write_health import ACK_ACTION
from nous.a2ui.service import SurfaceService
from nous.api.rest import create_app
from nous.audits import AUDIT_VERDICT_ACTION
from nous.storage.models import A2uiAction, A2uiSurface

pytestmark = pytest.mark.postgres_only

JSON = "application/json"

APPROVAL_PARAMS = {
    "title": "Cancel the running backfill?",
    "summary": "It has processed 40% of rows.",
    "risk": "Partial state; resumable from the watermark.",
    "options": [{"id": "cancel", "label": "Cancel"}, {"id": "let_it_run", "label": "Let it run"}],
}

FINDINGS_PARAMS = {
    "findings": [{"fingerprint": "fp-abc-123", "message": "Disk at 91%.", "urgency": "high"}]
}

TWO_FINDINGS_PARAMS = {
    "findings": [
        {"fingerprint": "fp-abc-123", "message": "Disk at 91%.", "urgency": "high"},
        {"fingerprint": "fp-def-456", "message": "Backup is 2 days old."},
    ]
}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeFindingStore:
    """The F034.1 finding lifecycle, reduced to what the handlers call."""

    def __init__(self, *, known: bool = True) -> None:
        self._known = known
        self.calls: list[tuple[str, str]] = []
        self.outcomes: list[tuple[str, Any]] = []

    def acknowledge(self, fingerprint: str) -> bool:
        self.calls.append(("acknowledge", fingerprint))
        return self._known

    def resolve(self, fingerprint: str) -> bool:
        self.calls.append(("resolve", fingerprint))
        return self._known

    def dismiss(self, fingerprint: str) -> bool:
        self.calls.append(("dismiss", fingerprint))
        return self._known

    def record_outcome(self, fingerprint: str, signal: Any) -> None:
        self.outcomes.append((fingerprint, signal))


class BlockingHeart:
    """A Heart whose censor check aborts everything it is shown."""

    def __init__(self) -> None:
        self.checked: list[str] = []

    async def check_censors(self, text: str, *, stops_only: bool) -> list[Any]:
        self.checked.append(text)
        return [
            SimpleNamespace(action="abort", reason="never cancel backfills", trigger_pattern="cancel")
        ]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def a2ui_agent_id() -> str:
    return f"test-a2ui-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def a2ui_settings(settings, a2ui_agent_id: str):
    return settings.model_copy(
        update={
            "agent_id": a2ui_agent_id,
            "telegram_bot_token": None,
            "telegram_chat_id": None,
        }
    )


@pytest.fixture
def finding_store() -> FakeFindingStore:
    return FakeFindingStore()


@pytest_asyncio.fixture
async def service(db, a2ui_settings, a2ui_agent_id: str):
    """A SurfaceService with NO heart, so pushes are never censor-blocked.

    The censor tests below attach a blocking heart to the ROUTER only —
    otherwise the fixture surface could never be created in the first place.
    """
    svc = SurfaceService(db, a2ui_settings)
    yield svc
    async with db.session() as session:
        await session.execute(delete(A2uiAction).where(A2uiAction.agent_id == a2ui_agent_id))
        await session.execute(delete(A2uiSurface).where(A2uiSurface.agent_id == a2ui_agent_id))
        await session.commit()


@pytest.fixture
def router(db, a2ui_settings, service: SurfaceService, finding_store: FakeFindingStore):
    return ActionRouter(
        db,
        a2ui_settings,
        service,
        heartbeat_runner=SimpleNamespace(finding_store=finding_store),
    )


async def _surface_row(db, surface_id: str) -> A2uiSurface:
    async with db.session() as session:
        row = await session.get(A2uiSurface, surface_id)
        assert row is not None
        return row


async def _audits(db, agent_id: str) -> list[A2uiAction]:
    async with db.session() as session:
        result = await session.execute(
            select(A2uiAction)
            .where(A2uiAction.agent_id == agent_id)
            .order_by(A2uiAction.created_at)
        )
        return list(result.scalars().all())


def _body(
    name: str,
    surface_id: str,
    *,
    nonce: str | None = None,
    nonce_in_context: bool = False,
    context: dict | None = None,
    source_component_id: str | None = None,
) -> dict:
    """A renderer->agent action payload, nonce on either accepted channel."""
    action: dict[str, Any] = {
        "name": name,
        "surfaceId": surface_id,
        "context": dict(context or {}),
    }
    if source_component_id is not None:
        # Top-level only — the wire shape. The renderer does NOT duplicate it
        # into context, and the audit must read it from the action object.
        action["sourceComponentId"] = source_component_id
    if nonce is not None:
        if nonce_in_context:
            action["context"]["surfaceNonce"] = nonce
        else:
            action["metadata"] = {"extensions": {"com_nous_nonce": nonce}}
    return {"version": "v1.0", "action": action}


# ---------------------------------------------------------------------------
# Request shape
# ---------------------------------------------------------------------------


async def test_non_json_content_type_is_refused(router: ActionRouter) -> None:
    """Content-Type is the CSRF control: no CORS middleware exists here, and

    a cross-origin simple request cannot set application/json without a
    preflight the browser will not make.
    """
    status, payload = await router.handle(
        _body("approval.choose", "whatever"), content_type="text/plain"
    )

    assert status == 415
    assert payload["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"


@pytest.mark.parametrize(
    ("content_type", "accepted"),
    [
        ("application/json", True),
        ("application/json; charset=utf-8", True),
        ("Application/JSON", True),
        ("text/plain; application/json", False),  # a type a page on another site can send with no preflight
        ("text/plain;application/json", False),
        ("application/json-patch+json", False),
        ("", False),
    ],
)
async def test_the_media_type_must_be_exactly_json(
    router: ActionRouter, service: SurfaceService, db, content_type: str, accepted: bool
) -> None:
    """On /a2ui/action and /a2ui/call alike: the media type before any parameter is exactly application/json."""
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(_body("approval.defer", surface_id, nonce=nonce), content_type=content_type)
    call_status, call_payload = await router.handle_call(
        {"callAgentFunction": {"surfaceId": surface_id, "functionCallId": "f1", "callFunction": {"call": "nope"}}},
        content_type=content_type,
    )

    if accepted:
        assert status == 200, payload
        assert call_status != 415, call_payload
    else:
        assert (status, payload["error"]["code"]) == (415, "UNSUPPORTED_MEDIA_TYPE")
        assert call_status == 415, call_payload


async def test_missing_action_fields_are_refused(router: ActionRouter) -> None:
    status, payload = await router.handle({"version": "v1.0", "action": {}}, content_type=JSON)

    assert status == 400
    assert payload["error"]["code"] == "VALIDATION_FAILED"


async def test_unknown_surface_is_not_found(router: ActionRouter) -> None:
    status, payload = await router.handle(
        _body("approval.choose", "nous:nope:nope:000000"), content_type=JSON
    )

    assert status == 404
    assert payload["error"]["code"] == "SURFACE_NOT_LIVE"


async def test_resolved_surface_rejects_further_actions(
    router: ActionRouter, service: SurfaceService, db
) -> None:
    """A card the user already answered cannot be answered twice — a stale

    browser tab replaying its last click must not re-run the handler.
    """
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce
    await service.resolve(surface_id)

    status, payload = await router.handle(
        _body("approval.choose", surface_id, nonce=nonce), content_type=JSON
    )

    assert status == 404
    assert payload["error"]["code"] == "SURFACE_NOT_LIVE"


# ---------------------------------------------------------------------------
# Allowlist + nonce
# ---------------------------------------------------------------------------


async def test_action_outside_the_surface_allowlist_is_rejected_and_audited(
    router: ActionRouter, service: SurfaceService, db, a2ui_agent_id: str
) -> None:
    """allowed_actions lives on the surface row, not in the request.

    A client that invents an action name gets 403 even if the name is a real
    registered handler — the surface decides what it offers.
    """
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body("heartbeat.dismiss", surface_id, nonce=nonce), content_type=JSON
    )

    assert status == 403
    assert payload["error"]["code"] == "ACTION_NOT_ALLOWED"

    audits = await _audits(db, a2ui_agent_id)
    assert [(a.action_name, a.status) for a in audits] == [("heartbeat.dismiss", "rejected")]
    assert "not offered" in audits[0].rejection_reason


@pytest.mark.parametrize("bad_nonce", [None, "stale-nonce"])
async def test_nonce_mismatch_is_rejected_and_audited(
    router: ActionRouter,
    service: SurfaceService,
    db,
    a2ui_agent_id: str,
    bad_nonce: str | None,
) -> None:
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))

    status, payload = await router.handle(
        _body("approval.choose", surface_id, nonce=bad_nonce), content_type=JSON
    )

    assert status == 403
    assert payload["error"]["code"] == "NONCE_MISMATCH"

    audits = await _audits(db, a2ui_agent_id)
    assert [a.status for a in audits] == ["rejected"]
    assert (await _surface_row(db, surface_id)).status == "live", "a rejection changes nothing"


@pytest.mark.parametrize("in_context", [False, True])
async def test_nonce_is_accepted_on_both_channels(
    router: ActionRouter, service: SurfaceService, db, in_context: bool
) -> None:
    """Two accepted carriers: action.metadata.extensions.com_nous_nonce (the

    Appendix A form our builders and renderer use) and context.surfaceNonce
    (the form the spec prose describes). Both must work or a spec-compliant
    renderer would be locked out.
    """
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body(
            "approval.choose",
            surface_id,
            nonce=nonce,
            nonce_in_context=in_context,
            context={"optionId": "cancel"},
        ),
        content_type=JSON,
        owner_verified=True,
    )

    assert status == 200, payload


# ---------------------------------------------------------------------------
# Rate limit
# ---------------------------------------------------------------------------


async def test_rate_limit_rejects_without_writing_audit_rows(
    db, a2ui_settings, service: SurfaceService, finding_store: FakeFindingStore, a2ui_agent_id: str
) -> None:
    """Server-side sliding window, keyed on agent_id — and 429s are NOT

    audited (codex P2): the limiter exists to bound what a hostile client
    can make the server persist, so it must gate every audit-writing path
    and itself write nothing.

    Uses heartbeat.acknowledge deliberately: the approval verbs RESOLVE the
    surface, so a second call would 404 on liveness before ever reaching the
    rate limiter and the test would pass for the wrong reason.
    """
    throttled = a2ui_settings.model_copy(update={"a2ui_action_rate_per_minute": 1})
    router = ActionRouter(
        db,
        throttled,
        service,
        heartbeat_runner=SimpleNamespace(finding_store=finding_store),
    )
    surface_id = await service.push_built(heartbeat_findings(FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce
    body = _body(
        "heartbeat.acknowledge", surface_id, nonce=nonce, context={"fingerprint": "fp-abc-123"}
    )

    first_status, _ = await router.handle(body, content_type=JSON)
    second_status, payload = await router.handle(body, content_type=JSON)

    assert first_status == 200
    assert second_status == 429
    assert payload["error"]["code"] == "RATE_LIMITED"

    statuses = [a.status for a in await _audits(db, a2ui_agent_id)]
    assert statuses == ["completed"]


# ---------------------------------------------------------------------------
# Censor gate
# ---------------------------------------------------------------------------


async def test_censor_abort_blocks_a_mutating_action(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str
) -> None:
    """A censor that fires on the surface prose stops the action.

    The match target is the surface title plus the action name and context —
    the risky text lives there, not in the opaque action token.
    """
    heart = BlockingHeart()
    router = ActionRouter(db, a2ui_settings, service, heart=heart)
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body("approval.choose", surface_id, nonce=nonce, context={"optionId": "cancel"}),
        content_type=JSON,
        owner_verified=True,
    )

    assert status == 403
    assert payload["error"]["code"] == "CENSORED"
    assert "never cancel backfills" in payload["error"]["message"]

    assert APPROVAL_PARAMS["title"] in heart.checked[0]
    assert (await _surface_row(db, surface_id)).status == "live"
    assert [a.status for a in await _audits(db, a2ui_agent_id)] == ["rejected"]


async def test_censor_gate_skips_non_mutating_actions(
    db, a2ui_settings, service: SurfaceService
) -> None:
    """approval.defer changes nothing, so it is not worth a censor round-trip

    (check_censors has side effects by design — it counts activations).
    """
    heart = BlockingHeart()
    router = ActionRouter(db, a2ui_settings, service, heart=heart)
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, _ = await router.handle(
        _body("approval.defer", surface_id, nonce=nonce), content_type=JSON
    )

    assert status == 200
    assert heart.checked == []


# ---------------------------------------------------------------------------
# Dispatch + audit
# ---------------------------------------------------------------------------


async def test_approval_choose_completes_patches_and_resolves(
    router: ActionRouter, service: SurfaceService, db, a2ui_agent_id: str
) -> None:
    """The full happy path, end to end: handler runs, the data model is

    patched, the surface tears down, and the audit row says 'completed'.
    """
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body(
            "approval.choose",
            surface_id,
            nonce=nonce,
            context={"optionId": "cancel"},
            source_component_id="opt_0",
        ),
        content_type=JSON,
        owner_verified=True,
    )

    assert status == 200
    assert payload == {"ok": True, "message": "chose cancel", "resolved": True}

    surface = await _surface_row(db, surface_id)
    assert surface.status == "resolved"
    assert surface.data_model["summary"] == "Decided: cancel."

    audits = await _audits(db, a2ui_agent_id)
    assert len(audits) == 1
    assert audits[0].action_name == "approval.choose"
    assert audits[0].status == "completed"
    assert audits[0].source_component_id == "opt_0"
    assert audits[0].completed_at is not None
    assert audits[0].rejection_reason is None


async def test_audit_records_the_actor(
    router: ActionRouter, service: SurfaceService, db, a2ui_agent_id: str
) -> None:
    """Who acted — never an implied human. The REST layer passes the

    oauth2-proxy identity header when fronted; unattributed otherwise, and
    an audit row must not claim consent the server cannot demonstrate.
    """
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    await router.handle(
        _body("approval.defer", surface_id, nonce=nonce),
        content_type=JSON,
        actor="tim@example.com",
    )

    assert [a.actor for a in await _audits(db, a2ui_agent_id)] == ["tim@example.com"]


async def test_actor_defaults_to_unattributed(
    router: ActionRouter, service: SurfaceService, db, a2ui_agent_id: str
) -> None:
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    await router.handle(_body("approval.defer", surface_id, nonce=nonce), content_type=JSON)

    assert [a.actor for a in await _audits(db, a2ui_agent_id)] == ["unattributed"]


async def test_heartbeat_verbs_delegate_to_the_finding_store(
    router: ActionRouter, service: SurfaceService, db, finding_store: FakeFindingStore
) -> None:
    surface_id = await service.push_built(heartbeat_findings(TWO_FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body(
            "heartbeat.resolve", surface_id, nonce=nonce, context={"fingerprint": "fp-abc-123"}
        ),
        content_type=JSON,
    )

    assert status == 200
    assert finding_store.calls == [("resolve", "fp-abc-123")]
    assert [fp for fp, _ in finding_store.outcomes] == ["fp-abc-123"]

    # The triage card stays live — the other findings still need answering.
    surface = await _surface_row(db, surface_id)
    assert surface.status == "live"
    assert surface.data_model["findings"]["fp-abc-123"] == "resolve"
    # Visible feedback: the card's status line and the response message both
    # say what happened, so a press never looks like a no-op.
    assert surface.data_model["status"]["fp-abc-123"].startswith("✓ Resolved")
    assert payload["message"].startswith("✓ Resolved")
    assert payload["resolved"] is False


async def _press(router: ActionRouter, surface_id: str, nonce: str, name: str, fingerprint: str | None = None):
    context = {"fingerprint": fingerprint} if fingerprint is not None else {}
    return await router.handle(_body(name, surface_id, nonce=nonce, context=context), content_type=JSON)


async def test_resolving_the_last_open_finding_closes_the_card(
    router: ActionRouter, service: SurfaceService, db
) -> None:
    """Tim, 2026-10-10: once every finding has a resolution the card closes."""
    surface_id = await service.push_built(heartbeat_findings(TWO_FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await _press(router, surface_id, nonce, "heartbeat.resolve", "fp-abc-123")
    assert status == 200 and payload["resolved"] is False
    assert (await _surface_row(db, surface_id)).status == "live"

    status, payload = await _press(router, surface_id, nonce, "heartbeat.resolve", "fp-def-456")
    assert status == 200
    assert payload["resolved"] is True
    assert payload["message"].startswith("✓ Resolved"), "the final press still confirms"
    surface = await _surface_row(db, surface_id)
    assert surface.status == "resolved"
    # The final patch landed before the resolve.
    assert surface.data_model["findings"] == {"fp-abc-123": "resolve", "fp-def-456": "resolve"}
    assert surface.data_model["status"]["fp-def-456"].startswith("✓ Resolved")


async def test_a_mix_of_resolve_and_dismiss_closes_the_card(
    router: ActionRouter, service: SurfaceService, db
) -> None:
    surface_id = await service.push_built(heartbeat_findings(TWO_FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    await _press(router, surface_id, nonce, "heartbeat.dismiss", "fp-abc-123")
    status, payload = await _press(router, surface_id, nonce, "heartbeat.resolve", "fp-def-456")

    assert status == 200 and payload["resolved"] is True
    assert (await _surface_row(db, surface_id)).status == "resolved"


async def test_an_acknowledged_finding_keeps_the_card_open(
    router: ActionRouter, service: SurfaceService, db
) -> None:
    """Acknowledge is not terminal: the item still waits for Resolve/Dismiss."""
    surface_id = await service.push_built(heartbeat_findings(TWO_FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    await _press(router, surface_id, nonce, "heartbeat.acknowledge", "fp-abc-123")
    status, payload = await _press(router, surface_id, nonce, "heartbeat.resolve", "fp-def-456")

    assert status == 200 and payload["resolved"] is False
    surface = await _surface_row(db, surface_id)
    assert surface.status == "live"
    assert surface.data_model["findings"] == {"fp-abc-123": "acknowledge", "fp-def-456": "resolve"}


@pytest.mark.parametrize("verb", ["resolve", "dismiss"])
async def test_a_single_finding_card_closes_on_a_terminal_verb(
    router: ActionRouter, service: SurfaceService, db, verb: str
) -> None:
    surface_id = await service.push_built(heartbeat_findings(FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await _press(router, surface_id, nonce, f"heartbeat.{verb}", "fp-abc-123")

    assert status == 200 and payload["resolved"] is True
    surface = await _surface_row(db, surface_id)
    assert surface.status == "resolved"
    assert surface.data_model["findings"] == {"fp-abc-123": verb}


async def test_a_single_finding_card_stays_open_on_acknowledge(
    router: ActionRouter, service: SurfaceService, db
) -> None:
    surface_id = await service.push_built(heartbeat_findings(FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await _press(router, surface_id, nonce, "heartbeat.acknowledge", "fp-abc-123")

    assert status == 200 and payload["resolved"] is False
    assert (await _surface_row(db, surface_id)).status == "live"


async def test_a_press_on_a_legacy_list_findings_map_does_not_close_or_crash(
    router: ActionRouter, service: SurfaceService, db
) -> None:
    """Codex P1 sweep-through: a malformed legacy card whose ``/findings`` is
    a list cannot be merged into a triage check; the press must not raise
    out of the handler, and the card is never closed on it."""
    surface_id = await service.push_built(heartbeat_findings(FINDINGS_PARAMS))
    async with db.session() as session:
        await session.execute(
            text(
                "UPDATE nous_system.a2ui_surfaces SET data_model = "
                "'{\"findings\": [\"fp-abc-123\"]}'::jsonb WHERE surface_id = :sid"
            ),
            {"sid": surface_id},
        )
        await session.commit()
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await _press(router, surface_id, nonce, "heartbeat.resolve", "fp-abc-123")

    assert status != 500, payload
    assert payload.get("resolved") is not True
    assert (await _surface_row(db, surface_id)).status == "live"


async def test_sweep_leaves_a_card_pushed_with_terminal_status_open(
    service: SurfaceService, db, a2ui_agent_id: str
) -> None:
    """Codex P1: a caller-supplied resolve/dismiss status is not a user
    answer, so the sweep must not auto-close the freshly pushed card."""
    surface_id = await service.push_built(
        heartbeat_findings(
            {
                "findings": [
                    {"fingerprint": "fp-abc-123", "status": "resolve"},
                    {"fingerprint": "fp-def-456", "status": "dismiss"},
                ]
            }
        )
    )

    await service.expire_sweep()

    surface = await _surface_row(db, surface_id)
    assert surface.status == "live"
    assert surface.data_model["findings"] == {"fp-abc-123": "open", "fp-def-456": "open"}
    assert await _audits(db, a2ui_agent_id) == []


async def test_sweep_closes_a_card_triaged_by_recorded_presses(
    router: ActionRouter, service: SurfaceService, db, a2ui_agent_id: str, monkeypatch
) -> None:
    """Every finding answered through the router, but the final press's
    resolve failed to deliver: the sweep closes the card."""
    surface_id = await service.push_built(heartbeat_findings(TWO_FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce
    await _press(router, surface_id, nonce, "heartbeat.dismiss", "fp-abc-123")

    async def undelivered(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("delivery failed")

    monkeypatch.setattr(service, "resolve", undelivered)
    status, payload = await _press(router, surface_id, nonce, "heartbeat.resolve", "fp-def-456")
    monkeypatch.undo()
    assert status == 200 and payload["resolved"] is False
    assert (await _surface_row(db, surface_id)).status == "live"

    await service.expire_sweep()

    assert (await _surface_row(db, surface_id)).status == "resolved"
    audits = await _audits(db, a2ui_agent_id)
    assert [(a.action_name, a.status) for a in audits] == [
        ("heartbeat.dismiss", "completed"),
        ("heartbeat.resolve", "completed"),
        ("auto_closed", "completed"),
    ]


async def test_close_card_resolves_without_touching_the_finding_store(
    router: ActionRouter,
    service: SurfaceService,
    db,
    finding_store: FakeFindingStore,
    a2ui_agent_id: str,
) -> None:
    surface_id = await service.push_built(heartbeat_findings(TWO_FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce
    await _press(router, surface_id, nonce, "heartbeat.acknowledge", "fp-abc-123")
    finding_store.calls.clear()

    status, payload = await _press(router, surface_id, nonce, "heartbeat.close_card")

    assert status == 200 and payload["resolved"] is True
    assert finding_store.calls == []
    assert finding_store.outcomes == []
    surface = await _surface_row(db, surface_id)
    assert surface.status == "resolved"
    assert surface.data_model["findings"] == {"fp-abc-123": "acknowledge", "fp-def-456": "open"}
    audits = await _audits(db, a2ui_agent_id)
    assert (audits[-1].action_name, audits[-1].status) == ("heartbeat.close_card", "completed")


async def test_unknown_fingerprint_fails_the_action_and_audits_it(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str
) -> None:
    """A finding that no longer exists is a failed action, not a silent 200.

    The user pressed Resolve and nothing was resolved; they have to be told.
    """
    router = ActionRouter(
        db,
        a2ui_settings,
        service,
        heartbeat_runner=SimpleNamespace(finding_store=FakeFindingStore(known=False)),
    )
    surface_id = await service.push_built(heartbeat_findings(FINDINGS_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    # Layer 1 (codex P1): a fingerprint this surface never rendered is
    # refused before the global store is touched — one surface's nonce must
    # not triage arbitrary findings.
    status, payload = await router.handle(
        _body("heartbeat.resolve", surface_id, nonce=nonce, context={"fingerprint": "ghost"}),
        content_type=JSON,
    )
    assert status == 422
    assert payload["error"]["code"] == "ACTION_FAILED"
    assert "not on this surface" in payload["error"]["message"]

    # Layer 2: a fingerprint the surface DID render but the store no longer
    # knows (restart, pruned) fails loudly too.
    status, payload = await router.handle(
        _body(
            "heartbeat.resolve", surface_id, nonce=nonce, context={"fingerprint": "fp-abc-123"}
        ),
        content_type=JSON,
    )
    assert status == 422
    assert "no longer tracked" in payload["error"]["message"]

    audits = await _audits(db, a2ui_agent_id)
    assert [a.status for a in audits] == ["rejected", "rejected"]
    assert "not on this surface" in audits[0].rejection_reason
    assert "no longer tracked" in audits[1].rejection_reason


async def test_handler_exception_is_a_500_not_a_silent_success(
    router: ActionRouter, service: SurfaceService, db, a2ui_agent_id: str
) -> None:
    """A crashing handler must never report success to the renderer."""

    async def _explode(ctx: Any) -> Any:
        raise RuntimeError("boom")

    router.register("approval.defer", _explode, mutating=False, owner_proof=False)
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body("approval.defer", surface_id, nonce=nonce), content_type=JSON
    )

    assert status == 500
    assert payload["error"]["code"] == "HANDLER_FAILED"
    assert [a.status for a in await _audits(db, a2ui_agent_id)] == ["rejected"]


async def test_review_revert_is_not_offered_and_forging_it_is_rejected(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str
) -> None:
    """review.revert is only offered when compensation declares revertible=True
    and a handler name. A surface without that must reject a forged revert at
    the ALLOWLIST — before any handler lookup — returning 403 ACTION_NOT_ALLOWED.
    """
    router = ActionRouter(db, a2ui_settings, service)
    # Create a surface WITHOUT revert offered (no compensation handler set).
    surface_id = await service.push_built(
        action_review(
            {
                "title": "Deleted 3 stale branches",
                "did": "Removed branches merged more than 90 days ago.",
            }
        )
    )
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body("review.revert", surface_id, nonce=nonce), content_type=JSON
    )

    assert status == 403
    assert payload["error"]["code"] == "ACTION_NOT_ALLOWED"
    assert [a.status for a in await _audits(db, a2ui_agent_id)] == ["rejected"]


async def test_approval_choose_rejects_an_option_that_was_never_offered(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str
) -> None:
    """A client with the nonce still cannot invent options (codex P2): the

    handler validates the submitted optionId against the surface's
    AUTHORITATIVE data model, not the client's copy — and a rejected choice
    must leave the surface live and undecided.
    """
    router = ActionRouter(db, a2ui_settings, service)
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body(
            "approval.choose",
            surface_id,
            nonce=nonce,
            context={"optionId": "rm_-rf_everything"},
        ),
        content_type=JSON,
        owner_verified=True,
    )

    assert status == 422
    assert "not offered" in payload["error"]["message"]
    assert (await _surface_row(db, surface_id)).status == "live"


async def test_audit_reads_source_component_id_from_the_action_object(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str
) -> None:
    """sourceComponentId lives at action.sourceComponentId on the wire; the

    audit must read it there (codex P2 — it was read from context, which the
    renderer never populates, so every audit row stored NULL).
    """
    router = ActionRouter(db, a2ui_settings, service)
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, _ = await router.handle(
        _body(
            "approval.choose",
            surface_id,
            nonce=nonce,
            context={"optionId": APPROVAL_PARAMS["options"][0]["id"]},
            source_component_id="opt_0",
        ),
        content_type=JSON,
        owner_verified=True,
    )

    assert status == 200
    audits = await _audits(db, a2ui_agent_id)
    assert audits and audits[-1].source_component_id == "opt_0"


async def test_overlapping_terminal_actions_dispatch_exactly_once(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str
) -> None:
    """Two concurrent POSTs for the same terminal action must not both

    execute (codex P2): the per-surface lock serializes them and the status
    re-read inside it turns the loser into a 404, so a surface is never
    answered twice.
    """
    import asyncio

    router = ActionRouter(db, a2ui_settings, service)
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce
    body = _body(
        "approval.choose",
        surface_id,
        nonce=nonce,
        context={"optionId": APPROVAL_PARAMS["options"][0]["id"]},
    )

    results = await asyncio.gather(
        router.handle(body, content_type=JSON, owner_verified=True),
        router.handle(body, content_type=JSON, owner_verified=True),
    )
    statuses = sorted(status for status, _ in results)

    assert statuses == [200, 404]
    completed = [a for a in await _audits(db, a2ui_agent_id) if a.status == "completed"]
    assert len(completed) == 1


async def test_defer_keeps_the_surface_live(
    router: ActionRouter, service: SurfaceService, db, a2ui_agent_id: str
) -> None:
    """'Ask me later' must not destroy the approval (codex P2): nothing

    reschedules a resolved card, so defer leaves it live until the user
    decides or expiry records it as expired_unanswered (never consent).
    """
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body("approval.defer", surface_id, nonce=nonce), content_type=JSON
    )

    assert status == 200
    assert payload["resolved"] is False
    assert (await _surface_row(db, surface_id)).status == "live"


async def test_censor_sees_prohibited_text_past_the_first_chunk(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str
) -> None:
    """The censor gate scans the FULL mutating-action content in overlapping

    chunks (codex P1): a single truncated slice let prohibited text bypass
    an abort censor by sitting past the cut while the handler consumed all
    of it.
    """

    class TailCensorHeart:
        def __init__(self) -> None:
            self.chunks: list[str] = []

        async def check_censors(self, text: str, *, stops_only: bool) -> list[Any]:
            self.chunks.append(text)
            if "FORBIDDEN-TAIL" in text:
                return [
                    SimpleNamespace(
                        action="abort", reason="prohibited phrase", trigger_pattern="forbidden"
                    )
                ]
            return []

    heart = TailCensorHeart()
    router = ActionRouter(db, a2ui_settings, service, heart=heart)
    surface_id = await service.push_built(
        action_review({"title": "Did a thing", "did": "something"})
    )
    nonce = (await _surface_row(db, surface_id)).nonce
    long_correction = ("x" * 5000) + " FORBIDDEN-TAIL"

    status, payload = await router.handle(
        _body(
            "review.course_correct",
            surface_id,
            nonce=nonce,
            context={"correction": long_correction},
        ),
        content_type=JSON,
    )

    assert status == 403
    assert payload["error"]["code"] == "CENSORED"
    assert len(heart.chunks) > 1


# ---------------------------------------------------------------------------
# The owner's proof: five verbs require it
# ---------------------------------------------------------------------------

GATED = ["approval.choose", "intention.approve", "intention.reject", "intention.answer", "intention.cancel"]
OWNER_VALUE = "owner-only-test-value"
PROXY_VALUE = "proxy-only-test-value"


def _owner_settings(a2ui_settings, **over: Any):
    return a2ui_settings.model_copy(
        update={
            "a2ui_enabled": True,
            "owner_route_secret_sha256": hashlib.sha256(OWNER_VALUE.encode()).hexdigest(),
            "mcp_client_ui_secret_sha256": hashlib.sha256(PROXY_VALUE.encode()).hexdigest(),
            **over,
        }
    )


async def _all_gated_card(db, service: SurfaceService) -> tuple[str, str]:
    """A live approval card that offers every gated verb (and defer): ``(surface_id, nonce)``. With no continuation
    runner and an option nobody offered, every verb that reaches its handler fails there and leaves the card up."""
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    async with db.session() as session:
        await session.execute(
            update(A2uiSurface)
            .where(A2uiSurface.surface_id == surface_id)
            .values(allowed_actions=[*GATED, "approval.defer"])
        )
        await session.commit()
    return surface_id, (await _surface_row(db, surface_id)).nonce


def _action_app(db, settings, service: SurfaceService, router: ActionRouter):
    stand_in = SimpleNamespace()
    return create_app(
        stand_in, stand_in, stand_in, stand_in, db, settings, surface_service=service, action_router=router
    )


async def _post_action(app, body: dict, headers: dict[str, str]):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/a2ui/action", content=json.dumps(body).encode(), headers=headers)


async def test_a_verb_that_needs_the_owners_proof_is_refused_without_it(
    router: ActionRouter, service: SurfaceService, db, a2ui_agent_id: str
) -> None:
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body("approval.choose", surface_id, nonce=nonce, context={"optionId": "cancel"}), content_type=JSON
    )

    assert status == 403
    assert payload["error"]["code"] == "OWNER_PROOF_REQUIRED"
    assert payload["error"]["message"] == OWNER_PROOF_TEXT
    audits = await _audits(db, a2ui_agent_id)
    assert [(a.action_name, a.status) for a in audits] == [("approval.choose", "rejected")]
    assert (await _surface_row(db, surface_id)).status == "live", "the card stays"


async def test_the_same_verb_with_the_proof_runs(router: ActionRouter, service: SurfaceService, db) -> None:
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce

    status, payload = await router.handle(
        _body("approval.choose", surface_id, nonce=nonce, context={"optionId": "cancel"}),
        content_type=JSON,
        owner_verified=True,
    )

    assert status == 200, payload
    assert (await _surface_row(db, surface_id)).status == "resolved"


async def test_the_owners_proof_is_checked_before_the_censor(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str
) -> None:
    """An unproven tap on a gated verb never reaches the censor (it is refused first, with no censor call); a proven
    one does (and this heart blocks it)."""
    heart = BlockingHeart()
    router = ActionRouter(db, a2ui_settings, service, heart=heart)
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce
    body = _body("approval.choose", surface_id, nonce=nonce, context={"optionId": "cancel"})

    unproven, payload = await router.handle(body, content_type=JSON)
    assert (unproven, payload["error"]["code"]) == (403, "OWNER_PROOF_REQUIRED")
    assert heart.checked == []

    proven, payload = await router.handle(body, content_type=JSON, owner_verified=True)
    assert (proven, payload["error"]["code"]) == (403, "CENSORED")
    assert len(heart.checked) >= 1
    assert (await _surface_row(db, surface_id)).status == "live"


async def test_a_stale_nonce_is_still_a_nonce_mismatch_without_the_proof(
    router: ActionRouter, service: SurfaceService
) -> None:
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    status, payload = await router.handle(
        _body("approval.choose", surface_id, nonce="stale", context={"optionId": "cancel"}), content_type=JSON
    )
    assert (status, payload["error"]["code"]) == (403, "NONCE_MISMATCH")


async def test_a_verb_that_needs_no_proof_runs_without_it(router: ActionRouter, service: SurfaceService, db) -> None:
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce
    status, _ = await router.handle(_body("approval.defer", surface_id, nonce=nonce), content_type=JSON)
    assert status == 200


def test_a_verb_registered_without_saying_fails(router: ActionRouter) -> None:
    async def fn(ctx: Any) -> Any:
        return None

    with pytest.raises(TypeError):
        router.register("x.y", fn, mutating=False)  # type: ignore[call-arg]


def test_every_verb_says_whether_it_needs_the_owners_proof(router: ActionRouter) -> None:
    # app.act needs the proof too. GATED is the set an approval card offers, so it is listed here on its own.
    expected = dict.fromkeys([*GATED, "app.act", "memory.answer", "memory.skip"], True) | dict.fromkeys(
        [
            "approval.defer",
            "review.acknowledge",
            "review.course_correct",
            "review.make_rule",
            "review.revert",
            "heartbeat.acknowledge",
            "heartbeat.resolve",
            "heartbeat.dismiss",
            "heartbeat.close_card",
            "decision.resolve",
            "dag.retry",
            "dag.cancel",
            AUDIT_VERDICT_ACTION,
            ACK_ACTION,
            "app.close",
        ],
        False,
    )
    assert {name: meta.owner_proof for name, meta in router._handlers.items()} == expected
    assert len(expected) == 23


async def test_a_gated_verb_through_the_real_route_and_router_with_no_header_is_refused(
    db, a2ui_settings, service: SurfaceService
) -> None:
    settings = _owner_settings(a2ui_settings)
    app = _action_app(db, settings, service, ActionRouter(db, settings, service))
    surface_id = await service.push_built(approval_gate(APPROVAL_PARAMS))
    nonce = (await _surface_row(db, surface_id)).nonce
    body = _body("approval.choose", surface_id, nonce=nonce, context={"optionId": "cancel"})

    bare = await _post_action(app, body, {"content-type": JSON})
    smuggled = await _post_action(
        app, body, {"content-type": "text/plain; application/json", "X-Nous-Proxy-Secret": PROXY_VALUE}
    )

    assert (bare.status_code, bare.json()["error"]["code"]) == (403, "OWNER_PROOF_REQUIRED")
    # Not JSON: the router's own media-type check refuses it before the surface is read.
    assert (smuggled.status_code, smuggled.json()["error"]["code"]) == (415, "UNSUPPORTED_MEDIA_TYPE")
    assert (await _surface_row(db, surface_id)).status == "live"


PROOFS = [
    ({"content-type": JSON}, "OWNER_PROOF_REQUIRED"),
    ({"content-type": JSON, "X-Nous-Owner-Secret": OWNER_VALUE}, "handler"),
    ({"content-type": JSON, "X-Nous-Proxy-Secret": PROXY_VALUE}, "handler"),
    ({"content-type": "application/json; charset=utf-8", "X-Nous-Proxy-Secret": PROXY_VALUE}, "handler"),
    ({"content-type": "text/plain; application/json", "X-Nous-Proxy-Secret": PROXY_VALUE}, "UNSUPPORTED_MEDIA_TYPE"),
    ({"content-type": "text/plain", "X-Nous-Proxy-Secret": PROXY_VALUE}, "UNSUPPORTED_MEDIA_TYPE"),
    ({"content-type": JSON, "X-Nous-Owner-Secret": "a-wrong-value"}, "OWNER_PROOF_REQUIRED"),
    # Not token-shaped: no live device has it (tests/test_companion_device_matrix.py runs every device row).
    ({"content-type": JSON, "X-Nous-Device-Token": "a-device-token"}, "DEVICE_TOKEN_REJECTED"),
]
PROOF_IDS = ["none", "owner", "proxy-json", "proxy-json-charset", "proxy-smuggled", "proxy-text", "wrong", "device"]


@pytest.mark.parametrize("verb", GATED)
@pytest.mark.parametrize(("headers", "outcome"), PROOFS, ids=PROOF_IDS)
async def test_each_gated_verb_through_the_real_route_against_each_proof(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str, verb: str, headers: dict, outcome: str
) -> None:
    """Through ``create_app``'s route and the real router. "handler" means the gate let the verb through to its
    handler, which refuses it on its own terms (no continuation runner; an option nobody offered) and leaves the
    card up: a 422 ``ACTION_FAILED`` whose audit row carries the handler's reason."""
    settings = _owner_settings(a2ui_settings)
    app = _action_app(db, settings, service, ActionRouter(db, settings, service))
    surface_id, nonce = await _all_gated_card(db, service)
    context = {"optionId": "never-offered"} if verb == "approval.choose" else {}

    response = await _post_action(app, _body(verb, surface_id, nonce=nonce, context=context), headers)

    code = response.json()["error"]["code"]
    if outcome == "handler":
        assert (response.status_code, code) == (422, "ACTION_FAILED"), response.json()
        audits = await _audits(db, a2ui_agent_id)
        assert [(a.action_name, a.status) for a in audits] == [(verb, "rejected")]
        reason = audits[0].rejection_reason
        assert "not offered" in reason if verb == "approval.choose" else reason == "continuation is not running"
    elif outcome == "UNSUPPORTED_MEDIA_TYPE":
        assert (response.status_code, code) == (415, outcome)
    else:
        assert (response.status_code, code) == (403, outcome)
    assert (await _surface_row(db, surface_id)).status == "live"


async def test_the_route_takes_no_rate_slot_of_its_own(
    db, a2ui_settings, service: SurfaceService, a2ui_agent_id: str
) -> None:
    """One action is one slot of the action limiter, taken by the router alone, in the caller's window: with a limit
    of two, a refused call and one carrying a malformed device token share the one window of every caller that is not
    granted, so a third such call is a 429, while the owner's calls have a window of their own. A route that also took
    a slot (for a device lookup, say) would fill the windows twice as fast."""
    settings = _owner_settings(a2ui_settings, a2ui_action_rate_per_minute=2)
    router = ActionRouter(db, settings, service)
    taken: list[str] = []
    rate_ok = router._rate_ok

    async def counted(caller: str = "anonymous") -> bool:
        taken.append(caller)
        return await rate_ok(caller)

    router._rate_ok = counted  # type: ignore[method-assign]
    app = _action_app(db, settings, service, router)
    surface_id, nonce = await _all_gated_card(db, service)
    body = _body("approval.choose", surface_id, nonce=nonce, context={"optionId": "never-offered"})
    owner = {"content-type": JSON, "X-Nous-Owner-Secret": OWNER_VALUE}

    refused = await _post_action(app, body, {"content-type": JSON})
    accepted = await _post_action(app, body, owner)
    device = await _post_action(app, body, {"content-type": JSON, "X-Nous-Device-Token": "a-device-token"})
    third = await _post_action(app, body, {"content-type": JSON})
    owner_again = await _post_action(app, body, owner)

    assert [r.json()["error"]["code"] for r in (refused, accepted, device, owner_again)] == [
        "OWNER_PROOF_REQUIRED",
        "ACTION_FAILED",
        "DEVICE_TOKEN_REJECTED",
        "ACTION_FAILED",
    ]
    assert (third.status_code, third.json()["error"]["code"]) == (429, "RATE_LIMITED")
    assert taken == ["anonymous", "owner", "anonymous", "anonymous", "owner"]  # one call each, by the router
    assert {key: len(window) for key, window in router._windows.items()} == {"anonymous": 2, "owner": 2}
    assert len(router._recent) == 4
    assert len(await _audits(db, a2ui_agent_id)) == 4  # the 429 writes none


async def test_no_log_record_carries_a_secret_on_the_action_route(
    db, a2ui_settings, service: SurfaceService, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    settings = _owner_settings(a2ui_settings)
    app = _action_app(db, settings, service, ActionRouter(db, settings, service))
    surface_id, nonce = await _all_gated_card(db, service)
    body = _body("approval.choose", surface_id, nonce=nonce, context={"optionId": "never-offered"})
    wrong = {"X-Nous-Owner-Secret": "a-wrong-value", "X-Nous-Proxy-Secret": "another-wrong-value"}

    codes = [
        (await _post_action(app, body, {"content-type": JSON, **headers})).json()["error"]["code"]
        for headers in (wrong, {"X-Nous-Owner-Secret": OWNER_VALUE}, {"X-Nous-Proxy-Secret": PROXY_VALUE})
    ]

    assert codes == ["OWNER_PROOF_REQUIRED", "ACTION_FAILED", "ACTION_FAILED"]
    for record in caplog.records:
        text = record.getMessage() + repr(record.args)
        for value in (OWNER_VALUE, PROXY_VALUE, "a-wrong-value", "another-wrong-value"):
            assert value not in text
