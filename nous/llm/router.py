"""Route the exact model requested. A purpose can select one fallback within the original deadline."""

from __future__ import annotations

import asyncio
import dataclasses
import time
import uuid
from contextlib import aclosing

from nous.llm import chat, provider_log
from nous.llm.capabilities import claude_effort, native_loading, portable
from nous.llm.jobs import JOBS, LOOPS
from nous.llm.openai_compat import ContextFull, OpenAICompatible, ProviderError, Unsupported
from nous.observability.model_calls import CallContext, current_fallback, scoped_call


def _with_effort(payload, choice):
    # Portable transports need the final tool list to translate the level, so take it from the call context.
    if not choice or portable(payload["model"]):
        return payload
    sent = payload.copy()
    config = dict(sent.pop("output_config", {}))
    config.pop("effort", None)
    level = claude_effort(sent["model"], choice)
    if level:
        config["effort"] = level
    if config:
        sent["output_config"] = config
    return sent


def _failure(exc):
    if isinstance(exc, ContextFull):
        return str(exc)
    return "Timed out" if isinstance(exc, TimeoutError) else "Failed"


def _charged(usage, prior):
    """Only the caller totals both attempts. The recorder keeps each model's own charge."""
    result = (usage or {}).copy()
    for key, value in prior.items():
        result[key] = (result.get(key) or 0) + value
    return result


def routed(client):
    """The router itself, or the one beneath a wrapper that watches its replies. None for any other client."""
    for candidate in (client, getattr(client, "_client", None)):
        if isinstance(candidate, Router):
            return candidate
    return None


def job_model(client, job, requested):
    """For jobs that share a setting or have captured the setting during startup."""
    router = routed(client)
    if router and router.directory.revision and job in JOBS:
        return router.directory.selected(job)
    return requested


class Router:
    supports_call_context = True

    def __init__(self, directory, claude, recorder=None):
        self.directory = directory
        self.claude = claude
        self.compat = OpenAICompatible(directory, recorder)
        self.started = False

    @property
    def supports_deferred_tools(self):
        """The runner also checks the selected model before deferring tools."""
        return getattr(self.claude, "supports_deferred_tools", False) is True

    @property
    def records_calls(self):
        return self.claude.records_calls

    def set_recorder(self, recorder):
        self.claude.set_recorder(recorder)
        self.compat.recorder = recorder

    async def start(self):
        if self.directory.claude:
            await self.claude.start()
            self.started = True

    async def close(self):
        if self.started:
            await self.claude.close()
        await self.directory.drain()

    def configured_model(self, name):
        return self.directory.profile.available(name, self.directory.claude)

    def dream_available(self, model):
        # Check before consuming a reservation. The transport rechecks permissions on send.
        d = self.directory
        if d.stays_home("dream_night") and not d.profile.local(model):
            return False
        if model.startswith("ChatGPT/"):
            plan = d.plan(d.profile)
            if not any(
                a["id"] == plan.get("active") and a["status"] == "ready" and "memory" in a["grants"]
                for a in plan["accounts"]
            ):
                return False
        return self.configured_model(model)

    def _require_claude(self, payload):
        if "/" in payload["model"] or not self.directory.claude or not self.directory.profile.claude:
            raise ProviderError("This job needs an enabled Claude model")

    def _turns(self, payload, ctx):
        from nous.api import tool_loading

        d = self.directory
        turn = ctx.turn_model
        if turn and turn.effort is None:
            turn.effort = d.profile.effort_for(ctx.job)
        choice = turn.effort if turn else d.profile.effort_for(ctx.job)
        if choice:
            ctx = dataclasses.replace(ctx, effort=choice)
        pinned = ctx.turn_model and ctx.turn_model.backup
        first = pinned or payload["model"]
        backup = d.fallback(ctx.job, first) if d.revision and not pinned else None
        if ctx.turn_model and ctx.turn_model.visible and (
            first.startswith("ChatGPT/") or (backup or "").startswith("ChatGPT/")
        ):
            backup = None
        if backup and not ctx.group_id:
            ctx = dataclasses.replace(ctx, group_id=uuid.uuid4())
        for index, model in enumerate((first, backup) if backup else (first,)):
            if d.stays_home(ctx.job) and not d.profile.local(model):
                raise ProviderError("The job must stay on the home network")
            sent = payload
            if index or pinned:
                ctx = dataclasses.replace(ctx, is_fallback=True, call_id=None if index else ctx.call_id)
                sent = {**payload, "model": model}
                if index and "/" not in model:
                    # A signature belongs to the model that produced it. Keep the tool/result pairs.
                    sent["messages"] = []
                    for message in payload["messages"]:
                        blocks = message["content"]
                        if message["role"] == "assistant" and isinstance(blocks, list):
                            blocks = [b for b in blocks if b["type"] not in ("thinking", "redacted_thinking")]
                            if not blocks:
                                continue
                            message = {**message, "content": blocks}
                        sent["messages"].append(message)
                if "/" not in model and (sent.get("tool_choice") or {}).get("type") in ("any", "tool"):
                    sent.pop("thinking", None)
                if index and ctx.turn_model:
                    ctx.turn_model.backup = model
            if ctx.turn_model:
                if not model.startswith("ChatGPT/"):
                    ctx.turn_model.plan = None
                ctx.turn_model.name = model
            current = ctx
            # Keep the original references for a possible switch back to native Claude.
            if portable(model) or (ctx.tool_window and not native_loading(model, self.supports_deferred_tools)):
                sent = {**sent, "messages": tool_loading.references_outside(sent["messages"], None)}
                if ctx.tool_window and sent.get("tools"):
                    tools = ctx.tool_window.portable_tools(sent["tools"])
                    sent["tools"] = tools
                    if ctx.stats:
                        names = [t["name"] for t in tools]
                        stats = dataclasses.replace(ctx.stats, tools_count=len(tools), tool_names=names)
                        current = dataclasses.replace(ctx, stats=stats)
            yield _with_effort(sent, choice), current, None if index else backup

    goal_model_allowed = None

    async def _check_goal(self, ctx, model):
        if ctx.goal_root and self.goal_model_allowed and not await self.goal_model_allowed(ctx.goal_root, model):
            raise ProviderError("Choose a company approved for this goal's private memories.")

    def stream(self, payload, *, call_context=None):
        ctx = scoped_call(call_context or current_fallback() or CallContext())
        if ctx.job in LOOPS and self.directory.revision:
            return self._stream_turn(payload, ctx)
        self._require_claude(payload)
        if ctx.goal_root:
            return self._goal_stream(payload, ctx)
        return self.claude.stream(payload, call_context=call_context)

    async def _goal_stream(self, payload, ctx):
        await self._check_goal(ctx, payload["model"])
        async for part in self.claude.stream(payload, call_context=ctx):
            yield part

    async def _stream_turn(self, payload, ctx):
        visible = False
        prior = None
        for sent, current, backup in self._turns(payload, ctx):
            model = sent["model"]
            await self._check_goal(current, model)
            try:
                if "/" in model:
                    stream = chat.stream(self.compat, sent, current)
                else:
                    self._require_claude(sent)
                    stream = self.claude.stream(sent, call_context=current)
                async with aclosing(stream):
                    async for event in stream:
                        if event.type == "error":
                            if backup and not visible:
                                raise ProviderError("Stream unavailable")
                            self.directory.note(ctx.job, model, None, "Failed", current.group_id)
                            yield event
                            return
                        if prior and event.type == "done":
                            event = dataclasses.replace(event, usage=_charged(event.usage, prior))
                        if event.type in ("text_delta", "thinking_delta", "tool_start", "done", "message_stop"):
                            visible = True
                            if ctx.turn_model:
                                ctx.turn_model.visible = True
                        yield event
                    return
            except Exception as exc:
                prior = exc.usage if isinstance(exc, ProviderError) else None
                next_model = backup if not visible and not isinstance(exc, Unsupported) else None
                self.directory.note(
                    ctx.job,
                    model,
                    next_model,
                    _failure(exc),
                    current.group_id,
                )
                if not next_model:
                    from nous.llm.plan_session import PlanError

                    if isinstance(exc, (PlanError, ContextFull)):
                        from nous.api.anthropic_client import StreamEvent

                        failure = "context" if isinstance(exc, ContextFull) else "plan"
                        yield StreamEvent(type="error", text=str(exc), failure=failure)
                        return
                    raise

    async def _turn(self, payload, ctx, kind):
        prior = None
        for sent, current, backup in self._turns(payload, ctx):
            model = sent["model"]
            await self._check_goal(current, model)
            try:
                if "/" in model:
                    response = await chat.complete_turn(self.compat, sent, current, kind)
                else:
                    self._require_claude(sent)
                    if kind == "aggregated":
                        response = await self.claude.call_streaming_aggregated(sent, call_context=current)
                    else:
                        response = await self.claude.call(sent, call_context=current)
                if ctx.turn_model and response.content:
                    ctx.turn_model.visible = True
                if prior:
                    response = dataclasses.replace(response, usage=_charged(response.usage, prior))
                return response
            except Exception as exc:
                prior = exc.usage if isinstance(exc, ProviderError) else None
                if isinstance(exc, Unsupported):
                    backup = None
                self.directory.note(
                    ctx.job,
                    model,
                    backup,
                    _failure(exc),
                    current.group_id,
                )
                if not backup:
                    raise

    async def call_streaming_aggregated(self, payload, *, call_context=None):
        ctx = scoped_call(call_context or current_fallback() or CallContext())
        if ctx.job in LOOPS and self.directory.revision:
            return await self._turn(payload, ctx, "aggregated")
        self._require_claude(payload)
        await self._check_goal(ctx, payload["model"])
        return await self.claude.call_streaming_aggregated(payload, call_context=call_context)

    async def call(self, payload, *, call_context=None):
        ctx = scoped_call(call_context or current_fallback() or CallContext())
        if ctx.job in LOOPS and self.directory.revision:
            return await self._turn(payload, ctx, "call")
        if ctx.single_attempt:
            return await self.route(payload, ctx)
        if not self.routes(ctx.job):
            self._require_claude(payload)
            await self._check_goal(ctx, payload["model"])
            return await self.claude.call(payload, call_context=call_context)
        return await self.route(payload, ctx)

    def routes(self, job):
        return self.directory.revision and job in JOBS and job not in LOOPS

    async def route(self, payload, ctx, *, structured=None, has_room=None):
        """One deadline and one fallback across the whole job, including format negotiation."""
        d = self.directory
        ctx = scoped_call(ctx)
        job = ctx.job
        if ctx.single_attempt:
            choice = "low" if job == "wide_picker" else "medium"
        else:
            choice = d.profile.effort_for(job)
        if choice:
            ctx = dataclasses.replace(ctx, effort=choice)
        target = payload["model"]
        backup = None if ctx.single_attempt or (has_room and not has_room(2)) else d.fallback(job, target)
        if backup and not ctx.group_id:
            ctx = dataclasses.replace(ctx, group_id=uuid.uuid4())
        limit = d.limit(job)
        deadline = time.monotonic() + limit * 0.97 if limit else None
        for number, model in enumerate([target, backup] if backup else [target]):
            await self._check_goal(ctx, model)
            # Asked again for the fallback: the owner may have changed the server while the first model answered.
            if d.stays_home(job) and not d.profile.local(model):
                raise ProviderError("The job must stay on the home network")
            sent = payload
            if number:
                sent = {**payload, "model": model}
                ctx = dataclasses.replace(ctx, is_fallback=True, call_id=None)
            sent = _with_effort(sent, choice)
            try:
                remaining = deadline - time.monotonic() if deadline else None
                if remaining is not None and remaining <= 0:
                    raise TimeoutError()
                if backup and not number and remaining:
                    remaining -= d.probes.get(backup, {}).get("seconds") or remaining * 0.35
                async with provider_log.observe_deadline(asyncio.timeout(remaining)):
                    client = self.compat if "/" in model else self.claude
                    if client is self.claude:
                        self._require_claude(sent)
                    if structured:
                        return await structured(client, sent, ctx)
                    return await client.call(sent, call_context=ctx)
            except Unsupported:
                d.note(job, model, None, "Unsupported request", ctx.group_id)
                raise
            except Exception as exc:
                reason = _failure(exc)
                next_model = backup if not number and (has_room is None or has_room(1)) else None
                d.note(job, model, next_model, reason, ctx.group_id)
                if not next_model:
                    raise
