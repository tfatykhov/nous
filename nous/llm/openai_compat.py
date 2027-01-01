"""Text and single-schema jobs over an owner's OpenAI-compatible endpoint."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
import uuid
from collections import OrderedDict
from contextlib import aclosing
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from referencing import Registry

from nous.api.preamble import CLAUDE_CODE_PREAMBLE
from nous.llm import provider_log
from nous.llm.capabilities import effort, split_input
from nous.observability.model_calls import open_scope
from nous.security.guarded_http import guarded_client, quiet_requests, url_problem

_HOME = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))


class ProviderError(Exception):
    """Only fixed messages and validated token counts cross the transport boundary."""

    usage: dict[str, int] | None = None

    def __init__(self, *args, status=None):
        super().__init__(*args)
        self.status = status


# Thinking counts against the limit on most servers, so a job's limit of 64 can end before the first word.
LEAST_OUTPUT = 2048


class InputTooLong(ProviderError):
    """The embedding server explicitly refused the input length."""


class ContextFull(ProviderError):
    """Never include the provider's error text, which can contain the whole prompt."""

    def __init__(self, size=None, limit=None):
        super().__init__("Context limit exceeded")
        self.size = size
        self.limit = limit

    def __str__(self):
        size = f"about {self.size:,} tokens" if self.size else "too large"
        limit = f"{self.limit:,} tokens" if self.limit else "not reported"
        return (
            f"The request is {size}. The model’s context limit is {limit}. "
            "Choose a larger context in Models or enable tool loading in Limits and tools."
        )


def check_context(body):
    if not isinstance(body, dict):
        return
    error = body.get("error", body)
    if not isinstance(error, dict):
        return
    codes = ("context_length_exceeded", "exceed_context_size_error")
    if error.get("type") in codes or error.get("code") in codes:

        def count(key):
            value = error.get(key)
            return value if type(value) is int and 0 < value <= 100_000_000 else None

        raise ContextFull(count("n_prompt_tokens"), count("n_ctx"))


class EffortRefused(ProviderError):
    """An explicit refusal before any output, safe to retry without effort."""


def check_effort(body):
    if not isinstance(body, dict):
        return
    error = body.get("error", body)
    if not isinstance(error, dict):
        return
    message = str(error.get("message", "")).lower()
    if error.get("param") in ("reasoning_effort", "reasoning.effort", "reasoning") or any(
        field in message for field in ("reasoning_effort", "reasoning.effort")
    ):
        raise EffortRefused("Server refused reasoning effort")


class CompletionLimitRequired(ProviderError):
    """The server explicitly requested max_completion_tokens instead."""


class Unsupported(ProviderError):
    """A text-only job cannot send this request to any destination."""


def home(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(urlsplit(address).hostname)
        return not getattr(ip, "scope_id", None) and any(ip in net for net in _HOME)
    except ValueError:
        return False


def patience(address: str) -> httpx.Timeout:
    """A home server may need minutes to read a long conversation before its first word."""
    return httpx.Timeout(300 if home(address) else 60, connect=10)


def validate_address(address: str) -> str:
    address = address.strip().rstrip("/")
    private = home(address)
    host = urlsplit(address).hostname or ""
    if url_problem(address, frozenset([host]) if private else frozenset()) or "?" in address or "#" in address:
        raise ValueError("Use HTTPS or HTTP with a private network IP, without credentials, query or fragment.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not private and (not ip.is_global or ip.is_multicast):
            raise ValueError("Use a private network or public server address.")
    return address


def usage_of(result):
    usage = result.get("usage") or {}
    count = {
        key: usage[name]
        for key, name in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"))
        if name in usage
    }
    if not all(type(n) is int and n >= 0 for n in count.values()):
        raise ProviderError("Invalid token counts")
    total = usage.get("total_tokens")
    if len(count) == 2 and type(total) is int:  # Gemini leaves its paid thinking out of completion_tokens
        count["output_tokens"] = max(count["output_tokens"], total - count["input_tokens"])
    split_input(count, usage.get("prompt_tokens_details"))
    return count


def budget_usage(usage, request, reply, scope):
    """Keep reported counts. Fill gaps using the context estimator's four characters per token."""
    if "input_tokens" in usage and "output_tokens" in usage:
        return
    for field, value in (("input_tokens", request), ("output_tokens", reply)):
        if field not in usage:
            size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
            estimate = max(1, (size + 3) // 4)
            if field == "input_tokens":
                estimate -= usage.get("cache_read_input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)
            usage[field] = max(0, estimate)
    if scope:
        scope.usage_estimated = True
        scope.observe_usage(usage)


def check_limit(status, response, data, reason):
    if status in (400, 413, 422) and data:
        try:
            body = response.json()
        except ValueError:
            return
        if isinstance(body, list) and body:  # Google wraps its error in a list.
            body = body[0]
        check_context(body)
        if status in (400, 422) and "reasoning_effort" in data:
            check_effort(body)
        error = body.get("error") if isinstance(body, dict) else None
        if status != 400 or "max_tokens" not in data or not isinstance(error, dict):
            return
        message = error.get("message", "").lower().replace("'", "").replace('"', "")
        if (error.get("param") == "max_tokens" or "max_tokens" in message) and (
            "use max_completion_tokens instead" in message
        ):
            raise CompletionLimitRequired(reason)


async def request(address, key, path, data=None, scope=None):
    """The address is the API base including its version. Never follow a redirect, even on the same host."""
    private = frozenset([urlsplit(address).hostname]) if home(address) else frozenset()
    start = time.monotonic()
    status = None
    reason = "Server unavailable"
    try:
        with quiet_requests():
            timeout = patience(address) if path == "/chat/completions" else 60
            async with guarded_client(private, 8 * 1024 * 1024, origin=address, timeout=timeout) as client:
                headers = {"Authorization": "Bearer " + key} if key else {}
                response = await client.request(
                    "GET" if data is None else "POST", address + path, json=data, headers=headers
                )
                status = response.status_code
                if response.is_success:
                    result = response.json()
                    if isinstance(result, dict) and (not key or key not in json.dumps(result, ensure_ascii=False)):
                        reason = None
                        return result
                    reason = "Invalid response"
                else:
                    reason = "Server refused request" if status in (400, 404, 405, 415, 422) else "Server error"
                    if path == "/embeddings" and status in (400, 413, 422):
                        # Never forward the server's message. It may echo private text.
                        detail = response.text[:4096].lower()
                        if status == 413 or any(
                            phrase in detail
                            for phrase in (
                                "context_length_exceeded",
                                "context length",
                                "input too long",
                                "input is too long",
                                "maximum input length",
                                "exceeds the maximum",
                                "too many tokens",
                                "token limit",
                            )
                        ):
                            raise InputTooLong("The embedding input was too long", status=status)
                    check_limit(status, response, data, reason)
    except ContextFull:
        reason = "Context limit exceeded"
        raise
    except (CompletionLimitRequired, InputTooLong, EffortRefused):
        raise
    except (httpx.TimeoutException, TimeoutError):
        reason = "Timed out"
    except Exception:
        pass
    finally:
        if scope:
            scope.attempt(status, reason, None, 1000 * (time.monotonic() - start))
    if reason == "Timed out":
        raise TimeoutError(reason)
    raise ProviderError(reason, status=status)


async def complete(address, key, data, scope=None):
    while True:
        try:
            return await request(address, key, "/chat/completions", data, scope)
        except CompletionLimitRequired:
            data = data.copy()
            data["max_completion_tokens"] = data.pop("max_tokens")
        except ProviderError as exc:
            # Gemini refuses a form with long lists in lists. The answer is still checked against the full form.
            shorter = _without_list_limits(data)
            if str(exc) != "Server refused request" or shorter == data:
                raise
            data = shorter


def _without_list_limits(value):
    if isinstance(value, dict):
        return {k: _without_list_limits(v) for k, v in value.items() if k != "maxItems" or not isinstance(v, int)}
    return [_without_list_limits(v) for v in value] if isinstance(value, list) else value


def closed(schema):
    """Only opt into strict output for a closed schema, including nested objects."""
    if isinstance(schema, list):
        return all(closed(item) for item in schema)
    if not isinstance(schema, dict):
        return True
    if schema.get("type") == "object" or "properties" in schema:
        if schema.get("additionalProperties") is not False or set(schema.get("required", [])) != set(
            schema.get("properties", {})
        ):
            return False
    return all(closed(value) for value in schema.values())


def _text(content, *, system=False):
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not all(
        isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) for b in content
    ):
        raise Unsupported("This job needs more than text")
    return "\n".join(b["text"] for b in content if not system or b["text"] != CLAUDE_CODE_PREAMBLE)


def translate(payload, model, limit):
    messages = []
    system = _text(payload.get("system", ""), system=True)
    if system and system != CLAUDE_CODE_PREAMBLE:
        messages.append({"role": "system", "content": system})
    for item in payload["messages"]:
        if item["role"] not in ("assistant", "user"):
            raise Unsupported("This job needs a tool loop")
        messages.append({"role": item["role"], "content": _text(item["content"])})
    maximum = payload.get("max_tokens") or limit
    data = {"model": model, "messages": messages}
    if maximum:
        maximum = max(maximum, LEAST_OUTPUT)
        data["max_tokens"] = min(maximum, limit or maximum)
    tools = payload.get("tools") or []
    fmt = payload.get("output_config", {}).get("format")
    if len(tools) > 1 or tools and fmt:
        raise Unsupported("This job needs a tool loop")
    tool = tools[0] if tools else None
    if tool or fmt:
        schema = tool["input_schema"] if tool else fmt["schema"]
        data["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": tool["name"] if tool else "answer", "schema": schema},
        }
        if closed(schema):
            data["response_format"]["json_schema"]["strict"] = True
    return data, tool


def parse(result, data, tool, log=None):
    from nous.api.models import ApiResponse

    try:
        count = usage_of(result)
        if log is not None:
            log.usage = count.copy()
        choice = result["choices"][0]
        stop = {"stop": "end_turn", "length": "max_tokens"}[choice["finish_reason"]]
        content = choice["message"]["content"]
        if not isinstance(content, str) or not content.strip() or choice["message"].get("refusal"):
            raise ProviderError("No answer")
        blocks = [{"type": "text", "text": content}]
        if "response_format" in data and stop != "max_tokens":
            value = json.loads(content)
            schema = data["response_format"]["json_schema"]["schema"]
            Draft202012Validator(schema, registry=Registry()).validate(value)
            if tool:
                blocks = [{"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex, "name": tool["name"], "input": value}]
                stop = "tool_use"
        return ApiResponse(content=blocks, stop_reason=stop, usage=count or None)
    except Exception:
        raise ProviderError("Answer did not fit the request") from None


class OpenAICompatible:
    supports_call_context = True

    def __init__(self, directory, recorder=None):
        self.directory = directory
        self.recorder = recorder
        # Opaque provider state stays out of tool blocks, transcripts and call logs.
        self._google_signatures: OrderedDict[str, str] = OrderedDict()
        self._refused_effort = directory.refused_effort

    async def responses(self, payload, data, address, send, ctx):
        key = (address, data["model"])
        level = effort(payload, data, address, self.directory.settings.thinking_mode, choice=ctx.effort if ctx else "")
        if level and key not in self._refused_effort:
            data["reasoning_effort"] = level
        started = False
        try:
            async with aclosing(send()) as events:
                async for event in events:
                    started = True
                    yield event
        except ProviderError as exc:
            # A server may refuse effort in words we do not know: try once without it, before any output.
            refused = isinstance(exc, EffortRefused) or str(exc) == "Server refused request"
            if (ctx and ctx.single_attempt) or started or not refused or not data.pop("reasoning_effort", None):
                raise
            async with aclosing(send()) as events:
                async for event in events:
                    self._refused_effort.add(key)  # Only once it worked without effort.
                    yield event

    async def call(self, payload, *, call_context=None):
        target = payload["model"]
        if target.startswith("ChatGPT/"):
            from nous.llm import chat, plan_inference

            model = plan_inference.prepare(payload)
            data, tool = translate(payload, model.name, model.output)
            answer = chat.Answer()
            with (
                open_scope(self.recorder, payload, call_context, "call") as scope,
                provider_log.Call(scope, call_context, target) as log,
            ):
                def send_plan():
                    return plan_inference.chunks(self.directory, call_context, data, log)

                async with aclosing(self.responses(payload, data, None, send_plan, call_context)) as events:
                    async for chunk in events:
                        answer.add(chunk)
                log.usage = answer.usage.copy()
                budget_usage(answer.usage, data, "".join(answer.text), scope)
                response = answer.finish(data, "")
                if tool:
                    value = json.loads(response.content[0]["text"])
                    response.content[:] = [
                        {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex, "name": tool["name"], "input": value}
                    ]
                    response.stop_reason = "tool_use"
                if scope:
                    scope.finish(response)
                return response
        server, model = self.directory.lookup(target)
        server, model = server.model_copy(), model.model_copy()
        data, tool = translate(payload, model.name, model.output)
        with (
            open_scope(self.recorder, payload, call_context, "call") as scope,
            provider_log.Call(scope, call_context, target) as log,
        ):
            async def send():
                if self.directory.lookup(target) != (server, model):
                    raise ProviderError("Model settings changed")
                if call_context and self.directory.stays_home(call_context.purpose) and not home(server.address):
                    raise ProviderError("The job must stay on the home network")
                yield await complete(server.address, self.directory.key(server), data, log)

            async with aclosing(self.responses(payload, data, server.address, send, call_context)) as events:
                result = await anext(events)
            response = parse(result, data, tool, log)
            response.usage = response.usage or {}
            budget_usage(response.usage, data, response.content, scope)
            if scope:
                scope.finish(response)
            return response


async def probe(server, model, key):
    """No user text. Keep a refusal separate from an unknown capability on a failed connection."""
    from nous.heart.date_window import _WINDOW_SCHEMA

    schema = {
        "type": "object",
        "properties": {"color": {"type": "string", "enum": ["blue"]}},
        "required": ["color"],
        "additionalProperties": False,
    }
    tool = {"name": "choose", "description": "Pick blue", "parameters": schema}
    base = {"model": model, "messages": [{"role": "user", "content": "Choose blue."}], "max_tokens": LEAST_OUTPUT}

    failures = {}

    async def check(mode):
        data = base.copy()
        if mode == "tools":
            data.update(
                tools=[{"type": "function", "function": tool}],
                tool_choice={"type": "function", "function": {"name": "choose"}},
            )
        if mode == "schema":
            data["messages"] = [
                {"role": "user", "content": "Does the word blue contain a date? Return has_date as false."}
            ]
            data["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "date_window", "schema": _WINDOW_SCHEMA},
            }
        if mode == "images":
            import base64
            import io

            from PIL import Image

            image = io.BytesIO()
            Image.new("RGB", (64, 64), "blue").save(image, "PNG")
            url = "data:image/png;base64," + base64.b64encode(image.getvalue()).decode()
            data["messages"] = [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": url}},
                        {"type": "text", "text": "Name the solid color in this image. One word."},
                    ],
                }
            ]
        start = time.monotonic()
        try:
            async with asyncio.timeout(15):
                if mode == "stream":
                    from nous.llm.chat import Answer, chunks

                    answer = Answer()
                    data.update(stream=True, stream_options={"include_usage": True})
                    async for chunk in chunks(server.address, key, data, None):
                        answer.add(chunk)
                    return bool(answer.text and answer.reason == "stop")
                result = await complete(server.address, key, data)
            message = result["choices"][0]["message"]
            if mode == "tools":
                call = message["tool_calls"][0]["function"]
                return call["name"] == "choose" and json.loads(call["arguments"]) == {"color": "blue"}
            if mode == "schema":
                answer = json.loads(message["content"])
                return Draft202012Validator(_WINDOW_SCHEMA).is_valid(answer) and answer["has_date"] is False
            if mode == "images":
                return "blue" in message["content"].lower() or None
            if message["content"].strip():
                return max(0.001, round(time.monotonic() - start, 3))
        except ProviderError as exc:
            failures[mode] = provider_log.reason(exc)
            if mode != "seconds" and str(exc) == "Server refused request":
                return False
        except TimeoutError:
            failures[mode] = "Timed out"
        except (ValueError, KeyError, AttributeError, IndexError, TypeError):
            pass
        return None

    modes = ("seconds", "tools", "schema", "images", "stream")
    start = time.monotonic()
    results = dict(zip(modes, await asyncio.gather(*(check(mode) for mode in modes)), strict=True))
    elapsed = results["seconds"] or time.monotonic() - start
    provider_log.test_result(server.name, model, elapsed, results, failures)
    return results
