"""Operational logs for owner-configured models. Never format payloads, addresses or exceptions."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar

import httpx

logger = logging.getLogger(__name__)
_deadline = ContextVar("provider_deadline", default=None)

# A provider's own error can quote credentials or the entire prompt.
_REASONS = {
    "Server unavailable",
    "Server refused request",
    "Context limit exceeded",
    "Server error",
    "Invalid response",
    "Timed out",
    "Stream interrupted",
    "Invalid stream",
    "Invalid reply",
    "Invalid token counts",
    "Invalid function",
    "Incomplete or invalid model reply",
    "Model called a tool it was not given",
    "Model sent broken tool arguments",
    "Answer did not fit the request",
    "Choose a saved, enabled server.",
    "Choose a home server for embeddings.",
    "The search address changed.",
    "Enable this server first.",
    "This model cannot shorten its vectors to 1536 numbers.",
    "ChatGPT did not accept this request. Check the model and tools.",
    "ChatGPT could not verify this session. Check your sign-in in Models.",
    "Access to ChatGPT is restricted by account, workspace or regional policy.",
    "The embedding input was too long",
    "ChatGPT unavailable",
    "ChatGPT declined this request.",
    "ChatGPT did not finish this answer.",
    "ChatGPT reached this job’s answer limit.",
}


@asynccontextmanager
async def observe_deadline(timer):
    # Inside the router's timeout a deadline looks like an ordinary cancellation.
    async with timer:
        token = _deadline.set(timer)
        try:
            yield
        finally:
            _deadline.reset(token)


def reason(exc, default="Unexpected answer"):
    if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
        timer = _deadline.get()
        return "Timed out" if timer and timer.expired() else "Cancelled"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or isinstance(exc.__context__, httpx.TimeoutException):
        return "Timed out"
    if exc.args and type(exc.args[0]) is str:
        if exc.args[0] in _REASONS:
            return exc.args[0]
        if default == "ChatGPT unavailable":
            from nous.llm.plan_session import MESSAGES

            if exc.args[0] in MESSAGES.values():
                return exc.args[0]
    return default


def name(value):
    if not isinstance(value, str) or "://" in value:
        return "?"
    return re.sub(r"[^A-Za-z0-9_./:@+-]", "_", value[:100])


def write(message, *, failed=False):
    with suppress(Exception):
        logger.log(logging.WARNING if failed else logging.INFO, message)


@contextmanager
def warn_on_failure(label):
    try:
        yield
    except (Exception, asyncio.CancelledError) as exc:
        with suppress(Exception):
            status = getattr(exc, "status", None)
            http = f" http={status}" if type(status) is int else ""
            write(f"{label}{http} {reason(exc)}", failed=True)
        raise


class Call:
    """Receive transport attempts even without a recorder. Wait for answer validation before reporting success."""

    def __init__(self, scope, context, model):
        self.scope = scope
        self.job = getattr(context, "job", "unlabelled")
        self.model = model
        self.usage = {}
        self.pending = None

    def __enter__(self):
        return self

    def attempt(self, status, failure, error_text, ms):
        if self.scope:
            self.scope.attempt(status, failure, error_text, ms)
        self.pending = status, failure, ms
        # These refusals can be retried inside the same call, after changing the request format.
        if failure == "Server refused request":
            self._finish(None)

    def __exit__(self, kind, exc, traceback):
        if self.pending:
            self._finish(exc)

    def _finish(self, exc):
        with suppress(Exception):
            status, failure, ms = self.pending
            self.pending = None
            if failure and failure not in _REASONS:
                failure = "Server unavailable"
            if exc is not None:
                failure = reason(exc, failure or "Unexpected answer")
            fields = [f"Model job={name(self.job)}", name(self.model), f"{ms / 1000:.3f}s"]
            if type(status) is int:
                fields.append(f"http={status}")
            for label, key in (("in", "input_tokens"), ("out", "output_tokens"), ("cached", "cache_read_input_tokens")):
                count = self.usage.get(key)
                if type(count) is int and count >= 0:
                    if label == "in":
                        count += self.usage.get("cache_read_input_tokens", 0) + self.usage.get(
                            "cache_creation_input_tokens", 0
                        )
                    fields.append(f"{label}={count}")
            write(" ".join([*fields, failure or "OK"]), failed=bool(failure))


def test_result(server, model, seconds, results, failures):
    with suppress(Exception):
        fields = [f"Test {name(server)}/{name(model)}", f"{seconds:.3f}s"]
        if not results["seconds"]:
            fields.append("no answer (" + failures.get("seconds", "Unexpected answer") + ")")
        for key, label in (("tools", "tools"), ("schema", "form"), ("images", "images"), ("stream", "streaming")):
            value = results[key]
            state = {True: "yes", False: "no", None: "unknown"}[value]
            if not value:
                state += " (" + failures.get(key, "Unexpected answer") + ")"
            fields.append(f"{label}={state}")
        write(" ".join(fields), failed=not results["seconds"])
