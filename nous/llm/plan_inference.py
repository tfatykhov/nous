"""ChatGPT plan transport. Full Responses history, no remote conversation state."""

from __future__ import annotations

import json
import time
import uuid
from contextlib import aclosing

import httpx

from nous.llm import plan_session as session
from nous.llm.jobs import Model, plan_group
from nous.llm.openai_compat import ContextFull, EffortRefused, check_context, check_effort
from nous.llm.plan_session import RESOURCE, PlanError
from nous.security.guarded_http import guarded_client, quiet_requests


def group_for(ctx):
    if session.owner_request.get() is False or not ctx:
        raise PlanError("This request cannot use a ChatGPT plan.")
    origin = ctx.plan_origin
    # A companion action uses worker routing but keeps its background-check grant.
    group = plan_group(ctx.purpose, origin)
    if origin in ("guest", "mcp") or not group:
        raise PlanError("This job cannot use a ChatGPT plan.")
    if group == "chat" and not (origin == "chat" or (origin == "interactive" and session.owner_request.get())):
        raise PlanError("ChatGPT needs a verified owner chat.")
    return group


class PlanTurn:
    """Ephemeral data scoped to one turn, sign-in and model. Never part of the conversation."""

    def __init__(self, binding):
        self.binding = binding
        self.state = ""
        self.uncached = False


def _cache_id(vault, directory, ctx, ref):
    # The random host namespace survives restarts. Neither local identifiers nor account labels go on the wire.
    conversation = ctx.session_id or ctx.subtask_id or ctx.turn_id
    if not conversation:
        return None
    name = json.dumps([ref, directory.agent, str(conversation), str(ctx.subtask_id or "")])
    return str(uuid.uuid5(uuid.UUID(vault.data["host"]), name))


class CacheRefused(PlanError):
    pass


def _check_cache(error):
    # Recognize only a specific refusal. A general model or permission error must not cause another attempt.
    problem = error.get("error", error) if isinstance(error, dict) else None
    if isinstance(problem, dict):
        text = " ".join(str(problem.get(k, "")) for k in ("param", "message", "code")).lower()
        if any(name in text for name in ("session-id", "thread-id", "prompt_cache_key", "x-codex-turn-state")):
            raise CacheRefused("ChatGPT refused cache settings.")


def request_body(data, rules=()):
    items = []
    body = dict(model=data["model"], store=False, stream=True, input=items)
    if "reasoning_effort" in data:
        body["reasoning"] = {"effort": data["reasoning_effort"]}
    for message in data["messages"]:
        role, content = message["role"], message["content"]
        if role == "system":
            # Only trusted, still-present sections can move. Do not parse headings in text from a tool or memory.
            fixed = []
            for rule in rules:
                if rule in content:
                    fixed.append(rule)
                    content = content.replace(rule, "", 1)
            if fixed:
                items.append(dict(role="developer", content="\n\n".join(fixed)))
            if content.strip():
                body["instructions"] = content.strip()
        elif role == "tool":
            items.append(dict(type="function_call_output", call_id=message["tool_call_id"], output=content))
        else:
            if isinstance(content, list):
                if any(p["type"] != "text" for p in content):
                    raise PlanError("ChatGPT plan requests support text and local tools only.")
                content = "\n".join(p["text"] for p in content)
            if content:
                items.append(dict(role=role, content=content))
            for call in message.get("tool_calls", []):
                items.append(dict(type="function_call", namespace="nous", call_id=call["id"], **call["function"]))
    if data.get("tools"):
        functions = [dict(type="function", **item["function"], strict=False) for item in data["tools"]]
        choice = data.get("tool_choice", "auto")
        if isinstance(choice, dict):
            functions = [t for t in functions if t["name"] == choice["function"]["name"]]
            if not functions:
                raise PlanError("The required tool is unavailable.")
            choice = "required"
        body["tools"] = [dict(type="namespace", name="nous", description="Tools run locally by Nous.", tools=functions)]
        body["tool_choice"] = choice
        if data.get("parallel_tool_calls") is False:
            body["parallel_tool_calls"] = False
    if "response_format" in data:
        fmt = data["response_format"]["json_schema"]
        body["text"] = {"format": {"type": "json_schema", "strict": False, **fmt}}
    return body


def prepare(payload):
    def media(content):
        return isinstance(content, list) and any(
            b["type"] in ("image", "document") or b["type"] == "tool_result" and media(b.get("content"))
            for b in content
        )

    if any(media(m["content"]) for m in payload["messages"]):
        raise PlanError("ChatGPT plan requests support text and local tools only.")
    slug = payload["model"].removeprefix("ChatGPT/")
    return Model(server="ChatGPT", name=slug, output=payload.get("max_tokens"))


def completed(response, sent, limit):
    if response.get("status", "completed") != "completed":
        raise PlanError("ChatGPT did not finish this answer.")
    calls = []
    text = []
    for item in response["output"]:
        if item["type"] == "message":
            for part in item["content"]:
                if part["type"] != "output_text":
                    raise PlanError("ChatGPT declined this request.")
                text.append(part["text"])
        elif item["type"] == "function_call":
            if item.get("namespace") != "nous" or item.get("status", "completed") != "completed":
                raise PlanError("Invalid ChatGPT tool call.")
            calls.append(dict(type="function", function=dict(name=item["name"], arguments=item["arguments"])))
        elif item["type"] != "reasoning":
            raise PlanError("Unsupported ChatGPT output.")
    final = "".join(text)
    if sent and sent != final:
        raise PlanError("ChatGPT returned inconsistent text.")
    usage = response.get("usage") or {}
    count = len(final.encode()) + sum(len(c["function"]["arguments"].encode()) for c in calls)
    # Not output_tokens: it also counts the reasoning, and the owner has already seen this answer.
    if count > limit:
        raise PlanError("ChatGPT reached this job’s answer limit.")
    message = dict(content="" if sent else final, tool_calls=calls)
    return dict(
        choices=[dict(message=message, finish_reason="tool_calls" if calls else "stop")],
        usage={
            name: usage[k]
            for k, name in (
                ("input_tokens", "prompt_tokens"),
                ("output_tokens", "completion_tokens"),
                ("input_tokens_details", "prompt_tokens_details"),
            )
            if k in usage
        },
    )


async def read(response, ref, generation, key, limit, effort=False, cache=False):
    if response.status_code != 200:
        await response.aread()
        try:
            check_context(response.json())
            if cache and response.status_code in (400, 422):
                _check_cache(response.json())
        except ValueError:
            pass
        if effort and response.status_code in (400, 422):
            raise EffortRefused("Server refused request")
        await session.rejected(ref, generation, session.response_code(response), response.status_code)
    sent = ""
    pending = ""
    size = 0
    started = False
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        event = json.loads(line[5:])
        if key in json.dumps(event, ensure_ascii=False):
            raise PlanError("Invalid ChatGPT reply.")
        kind = event["type"]
        if kind.startswith(("response.output_", "response.function_call_", "response.reasoning")):
            started = True
        if kind in ("error", "response.failed", "response.incomplete"):
            check_context(event.get("response", event))
            if cache and not started:
                _check_cache(event.get("response", event))
            if effort and not started:
                check_effort(event.get("response", event))
            await session.rejected(ref, generation, session.failure(event.get("response", event)))
        if kind in ("response.output_text.delta", "response.function_call_arguments.delta"):
            # No server-side cap on this route: stop here, also inside partial tool arguments.
            delta = event["delta"]
            size += len(delta.encode())
            if size > limit:
                raise PlanError("ChatGPT reached this job’s answer limit.")
            if kind == "response.output_text.delta" and delta:
                # Never publish a reflected bearer split across stream events.
                pending += delta
                if key in pending:
                    raise PlanError("Invalid ChatGPT reply.")
                prefix = min(len(pending), len(key) - 1)
                while prefix and not pending.endswith(key[:prefix]):
                    prefix -= 1
                safe, pending = pending[: len(pending) - prefix], pending[len(pending) - prefix :]
                if safe:
                    sent += safe
                    yield {"choices": [{"delta": {"content": safe}}]}
        elif kind == "response.completed":
            result = completed(event["response"], sent + pending, limit)
            if pending:
                yield {"choices": [{"delta": {"content": pending}}]}
            yield result
            return
    raise PlanError("ChatGPT did not finish this answer.")


async def chunks(directory, ctx, data, log):
    for cached in (True, False):
        async with aclosing(_attempt(directory, ctx, data, log, cached)) as events:
            try:
                async for event in events:
                    yield event
                return
            except CacheRefused:
                if ctx.turn_model and ctx.turn_model.plan:
                    ctx.turn_model.plan.uncached = True


async def _attempt(directory, ctx, data, log, cached):
    # Keep recording preflight failures, but log only attempts actually sent.
    scope = log.scope
    start = time.monotonic()
    status = None
    reason = "ChatGPT unavailable"
    group = group_for(ctx)
    if not directory.profile.chatgpt:
        raise PlanError("ChatGPT is off in Models.")
    turn = ctx.turn_model
    body = request_body(data, turn.plan_rules if turn else ())
    try:
        async with guarded_client(
            frozenset(), 8 * 1024 * 1024, timeout=httpx.Timeout(60, read=300), origin=RESOURCE
        ) as client:
            async with session.locked() as vault:
                account = vault.current()
                session.check(account, group, data["model"])
                await session.refresh(vault, account)
                session.check(account, group, data["model"])
                if not directory.profile.chatgpt:
                    raise PlanError("ChatGPT is off in Models.")
                if directory.stays_home(ctx.job):
                    raise PlanError("The job must stay on the home network.")
                ref, generation = vault.data["active"], account["generation"]
                key = account["tokens"]["access_token"]
                cache_id = _cache_id(vault, directory, ctx, ref)
                binding = (ref, generation, data["model"], cache_id, ctx.turn_id)
                if turn and (turn.plan is None or turn.plan.binding != binding):
                    turn.plan = PlanTurn(binding)
                plan = turn.plan if turn else None
                headers = {"Authorization": "Bearer " + key}
                if cached and cache_id and not (plan and plan.uncached):
                    headers["session-id"] = headers["thread-id"] = body["prompt_cache_key"] = cache_id
                    if plan and plan.state:
                        headers["x-codex-turn-state"] = plan.state
                req = client.build_request("POST", RESOURCE + "/responses", headers=headers, json=body)
                scope = log
                with quiet_requests():
                    response = await client.send(req, stream=True)
            try:
                status = response.status_code
                limit = 4 * data.get("max_tokens", 8192)
                cache = "prompt_cache_key" in body
                if plan and cache and status == 200 and "x-codex-turn-state" in response.headers:
                    states = response.headers.get_list("x-codex-turn-state")
                    state = states[0] if len(states) == 1 else ""
                    plan.state = state if len(state) <= 4096 and state.isascii() and state.isprintable() else ""
                async with aclosing(read(response, ref, generation, key, limit, "reasoning" in body, cache)) as events:
                    async for event in events:
                        yield event
                reason = None
            finally:
                await response.aclose()
    except CacheRefused:
        reason = "Server refused request"
        raise
    except ContextFull:
        reason = "Context limit exceeded"
        raise
    except (PlanError, EffortRefused):
        raise
    except Exception:
        raise PlanError(session.UNAVAILABLE) from None
    finally:
        if scope:
            scope.attempt(status, reason, None, 1000 * (time.monotonic() - start))
