"""Exercise the real model router with synthetic Responses event streams."""

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from starlette.applications import Starlette

from nous.api.execution_context import TurnModel
from nous.api.model_routes import model_routes
from nous.api.owner_guard import OwnerGuard
from nous.llm import openai_compat, plan_inference, plan_session
from nous.llm.directory import Conflict, Directory
from nous.llm.jobs import JOBS, Choice, Profile, plan_group
from nous.llm.router import Router
from nous.observability.model_calls import CallContext
from tests.test_model_providers import FIRST, SAMPLE, SCHEMA, SECOND, USER_SECRET, profile, settings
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


@pytest.mark.parametrize("purpose", ["dream_night", "wide_picker"])
async def test_dreaming_obeys_the_memory_grant_before_spending_a_batch(app, purpose):
    assert not app.dream_available(PLAN)
    await manage("consent", group="memory", allow=True)
    assert app.dream_available(PLAN)
    await app.call(PAYLOAD, call_context=CallContext(purpose=purpose))
    assert len(app.requests) == 1
    await manage("consent", group="memory", allow=False)
    assert not app.dream_available(PLAN)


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
        ("chat", "agent_action", "checks"),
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


@pytest.mark.parametrize("target", [PLAN, SECOND, "claude-other"])
@pytest.mark.parametrize("default", ["", FIRST])
async def test_chat_only_changes_chat(app, target, default):
    from nous import worker_options

    d = app.directory
    d.settings._model_providers = d
    d.claude = True
    p = d.profile
    p.choices.clear()
    p.default = default
    d.publish(2, p, {}, {})
    before = {job: (d.selected(job), d.fallback(job, SECOND)) for job in JOBS if job not in ("chat", "goal_help")}
    workers = worker_options.model_list(d.settings)
    p.choices["chat"] = Choice(model=target)
    d.publish(3, p, {}, {})
    assert d.settings.model == d.selected("goal_help") == target  # Nous itself answers a goal's lead
    assert {job: (d.selected(job), d.fallback(job, SECOND)) for job in before} == before
    assert d.selected("team_lead") == (default or d.defaults["chat"])
    assert worker_options.model_list(d.settings) == workers


@pytest.mark.parametrize(
    "group,blocked", [("Conversation", ["mcp"]), ("Reading", ["file_analysis", "pdf_transcription"])]
)
async def test_group_skips_incapable_jobs_for_both_choices(app, group, blocked):
    d = app.directory
    d.stored = AsyncMock(return_value=[])
    p = profile()
    p.choices[group] = Choice(model=PLAN, fallback="ChatGPT/alpha")
    await d.validate(p, {})
    d.publish(2, p, {}, {})
    for job in blocked:
        assert plan_group(job) is None
        assert d.selected(job) == FIRST
        assert d.fallback(job, FIRST) is None
    if group == "Reading":
        assert d.settings.file_analysis_model == d.settings.attachments_pdf_transcription_model == FIRST
    eligible = "reflection" if group == "Conversation" else "date_window"
    assert d.selected(eligible) == PLAN and d.fallback(eligible, PLAN) == "ChatGPT/alpha"
    assert not plan_session.summary()["accounts"][0]["grants"]


async def test_work_group_skips_home_and_respects_job_and_team_backup(app):
    d = app.directory
    d.stored = AsyncMock(return_value=[])
    p = profile()
    p.choices.update(
        Work=Choice(model=PLAN, fallback="ChatGPT/alpha"),
        heartbeat=Choice(local_only=True),
        continuation=Choice(model=SECOND, fallback="stop"),
        team_lead=Choice(fallback=FIRST),
    )
    await d.validate(p, {})
    d.publish(2, p, {}, {})
    assert d.settings.heartbeat_model == FIRST and d.fallback("heartbeat", FIRST) is None
    assert d.selected("continuation") == SECOND and not d.fallback("continuation", SECOND)
    ctx = CallContext(purpose="continuation", plan_origin="team")
    assert ctx.job == "team_lead" and plan_inference.group_for(ctx) == "team"
    assert d.selected(ctx.job) == PLAN and d.fallback(ctx.job, PLAN) == FIRST


async def test_plan_default_skips_incompatible_jobs_and_never_becomes_implicit_backup(app):
    d = app.directory
    d.stored = AsyncMock(return_value=[])
    p = profile()
    p.default = PLAN
    p.choices["reflection"] = Choice(model=SECOND)
    await d.validate(p, {})
    d.publish(2, p, {}, {})
    assert d.selected("chat") == PLAN and d.selected("team_lead") == PLAN
    assert d.fallback("reflection", SECOND) is None
    for job in ("mcp", "file_analysis", "pdf_transcription"):
        assert d.selected(job) == d.standard(job, p) != PLAN
    p.chatgpt = False
    with pytest.raises(Conflict, match="Default"):
        await d.validate(p, {})
    with pytest.raises(plan_session.PlanError, match="off"):
        await app.call(PAYLOAD, call_context=CHAT)
    assert not app.requests


@pytest.mark.parametrize("shape", ["empty", "chat", "work", "conversation", "default", "claude_off"])
async def test_existing_profiles_keep_routes_except_implicit_external_review(app, shape):
    d = app.directory
    d.claude = True
    raw = profile().model_dump(exclude={"chatgpt"})
    raw["default"] = FIRST if shape == "default" else ""
    raw["claude"] = shape != "claude_off"
    if shape in ("work", "conversation"):
        raw["choices"] = {shape.title(): {"model": FIRST}}
    if shape == "chat":
        raw["choices"] = {"chat": {"model": PLAN}}
    d.publish(2, Profile.model_validate(raw), {}, {})
    assert d.profile.chatgpt
    # Snapshot of primary and backup ids before the team lead had its own choice.
    small = set(
        (
            "dag_fix action_gate epistemic_gate promise_gate_classifier promise_repeat_check promise_backing_check "
            "brief_judge outcome_detector contradiction fact_dedup actionability query_expansion date_window "
            "file_analysis pdf_transcription"
        ).split()
    )
    for job in JOBS.keys() - {"team_lead", "goal_help"}:
        expected = "claude-haiku-5-5" if job in small else "claude-sonnet-4-6"
        backup = None
        if job == "goal_review":
            expected = "auto"
        if shape == "default" or (shape == "conversation" and (JOBS[job] == "Conversation" or job == "dag_summary")):
            expected = FIRST
        if shape == "chat" and job == "chat":
            expected = PLAN
        if shape == "work" and (job == "dag_fix" or job not in small | {"chat", "mcp", "reflection", "critic"}):
            expected, backup = FIRST, None if job in ("outside_judge", "share_candidates") else "claude-sonnet-4-6"
        assert (d.selected(job), d.fallback(job, expected)) == (expected, backup), job


async def test_known_limitations_skip_group_and_default_but_unknown_support_is_allowed(app):
    d = app.directory
    d.stored = AsyncMock(return_value=[])
    p = profile()
    p.choices.update(Reading=Choice(model=SECOND), Conversation=Choice(model=SECOND), Checks=Choice(model=SECOND))
    probes = {SECOND: {"images": False, "tools": False, "schema": False}, FIRST: {"images": None}}
    await d.validate(p, probes)
    d.publish(2, p, {}, probes)
    assert d.settings.file_analysis_model == d.settings.attachments_pdf_transcription_model == FIRST
    assert d.settings.model == d.selected("epistemic_gate") == FIRST
    assert d.selected("reflection") == SECOND
    p.default = SECOND
    assert d.selected("file_analysis") == d.defaults["file_analysis"]
    assert d.selected("chat") == d.defaults["chat"]


async def test_chat_without_another_provider_does_not_opt_other_jobs_into_the_plan(app):
    d = app.directory
    d.publish(2, Profile(choices={"chat": Choice(model=PLAN, fallback="ChatGPT/alpha")}), {}, {})
    assert d.selected("chat") == PLAN
    for job in JOBS.keys() - {"chat", "goal_help"}:
        assert not d.selected(job).startswith("ChatGPT/")
        assert not d.fallback(job, d.selected(job))
    action = CallContext(purpose="chat", plan_origin="agent_action")
    assert action.job == "subtask" and plan_inference.group_for(action) == "checks"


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


async def test_plan_gets_only_attached_definitions_and_words_for_references(app):
    from nous.api.tool_loading import ToolLoadingConfig, open_window

    tools = [TOOL, {**TOOL, "name": "canvas"}]
    window = open_window(ToolLoadingConfig(mode="on", core=()), "chat", tools)
    ctx = CallContext(purpose="chat", plan_origin="chat", tool_window=window)
    app.events = [
        done("", dict(type="function_call", namespace="nous", name="load_tools", arguments='{"names":["paint"]}'))
    ]
    response = await app.call({**PAYLOAD, "tools": window.request_tools()}, call_context=ctx)
    [call] = response.content
    answer = window.answer(call["name"], call["input"])
    history = [
        *PAYLOAD["messages"],
        {"role": "assistant", "content": [call]},
        {"role": "user", "content": [answer.result(call["id"])]},
    ]
    app.events = [done("ok")]
    await app.call({**PAYLOAD, "tools": window.request_tools(), "messages": history}, call_context=ctx)
    assert [[t["name"] for t in r["tools"][0]["tools"]] for r in app.requests] == [
        ["load_tools"],
        ["load_tools", "paint"],
    ]
    assert app.requests[-1]["input"][-1]["output"] == "Loaded: paint."
    before, after = app.requests
    assert after["input"][:len(before["input"])] == before["input"]
    assert after["tools"][0]["tools"][:-1] == before["tools"][0]["tools"]
    assert "tool_reference" not in str(app.requests) and "defer_loading" not in str(app.requests)


async def test_plan_context_error_is_explained_once_without_provider_text(app):
    app.events = httpx.Response(400, json={"error": {"code": "context_length_exceeded", "message": "private"}})
    [event] = [e async for e in app.stream(PAYLOAD, call_context=CHAT)]
    assert event.failure == "context" and "Models" in event.text and "private" not in event.text
    assert len(app.requests) == 1


@pytest.mark.parametrize("stream_error", [False, True, None])
async def test_plan_effort_is_nested_and_only_negotiated_once(app, issuer, monkeypatch, stream_error):  # noqa: F811
    issuer.models.append({"slug": "gpt-6.3-astra", "visibility": "list", "display_name": "Astra"})
    await manage("models")
    sent = []

    def respond(req):
        sent.append(json.loads(req.content))
        if len(sent) == 1:
            if stream_error:
                return sse({"type": "error", "param": "reasoning.effort"})
            if stream_error is None:  # Words we do not know.
                return httpx.Response(400, json={"detail": "Unsupported value"})
            return httpx.Response(400, json={"error": {"param": "reasoning.effort"}})
        return sse(done("OK"))

    monkeypatch.setattr(
        plan_inference, "guarded_client", lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    payload = {**PAYLOAD, "model": "ChatGPT/gpt-6.3-astra", "output_config": {"effort": "medium"}}
    for _ in range(2):
        await app.call(payload, call_context=CHAT)
    assert [r.get("reasoning") for r in sent] == [{"effort": "medium"}, None, None]
    assert all("max_output_tokens" not in r and "reasoning_effort" not in r for r in sent)


def test_plan_permissions_include_actual_origins():
    from nous.llm.jobs import plan_groups

    assert plan_groups("subtask") == ["scheduled", "team", "checks"]
    assert plan_groups("goal_review") == ["scheduled", "team"]
    assert plan_groups("team_lead") == ["team"]
    assert not plan_groups("mcp")
    for ctx in (
        CallContext(purpose="chat", plan_origin="agent_action"),
        CallContext(purpose="subtask", plan_origin="team", review=True),
        CallContext(purpose="subtask", plan_origin="team"),
        CallContext(purpose="continuation", plan_origin="team"),
    ):
        assert plan_inference.group_for(ctx) in plan_groups(ctx.job)


@pytest.mark.parametrize(
    ("job", "parent"),
    [
        ("email_classify", "heartbeat"),
        ("background_check", "heartbeat"),
        ("fact_dedup", "contradiction"),
        ("promise_repeat_check", "promise_gate_classifier"),
        ("promise_backing_check", "promise_gate_classifier"),
    ],
)
async def test_inherit_network_policy_for_primary_and_fallback(app, job, parent):
    d = app.directory
    p = profile()
    p.servers[1].address = "https://remote.example.org/v1"
    p.default = SECOND
    p.choices[parent] = Choice(model=FIRST, local_only=True)
    d.publish(2, p, {}, {})
    assert d.selected(job) == FIRST
    assert d.stays_home(job)
    assert d.fallback(job, FIRST) is None
    p.choices[JOBS[job]] = Choice(fallback=SECOND)
    assert d.fallback(job, FIRST) is None
    p.choices[job] = Choice(model=SECOND)
    assert d.selected(job) == SECOND and not d.stays_home(job)
    p.choices[job] = Choice()
    p.choices[JOBS[job]] = Choice(model=SECOND)
    assert d.selected(job) == SECOND and not d.stays_home(job)


async def test_responses_cache_details_round_trip(app):
    last = done("Hi")
    last["response"]["usage"]["input_tokens_details"] = {"cached_tokens": 5, "cache_write_tokens": 3}
    app.events = [last]
    result = await app.call(PAYLOAD, call_context=CHAT)
    assert result.usage == dict(
        input_tokens=1, output_tokens=4, cache_read_input_tokens=5, cache_creation_input_tokens=3
    )


async def test_saved_effort_on_plan_stream(app, issuer):  # noqa: F811
    issuer.models.append({"slug": "gpt-6.3-astra", "visibility": "list", "display_name": "Astra"})
    await manage("models")
    app.directory.profile.effort = "low"
    app.directory.profile.choices["chat"].effort = "max"
    payload = {"model": "ChatGPT/gpt-6.3-astra", "messages": PAYLOAD["messages"]}
    assert [ev async for ev in app.stream(payload, call_context=CHAT)]
    assert app.requests[-1]["reasoning"] == {"effort": "max"}
