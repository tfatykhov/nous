"""Text and single-schema jobs over an owner's OpenAI-compatible endpoint."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
import uuid
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from referencing import Registry

from nous.api.preamble import CLAUDE_CODE_PREAMBLE
from nous.observability.model_calls import open_scope
from nous.security.guarded_http import guarded_client, quiet_requests, url_problem

_HOME = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))


class ProviderError(Exception):
    """Only fixed messages cross the transport boundary."""


class Unsupported(ProviderError):
    """A text-only job cannot send this request to any destination."""


def home(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(urlsplit(address).hostname)
        return not getattr(ip, "scope_id", None) and any(ip in net for net in _HOME)
    except ValueError:
        return False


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


async def request(address, key, path, data=None, scope=None):
    """The address is the API base including its version. Never follow a redirect, even on the same host."""
    private = frozenset([urlsplit(address).hostname]) if home(address) else frozenset()
    start = time.monotonic()
    status = None
    reason = "Server unavailable"
    try:
        with quiet_requests():
            async with guarded_client(private, 8 * 1024 * 1024, origin=address, timeout=60) as client:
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
    except (httpx.TimeoutException, TimeoutError):
        reason = "Timed out"
    except Exception:
        pass
    finally:
        if scope:
            scope.attempt(status, reason, None, 1000 * (time.monotonic() - start))
    if reason == "Timed out":
        raise TimeoutError(reason)
    raise ProviderError(reason)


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
            "json_schema": {"name": tool["name"] if tool else "answer", "schema": schema, "strict": True},
        }
    return data, tool


def parse(result, data, tool):
    from nous.api.models import ApiResponse

    try:
        choice = result["choices"][0]
        stop = {"stop": "end_turn", "length": "max_tokens"}[choice["finish_reason"]]
        content = choice["message"]["content"]
        if not isinstance(content, str) or not content.strip() or choice["message"].get("refusal"):
            raise ProviderError("No answer")
        usage = result.get("usage") or {}
        count = {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0)}
        if not all(type(n) is int and n >= 0 for n in count.values()):
            raise ProviderError("Invalid token counts")
        blocks = [{"type": "text", "text": content}]
        if "response_format" in data and stop != "max_tokens":
            value = json.loads(content)
            schema = data["response_format"]["json_schema"]["schema"]
            Draft202012Validator(schema, registry=Registry()).validate(value)
            if tool:
                blocks = [{"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex, "name": tool["name"], "input": value}]
                stop = "tool_use"
        return ApiResponse(content=blocks, stop_reason=stop, usage=count)
    except Exception:
        raise ProviderError("Answer did not fit the request") from None


class OpenAICompatible:
    supports_call_context = True

    def __init__(self, directory, recorder=None):
        self.directory = directory
        self.recorder = recorder

    async def call(self, payload, *, call_context=None):
        target = payload["model"]
        server, model = self.directory.lookup(target)
        data, tool = translate(payload, model.name, model.output)
        with open_scope(self.recorder, payload, call_context, "call") as scope:
            result = await request(server.address, self.directory.key(server), "/chat/completions", data, scope)
            response = parse(result, data, tool)
            if scope:
                scope.finish(response)
            return response


async def probe(server, model, key):
    """No user text. Keep a refusal separate from an unknown capability on a failed connection."""
    schema = {
        "type": "object",
        "properties": {"color": {"type": "string", "enum": ["blue"]}},
        "required": ["color"],
        "additionalProperties": False,
    }
    tool = {"name": "choose", "description": "Pick blue", "parameters": schema}
    base = {"model": model, "messages": [{"role": "user", "content": "Choose blue."}], "max_tokens": 64}

    async def check(mode):
        data = base.copy()
        if mode == "tools":
            data.update(
                tools=[{"type": "function", "function": tool}],
                tool_choice={"type": "function", "function": {"name": "choose"}},
            )
        if mode == "schema":
            data["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "choice", "schema": schema, "strict": True},
            }
        start = time.monotonic()
        try:
            async with asyncio.timeout(15):
                result = await request(server.address, key, "/chat/completions", data)
            message = result["choices"][0]["message"]
            if mode == "tools":
                call = message["tool_calls"][0]["function"]
                return call["name"] == "choose" and json.loads(call["arguments"]) == {"color": "blue"}
            if mode == "schema":
                return json.loads(message["content"]) == {"color": "blue"}
            if message["content"].strip():
                return max(0.001, round(time.monotonic() - start, 3))
        except ProviderError as exc:
            if mode != "seconds" and str(exc) == "Server refused request":
                return False
        except (TimeoutError, ValueError, KeyError, AttributeError, IndexError, TypeError):
            pass
        return None

    seconds, tools, form = await asyncio.gather(*(check(mode) for mode in ("seconds", "tools", "schema")))
    return {"seconds": seconds, "tools": tools, "schema": form}
