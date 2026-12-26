"""Route the exact model requested. A purpose can select one fallback within the original deadline."""

from __future__ import annotations

import asyncio
import dataclasses
import time
import uuid

from nous.llm.jobs import JOBS, LOOPS
from nous.llm.openai_compat import OpenAICompatible, ProviderError, Unsupported
from nous.observability.model_calls import CallContext, current_fallback


def job_model(client, job, requested):
    """For jobs that share a setting or have captured the setting during startup."""
    if isinstance(client, Router) and client.directory.revision and job in JOBS:
        return client.directory.selected(job)
    return requested


class Router:
    supports_call_context = True

    def __init__(self, directory, claude, recorder=None):
        self.directory = directory
        self.claude = claude
        self.compat = OpenAICompatible(directory, recorder)
        self.started = False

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

    def _require_claude(self, payload):
        if "/" in payload["model"] or not self.directory.claude or not self.directory.profile.claude:
            raise ProviderError("This job needs an enabled Claude model")

    def stream(self, payload, *, call_context=None):
        self._require_claude(payload)
        return self.claude.stream(payload, call_context=call_context)

    async def call_streaming_aggregated(self, payload, *, call_context=None):
        self._require_claude(payload)
        return await self.claude.call_streaming_aggregated(payload, call_context=call_context)

    async def call(self, payload, *, call_context=None):
        ctx = call_context or current_fallback() or CallContext()
        if not self.routes(ctx.purpose):
            self._require_claude(payload)
            return await self.claude.call(payload, call_context=call_context)
        return await self.route(payload, ctx)

    def routes(self, job):
        return self.directory.revision and job in JOBS and job not in LOOPS

    async def route(self, payload, ctx, *, structured=None, has_room=None):
        """One deadline and one fallback across the whole job, including format negotiation."""
        d = self.directory
        job = ctx.purpose
        target = payload["model"]
        choice = d.profile.choice(job)
        group = d.profile.choice(JOBS[job])
        if (choice.local_only or group.local_only) and not d.profile.local(target):
            raise ProviderError("The job must stay on the home network")
        backup = d.fallback(job, target) if has_room is None or has_room(2) else None
        if backup and not ctx.group_id:
            ctx = dataclasses.replace(ctx, group_id=uuid.uuid4())
        limit = d.limit(job)
        deadline = time.monotonic() + limit * 0.97 if limit else None
        for number, model in enumerate([target, backup] if backup else [target]):
            sent = payload
            if number:
                sent = {**payload, "model": model}
                ctx = dataclasses.replace(ctx, is_fallback=True, call_id=None)
            try:
                remaining = deadline - time.monotonic() if deadline else None
                if remaining is not None and remaining <= 0:
                    raise TimeoutError()
                if backup and not number and remaining:
                    remaining -= d.probes.get(backup, {}).get("seconds") or remaining * 0.35
                async with asyncio.timeout(remaining):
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
                reason = "Timed out" if isinstance(exc, TimeoutError) else "Failed"
                next_model = backup if not number and (has_room is None or has_room(1)) else None
                d.note(job, model, next_model, reason, ctx.group_id)
                if not next_model:
                    raise
