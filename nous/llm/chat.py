"""Convert one turn between Nous history blocks and Chat Completions."""

from __future__ import annotations

import json
import time
import uuid
from contextlib import aclosing
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from referencing import Registry

from nous.llm import openai_compat as compat
from nous.llm import provider_log
from nous.llm.openai_compat import ProviderError, Unsupported
from nous.observability.model_calls import open_scope


def _parts(content, images, documents):
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    parts = []
    for block in content:
        kind = block["type"]
        if kind == "text" and block.get("text"):
            parts.append({"type": "text", "text": block["text"]})
        elif kind in ("image", "document"):
            src = block.get("source", {})
            if src.get("type") == "text":
                parts.append({"type": "text", "text": src["data"]})
            elif src.get("type") == "base64" and (images if kind == "image" else documents):
                uri = "data:" + src["media_type"] + ";base64," + src["data"]
                if kind == "image":
                    parts.append({"type": "image_url", "image_url": {"url": uri}})
                else:
                    parts.append({"type": "file", "file": {"filename": "document.pdf", "file_data": uri}})
            else:
                parts.append({"type": "text", "text": f"[{kind} unavailable to this model]"})
    return parts


def _history(messages, images, documents):
    for message in messages:
        role = message["role"]
        content = message["content"]
        blocks = content if isinstance(content, list) else []
        parts = _parts(content, images, documents)
        if role == "assistant":
            text = "\n".join(p["text"] for p in parts if p["type"] == "text")
            calls = [
                {
                    "type": "function",
                    "id": b["id"],
                    "function": {"name": b["name"], "arguments": json.dumps(b["input"])},
                }
                for b in blocks
                if b["type"] == "tool_use"
            ]
            if calls:
                yield {"role": role, "content": text or None, "tool_calls": calls}
            elif text:
                yield {"role": role, "content": text}
        elif role == "user":
            for b in blocks:
                if b["type"] == "tool_result":
                    result = _parts(b.get("content", ""), images, documents)
                    text = "\n".join(p["text"] for p in result if p["type"] == "text")
                    if b.get("is_error"):
                        text = "Tool error: " + text
                    yield {"role": "tool", "tool_call_id": b["tool_use_id"], "content": text}
                    parts.extend(p for p in result if p["type"] != "text")
            if parts:
                yield {"role": role, "content": parts[0]["text"] if len(parts) == 1 and "text" in parts[0] else parts}
        else:
            raise Unsupported("Unknown message role")


def translate(payload, model, capabilities, stream):
    base = {**payload, "messages": [], "tools": []}
    data, _ = compat.translate(base, model.name, model.output)
    data["messages"].extend(
        _history(
            payload["messages"], capabilities.get("images") is not False, capabilities.get("documents") is not False
        )
    )
    tools = []
    for t in payload.get("tools") or []:
        if "input_schema" in t:
            function = {"name": t["name"], "parameters": t["input_schema"], "description": t.get("description", "")}
            tools.append({"type": "function", "function": function})
    if tools:
        if capabilities.get("tools") is False:
            raise ProviderError("This model cannot call tools")
        data["tools"] = tools
        choice = payload.get("tool_choice") or {}
        kind = choice.get("type")
        if kind == "tool":
            data["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
        elif kind:
            data["tool_choice"] = "required" if kind == "any" else kind
        if choice.get("disable_parallel_tool_use"):
            data["parallel_tool_calls"] = False
    if stream and capabilities.get("stream") is not False:
        data.update(stream=True, stream_options={"include_usage": True})
    return data


def _google_history(messages, signatures):
    """Only touch translated calls on their way to Google. A fork or restart may lack the original signature."""
    for message in messages:
        for i, call in enumerate(message.get("tool_calls", [])):
            signature = signatures.get(call["id"])
            if signature or i == 0:
                call["extra_content"] = {
                    "google": {"thought_signature": signature or "skip_thought_signature_validator"}
                }


class Answer:
    """Expose text as it arrives. Hold all calls until every argument and the stop are valid."""

    def __init__(self):
        self.text = []
        self.calls = {}
        self.ids = {}
        self.signatures = {}
        self.usage = {}
        self._counts = {}
        self.reason = None

    def add(self, chunk):
        if "error" in chunk:
            compat.check_context(chunk)
            raise ProviderError("Server error")
        if raw := chunk.get("usage"):
            # A streaming server can send the total and its breakdown in different events.
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if key in raw:
                    self._counts[key] = raw[key]
            details = raw.get("prompt_tokens_details")
            if isinstance(details, dict):
                for field in ("cached_tokens", "cache_write_tokens"):
                    if field in details:
                        self._counts.setdefault("prompt_tokens_details", {})[field] = details[field]
            counts = compat.usage_of({"usage": self._counts})
            self.usage.clear()
            self.usage.update(counts)
        if not chunk.get("choices"):
            return
        item = chunk["choices"][0]
        delta = item.get("delta") or item.get("message") or {}
        if delta.get("refusal") or self.reason and (delta.get("content") or delta.get("tool_calls")):
            raise ProviderError("Invalid response")
        self.reason = item.get("finish_reason") or self.reason
        for index, call in enumerate(delta.get("tool_calls") or []):
            # Complete messages carry an ordered list. A streamed list may
            # contain just one fragment of one of several parallel calls.
            if "delta" not in item:
                slot = index
            elif "index" in call:
                if self.ids:
                    raise ProviderError("Invalid function")
                slot = call["index"]
            else:
                call_id = call.get("id")
                if not isinstance(call_id, str) or not call_id.strip() or (self.calls and not self.ids):
                    raise ProviderError("Invalid function")
                slot = self.ids.setdefault(call_id, len(self.ids))
            if type(slot) is not int or not 0 <= slot < 128 or call.get("type", "function") != "function":
                raise ProviderError("Invalid function")
            extra = call.get("extra_content")
            google = extra.get("google") if isinstance(extra, dict) else None
            signature = google.get("thought_signature") if isinstance(google, dict) else None
            if isinstance(signature, str) and 0 < len(signature) <= 8192:
                self.signatures[slot] = signature
            name, args = self.calls.setdefault(slot, ([], []))
            function = call.get("function") or {}
            name.append(function.get("name") or "")
            args.append(function.get("arguments") or "")
        text = delta.get("content")
        if text:
            if not isinstance(text, str):
                raise ProviderError("Invalid reply")
            self.text.append(text)
            return text

    def finish(self, data, key, window=None, loop=False):
        """``loop``: a turn's tool loop, where dispatch repairs arguments or answers the model, as for Claude."""
        from nous.api.models import ApiResponse
        from nous.api.tool_loading import LOADER_NAME

        try:
            text = "".join(self.text)
            blocks = [{"type": "text", "text": text}] if text else []
            stop = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use"}[self.reason]
            if stop != "max_tokens":
                offered = {t["function"]["name"]: t["function"]["parameters"] for t in data.get("tools", [])}
                choice = data.get("tool_choice")
                if isinstance(choice, dict):
                    name = choice["function"]["name"]
                    offered = {name: offered[name]}
                if (choice == "required" or isinstance(choice, dict) or stop == "tool_use") and not self.calls:
                    raise ValueError()
                if self.calls and (
                    choice == "none" or data.get("parallel_tool_calls") is False and len(self.calls) > 1
                ):
                    raise ValueError()
                for index in range(len(self.calls)):
                    names, fragments = self.calls[index]
                    name = "".join(names)
                    if window and name in window.unloaded and not isinstance(choice, dict):
                        # The turn's window refuses this call even if a parallel loader just loaded it.
                        args = {}
                    elif window and name == LOADER_NAME and name in offered:
                        # A loader is answered by the window, never dispatched. Let it explain bad input.
                        try:
                            args = json.loads("".join(fragments))
                        except ValueError:
                            args = {}
                        if not isinstance(args, dict):
                            args = {}
                    else:
                        if name not in offered:
                            raise ProviderError("Model called a tool it was not given")
                        try:
                            args = json.loads("".join(fragments))
                        except ValueError:
                            raise ProviderError("Model sent broken tool arguments") from None
                        if not isinstance(args, dict):
                            raise ProviderError("Model sent broken tool arguments")
                        if not loop or isinstance(choice, dict):
                            Draft202012Validator(offered[name], registry=Registry()).validate(args)
                    blocks.append({"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex, "name": name, "input": args})
                    stop = "tool_use"
                if not self.calls and "response_format" in data:
                    schema = data["response_format"]["json_schema"]["schema"]
                    Draft202012Validator(schema, registry=Registry()).validate(json.loads(text))
            encoded = json.dumps(blocks, allow_nan=False, ensure_ascii=False)
            if key and key in encoded or not self.calls and not text.strip() and stop != "max_tokens":
                raise ValueError()
            return ApiResponse(content=blocks, stop_reason=stop, usage=self.usage or None)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("Incomplete or invalid model reply") from None


async def _sse(address, key, data, scope):
    private = frozenset([urlsplit(address).hostname]) if compat.home(address) else frozenset()
    start = time.monotonic()
    status = None
    reason = "Server unavailable"
    try:
        async with compat.guarded_client(
            private, 8 * 1024 * 1024, origin=address, timeout=compat.patience(address)
        ) as client:
            headers = {"Authorization": "Bearer " + key} if key else {}
            req = client.build_request("POST", address + "/chat/completions", json=data, headers=headers)
            with compat.quiet_requests():
                response = await client.send(req, stream=True)
            try:
                status = response.status_code
                if not response.is_success:
                    reason = "Server refused request" if status in (400, 404, 405, 415, 422) else "Server error"
                    await response.aread()
                    compat.check_limit(status, response, data, reason)
                    raise ProviderError(reason)
                reason = "Stream interrupted"
                first = True
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    body = line[5:].strip()
                    if body == "[DONE]":
                        break
                    chunk = json.loads(body)
                    if not isinstance(chunk, dict) or key and key in json.dumps(chunk, ensure_ascii=False):
                        raise ProviderError("Invalid stream")
                    if first and "error" in chunk and "reasoning_effort" in data:
                        compat.check_context(chunk)
                        compat.check_effort(chunk)
                    first = False
                    yield chunk
                reason = None
            finally:
                await response.aclose()
    except compat.ContextFull:
        reason = "Context limit exceeded"
        raise
    except ProviderError:
        raise
    except (httpx.TimeoutException, TimeoutError):
        reason = "Timed out"
        raise TimeoutError(reason) from None
    except Exception:
        raise ProviderError(reason or "Invalid stream") from None
    finally:
        if scope:
            scope.attempt(status, reason, None, 1000 * (time.monotonic() - start))


async def chunks(address, key, data, scope, check=lambda: None):
    """Negotiate only on HTTP refusal, before any content. Never change the original validation schema."""
    while True:
        check()
        try:
            if data.get("stream"):
                async with aclosing(_sse(address, key, data, scope)) as events:
                    async for event in events:
                        yield event
            else:
                yield await compat.request(address, key, "/chat/completions", data, scope)
            return
        except compat.CompletionLimitRequired:
            data = data.copy()
            data["max_completion_tokens"] = data.pop("max_tokens")
        except ProviderError as exc:
            if str(exc) != "Server refused request":
                raise
            shorter = {
                k: compat._without_list_limits(v) if k in ("tools", "response_format") else v for k, v in data.items()
            }
            if shorter != data:
                data = shorter
            elif "stream_options" in data:
                data = data.copy()
                del data["stream_options"]
            else:
                raise


def _end(response):
    from nous.api.anthropic_client import StreamEvent

    usage = response.usage or {}
    yield StreamEvent(type="message_start", usage={k: v for k, v in usage.items() if k != "output_tokens"})
    for index, block in enumerate(response.content):
        if block["type"] == "tool_use":
            yield StreamEvent(type="tool_start", tool_name=block["name"], tool_id=block["id"], block_index=index)
            yield StreamEvent(type="tool_input_delta", text=json.dumps(block["input"]), block_index=index)
        yield StreamEvent(type="block_stop", block_index=index)
    yield StreamEvent(
        type="done", stop_reason=response.stop_reason, usage={k: v for k, v in usage.items() if k == "output_tokens"}
    )
    yield StreamEvent(type="message_stop")


def fit(data, window, required):
    """Allow for the reply and protocol overhead. Never silently drop a required tool or trim history."""

    def tokens(value):
        return len(json.dumps(value, ensure_ascii=False)) // 4 + 8

    size = 128
    for message in data["messages"]:
        content = message.get("content")
        if isinstance(content, list):
            size += sum(
                1600 if p["type"] == "image_url" else 7500 if p["type"] == "file" else tokens(p) for p in content
            )
        else:
            size += tokens(message)
    if "response_format" in data:
        size += tokens(data["response_format"])
    required = set(required)
    choice = data.get("tool_choice")
    if isinstance(choice, dict):
        required.add(choice["function"]["name"])
    tools = data.get("tools", [])
    kept = set()
    room = window - size
    for tool in sorted(tools, key=lambda t: t["function"]["name"] not in required):
        name = tool["function"]["name"]
        cost = tokens(tool)
        if name in required or cost <= room - min(data.get("max_tokens", 2048), max(64, window // 5)):
            kept.add(name)
            room -= cost
    if room < 32 or tools and not kept:
        raise compat.ContextFull(size + sum(tokens(tool) for tool in tools), window)
    data["max_tokens"] = min(room, data.get("max_tokens", 2048))
    if len(kept) < len(tools):
        data["tools"] = [t for t in tools if t["function"]["name"] in kept]
        return "Small context. Tools kept: " + ", ".join(sorted(kept))
    return None


async def _run(client, payload, ctx, kind, scope):
    from nous.api.anthropic_client import StreamEvent

    d = client.directory
    target = payload["model"]
    plan = target.startswith("ChatGPT/")
    if plan:
        from nous.llm import plan_inference

        model = plan_inference.prepare(payload)
        key = ""
    else:
        server, model = d.lookup(target)
        # Freeze the endpoint that owns this credential across asynchronous retries.
        server, model = server.model_copy(), model.model_copy()
        key = d.key(server)

    def check():
        if d.lookup(target) != (server, model) or d.key(server) != key:
            raise ProviderError("Model settings changed")
        if d.stays_home(ctx.job) and not compat.home(server.address):
            raise ProviderError("The job must stay on the home network")

    capabilities = d.probes.get(target, {})
    if (
        ctx.job == "file_analysis"
        and capabilities.get("images") is False
        and any(
            b["type"] == "image" for m in payload["messages"] if isinstance(m["content"], list) for b in m["content"]
        )
    ):
        raise ProviderError("This model cannot read images")
    data = translate(payload, model, capabilities, kind != "call")
    signatures = None
    if not plan:
        url = urlsplit(server.address)
        if url.scheme == "https" and url.hostname == "generativelanguage.googleapis.com" and url.port in (None, 443):
            signatures = client._google_signatures
            _google_history(data["messages"], signatures)
    if model.context or d.settings.context_window:
        required = ctx.required_tools
        if ctx.tool_window and not ctx.tool_window.broken:
            required = required | ctx.tool_window.in_full | set(ctx.tool_window.loaded)
        notice = fit(data, d.settings._get_context_window(target), required)
        if notice:
            d.note(ctx.job, target, None, notice, ctx.group_id)
    answer = Answer()
    tail = ""
    with provider_log.Call(scope, ctx, target) as log:
        log.usage = answer.usage
        try:
            def send():
                if plan:
                    return plan_inference.chunks(d, ctx, data, log)
                return chunks(server.address, key, data, log, check)

            source = client.responses(payload, data, None if plan else server.address, send, ctx)
            async with aclosing(source) as events:
                async for chunk in events:
                    text = answer.add(chunk)
                    if scope and chunk.get("usage"):
                        scope.observe_usage(answer.usage)
                    if text and kind == "stream":
                        if key:
                            tail += text
                            if key in tail:
                                raise ProviderError("Invalid stream")
                            tail = tail[-len(key) :]
                        if len(answer.text) == 1:
                            yield StreamEvent(type="text_block_start")
                        yield StreamEvent(type="text_delta", text=text)
            log.usage = answer.usage.copy()
            compat.budget_usage(answer.usage, data, ["".join(answer.text), answer.calls], scope)
            response = answer.finish(data, key, ctx.tool_window, loop=ctx.turn_model is not None)
            if plan and ctx.turn_model and ctx.turn_model.plan and ctx.turn_model.plan.pending:
                local = _history([{"role": "assistant", "content": response.content}], False, False)
                assistant = plan_inference.request_body({"model": model.name, "messages": local})["input"]
                ctx.turn_model.plan.confirm(assistant)
        except ProviderError as exc:
            if isinstance(exc, compat.ContextFull):
                exc.size = exc.size or len(json.dumps(data, ensure_ascii=False)) // 4
                exc.limit = exc.limit or model.context or d.settings.context_window
            exc.usage = answer.usage
            raise
        except TimeoutError:
            raise
        except Exception:
            raise ProviderError("Invalid reply") from None
    if signatures is not None and answer.signatures:
        # Key by the fresh local ID that survives streaming and history copies,
        # never an ID supplied by the server. Only validated calls reach here.
        tools = [b for b in response.content if b["type"] == "tool_use"]
        for i, block in enumerate(tools):
            if i in answer.signatures:
                signatures[block["id"]] = answer.signatures[i]
                if len(signatures) > 512:
                    signatures.popitem(last=False)
    if kind == "stream":
        for event in _end(response):
            yield event
    else:
        yield response


async def stream(client, payload, ctx):
    with open_scope(client.recorder, payload, ctx, "stream") as scope:
        async with aclosing(_run(client, payload, ctx, "stream", scope)) as events:
            async for event in events:
                if scope:
                    scope.observe_stream_event(event)
                yield event


async def complete_turn(client, payload, ctx, kind):
    with open_scope(client.recorder, payload, ctx, kind) as scope:
        async with aclosing(_run(client, payload, ctx, kind, scope)) as events:
            response = await anext(events)
            if scope:
                scope.finish(response)
            return response
