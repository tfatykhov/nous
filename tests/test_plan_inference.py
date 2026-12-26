"""Exercise the real model router with synthetic Responses event streams."""

import json
from unittest.mock import MagicMock

import httpx
import pytest
from starlette.applications import Starlette

from nous.api.execution_context import TurnModel
from nous.api.model_routes import model_routes
from nous.api.owner_guard import OwnerGuard
from nous.llm import openai_compat, plan_inference, plan_session
from nous.llm.directory import Conflict, Directory
from nous.llm.jobs import Choice
from nous.llm.router import Router
from nous.observability.model_calls import CallContext
from tests.test_model_providers import FIRST, SAMPLE, SCHEMA, USER_SECRET, profile, settings
from tests.test_model_tools import sse
from tests.test_plan_session import TOKEN, issuer, manage  # noqa: F401

PLAN = "ChatGPT/zeta"
PAYLOAD = {**SAMPLE, "model": PLAN}
TOOL = {"name": "paint", "input_schema": SCHEMA}
LIMIT = {"code": "subscription_sharing_usage_limit_exceeded"}
CHAT = CallContext(purpose="chat", plan_origin="chat")


def delta(text):
    return {"type": "response.output_text.delta", "delta": text}


def done(text="", *tools):
    output = []
    if text:
        output.append(dict(type="message", content=[dict(type="output_text", text=text)]))
    output.extend(tools)
    return dict(
        type="response.completed",
        response=dict(status="completed", output=output, usage=dict(input_tokens=9, output_tokens=4)),
    )


@pytest.fixture
async def app(issuer, monkeypatch):  # noqa: F811
    await issuer.register()
    await manage("models")
    directory = Directory(settings(), None)
    p = profile()
    p.choices["chat"] = Choice(model=PLAN)
    directory.publish(1, p, {}, {})
    directory.note = MagicMock()
    router = Router(directory, MagicMock())
    router.requests = []
    router.events = [delta("Hi"), done("Hi")]

    def respond(req):
        assert str(req.url) == plan_session.RESOURCE + "/responses"
        assert req.headers["Authorization"] == f"Bearer {TOKEN}"
        router.requests.append(json.loads(req.content))
        return router.events if isinstance(router.events, httpx.Response) else sse(*router.events)

    monkeypatch.setattr(
        plan_inference, "guarded_client", lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    return router


async def test_site_and_permissions(app):
    d = app.directory
    d.settings._model_providers = d
    site = Starlette(routes=model_routes(d.settings, OwnerGuard(d.settings)))
    path = "/settings/models/chatgpt"
    info = plan_session.summary()
    body = dict(action="consent", account=info["active"], revision=info["revision"], group="memory", allow=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site), base_url="http://test") as client:
        assert (await client.get(path + "/helper.py")).status_code == 403
        assert (await client.post(path, json=body)).status_code == 403
        client.headers["X-Nous-Owner-Secret"] = USER_SECRET
        helper = await client.get(path + "/helper.py")
        assert helper.status_code == 200 and "def connect(" in helper.text
        assert "attachment" in helper.headers["Content-Disposition"]
        res = await client.post(path, json=body)
        assert res.json()["plan"]["accounts"][0]["grants"] == ["memory"]
        assert TOKEN not in res.text
        assert (await client.post(path, json=body)).status_code == 409
        assert (await client.post(path, json={**body, "action": "import"})).status_code != 200


async def test_body_tool_validation_and_history(app):
    call = dict(type="function_call", namespace="nous", name="paint", call_id="a", arguments='{"color":"red"}')
    app.events = [done("", call)]
    payload = {**PAYLOAD, "tools": [TOOL], "temperature": 1}
    result = await app.call(payload, call_context=CHAT)
    block = result.content[0]
    assert result.stop_reason == "tool_use" and block["input"] == {"color": "red"}
    assert result.usage == {"input_tokens": 9, "output_tokens": 4}
    app.events = [delta("Hi"), done("Hi")]
    messages = [
        *payload["messages"],
        {"role": "assistant", "content": [block]},
        {"role": "user", "content": [dict(type="tool_result", tool_use_id=block["id"], content="painted")]},
    ]
    result = await app.call_streaming_aggregated({**payload, "messages": messages}, call_context=CHAT)
    assert result.content == [{"type": "text", "text": "Hi"}]
    body = app.requests[-1]
    assert set(body) == {"input", "model", "stream", "store", "instructions", "tools", "tool_choice"}
    assert body["instructions"] == "Sort words" and body["model"] == "zeta"
    assert body["stream"] is True and body["store"] is False
    assert body["tools"][0]["type"] == "namespace" and body["tools"][0]["name"] == "nous"
    assert body["input"][1]["call_id"] == body["input"][2]["call_id"] == block["id"]
    assert body["input"][2]["output"] == "painted"
    app.events = [done("", {**call, "arguments": "{}"})]
    with pytest.raises(openai_compat.ProviderError):
        await app.call(payload, call_context=CHAT)


@pytest.mark.parametrize(
    "bad",
    [
        [delta("Hi")],
        [delta("Hi"), done("No")],
        [delta("a" * 401)],
        [done("b" * 401)],
        [dict(type="response.failed", response={"error": {"code": "no"}})],
        [dict(type="response.incomplete")],
        [done()],
        [delta(TOKEN), done(TOKEN)],
    ],
)
async def test_never_accept_partial_oversized_or_reflected_secret(app, bad):
    app.events = bad
    with pytest.raises(openai_compat.ProviderError) as error:
        await app.call(PAYLOAD, call_context=CHAT)
    assert TOKEN not in str(error.value)
    assert len(app.requests) == 1


async def test_reasoning_does_not_use_up_the_answer_limit(app):
    answer = done("a" * 400)
    answer["response"]["usage"]["output_tokens"] = 5000
    app.events = [delta("a" * 400), answer]
    result = await app.call(PAYLOAD, call_context=CHAT)
    assert result.usage["output_tokens"] == 5000


async def test_limit_midstream_stops_even_chosen_backup(app):
    app.directory.profile.choices["chat"].fallback = FIRST
    app.events = [delta("partial"), dict(type="response.failed", response={"error": LIMIT})]
    events = [e async for e in app.stream(PAYLOAD, call_context=CHAT)]
    assert [e.type for e in events] == ["text_block_start", "text_delta", "error"]
    assert "Manage usage" in events[-1].text
    assert plan_session.summary()["accounts"][0]["status"] == "paused"
    assert app.directory.note.call_args.args[2] is None
    app.directory.profile.choices["chat"].fallback = ""
    with pytest.raises(plan_session.PlanError, match="Manage usage"):
        await app.call(PAYLOAD, call_context=CHAT)
    assert len(app.requests) == 1
    await manage("resume")
    assert plan_session.summary()["accounts"][0]["status"] == "ready"


async def test_explicit_backup_only_before_first_visible_segment(app, monkeypatch):
    d = app.directory
    app.events = httpx.Response(429, json={"error": LIMIT})
    assert not d.fallback("chat", PLAN)
    d.profile.choices["chat"].fallback = FIRST
    backups = []

    async def backup(*args):
        backups.append(True)
        return {"choices": [dict(finish_reason="stop", message={"content": "alternate"})]}

    monkeypatch.setattr(openai_compat, "request", backup)
    ctx = CallContext(purpose="chat", plan_origin="chat", turn_model=TurnModel())
    assert (await app.call(PAYLOAD, call_context=ctx)).content[0]["text"] == "alternate"
    assert backups == [True] and ctx.turn_model.backup == FIRST
    await manage("resume")
    ctx = CallContext(purpose="chat", plan_origin="chat", turn_model=TurnModel())
    app.events = [done("Earlier")]
    await app.call(PAYLOAD, call_context=ctx)
    app.events = [dict(type="error", **LIMIT)]
    with pytest.raises(plan_session.PlanError):
        await app.call(PAYLOAD, call_context=ctx)
    assert backups == [True]


@pytest.mark.parametrize(
    "ctx",
    [
        CallContext(purpose="chat"),
        CallContext(purpose="chat", plan_origin="guest"),
        CallContext(purpose="mcp"),
        CallContext(purpose="pdf_transcription"),
        CallContext(purpose="file_analysis"),
        CallContext(purpose="subtask", plan_origin="team"),
        CallContext(purpose="chat", plan_origin="agent_action"),
    ],
)
async def test_chat_grant_is_not_background_or_guest_access(app, ctx):
    with pytest.raises(plan_session.PlanError):
        await app.call(PAYLOAD, call_context=ctx)
    assert not app.requests


@pytest.mark.parametrize(
    "purpose,origin,group",
    [
        ("subtask", "scheduled", "scheduled"),
        ("subtask", "team", "team"),
        ("heartbeat", "heartbeat_triage", "checks"),
        ("compaction", "chat", "memory"),
    ],
)
async def test_consent_checked_again_for_every_call(app, purpose, origin, group):
    ctx = CallContext(purpose=purpose, plan_origin=origin)
    await manage("consent", group=group, allow=True)
    await app.call(PAYLOAD, call_context=ctx)
    await manage("consent", group=group, allow=False)
    with pytest.raises(plan_session.PlanError):
        await app.call(PAYLOAD, call_context=ctx)
    assert len(app.requests) == 1


async def test_structured_memory_and_backup_policy(app, monkeypatch):
    await manage("consent", group="memory", allow=True)
    ctx = CallContext(purpose="fact_dedup")
    app.events = [done('{"color":"blue"}')]
    answer = await app.call({**PAYLOAD, "tools": [TOOL]}, call_context=ctx)
    assert answer.stop_reason == "tool_use" and answer.content[0]["input"] == {"color": "blue"}
    assert "tools" not in app.requests[0] and app.requests[0]["text"]["format"]["schema"] == SCHEMA
    app.directory.profile.choices["fact_dedup"] = Choice(model=FIRST, fallback=PLAN)

    async def fail(*args):
        raise openai_compat.ProviderError("server unavailable")

    monkeypatch.setattr(openai_compat, "complete", fail)
    await manage("consent", group="memory", allow=False)
    with pytest.raises(plan_session.PlanError):
        await app.call(SAMPLE, call_context=ctx)
    assert len(app.requests) == 1


async def test_the_plan_for_chat_does_not_move_the_jobs_that_follow_chat(app):
    d = app.directory
    followers = ("mcp", "reflection", "dag_summary")
    before = d.defaults["chat"]
    d.claude = True
    assert d.selected("chat") == PLAN and [d.selected(job) for job in followers] == [before] * 3
    d.profile.choices["chat"] = Choice(model=FIRST)
    assert [d.selected(job) for job in followers] == [FIRST] * 3
    d.profile.choices["chat"] = Choice(model=PLAN)
    d.claude = False  # Nothing else is left to answer.
    assert [d.selected(job) for job in followers] == [PLAN] * 3


async def test_keep_at_home_media_and_made_up_slug(app):
    d = app.directory
    d.profile.choices["chat"].local_only = True
    with pytest.raises(openai_compat.ProviderError):
        await app.call(PAYLOAD, call_context=CHAT)
    with pytest.raises(Conflict):
        await d.validate(d.profile, {})
    d.profile.choices["chat"].local_only = False
    with pytest.raises(plan_session.PlanError):
        await app.call({**PAYLOAD, "model": "ChatGPT/other"}, call_context=CHAT)
    with pytest.raises(plan_session.PlanError):
        await app.call({**PAYLOAD, "messages": [{"role": "user", "content": [{"type": "image"}]}]}, call_context=CHAT)
    assert not app.requests


async def test_revoked_sign_in_stops_requests(app):
    app.events = httpx.Response(401, json={"error": {"code": "token_revoked"}})
    for _ in range(2):
        with pytest.raises(plan_session.PlanError, match="Sign in"):
            await app.call(PAYLOAD, call_context=CHAT)
    assert len(app.requests) == 1
    assert plan_session.summary()["accounts"][0]["status"] == "offline"


@pytest.mark.parametrize(
    "path,owner,allowed", [("/chat", True, True), ("/chat/stream", False, False), ("/mcp", True, False)]
)
async def test_request_proof_covers_secondary_calls_and_streaming(app, path, owner, allowed):
    from starlette.responses import StreamingResponse

    from nous.api.model_routes import PlanAudience

    await manage("consent", group="memory", allow=True)
    guard = OwnerGuard(app.directory.settings)

    async def serve(scope, receive, send):
        async def stream():
            for ctx in (CallContext(purpose="chat", plan_origin="interactive"), CallContext(purpose="compaction")):
                if allowed:
                    await app.call(PAYLOAD, call_context=ctx)
                else:
                    with pytest.raises(plan_session.PlanError):
                        await app.call(PAYLOAD, call_context=ctx)
                yield "checked"

        await StreamingResponse(stream())(scope, receive, send)

    site = PlanAudience(serve, guard)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site), base_url="https://test") as client:
        if owner:
            client.headers["X-Nous-Owner-Secret"] = USER_SECRET
        assert (await client.post(path, json={})).text == "checkedchecked"
    assert len(app.requests) == (2 if allowed else 0)
    assert plan_session.owner_request.get() is None


async def test_stream_holds_back_fragments_of_a_reflected_credential(app):
    app.events = [delta("safe "), delta(TOKEN[:8]), delta(TOKEN[8:])]
    events = [e async for e in app.stream(PAYLOAD, call_context=CHAT)]
    assert events[-1].type == "error"
    assert "".join(e.text for e in events if e.type == "text_delta") == "safe "


async def test_home_only_checked_again_after_refresh(app, monkeypatch):
    async def switch_to_home(*args):
        app.directory.profile.choices["chat"].local_only = True

    monkeypatch.setattr(plan_session, "refresh", switch_to_home)
    with pytest.raises(plan_session.PlanError, match="home"):
        await app.call(PAYLOAD, call_context=CHAT)
    assert not app.requests
