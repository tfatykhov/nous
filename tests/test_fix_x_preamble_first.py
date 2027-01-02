"""Every hand-built Messages request puts the Claude Code preamble at system block 0.

Under an OAuth token the API answers a request to any model but Haiku 4.5
(Haiku 5.5 included) with a 429 unless system block 0 is the Claude Code
preamble. The builders in nous/handlers, nous/heart/admission.py and the
runner add it; the fix-node dispatcher, query expansion and the scanned-PDF
transcription built their own payloads without it. Every request here goes to a stubbed
transport under the real backends: nothing reaches the network. A source
guard lists every site in nous/ that sends a request, so a new one fails
until it is reviewed for the preamble.
"""

from __future__ import annotations

import ast
import json
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import nous
import nous.handlers
from nous.api import anthropic_client
from nous.api.attachment_store import _transcribe_and_ingest_pdf
from nous.api.builtin_tools import read_file_tool
from nous.config import Settings
from nous.dag.fix_executor import choose_action_llm
from nous.heart.query_expansion import QueryExpander

_PREAMBLE = {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}
_MODEL = "claude-sonnet-5-5"
_REJECTION = {
    "type": "error",
    "error": {
        "type": "invalid_request_error",
        "message": 'tool_choice: type "tool" and "any" are not supported for this model.',
    },
}


@pytest.fixture(autouse=True)
def _no_model_remembered(monkeypatch):
    monkeypatch.setattr(nous.handlers, "_REJECTS_FORCED_TOOL_CHOICE", set())


async def _fix_dispatch(client: Any, monkeypatch) -> Any:
    result = await choose_action_llm(
        parent_name="export_report",
        parent_instructions="Export the weekly failed-jobs report as CSV.",
        parent_error="TimeoutError: the export query exceeded 30 s",
        parent_result=None,
        fix_instructions=None,
        fix_actions=["skip", "abort"],
        llm_client=client,
        model=_MODEL,
        timeout_seconds=5.0,
    )
    return result.action


async def _read_file_question(client: Any, monkeypatch) -> Any:
    import tempfile
    from types import SimpleNamespace

    owner = SimpleNamespace(file_analysis_model=_MODEL, worker_models=(_MODEL,))
    with tempfile.TemporaryDirectory() as workspace:
        (Path(workspace) / "notes.txt").write_text("Invoice 4471", encoding="utf-8")
        result = await read_file_tool(
            "notes.txt", question="The number?", _workspace_dir=workspace, _settings=owner, _client=client
        )
    return result["content"][0]["text"]


async def _query_expansion(client: Any, monkeypatch) -> Any:
    expander = QueryExpander(client, Settings(_env_file=None), model=_MODEL)
    return await expander._call_haiku("how did we fix the flaky staging deploy")


async def _pdf_transcription(client: Any, monkeypatch) -> Any:
    ingest = AsyncMock(return_value={})
    monkeypatch.setattr("nous.api.tools.ingest_document_text", ingest)
    await _transcribe_and_ingest_pdf(
        b"%PDF raw",
        object(),
        Settings(_env_file=None),
        client,
        source_ref="scan.pdf",
        model=_MODEL,
        max_tokens=512,
        filename="scan.pdf",
    )
    return ingest.await_args.kwargs["content"] if ingest.await_args else None


_FIX = {"type": "tool_use", "id": "t", "name": "choose_fix_action", "input": {"action": "skip", "rationale": "ok"}}
_EXPAND = {"type": "tool_use", "id": "t", "name": "expand_query", "input": {"alternative_queries": ["a b", "c d"]}}
_SITES = [
    (_fix_dispatch, [_FIX], "skip", []),
    (_query_expansion, [_EXPAND], ["a b", "c d"], ["You rewrite search queries into semantic variants."]),
    (
        _pdf_transcription,
        [{"type": "text", "text": "Invoice 4471 due 2026-10-10"}],
        "Invoice 4471 due 2026-10-10",
        ["You are a document transcription engine."],
    ),
    (
        _read_file_question,
        [{"type": "text", "text": "4471"}],
        f"[read_file: {_MODEL} read notes.txt and answered:]\n4471",
        ["You read one file for another assistant"],
    ),
]
_IDS = ["fix-node dispatch", "query expansion", "scanned-PDF transcription", "read_file question"]


async def _run(site, reply, backend: str, credentials: dict[str, str], monkeypatch) -> tuple[Any, list[dict]]:
    bodies: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        status, payload = reply(body)
        return httpx.Response(status, json=payload)

    monkeypatch.setattr(
        anthropic_client, "_build_transport_with_env_proxies", lambda **_: (httpx.MockTransport(answer), {})
    )
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    client = anthropic_client.create_client(Settings(_env_file=None, api_backend=backend, **credentials))
    await client.start()
    try:
        return await site(client, monkeypatch), bodies
    finally:
        await client.close()


def _message(content: list[dict[str, Any]]) -> dict[str, Any]:
    message = {"id": "msg_1", "type": "message", "role": "assistant", "model": _MODEL}
    message |= {"content": content, "stop_reason": "end_turn", "stop_sequence": None}
    return message | {"usage": {"input_tokens": 1, "output_tokens": 1}}


@pytest.mark.parametrize("auth", ["oauth", "api_key"])
@pytest.mark.parametrize("backend", ["httpx", "sdk"])
@pytest.mark.parametrize(("site", "content", "expected", "own_system"), _SITES, ids=_IDS)
async def test_the_request_opens_with_the_claude_code_preamble(
    site, content, expected, own_system, backend, auth, monkeypatch
):
    credentials = (
        {"ANTHROPIC_AUTH_TOKEN": "sk-ant-oat-test-token"} if auth == "oauth" else {"ANTHROPIC_API_KEY": "test-key"}
    )
    result, bodies = await _run(site, lambda body: (200, _message(content)), backend, credentials, monkeypatch)

    assert result == expected
    (body,) = bodies
    system = body["system"]
    assert isinstance(system, list) and system[0] == _PREAMBLE, (
        f"system block 0 is not the Claude Code preamble: {str(system)[:120]}"
    )
    assert [block["text"][: len(start)] for block, start in zip(system[1:], own_system)] == own_system
    assert len(system) == 1 + len(own_system)


@pytest.mark.parametrize("backend", ["httpx", "sdk"])
@pytest.mark.parametrize(("site", "content", "expected", "own_system"), _SITES[:2], ids=_IDS[:2])
async def test_the_request_asking_for_the_tool_opens_with_the_preamble_too(
    site, content, expected, own_system, backend, monkeypatch
):
    """On a model that rejects a forced tool_choice the request is sent again without it; that one needs the
    preamble too, or it is a 429 under an OAuth token."""

    def reply(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (400, _REJECTION) if "tool_choice" in body else (200, _message(content))

    result, bodies = await _run(site, reply, backend, {"ANTHROPIC_AUTH_TOKEN": "sk-ant-oat-test-token"}, monkeypatch)

    assert result == expected
    forced, asked = bodies
    for body in (forced, asked):
        assert isinstance(body["system"], list) and body["system"][0] == _PREAMBLE, (
            f"system block 0 is not the Claude Code preamble: {str(body['system'])[:120]}"
        )
    assert asked["system"][-1]["text"].startswith("Respond only by calling the")


# Every place in nous/ that sends a request through an LLM client, outside the client itself
# (nous/api/anthropic_client.py), and every caller of call_with_tool_choice, which sends the payload its caller
# built. Keyed by (module, enclosing function, called expression); the value is how many such calls the function
# makes and why each request opens with the Claude Code preamble. A new site fails the guard below until it is
# reviewed and added here; a site that moves or goes away fails it too, so the list stays true.
_REVIEWED_SITES: dict[tuple[str, str, str], tuple[int, str]] = {
    ("nous/api/runner.py", "AgentRunner._call_api", "self._api.call"): (
        1,
        "the payload comes from _build_api_payload, whose system block 0 is the preamble on both prompt paths",
    ),
    ("nous/api/runner.py", "AgentRunner._call_api", "self._api.call_streaming_aggregated"): (
        1,
        "the same _build_api_payload payload as the call() beside it",
    ),
    ("nous/api/runner.py", "AgentRunner._call_api_stream", "self._api.stream"): (
        1,
        "the payload comes from _build_api_payload",
    ),
    ("nous/handlers/__init__.py", "call_background_llm", "client.call"): (
        1,
        "builds its own payload with the preamble at block 0",
    ),
    ("nous/brain/rebuild.py", "Rebuild.preview", "s.stream"): (1, "SQLAlchemy source rows for length checks"),
    ("nous/api/browser_setup.py", "BrowserSetup.finish", "probe.call"): (
        1, "fixed ChatGPT Responses test during setup, never sent to Claude"
    ),
    ("nous/api/browser_setup.py", "BrowserSetup.login", "request.stream"): (1, "incoming browser sign-in body"),
    ("nous/api/model_routes.py", "model_routes.models", "request.stream"): (1, "owner settings request body"),
    ("nous/llm/router.py", "Router._turn", "self.claude.call"): (1, "original system and turn context"),
    ("nous/llm/router.py", "Router._turn", "self.claude.call_streaming_aggregated"): (1, "same turn, aggregated"),
    ("nous/llm/router.py", "Router._stream_turn", "self.claude.stream"): (1, "original system and turn context"),
    ("nous/llm/router.py", "Router._stream_turn", "chat.stream"): (1, "turn context, compatible server omits preamble"),
    ("nous/llm/router.py", "Router.call", "self.claude.call"): (1, "unchanged request"),
    ("nous/llm/router.py", "Router.route", "client.call"): (1, "original system blocks, even on fallback"),
    ("nous/llm/router.py", "Router.stream", "self.claude.stream"): (1, "unchanged stream request"),
    ("nous/llm/router.py", "Router._goal_stream", "self.claude.stream"): (1, "unchanged stream request"),
    ("nous/llm/router.py", "Router.call_streaming_aggregated", "self.claude.call_streaming_aggregated"): (
        1, "unchanged stream request"
    ),
    ("nous/handlers/__init__.py", "_request_tool", "client.call"): (
        3,
        "sends the payload of one of the reviewed call_with_tool_choice callers below, all of which put the "
        "preamble at block 0; the requests asking for the tool or for JSON append to that list, so block 0 stays",
    ),
    ("nous/handlers/__init__.py", "call_background_llm_structured", "call_with_tool_choice"): (
        1,
        "builds its own payload with the preamble at block 0",
    ),
    ("nous/dag/fix_executor.py", "choose_action_llm", "call_with_tool_choice"): (
        1,
        "system is [preamble]; test_the_request_opens_with_the_claude_code_preamble sends it",
    ),
    ("nous/heart/query_expansion.py", "QueryExpander._call_haiku", "call_with_tool_choice"): (
        1,
        "system is [preamble, own prompt]; test_the_request_opens_with_the_claude_code_preamble sends it",
    ),
    ("nous/api/builtin_tools.py", "_analysed", "client.call"): (
        1,
        "system is [preamble, own prompt]; test_the_request_opens_with_the_claude_code_preamble sends it",
    ),
    ("nous/api/attachment_store.py", "_transcribe_and_ingest_pdf", "llm_client.call"): (
        1,
        "system is [preamble, own prompt]; test_the_request_opens_with_the_claude_code_preamble sends it",
    ),
    ("nous/heart/night_question.py", "_call", "client.call"): (
        1, "the shared _payload starts with the preamble, checked in test_night_question",
    ),
    ("nous/heart/later_news.py", "_ask", "client.call"): (
        1, "uses the shared _payload and appends the instruction after the preamble, checked in test_later_news",
    ),
    ("nous/heart/shelf_life.py", "label_notes", "client.call"): (
        1, "uses the shared _payload with the preamble first, checked in test_shelf_life",
    ),
    ("nous/heart/dreaming.py", "Dreaming.sleep", "self.client.call"): (
        1, "the shared _payload opens with the preamble, tested in test_dreaming",
    ),
    ("nous/heart/dreaming.py", "Dreaming._pick", "self.client.call"): (
        2, "both picker branches use _payload, with system block 0 checked at the HTTP transport in test_dreaming",
    ),
    ("nous/heart/replacement.py", "judge", "client.call"): (
        1,
        "the replacement batch opens with the preamble at block 0, followed by the scope and verdict prompt",
    ),
    ("nous/heart/admission.py", "AdmissionLLMClient.complete", "self._client.call"): (
        1,
        "builds its own payload with the preamble at block 0",
    ),
    ("nous/telegram_bot.py", "NousTelegramBot._chat_streaming", "self._http.stream"): (
        1,
        "not an LLM client: a plain httpx client posting to Nous's own REST endpoint /chat/stream",
    ),
    ("nous/peers/protocol.py", "read", "request.stream"): (1, "incoming message of a connected Nous"),
    ("nous/peers/transport.py", "post", "client.stream"): (1, "delivery to a connected Nous, no model"),
    ("nous/mcp_client/oauth.py", "_request", "client.stream"): (
        1,
        "not an LLM client: the MCP client's guarded httpx client sending one OAuth request (discovery, registration, "
        "the code exchange, a refresh) to an external MCP server or its sign-in provider (F112 PR 2d)",
    ),
    ("nous/api/service_credential_routes.py", "build_service_credential_routes.read_body", "request.stream"): (
        1,
        "Starlette reads the incoming service configuration or key update, capped at 64 KiB before JSON parsing",
    ),
    ("nous/integrations/service_request.py", "request_output", "client.stream"): (
        1,
        "a guarded httpx client posts the owner's fixed service request and reads bounded output bytes",
    ),
    ("nous/api/safe_fetch.py", "_get_pinned", "client.stream"): (
        1,
        "not an LLM client: a fresh httpx client per request, fetching the web page or skill file a URL names for "
        "web_fetch and learn_skill, from an address that passed the public-address check",
    ),
    ("nous/judge/jev_judge.py", "JevJudge._send", "client.stream"): (
        1,
        "not an Anthropic request: a fresh httpx client per request posting the second outside judge's record to "
        "TypeSafe's System One API (F118), whose request has no system blocks",
    ),
    ("nous/api/judge_second_routes.py", "_parse", "request.stream"): (
        1,
        "not a request: the body of an incoming request to the second judge's settings routes (F118 PR 3), read "
        "from Starlette's stream and refused past 4096 bytes",
    ),
    ("nous/heart/entity_profile.py", "_ReplySeen.call", "(via or self._client).call"): (
        1,
        "passes on, unchanged, the payload call_background_llm_structured built with the preamble at block 0 "
        "(F119: the wrapper only notes that a reply came back)",
    ),
    ("nous/judge/model_judge.py", "_ModelAsked.call", "(via or self._client).call"): (
        1,
        "passes on, unchanged, the payload call_background_llm_structured built with the preamble at block 0 "
        "(the outside judge's wrapper only notes the model)",
    ),
    ("nous/judge/brief_judge.py", "_LastReply.call", "(via or self._client).call"): (
        1,
        "passes on, unchanged, the payload call_background_llm_structured built with the preamble at block 0 "
        "(the brief judge's wrapper only keeps the reply)",
    ),
    ("nous/api/tool_loading_routes.py", "_parse", "request.stream"): (
        1,
        "not a request: the body of an incoming request to the tool-loading route (F120), read from Starlette's "
        "stream and refused past 16384 bytes",
    ),
    ("nous/api/chat_voice.py", "_body", "request.stream"): (
        1, "Starlette reads a bounded JSON request for read aloud.",
    ),
    ("nous/api/chat_voice.py", "Voice._fetch", "client.stream"): (
        1, "Deepgram returns MP3 speech over HTTP. No chat prompt or completion.",
    ),
    ("nous/api/owner_chat.py", "build_owner_chat_routes.search", "request.stream"): (
        1,
        "Starlette reads the incoming chat search body with a 4 KiB limit",
    ),
    ("nous/api/chat_files.py", "read_upload", "request.stream"): (
        1,
        "Starlette streams the raw body of an owner chat upload up to the detected type's byte limit (F127)",
    ),
    ("nous/api/goal_routes.py", "_bounded_body", "request.stream"): (
        1,
        "not a request: the body of an owner's upload of a goal attachment (F114), read from Starlette's stream and "
        "refused past its base64 size",
    ),
}
_REQUEST_METHODS = frozenset({"call", "stream", "call_streaming_aggregated"})


def _request_sites() -> Counter[tuple[str, str, str]]:
    root = Path(nous.__file__).parent
    found: Counter[tuple[str, str, str]] = Counter()
    for path in sorted(root.rglob("*.py")):
        module = path.relative_to(root.parent).as_posix()
        if module == "nous/api/anthropic_client.py":
            continue

        def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    visit(child, (*scope, child.name))
                    continue
                if isinstance(child, ast.Call):
                    func = child.func
                    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                    if (
                        isinstance(func, ast.Attribute) and name in _REQUEST_METHODS
                    ) or name == "call_with_tool_choice":
                        found[(module, ".".join(scope), ast.unparse(func))] += 1
                visit(child, scope)

        visit(ast.parse(path.read_text("utf-8")), ())
    return found


def test_every_request_site_is_reviewed_for_the_preamble():
    """A request built anywhere in nous/ must open with the preamble; this lists every site that sends one."""
    found = _request_sites()
    reviewed = {site: count for site, (count, _reason) in _REVIEWED_SITES.items()}
    new = {site: n for site, n in found.items() if reviewed.get(site) != n}
    gone = {site: n for site, n in reviewed.items() if found.get(site) != n}
    assert not new and not gone, (
        f"request sites changed; put the preamble at system block 0 and review _REVIEWED_SITES. "
        f"unreviewed or changed: {new}; reviewed but not found: {gone}"
    )


# Modules under nous/ that may reach the Messages API without the shared client, each with the reason. Every
# other module is an offender in the guard below, and an entry that no longer reaches the API fails it too.
_DIRECT_API_MODULES: dict[str, str] = {
    "api/anthropic_client.py": "the shared client itself",
    "browser/loop.py": (
        "F100's inner loop posts its payload as is: the SDK backend, which prod uses (api_backend defaults to "
        "sdk), drops toolset_name, context_management and the top-level cache_control the browser toolset "
        "needs. Its auth headers are the httpx client's (test_browser_task.py::TestApiCaller compares them), "
        "and test_every_request_opens_with_the_preamble pins CLAUDE_CODE_PREAMBLE at system block 0 of every "
        "request it builds. It leaves thinking at the model default on purpose (no with_default_thinking). "
        "F108: with a recorder (make_api_caller's recorder, from loop.set_recorder) each call is one browser_step "
        "row and each HTTP try one of its attempts; recording reads the response and never changes the request "
        "(test_model_call_bypasses.py::test_browser_loop_still_opens_with_the_preamble)."
    ),
}


def _direct_api_modules() -> list[str]:
    root = Path(nous.__file__).resolve().parent
    direct = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        sdk = any(
            (isinstance(node, ast.Import) and any(a.name.split(".")[0] == "anthropic" for a in node.names))
            or (isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "anthropic")
            for node in ast.walk(tree)
        )
        if sdk or "/v1/messages" in text:
            direct.append(path.relative_to(root).as_posix())
    return direct


def _unreviewed(direct: list[str], allowed: dict[str, str]) -> tuple[list[str], list[str]]:
    return [m for m in direct if m not in allowed], [m for m in allowed if m not in direct]


def test_only_the_client_module_talks_to_the_messages_api_directly():
    # The call-site guard above follows calls on an LLM client. A module could still reach the API without one:
    # its own SDK client, or an HTTP post to the endpoint. Neither is reviewed for the preamble or for
    # with_default_thinking, so both may appear only in the modules listed, with a reason, in _DIRECT_API_MODULES.
    offenders, stale = _unreviewed(_direct_api_modules(), _DIRECT_API_MODULES)
    assert offenders == [] and stale == [], f"not reviewed: {offenders}; listed but no longer direct: {stale}"


def test_the_direct_api_allowlist_still_fails_for_any_other_module():
    # Mutation check: drop an entry and its module is an offender; list a module that is not direct and it is stale.
    direct = _direct_api_modules()
    assert "browser/loop.py" in direct
    trimmed = {k: v for k, v in _DIRECT_API_MODULES.items() if k != "browser/loop.py"}
    assert _unreviewed(direct, trimmed)[0] == ["browser/loop.py"]
    assert _unreviewed(direct, {**_DIRECT_API_MODULES, "no_such.py": "x"})[1] == ["no_such.py"]
