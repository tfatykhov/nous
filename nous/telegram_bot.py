"""Telegram bot for Nous agent.

Polls Telegram for messages and forwards them to the Nous /chat REST API.
Sends responses back to the user.

Usage:
    TELEGRAM_BOT_TOKEN=... NOUS_API_URL=http://localhost:8000 python -m nous.telegram_bot

Environment:
    TELEGRAM_BOT_TOKEN  - Bot token from @BotFather
    NOUS_API_URL        - Nous REST API base URL (default: http://localhost:8000)
    NOUS_ALLOWED_USERS  - Comma-separated Telegram user IDs (optional, empty = allow all)
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import mimetypes
import os
import sys
import time
from typing import Any

import httpx

from nous.api.attachments import classify_attachment, sanitize_filename
from nous.api.models import Attachment
from nous.brain.commitments import format_short_id, parse_short_id
from nous import telegram_intake
from nous.log_redaction import configure_logging
from nous.owner_actions import ANSWER_REFUSALS, CANCEL_REFUSALS, DECISION_REFUSALS, parse_callback
from nous.tables_to_lists import table_cells

logger = logging.getLogger(__name__)


class _RetryGoalIntake(Exception):
    """Keep this update pending when the API may have committed its goal."""


# Telegram Bot API base
TG_API = "https://api.telegram.org/bot{token}/{method}"

# Session TTL: if no activity for this long, start a new session.
# Mirrors server-side session_idle_timeout (default 1800s = 30min).
SESSION_TTL_SECONDS = 1800

# Max Telegram message length
TG_MAX_LEN = 4096

# Regex patterns for markdown sanitization
import html as html_module
import re

_FENCED_BLOCK_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_TABLE_SEP_RE = re.compile(r"^\|[-:| ]+\|$", re.MULTILINE)  # |---|---|
_TABLE_ROW_RE = re.compile(r"^\|(.+)\|$", re.MULTILINE)  # | col | col |
_HEADER_RE = re.compile(r"^#{1,6}\s+(.+)$", re.MULTILINE)  # ## Header
_HR_RE = re.compile(r"^-{3,}$", re.MULTILINE)  # ---

# Additional patterns for HTML conversion
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")  # **bold**
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")  # `inline code`
_LINK_RE = re.compile(r"\[([^\]]+)(?:\]\(([^)]*)(\)?))?")  # [text](url)
_HTML_TAG_RE = re.compile(r"<[^>]+(>?)")

# ---- F099 Phase 2d: the owner's actions ------------------------------------------------------------------------
# Deterministic: parsed in code, sent to the REST routes, never to a model (what the bot does not consume goes on to
# /chat unchanged, as before 2d). Every line the owner reads
# back is fixed vocabulary here: a result, an error and every other string the server returns stays out of
# Telegram (a tool's output or a model's text could contain a tappable /command).
_ID_ARG_RE = re.compile(r"[0-9a-fA-F-]{8,36}")
_HEX_ID_RE = re.compile(r"[0-9a-f]{8,32}")
_UNREACHABLE = "I could not reach Nous. Try again in a moment."
_NOT_RUNNING = "Nous is not running its follow-up work."
# A 403 from an owner route: the bot's secret is missing or does not match the API's digest.
_OWNER_NOT_SET_UP = "Owner actions are not set up on this server."
_OWNER_REFUSED_LOG = "the API refused the bot's owner secret; set NOUS_OWNER_ROUTE_SECRET to match the API"
OWNER_REQUEST_TIMEOUT = 300  # an approve runs the call inline, bounded by the server's tool timeout


def parse_chat_id(value: object) -> int | None:
    """The owner chat from ``telegram_chat_id`` (a string such as ``8080`` or ``-1001234``), else None."""
    text = str(value).strip() if value is not None else ""
    return int(text) if re.fullmatch(r"-?\d+", text) else None


def _hex_id(arg: str) -> str | None:
    """An id or a prefix as hex only (dashes dropped), or None: the one shape allowed into a URL."""
    if not _ID_ARG_RE.fullmatch(arg):
        return None
    cleaned = arg.replace("-", "").lower()
    return cleaned if _HEX_ID_RE.fullmatch(cleaned) else None


def describe_decision(status: int, body: dict, approve: bool, short_id: str) -> tuple[str, bool]:
    """``(text, final)`` for the answer of the decide route. ``final`` says the buttons come off: the proposal can
    no longer be decided. Fixed vocabulary only (the state and refusal are looked up, never echoed)."""
    state = body.get("state")
    known = {
        "executed": f"Approved and executed ({short_id}).",
        "failed": f"Approved, but the call failed ({short_id}). Nothing was retried.",
        "rejected": f"Rejected ({short_id}).",
        "approved": f"Approved ({short_id}).",
        "executing": f"Already running ({short_id}).",
    }
    decided = known.get(state) if isinstance(state, str) else None
    earlier = "That proposal was already decided: "  # in the app, or here before
    if status == 200:
        text = decided or f"Done ({short_id})."
        return (earlier + text if body.get("changed") is False else text), True
    if status == 404:
        return "That proposal is no longer available.", True
    if status == 409:
        refusal = body.get("refusal")
        if refusal == "not_pending" and decided:
            return earlier + decided, True
        text = DECISION_REFUSALS.get(refusal) if isinstance(refusal, str) else None
        return text or "That proposal can no longer be decided.", True
    if status == 400:
        return "I could not read that id.", False
    if status == 503:
        return _NOT_RUNNING, False
    if status == 403:
        logger.warning(_OWNER_REFUSED_LOG)
        return _OWNER_NOT_SET_UP, False
    return _UNREACHABLE, False


def describe_answer(status: int, body: dict) -> str:
    """The text for the answer of an answer route (fixed vocabulary, like ``describe_decision``). Not called for a
    404, and for a reply only on a 200 or a 409."""
    if status == 200:
        return "Answer recorded."
    # No 404 arm: a 404 is passed on to chat by both callers before this is called (C18, strict parity). A reply
    # passes on every status but 200 and 409 too (final review I1); only /answer reaches the arms below.
    if status == 409:
        reason = body.get("reason")
        text = ANSWER_REFUSALS.get(reason) if isinstance(reason, str) else None
        return text or "That question can no longer be answered."
    if status == 400:
        return "I could not read that."
    if status == 503:
        return _NOT_RUNNING
    if status == 403:
        logger.warning(_OWNER_REFUSED_LOG)
        return _OWNER_NOT_SET_UP
    return _UNREACHABLE


INTENTIONS_SHOWN = 10  # the roots /intentions lists (the route is asked for one more, so its own cut is counted)
INTENT_SHOWN_CHARS = 160  # one root's intent, as /intentions shows it
TELEGRAM_TEXT_LIMIT = 3900  # UTF-16 units of the escaped text: a message stays under Telegram's 4096
INTENTIONS_NOT_SHOWN = "This list could not be shown."  # what a list Telegram refuses falls back to
# What a /debug or /identity chunk Telegram refuses falls back to: a fixed line, never the stripped text.
DEBUG_NOT_SHOWN = "This part of the debug output could not be shown."
IDENTITY_NOT_SHOWN = "This part of the identity could not be shown."
# The owner's message waits behind one written in the companion app; without a word it looks lost and is sent again.
BEHIND_THE_APP = "Nous is still answering a message from the companion app. Yours has arrived and waits its turn."
# What a chat the API refused (403) is answered with; the server's text is never shown.
CHAT_REFUSED = (
    "Nous refused this message: the bot's owner secret is missing or does not match the API. "
    "Set NOUS_OWNER_ROUTE_SECRET on the bot to the secret whose SHA-256 the API holds."
)
# What a chat that fails is answered with: fixed words, never the text of an exception or of the server.
CHAT_INTERRUPTED = (
    "\u26a0\ufe0f Nous was interrupted before it finished. It may have done part of the work already, "
    "so ask it to go on rather than sending the message again."
)
CHAT_NOT_REACHED = "\u274c Nous cannot be reached right now. Your message did not arrive and was not answered."
CHAT_NO_ANSWER = (
    "\u274c Nous cannot be reached right now and your message was not answered. "
    "It may have started on it, so check before you send it again."
)
CHAT_NOT_SHOWN = (
    "\u26a0\ufe0f The answer could not be shown here completely. Nous may have done the work already, "
    "so ask it to go on rather than sending the message again."
)
CHAT_TIMED_OUT = (
    "\u23f1 Nous took too long to answer. It may still be working on your message, "
    "so check before you send it again."
)
CHAT_NOT_ANSWERED = (
    "\u274c Nous could not answer this message. It may have done part of the work already, "
    "so check before you send it again."
)
CHAT_NOT_ACCEPTED = "\u274c Nous did not accept this message, so nothing was done with it."
# Fixed vocabulary for a root's state: the state names of the server are looked up, never echoed.
ROOT_STATE_WORDS = {
    "pending": "running",
    "result_ready": "result ready",
    "deciding": "thinking",
    "awaiting_owner": "waiting for you",
}
_SHORT_ID_RE = re.compile(r"[0-9a-f]{8}")


def _shown(text: object, limit: int) -> str:
    """Model-authored text as one printable line, clipped: control characters and runs of white space become a space."""
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in str(text or "")).split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "\u2026"


def _utf16_units(text: str) -> int:
    """The length Telegram counts: UTF-16 code units (an emoji is two)."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _escaped_units(text: str) -> int:
    return _utf16_units(html_module.escape(text, quote=False))


def pre_chunks(text: str, limit: int = TELEGRAM_TEXT_LIMIT) -> list[str]:
    """Plain text that carries model or memory text, as messages that each hold one ``<pre>`` block (where Telegram
    links no command), HTML-escaped and at most ``limit`` UTF-16 units of escaped text long. Split between lines
    where a line fits, inside a line where it does not; escaped chunk by chunk, so no entity is cut in two."""
    room = limit - _utf16_units("<pre></pre>")
    chunks: list[str] = []
    current, used = "", 0
    for line in text.splitlines(keepends=True):
        for piece in [line] if _escaped_units(line) <= room else line:
            cost = _escaped_units(piece)
            if current and used + cost > room:
                chunks.append(current)
                current, used = "", 0
            current += piece
            used += cost
    chunks.append(current)
    return [f"<pre>{html_module.escape(chunk, quote=False)}</pre>" for chunk in chunks if chunk.strip()]


def describe_intentions(body: dict) -> str:
    """The HTML text of ``/intentions`` for the body of ``GET /intentions``. The roots' intents are model-authored
    (a spawning turn wrote them from whatever it read), so each sits inside ``<pre>``, HTML-escaped, where Telegram
    parses no command, link or mention; everything outside ``<pre>`` is fixed words, a short id the server minted
    (checked to be 8 hex characters) and a looked-up state word. Built root by root and measured as Telegram
    measures (UTF-16 units of the escaped text), so it never outgrows one message; what is left out is counted."""
    roots = body.get("roots")
    listed = [
        r
        for r in (roots if isinstance(roots, list) else [])
        if isinstance(r, dict) and isinstance(r.get("short_id"), str) and _SHORT_ID_RE.fullmatch(r["short_id"])
    ]
    if not listed:
        return "Nothing is running that I could cancel."
    heading, footer = "<b>Open work</b>", "To stop one: /cancel_intention &lt;id&gt;"
    lines = [heading]
    # Room is kept for the "(and N more)" line whether or not it is needed, so the footer always fits. More roots
    # than are shown means the server's own cut was reached (it is asked for one more): the true count is unknown.
    beyond = len(listed) > INTENTIONS_SHOWN
    more = "(and at least {} more)" if beyond else "(and {} more)"
    used = _utf16_units(heading) + 1 + _utf16_units(footer) + _utf16_units(more.format(len(listed))) + 1
    for root in listed[:INTENTIONS_SHOWN]:
        steps = root.get("open_rows")
        steps = steps if isinstance(steps, int) and not isinstance(steps, bool) and steps >= 0 else 0
        state = ROOT_STATE_WORDS.get(str(root.get("state")), "open")
        if root.get("wake_policy") == "container":
            state = "scheduled"
        intent = _shown(root.get("intent"), INTENT_SHOWN_CHARS)
        block = f"<code>{root['short_id']}</code> \u00b7 {state} \u00b7 {steps} open step(s)\n" + (
            f"<pre>{html_module.escape(intent)}</pre>" if intent else "<i>(no intent)</i>"
        )
        cost = _utf16_units(block) + 1
        if used + cost > TELEGRAM_TEXT_LIMIT:
            break
        lines.append(block)
        used += cost
    shown = len(lines) - 1
    if shown < len(listed):
        lines.append(more.format(len(listed) - shown))
    lines.append(footer)
    return "\n".join(lines)


def describe_commitment_close(status: int, body: dict, drop: bool, short_id: int) -> str:
    """F111: the answer to /drop or /done, fixed vocabulary and the id only (the row's text is never echoed)."""
    label = format_short_id(short_id)
    if status == 200:
        if body.get("changed") is True:
            return f"Dropped {label}; it will not be followed up." if drop else f"Marked {label} as done."
        return f"{label} was already closed; nothing changed."
    if status == 404:
        return f"No commitment {label}."
    if status == 400:
        return "That is not a commitment id (use the form C-42)."
    if status == 403:
        logger.warning("F111: the commitment route refused the bot; set NOUS_OWNER_ROUTE_SECRET to match the API")
        return f"Could not close {label}: closing commitments is not set up."
    logger.warning("F111: /%s %s answered %s", "drop" if drop else "done", label, status)
    return f"Could not close {label} right now; try again."


def describe_cancel(status: int, body: dict, short_id: str) -> str:
    """The text for the answer of the cancel route (fixed vocabulary, like ``describe_decision``). Not called for a
    404: a command whose id the server does not know goes on to chat (C18)."""
    if status == 200:
        counts = [body.get(k) for k in ("cancelled_intentions", "cancelled_subtasks", "cancelled_dags")]
        stopped = sum(c for c in counts if isinstance(c, int) and not isinstance(c, bool))
        schedules = body.get("deactivated_schedules")
        turned_off = ""
        if isinstance(schedules, int) and not isinstance(schedules, bool) and schedules > 0:
            # A cancelled schedule never fires again: the owner is told, not left to find out.
            turned_off = " Its schedule is turned off too." if schedules == 1 else " Its schedules are turned off too."
        if body.get("truncated") is True:  # the cascade stopped at its bound: a repeat takes the rest
            return (
                f"Partly cancelled ({short_id}): {stopped} piece(s) of work stopped, but not all of it.{turned_off} "
                "Send the command again to stop the rest."
            )
        if body.get("already_cancelled") is True:
            return f"Already cancelled ({short_id})."
        return f"Cancelled ({short_id}): {stopped} piece(s) of work stopped.{turned_off}"
    if status == 409:
        refusal = body.get("refusal")
        text = CANCEL_REFUSALS.get(refusal) if isinstance(refusal, str) else None
        return text or "That work cannot be cancelled."
    if status == 400:
        if body.get("refusal") == "ambiguous":
            return "That id matches more than one; give more of it."
        return "I could not read that id."
    if status == 503:
        return _NOT_RUNNING
    if status == 403:
        logger.warning(_OWNER_REFUSED_LOG)
        return _OWNER_NOT_SET_UP
    return _UNREACHABLE


def sanitize_telegram(text: str) -> str:
    """Convert markdown patterns that don't render in Telegram.

    Fallback sanitizer for when the LLM ignores formatting instructions.
    - Markdown tables → bullet lists
    - ## Headers → **bold**
    - --- horizontal rules → removed
    - Fenced code blocks are preserved (not sanitized).
    """
    # Stash fenced code blocks to protect them from sanitization
    stash: list[str] = []

    def _stash_block(match: re.Match) -> str:
        stash.append(match.group(0))
        return f"\x00CODEBLOCK{len(stash) - 1}\x01"

    text = _FENCED_BLOCK_RE.sub(_stash_block, text)

    # Remove table separator rows first
    text = _TABLE_SEP_RE.sub("", text)

    # Convert table rows to bullet points
    text = _TABLE_ROW_RE.sub(_table_row_to_bullet, text)

    # Convert headers to bold
    text = _HEADER_RE.sub(r"**\1**", text)

    # Remove horizontal rules
    text = _HR_RE.sub("", text)

    # Clean up excessive blank lines left by removals
    text = re.sub(r"\n{3,}", "\n\n", text)

    # Restore fenced code blocks
    text = _restore(text, "CODEBLOCK", stash)

    return text.strip()


def _restore(text: str, kind: str, stash: list[str]) -> str:
    """Put stashed pieces back in place of their markers (start and end differ, so none begins at another's end)."""
    pieces = {f"\x00{kind}{i}\x01": piece for i, piece in enumerate(stash)}
    return re.sub(rf"\x00{kind}\d+\x01", lambda m: pieces.get(m[0], m[0]), text)


def _table_row_to_bullet(match: re.Match) -> str:
    """Convert a markdown table row to a bullet point: an empty cell is written "–", an empty row is left out."""
    cells = table_cells(match[0])
    return "• " + " — ".join(c or "–" for c in cells) if any(cells) else ""


def format_telegram_html(text: str) -> str:
    """Convert markdown to Telegram-compatible HTML for parse_mode='HTML'.

    Full conversion for final message sends. Handles:
    - Fenced code blocks → <pre><code>
    - Inline code → <code>
    - **bold** → <b>
    - ## Headers → <b>
    - [text](url) → <a href>
    - Tables → bullet lists (plain text)
    - --- horizontal rules → removed
    - HTML entity escaping for safe rendering
    """
    # 1. Stash fenced code blocks (protect from all processing)
    code_stash: list[str] = []

    def _stash_code(match: re.Match) -> str:
        code_stash.append(match.group(0))
        return f"\x00CODEBLOCK{len(code_stash) - 1}\x01"

    text = _FENCED_BLOCK_RE.sub(_stash_code, text)

    # 2. Stash inline code (protect from HTML escaping)
    inline_stash: list[str] = []

    def _stash_inline(match: re.Match) -> str:
        inline_stash.append(match.group(1))
        return f"\x00INLINE{len(inline_stash) - 1}\x01"

    text = _INLINE_CODE_RE.sub(_stash_inline, text)

    # 3. Escape HTML entities in remaining text
    text = text.replace("&", "&amp;")
    text = text.replace("<", "&lt;")
    text = text.replace(">", "&gt;")

    # 4. Convert tables to bullet points (plain text)
    text = _TABLE_SEP_RE.sub("", text)
    text = _TABLE_ROW_RE.sub(_table_row_to_bullet, text)

    # 5. Convert ## Headers → <b>Header</b>
    text = _HEADER_RE.sub(r"<b>\1</b>", text)

    # 6. Convert **bold** → <b>bold</b>
    text = _BOLD_RE.sub(r"<b>\1</b>", text)

    # 7. Convert [text](url) → <a href="url">text</a>
    text = _LINK_RE.sub(lambda m: f'<a href="{m[2]}">{m[1]}</a>' if m[2] and m[3] else m[0], text)

    # 8. Remove horizontal rules
    text = _HR_RE.sub("", text)

    # 9. Clean up excessive blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)

    # 10. Restore inline code as <code> (with HTML escaping)
    for i, code in enumerate(inline_stash):
        escaped = code.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        inline_stash[i] = f"<code>{escaped}</code>"
    text = _restore(text, "INLINE", inline_stash)

    # 11. Restore code blocks as <pre> (with HTML escaping)
    for i, block in enumerate(code_stash):
        block_match = re.match(r"```(\w*)\n?([\s\S]*?)```", block)
        if block_match:
            lang = block_match.group(1)
            code = block_match.group(2).rstrip()
            code = code.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            if lang:
                code_stash[i] = f'<pre><code class="language-{lang}">{code}</code></pre>'
            else:
                code_stash[i] = f"<pre>{code}</pre>"
    text = _restore(text, "CODEBLOCK", code_stash)

    return text.strip()


def _strip_html_tags(text: str) -> str:
    """Strip HTML tags and unescape entities for plain text fallback."""
    text = _HTML_TAG_RE.sub(lambda m: "" if m[1] else m[0], text)
    text = text.replace("&lt;", "<")
    text = text.replace("&gt;", ">")
    text = text.replace("&amp;", "&")
    return text


def format_usage_footer(usage: dict[str, int]) -> str:
    """Format token usage as a compact footer string."""
    inp = usage.get("input_tokens", 0)
    out = usage.get("output_tokens", 0)
    inp_str = f"{inp / 1000:.1f}K" if inp >= 1000 else str(inp)
    out_str = f"{out / 1000:.1f}K" if out >= 1000 else str(out)
    return f"\U0001f4ca {inp_str} in / {out_str} out"


def format_event_bus_status(stats: dict) -> str:
    """F035.1: Format event bus stats for Telegram /status output."""
    total = stats.get("total_processed", 0)
    dropped = stats.get("total_dropped", 0)
    queue = stats.get("queue_depth", 0)
    uptime_s = stats.get("uptime_seconds", 0)
    hours = int(uptime_s // 3600)
    mins = int((uptime_s % 3600) // 60)
    uptime_str = f"{hours}h {mins}m" if hours else f"{mins}m"

    lines = ["\n<b>Event Bus</b>", f"  {total} events processed, {dropped} dropped",
             f"  Queue: {queue} pending | Uptime: {uptime_str}", "", "  Handlers:"]

    for name, h in stats.get("handlers", {}).items():
        # Safe class name extraction that handles names without dots
        parts = name.split(".")
        short_name = parts[-2] if len(parts) >= 2 else name
        invocations = h.get("invocations", 0)
        successes = h.get("successes", 0)
        error_rate = h.get("error_rate", 0.0)
        flag = "!!" if error_rate > 0.10 else "OK"
        lines.append(f"  {flag} {short_name}: {successes}/{invocations}")
    return "\n".join(lines)


def format_trace_summary(trace_data: dict) -> str:
    """F035.2: Format a causal chain for Telegram."""
    events = trace_data.get("events", [])
    if not events:
        return "No events found for this trace."
    lines = [f"<b>Trace: {trace_data.get('trace_id', '?')}</b>",
             f"Root: {trace_data.get('root_event', '?')}",
             f"Depth: {trace_data.get('depth', 0)} events"]
    if trace_data.get("duration_ms"):
        lines.append(f"Duration: {trace_data['duration_ms']:.0f}ms")
    lines.append("")
    for e in events:
        indent = "  " if e.get("caused_by") else ""
        mod = " [MOD]" if e.get("data", {}).get("modifies") else ""
        lines.append(f"{indent}{e.get('type', '?')}{mod}")
    return "\n".join(lines)


def format_context_summary(entry_data: dict) -> str:
    """F035.4: Format context log entry for Telegram."""
    total = entry_data.get("total_tokens_est", 0)
    actual = entry_data.get("input_tokens_actual")
    utilization = entry_data.get("utilization_pct", 0)
    duration = entry_data.get("duration_ms")
    lines = [
        f"<b>Last API Call (Turn {entry_data.get('turn_number', '?')})</b>",
        f"  Model: {entry_data.get('model', '?')}",
        f"  Frame: {entry_data.get('frame_id', '?')}",
    ]
    token_str = f"  Tokens: ~{total:,} est"
    if actual:
        token_str += f" / {actual:,} actual"
    token_str += f" ({utilization:.1f}% of window)"
    lines.append(token_str)
    if duration:
        lines.append(f"  Duration: {duration / 1000:.1f}s")
    breakdown = entry_data.get("token_breakdown", {})
    if breakdown:
        lines.extend(["", "  Token Breakdown:"])
        for name, tokens in sorted(breakdown.items(), key=lambda x: x[1], reverse=True)[:5]:
            pct = (tokens / total * 100) if total else 0
            lines.append(f"  - {name}: {tokens:,} ({pct:.0f}%)")
    facts = entry_data.get("loaded_facts", 0)
    decisions = entry_data.get("loaded_decisions", 0)
    procedures = entry_data.get("loaded_procedures", 0)
    if facts or decisions or procedures:
        lines.append(f"\n  Memory: {facts} facts, {procedures} procedures, {decisions} decisions")
    lines.append(f"  Tools: {entry_data.get('tools_count', 0)}")
    return "\n".join(lines)


class StreamingMessage:
    """Manages progressive message editing for Telegram streaming."""

    # Tool name -> (emoji, display label)
    TOOL_INDICATORS: dict[str, tuple[str, str]] = {
        "web_search": ("\U0001f50d", "Searching"),
        "web_fetch": ("\U0001f310", "Fetching"),
        "recall_deep": ("\U0001f9e0", "Remembering"),
        "record_decision": ("\U0001f4dd", "Recording"),
        "learn_fact": ("\U0001f4a1", "Learning"),
        "bash": ("\u2699\ufe0f", "Running"),
        "box_run": ("\u2699\ufe0f", "Running"),
        "read_file": ("\U0001f4c4", "Reading"),
        "write_file": ("\u270f\ufe0f", "Writing"),
        "run_python": ("\U0001f4bb", "Scripting"),
        "send_file": ("\U0001f4ce", "Sending file"),
    }

    def __init__(self, bot: NousTelegramBot, chat_id: int):
        self._bot = bot
        self.chat_id = chat_id
        self.message_id: int | None = None
        self.text = ""
        self._base_text = ""  # Text without tool indicators
        self._tool_counts: dict[str, int] = {}  # tool_name -> count
        self._last_edit = 0.0
        self._min_interval = 1.2  # N6: ~20 edits/msg limit
        self._pending = False
        self._usage: dict[str, int] | None = None  # Token usage stats
        self._thinking_text = ""           # accumulated thinking content
        self._thinking_count = 0           # number of thinking blocks seen
        self._thinking_displayed = False   # whether we've shown an indicator

    def set_usage(self, usage: dict[str, int]) -> None:
        """Set token usage for the footer."""
        self._usage = usage

    async def start_thinking(self) -> None:
        """Called on thinking_start event."""
        self._thinking_count += 1
        self._thinking_text = ""
        self._thinking_displayed = False

    async def append_thinking(self, text: str) -> None:
        """Called on thinking_delta event."""
        self._thinking_text += text
        # Show preview after accumulating enough text (first 100 chars)
        if not self._thinking_displayed and len(self._thinking_text) >= 50:
            self.text = self._build_display_text()
            await self._send_or_edit()
            self._thinking_displayed = True

    async def append_text(self, text: str) -> None:
        """Append text delta to the base text and update display."""
        await self.update(self._base_text + text)

    async def update(self, new_text: str) -> None:
        """Update message text. Creates on first call, edits after."""
        self._base_text = new_text
        self.text = self._build_display_text()
        now = time.time()
        if now - self._last_edit < self._min_interval:
            self._pending = True
            return
        await self._send_or_edit()

    async def append_tool_indicator(self, tool_name: str) -> None:
        """Track tool usage with grouped counters instead of appending lines."""
        self._tool_counts[tool_name] = self._tool_counts.get(tool_name, 0) + 1
        self.text = self._build_display_text()
        await self._send_or_edit()

    def _build_display_text(self) -> str:
        """Build display text: thinking indicator + base text + collapsed tool indicators."""
        parts = []

        # Thinking indicator (before response text)
        if self._thinking_count > 0 and self._thinking_text:
            preview = self._thinking_text[:100].replace("\n", " ").strip()
            if len(self._thinking_text) > 100:
                preview += "..."
            if self._thinking_count > 1:
                parts.append(f"\U0001f4ad Thinking ({self._thinking_count}): {preview}")
            else:
                parts.append(f"\U0001f4ad {preview}")

        if self._base_text:
            parts.append(self._base_text)

        if self._tool_counts:
            indicators: list[str] = []
            for tool_name, count in self._tool_counts.items():
                emoji, label = self.TOOL_INDICATORS.get(
                    tool_name, ("\U0001f527", tool_name)
                )
                if count > 1:
                    indicators.append(f"{emoji} {label}... ({count})")
                else:
                    indicators.append(f"{emoji} {label}...")
            parts.append(" ".join(indicators))

        return "\n\n".join(parts)

    async def finalize(self) -> None:
        """Send final version of message with HTML formatting and usage footer."""
        parts = []

        # Thinking summary (before response text)
        if self._thinking_count > 0:
            if self._thinking_text:
                preview = self._thinking_text[:100].replace("\n", " ").strip()
                if len(self._thinking_text) > 100:
                    preview += "..."
                if self._thinking_count > 1:
                    parts.append(f"\U0001f4ad Thinking ({self._thinking_count}): {preview}")
                else:
                    parts.append(f"\U0001f4ad {preview}")
            else:
                # Redacted thinking — no content available
                parts.append("\U0001f4ad Thinking... (redacted)")

        # Tool summary
        if self._tool_counts:
            total = sum(self._tool_counts.values())
            parts.append(f"\U0001f527 Ran {total} tool{'s' if total > 1 else ''}")

        # Response text
        if self._base_text:
            parts.append(self._base_text)

        # Usage footer
        if self._usage:
            parts.append(format_usage_footer(self._usage))

        self.text = "\n\n".join(parts)
        self._tool_counts.clear()

        await self._send_or_edit(parse_mode="HTML")

    async def _send_or_edit(self, parse_mode: str | None = None) -> None:
        if not self.text.strip():
            return

        if parse_mode == "HTML":
            display_text = format_telegram_html(self.text)
        else:
            display_text = sanitize_telegram(self.text)

        # N7: Handle 4096 char overflow
        if len(display_text) > 4000 and self.message_id is not None:
            overflow = display_text[4000:]
            truncated = display_text[:4000] + "\n\n(continued...)"
            edit_params: dict[str, Any] = {
                "chat_id": self.chat_id,
                "message_id": self.message_id,
                "text": truncated,
            }
            if parse_mode:
                edit_params["parse_mode"] = parse_mode
            await self._bot._tg("editMessageText", params=edit_params)
            result = await self._bot._send(self.chat_id, overflow, parse_mode=parse_mode)
            if isinstance(result, dict) and "message_id" in result:
                self.message_id = result["message_id"]
            self.text = overflow
            self._last_edit = time.time()
            self._pending = False
            return

        if self.message_id is None:
            result = await self._bot._send(
                self.chat_id, display_text, parse_mode=parse_mode
            )
            if isinstance(result, dict) and "message_id" in result:
                self.message_id = result["message_id"]
        else:
            edit_params = {
                "chat_id": self.chat_id,
                "message_id": self.message_id,
                "text": display_text,
            }
            if parse_mode:
                edit_params["parse_mode"] = parse_mode
            await self._bot._tg("editMessageText", params=edit_params)
        self._last_edit = time.time()
        self._pending = False


class NousTelegramBot:
    """Lightweight Telegram bot that proxies to Nous /chat API."""

    def __init__(
        self,
        bot_token: str,
        nous_url: str = "http://localhost:8000",
        allowed_users: set[int] | None = None,
        attachments_enabled: bool = False,
        owner_chat_id: int | None = None,
        owner_route_secret: str | None = None,
        member_chat_secret: str | None = None,
    ):
        self.member_chat_secret = member_chat_secret
        if member_chat_secret is not None:
            if owner_route_secret or len(member_chat_secret.strip()) < 32:
                raise ValueError("Member chat needs its own secret and no owner secret")
            if not owner_chat_id or owner_chat_id < 0 or allowed_users != {owner_chat_id}:
                raise ValueError("Member chat needs exactly one allowed private sender matching the delivery chat")
        self.bot_token = bot_token
        # F111: sent as X-Nous-Owner-Secret to the owner's routes and on chat; the API holds just its SHA-256.
        self.owner_route_secret = owner_route_secret or None
        self._owner_refusal_logged = False  # a reply's 403 is logged once per process
        self._chat_refusal_logged = False  # a chat's 403 likewise
        self.nous_url = nous_url.rstrip("/")
        self.allowed_users = allowed_users
        self.attachments_enabled = attachments_enabled
        self.owner_chat_id = owner_chat_id
        self._offset = 0
        # Map telegram chat_id -> nous session_id for continuity
        self._sessions: dict[int, str] = {}
        # Track last activity time per chat to detect stale sessions
        self._session_last_active: dict[int, float] = {}
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=300, write=10, pool=10))

    async def start(self) -> None:
        """Start polling loop."""
        me = await self._tg("getMe")
        logger.info("Bot started: @%s (%s)", me.get("username"), me.get("id"))
        print(f"Nous Telegram bot started: @{me.get('username')}")

        while True:
            try:
                updates = await self._tg(
                    "getUpdates",
                    params={"offset": self._offset, "timeout": 30},
                )
                for update in updates:
                    self._offset = update["update_id"] + 1
                    try:
                        await self._handle_update(update)
                    except _RetryGoalIntake:
                        self._offset = update["update_id"]
                        raise
            except httpx.ReadTimeout:
                continue  # Normal for long polling
            except Exception as e:
                logger.error("Polling error: %s", e)
                await asyncio.sleep(5)

    async def _download_telegram_file(self, file_id: str) -> bytes:
        """Resolve file_id via getFile, then GET the file-download URL.

        Telegram files are downloadable for ~1h; Bot API max 20 MB.
        """
        info = await self._tg("getFile", params={"file_id": file_id})
        file_path = info.get("file_path")
        if not file_path:
            raise ValueError(f"getFile returned no file_path for {file_id}")
        url = f"https://api.telegram.org/file/bot{self.bot_token}/{file_path}"
        resp = await self._http.get(url, timeout=60)
        if resp.status_code != 200:
            # Do NOT include `url` (it carries the bot token) in the error.
            raise ValueError(
                f"Telegram file download failed: HTTP {resp.status_code} for file_path={file_path}")
        data = resp.content
        if not data:
            raise ValueError(f"Empty download for file_id={file_id}")
        return data

    async def _handle_update(self, update: dict[str, Any]) -> None:
        """Handle a single Telegram update."""
        if self.member_chat_secret:
            message = update.get("message") or {}
            chat = message.get("chat", {})
            sender = message.get("from", {})
            if (update.get("callback_query") or chat.get("type") != "private" or sender.get("is_bot")
                    or sender.get("id") != self.owner_chat_id or chat.get("id") != self.owner_chat_id):
                return
            text = (message.get("text") or "").strip()
            if not text:
                await self._send(chat["id"], "I can only read text here for now. Please send a text message.")
                return
            if text.startswith("/") and text not in ("/start", "/new"):
                return

        callback_query = update.get("callback_query")
        if callback_query:
            await self._handle_callback(callback_query)  # F099 2d: a tap on a proposal's button
            return
        message = update.get("message")
        if not message:
            return

        chat_id = message["chat"]["id"]
        user_id = message.get("from", {}).get("id")
        # Photos/documents/stickers arrive with a caption (or no text at all).
        text = (message.get("text") or message.get("caption") or "").strip()

        # Access control — must precede any download or forwarding.
        if self.allowed_users and user_id not in self.allowed_users:
            await self._send(chat_id, "⛔ Not authorized.")
            return

        # Handle /start
        if text == "/start":
            await self._send(chat_id, "🧠 *Nous* is ready\\. Send me a message\\!", parse_mode="MarkdownV2")
            return

        # Handle /new - end current session properly, then start fresh
        if text == "/new":
            headers = self._owner_headers()
            # The server picks the owner's session while the shared chat is on, so the bot cannot end it itself.
            if headers and chat_id == user_id and self._is_owner(chat_id, user_id):
                # Not left open for long: the bot does nothing else meanwhile. No answer (status 0) is refused below,
                # because the server may have started the new chat, and then ending the old session is not the bot's
                # job; asking again is safe.
                status, _body = await self._owner_post("/conversation/new", {}, headers, read=10)
                if 200 <= status < 300:
                    self._sessions.pop(chat_id, None)
                    self._session_last_active.pop(chat_id, None)
                    await self._send(chat_id, "🔄 New session started.")
                    return
                if status not in (403, 404):
                    await self._send(chat_id, "⚠️ Could not start a new session. Send /new again.")
                    return
            old_session_id = self._sessions.pop(chat_id, None)
            self._session_last_active.pop(chat_id, None)
            if old_session_id:
                try:
                    response = await self._http.delete(
                        f"{self.nous_url}/chat/{old_session_id}",
                        timeout=10,
                        **self._chat_headers(),
                    )
                except Exception:
                    logger.warning("Failed to end session %s via API", old_session_id)
                else:
                    if response.status_code == 403:
                        await self._chat_refused(chat_id)
                        return
            await self._send(chat_id, "🔄 New session started.")
            return

        # Handle /debug - toggle debug mode
        if text == "/debug":
            await self._chat(chat_id, "Show me your current status and available tools.", debug=True)
            return

        # Handle /identity - show current agent identity
        if text == "/identity":
            await self._show_identity(chat_id)
            return

        # F099 2d: /approve, /reject, /answer and a reply to one of our messages, from the owner chat only.
        if await self._handle_owner_text(message, chat_id, user_id, text):
            return
        if await self._handle_goal_request(message):
            return

        # Download inbound attachments (photos/documents/stickers).
        attachments: list[Attachment] = []
        if self.attachments_enabled:
            failed = 0
            # photo
            photos = message.get("photo") or []
            if photos:
                try:
                    p = photos[-1]  # largest size
                    raw = await self._download_telegram_file(p["file_id"])
                    attachments.append(Attachment(
                        filename=f"photo_{p['file_unique_id']}.jpg",
                        media_type="image/jpeg",
                        data_base64=base64.b64encode(raw).decode(),
                        size_bytes=len(raw), source="telegram", content_type="image"))
                except Exception as e:
                    failed += 1
                    logger.error("photo download failed: %s", e, exc_info=True)

            # document
            doc = message.get("document")
            if doc:
                try:
                    raw = await self._download_telegram_file(doc["file_id"])
                    mime = (doc.get("mime_type")
                            or mimetypes.guess_type(doc.get("file_name", ""))[0]
                            or "application/octet-stream")
                    fname = sanitize_filename(doc.get("file_name") or "document")
                    attachments.append(Attachment(
                        filename=fname, media_type=mime,
                        data_base64=base64.b64encode(raw).decode(),
                        size_bytes=len(raw), source="telegram",
                        content_type=classify_attachment(fname, mime)))
                except Exception as e:
                    failed += 1
                    logger.error("document download failed: %s", e, exc_info=True)

            # sticker (skip animated/video)
            sticker = message.get("sticker")
            if sticker and not sticker.get("is_animated") and not sticker.get("is_video"):
                try:
                    raw = await self._download_telegram_file(sticker["file_id"])
                    attachments.append(Attachment(
                        filename=f"sticker_{sticker['file_unique_id']}.webp",
                        media_type="image/webp",
                        data_base64=base64.b64encode(raw).decode(),
                        size_bytes=len(raw), source="telegram", content_type="image"))
                except Exception as e:
                    failed += 1
                    logger.error("sticker download failed: %s", e, exc_info=True)

            # voice/audio unsupported
            if (message.get("voice") or message.get("audio")) and not attachments:
                await self._send(chat_id, "\U0001F3A4 I can't process audio yet. "
                                          "Send text, images, PDFs, or code files.")
                if not text:
                    return

            if failed:
                await self._send(
                    chat_id,
                    f"⚠️ I couldn't download {failed} file(s); continuing with what I have.")
                if not attachments and not text:
                    return

        if not text and not attachments:
            return

        # Forward to Nous (streaming) — 007.4: pass user identity. An attachment without a caption goes with no
        # text: the API asks the default question itself, and the chat does not show it as the owner's words.
        user_display_name = message.get("from", {}).get("first_name")
        await self._chat_streaming(
            chat_id, text, user_id=str(user_id) if user_id else None,
            user_display_name=user_display_name, attachments=attachments or None)

    # ------------------------------------------------------------------
    # F099 Phase 2d: the owner's actions
    # ------------------------------------------------------------------

    async def _handle_goal_request(self, message: dict) -> bool:
        chat = message["chat"]
        sender = message.get("from") or {}
        chat_id, sender_id = chat["id"], sender.get("id")
        text = message.get("text", "").strip()
        message_id = message.get("message_id")
        if (
            not self._is_owner(chat_id, sender_id)
            or chat.get("type") != "private"
            or chat_id != sender_id
            or sender.get("is_bot")
            or not isinstance(message_id, int)
            or message_id <= 0
            or any(
                key in message for key in ("forward_origin", "forward_from", "forward_date", "sender_chat", "via_bot")
            )
            or telegram_intake.objective(text) is None
        ):
            return False
        headers = self._owner_headers()
        if headers is None:
            return False
        headers["X-Nous-Telegram-Proof"] = telegram_intake.signature(
            self.bot_token, chat_id, sender_id, message_id, text
        )
        status, result = await self._owner_post(
            "/goals/telegram-intake",
            {"chat_id": chat_id, "sender_id": sender_id, "message_id": message_id, "text": text},
            headers,
        )
        if status == 0 or status == 429 or status >= 500:
            raise _RetryGoalIntake("waiting for the goal intake receipt")
        if status == 200 and result.get("disposition") == "chat":
            return False
        if status == 200 and result.get("disposition") == "goal":
            await self._send(chat_id, f"Goal {result['goal']} is {result['state']}.")
        elif status == 200 and result.get("disposition") == "clarify":
            await self._send(
                chat_id,
                "What should I complete? Send /goal followed by the task and the result you want, in up to 4,000 characters.",
            )
        else:
            await self._send(
                chat_id, "I could not confirm a goal for this message. Check the Goals screen for its status."
            )
        return True

    def _is_owner(self, chat_id: Any, user_id: Any) -> bool:
        """An owner action is accepted only from the owner chat (``telegram_chat_id``) and, when
        ``NOUS_ALLOWED_USERS`` is set, only from an allowed user. Without an allowlist the user must BE the owner
        chat (a private chat's id is the user's id); a group chat therefore needs an allowlist. Fails closed."""
        if self.member_chat_secret or self.owner_chat_id is None or chat_id != self.owner_chat_id or user_id is None:
            return False
        if self.allowed_users:
            return user_id in self.allowed_users
        return user_id == self.owner_chat_id

    def _owner_headers(self) -> dict[str, str] | None:
        """The owner's secret for an owner route's POST, or None when the bot has none (no header is sent)."""
        return {"X-Nous-Owner-Secret": self.owner_route_secret} if self.owner_route_secret else None

    def _chat_headers(self) -> dict[str, dict[str, str]]:
        """The keyword arguments that send the owner's secret on a chat call; none when the bot has no secret."""
        if self.member_chat_secret:
            return {"headers": {"X-Nous-Member-Chat": self.member_chat_secret}}
        headers = self._owner_headers()
        return {"headers": headers} if headers else {}

    async def _chat_refused(self, chat_id: int) -> None:
        """A chat the API refused (403): fixed words to the owner, and one warning per process."""
        if not self._chat_refusal_logged:
            self._chat_refusal_logged = True
            logger.warning("the API refused a chat call (403): NOUS_OWNER_ROUTE_SECRET is missing or does not match")
        await self._send(chat_id, CHAT_REFUSED)

    async def _chat_failed(self, chat_id: int, exc: Exception | None, partial: bool = False) -> None:
        """A chat that broke: fixed words only (``partial``: some answer was already shown); the class is logged."""
        logger.error("chat failed (%s)", type(exc).__name__ if exc else "error event")
        if isinstance(exc, httpx.RequestError) and not self._asked_nous(exc):
            text = CHAT_NOT_SHOWN  # it was a call to Telegram that failed, so the message had arrived
        elif isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            text = CHAT_NOT_REACHED  # never connected: nothing was sent, so sending again is safe
        elif partial:
            text = CHAT_INTERRUPTED
        elif isinstance(exc, httpx.TimeoutException):
            text = CHAT_TIMED_OUT
        elif isinstance(exc, httpx.TransportError):
            text = CHAT_NO_ANSWER
        else:
            text = CHAT_NOT_ANSWERED
        await self._send(chat_id, text)

    def _asked_nous(self, exc: httpx.RequestError) -> bool:
        """Whether the request that failed went to Nous. The calls to Telegram use the same client."""
        try:
            asked, nous = exc.request.url, httpx.URL(self.nous_url)
            return (asked.scheme, asked.host, asked.port) == (nous.scheme, nous.host, nous.port)
        except RuntimeError:  # it carries no request
            return True

    async def _owner_post(
        self,
        path: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
        *,
        read: float = OWNER_REQUEST_TIMEOUT,
    ) -> tuple[int, dict]:
        """POST to a REST owner route: ``(status, body)``; status 0 when the server could not be reached."""
        try:
            response = await self._http.post(
                f"{self.nous_url}{path}",
                json=payload,
                timeout=httpx.Timeout(connect=10, read=read, write=10, pool=10),
                **({"headers": headers} if headers else {}),
            )
        except Exception as exc:
            logger.warning("owner action request failed (%s)", type(exc).__name__)
            return 0, {}
        try:
            body = response.json()
        except Exception:
            body = {}
        return response.status_code, body if isinstance(body, dict) else {}

    async def _owner_get(self, path: str) -> tuple[int, dict]:
        """GET a REST owner route: ``(status, body)``; status 0 when the server could not be reached. The connect is
        bounded like ``_owner_post``'s; a read takes no call, so 30 s is plenty."""
        try:
            response = await self._http.get(
                f"{self.nous_url}{path}", timeout=httpx.Timeout(connect=10, read=30, write=10, pool=10)
            )
        except Exception as exc:
            logger.warning("owner request failed (%s)", type(exc).__name__)
            return 0, {}
        try:
            body = response.json()
        except Exception:
            body = {}
        return response.status_code, body if isinstance(body, dict) else {}

    async def _answer_callback(self, query_id: Any, text: str) -> None:
        if query_id is not None:
            await self._tg("answerCallbackQuery", params={"callback_query_id": query_id, "text": text})

    async def _decide(self, hex_id: str, approve: bool, user_id: Any) -> tuple[int, str, bool]:
        """``(status, text, final)``: the route's status, and what ``describe_decision`` says of it."""
        status, body = await self._owner_post(
            f"/intentions/proposals/{hex_id}/decide",
            {"decision": "approve" if approve else "reject", "actor": f"telegram:{user_id}"},
            headers=self._owner_headers(),
        )
        return (status, *describe_decision(status, body, approve, hex_id[:8]))

    async def _handle_callback(self, query: dict[str, Any]) -> None:
        """A tap on a proposal's Approve or Reject button."""
        query_id = query.get("id")
        message = query.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        user_id = (query.get("from") or {}).get("id")
        if not self._is_owner(chat_id, user_id):
            await self._answer_callback(query_id, "Not authorized.")
            return
        data = query.get("data")
        if isinstance(data, str) and re.fullmatch(
            r"f099:(?:g:[a-f0-9]{32}:(?:start|allow|change|later)|share:[a-f0-9]{32}:(?:yes|no)|resume:[a-f0-9]{32})",
            data,
        ):
            headers = self._owner_headers()
            message_id = message.get("message_id")
            if not headers or not message_id or user_id != chat_id or chat_id <= 0 or query["from"].get("is_bot"):
                await self._answer_callback(query_id, "This card is unavailable.")
                return
            await self._answer_callback(query_id, "Checking the draft")
            headers["X-Nous-Telegram-Proof"] = telegram_intake.signature(
                self.bot_token, chat_id, user_id, message_id, data, tap=True
            )
            status, result = await self._owner_post(
                "/goals/telegram-choice",
                {"chat_id": chat_id, "sender_id": user_id, "message_id": message_id, "text": data},
                headers,
            )
            text = result.get("message") if status == 200 else None
            if data.startswith("f099:share:"):
                if status == 409:
                    text = result.get("error")
                await self._send_owner(chat_id, text or "Could not confirm that choice. Check sharing in Settings.")
            else:
                await self._send_owner(chat_id, text or "Could not confirm that choice. Check Goals.")
            return
        if isinstance(data, str) and re.fullmatch(r"f099:allow:[a-f0-9]{32}", data):
            if user_id != chat_id or query["from"].get("is_bot"):
                await self._answer_callback(query_id, "Not authorized.")
                return
            await self._answer_callback(query_id, "Checking approval")
            ref = data.split(":")[-1]
            status, body = await self._owner_post(
                f"/intentions/proposals/{ref}/decide",
                {"decision": "allow_goal", "actor": f"telegram:{user_id}"}, headers=self._owner_headers(),
            )
            await self._send_owner(chat_id, describe_decision(status, body, True, ref[:8])[0])
            return
        parsed = parse_callback(query.get("data"))
        if parsed is None:
            await self._answer_callback(query_id, "Unknown button.")
            return
        _kind, hex_id, action = parsed
        approve = action == "a"
        await self._answer_callback(query_id, "Approving\u2026" if approve else "Rejecting\u2026")
        _status, text, final = await self._decide(hex_id, approve, user_id)  # a tap has no chat to fall through to
        # The call may have run by now: a raised Telegram call (transport error, an HTML error page) is logged, and
        # one never skips the other, so the owner is still told.
        if final and message.get("message_id") is not None:
            try:
                await self._tg(
                    "editMessageReplyMarkup",
                    params={
                        "chat_id": chat_id,
                        "message_id": message["message_id"],
                        "reply_markup": json.dumps({"inline_keyboard": []}),
                    },
                )
            except Exception as exc:
                logger.warning("could not remove the buttons of a proposal (%s)", type(exc).__name__)
        try:
            await self._send_owner(chat_id, text)
        except Exception as exc:
            logger.warning("could not send the follow-up of an owner action (%s)", type(exc).__name__)

    async def _handle_owner_text(self, message: dict[str, Any], chat_id: Any, user_id: Any, text: str) -> bool:
        """``/approve``, ``/reject``, ``/answer``, ``/intentions``, ``/cancel_intention``, ``/drop`` and ``/done``
        (F111) and a reply to one of our messages, in the owner chat. True when
        the message was consumed; anything else (another chat, another command, a malformed or missing id, an id
        the server answers 404 for, a reply the answer route does not confirm with a 200 or a 409) is left for the
        ordinary path, unchanged: under
        prod's flags nothing exists to approve, so the bot behaves as it did before 2d."""
        if not self._is_owner(chat_id, user_id):
            return False
        command, _, rest = text.strip().partition(" ")
        command = command.split("@", 1)[0].lower()
        if command in ("/approve", "/reject"):
            args = rest.split()
            hex_id = _hex_id(args[0]) if len(args) == 1 else None
            if hex_id is None:
                return False  # not a proposal id: it was never ours (and no argument reaches a URL)
            status, reply, _final = await self._decide(hex_id, command == "/approve", user_id)
            if status == 404:
                return False  # no such proposal: ordinary chat, as before 2d
            await self._send_owner(chat_id, reply)
            return True
        if command == "/answer":
            parts = rest.strip().split(None, 1)
            hex_id = _hex_id(parts[0]) if len(parts) == 2 else None
            if hex_id is None:
                return False
            status, body = await self._owner_post(
                f"/intentions/questions/{hex_id}/answer",
                {"text": parts[1].strip(), "actor": f"telegram:{user_id}"},
                headers=self._owner_headers(),
            )
            if status == 404:
                return False  # no such question: ordinary chat, as before 2d
            await self._answer_receipt(chat_id, status, body)
            return True
        if command == "/intentions" and not rest.strip():
            status, body = await self._owner_get(f"/intentions?state=open&limit={INTENTIONS_SHOWN + 1}")
            if status != 200 or body.get("continuation") is not True:
                # Anything but a definite answer from a server that runs the continuation (an older server, an
                # outage, continuation off) is not ours: the message goes on to chat as it always did.
                return False
            await self._send_owner(chat_id, describe_intentions(body), html_fallback=INTENTIONS_NOT_SHOWN)
            return True
        if command == "/cancel_intention":
            args = rest.split()
            hex_id = _hex_id(args[0]) if len(args) == 1 else None
            if hex_id is None:
                return False  # no id, or not one: it was never ours (and no argument reaches a URL)
            status, body = await self._owner_post(
                f"/intentions/{hex_id}/cancel",
                {"actor": f"telegram:{user_id}", "reason": "cancelled from Telegram"},
                headers=self._owner_headers(),
            )
            if status == 404:
                return False  # no such root: ordinary chat, as before 2e
            await self._send_owner(chat_id, describe_cancel(status, body, hex_id[:8]))
            return True
        if command in ("/drop", "/done"):
            args = rest.split()
            short_id = parse_short_id(args[0]) if len(args) == 1 else None
            if short_id is None:
                return False  # not a commitment id: it was never ours (and no argument reaches a URL)
            status, body = await self._owner_post(
                f"/commitments/{short_id}/{command[1:]}",
                {"actor": f"telegram:{user_id}"},
                headers=self._owner_headers(),
            )
            # A 404 is answered too (unlike /cancel_intention): the id came from a footer, and passed on to chat the
            # model could claim it dropped something.
            await self._send_owner(chat_id, describe_commitment_close(status, body, command == "/drop", short_id))
            return True
        reply_to = message.get("reply_to_message")
        if (
            isinstance(reply_to, dict)
            and (reply_to.get("from") or {}).get("is_bot")
            and reply_to.get("message_id") is not None
            and text.strip()
        ):
            return await self._try_answer_reply(chat_id, user_id, reply_to["message_id"], text.strip())
        return False

    async def _answer_receipt(self, chat_id, status, body):
        if status == 200 and body.get("hold"):
            pause = body.get("pause_id", "")
            if re.fullmatch(r"[a-f0-9]{32}", pause):
                markup = {"inline_keyboard": [[{"text": "Resume", "callback_data": f"f099:resume:{pause}"}]]}
                await self._tg("sendMessage", params={
                    "chat_id": chat_id, "text": body["hold"], "reply_markup": json.dumps(markup),
                })
                return
            await self._send_owner(chat_id, body["hold"])
            return
        await self._send_owner(chat_id, describe_answer(status, body))

    async def _try_answer_reply(self, chat_id: Any, user_id: Any, message_id: Any, text: str) -> bool:
        """A reply to a bot message: the answer to the question that was sent as it. Only a 200 (recorded) or a 409
        (a known question that can no longer be answered) proves the reply was addressed to a question; anything
        else (a 404, an error status, no answer at all) goes on to the ordinary chat path with the original text,
        so a route failure never swallows an ordinary reply (a 403 included: it is logged once per process)."""
        status, body = await self._owner_post(
            "/intentions/questions/answer",
            {"chat_id": chat_id, "message_id": message_id, "text": text, "actor": f"telegram:{user_id}"},
            headers=self._owner_headers(),
        )
        if status == 403 and not self._owner_refusal_logged:
            self._owner_refusal_logged = True
            logger.warning(_OWNER_REFUSED_LOG)
        if status not in (200, 409):
            return False
        await self._answer_receipt(chat_id, status, body)
        return True

    async def _show_identity(self, chat_id: int) -> None:
        """Show current agent identity via REST API."""
        try:
            from html import escape
            resp = await self._http.get(f"{self.nous_url}/identity", timeout=10)
            if resp.status_code != 200:
                await self._send(chat_id, f"❌ Failed to fetch identity: {escape(resp.text)}")
                return
            data = resp.json()

            if not data.get("sections"):
                await self._send(chat_id, "🧠 No identity configured yet. Start a conversation to begin initiation.")
                return

            initiated = "\u2705" if data.get("is_initiated") else "\u274c"
            parts = [f"\U0001f9e0 Agent Identity ({data.get('agent_id', 'unknown')})\nInitiated: {initiated}"]
            for section, content in data.get("sections", {}).items():
                parts.append(f"{section.title()}\n{content}")
            # Agent-authored text: each chunk in its own <pre>, and a chunk Telegram refuses becomes a fixed
            # line, never live text.
            await self._send_pre(chat_id, "\n\n".join(parts), fallback=IDENTITY_NOT_SHOWN)
        except Exception as e:
            await self._send(chat_id, f"❌ Error: {e}")

    async def _chat(self, chat_id: int, text: str, debug: bool = False) -> None:
        """Send message to Nous API and relay response to Telegram."""
        # Send typing indicator
        await self._tg("sendChatAction", params={"chat_id": chat_id, "action": "typing"})

        # Zombie session fix: expire stale session IDs
        last_active = self._session_last_active.get(chat_id, 0)
        if chat_id in self._sessions and (time.time() - last_active) > SESSION_TTL_SECONDS:
            logger.info("Session %s expired (idle %.0fs), starting fresh",
                        self._sessions[chat_id], time.time() - last_active)
            del self._sessions[chat_id]
        session_id = self._sessions.get(chat_id)
        # F098: the server routes background results by chat_id (the channel).
        payload: dict[str, Any] = {"message": text, "platform": "telegram", "chat_id": chat_id}
        if session_id:
            payload["session_id"] = session_id
        if debug:
            payload["debug"] = True

        try:
            response = await self._http.post(
                f"{self.nous_url}/chat",
                json=payload,
                timeout=120,
                **self._chat_headers(),
            )
            if response.status_code == 403:
                await self._chat_refused(chat_id)
                return
            if response.status_code != 200:
                logger.error("chat refused with status %s", response.status_code)
                await self._send(chat_id, CHAT_NOT_ACCEPTED if response.is_client_error else CHAT_NOT_ANSWERED)
                return
            data = response.json()

            # Store session for continuity
            if "session_id" in data:
                self._sessions[chat_id] = data["session_id"]
                self._session_last_active[chat_id] = time.time()

            # Build response text (convert LLM markdown to Telegram HTML)
            reply = format_telegram_html(data.get("response", "No response"))
            frame = data.get("frame", "unknown")

            # Add frame indicator
            frame_emoji = {
                "task": "🔧",
                "question": "❓",
                "decision": "⚖️",
                "creative": "🎨",
                "conversation": "💬",
                "debug": "🐛",
            }
            frame_tag = f"{frame_emoji.get(frame, '🧠')} [{frame}]"

            # Debug info if requested: sent after the reply, as plain text in <pre> chunks (see below)
            debug_info = None
            if debug and "debug" in data:
                d = data["debug"]
                debug_info = (
                    f"\U0001f50d Debug Info:\n"
                    f"Frame: {frame} (confidence: {d.get('frame_confidence', '?')})\n"
                    f"Censors: {d.get('active_censors', 0)}\n"
                    f"Decisions: {d.get('related_decisions', 0)}\n"
                    f"Facts: {d.get('related_facts', 0)}\n"
                    f"Episodes: {d.get('related_episodes', 0)}\n"
                    f"Context tokens: {d.get('context_tokens', 0)}\n"
                    f"\n\U0001f4cb SYSTEM PROMPT:\n{d.get('system_prompt', '(empty)')}"
                )

            # Add usage footer if available
            usage = data.get("usage")
            if usage:
                reply += f"\n\n{format_usage_footer(usage)}"

            # Split long messages
            full_reply = f"{frame_tag}\n\n{reply}"
            await self._send_long(chat_id, full_reply, parse_mode="HTML")

            # The system prompt carries memory text: each chunk in its own <pre>, and a chunk Telegram refuses
            # becomes a fixed line, never live text (a /approve in it would be tappable).
            if debug_info is not None:
                await self._send_pre(chat_id, debug_info, fallback=DEBUG_NOT_SHOWN)

            # If decision was recorded, add a subtle indicator
            if data.get("decision_id"):
                await self._tg(
                    "setMessageReaction",
                    params={
                        "chat_id": chat_id,
                        "message_id": (await self._get_last_bot_message_id(chat_id)),
                        "reaction": json.dumps([{"type": "emoji", "emoji": "🧠"}]),
                    },
                )

        except Exception as e:
            await self._chat_failed(chat_id, e)

    async def _chat_streaming(
        self, chat_id: int, text: str,
        user_id: str | None = None, user_display_name: str | None = None,
        attachments: list[Attachment] | None = None,
    ) -> None:
        """Send message to Nous streaming API and progressively edit Telegram message."""
        from uuid import uuid4

        await self._tg("sendChatAction", params={"chat_id": chat_id, "action": "typing"})

        # P1 fix: generate session_id upfront so client and server use same ID
        # Zombie session fix: expire stale session IDs to match server-side idle timeout
        last_active = self._session_last_active.get(chat_id, 0)
        if chat_id in self._sessions and (time.time() - last_active) > SESSION_TTL_SECONDS:
            logger.info("Session %s expired (idle %.0fs), starting fresh",
                        self._sessions[chat_id], time.time() - last_active)
            del self._sessions[chat_id]
        session_id = self._sessions.setdefault(chat_id, str(uuid4()))
        self._session_last_active[chat_id] = time.time()
        payload: dict[str, Any] = {
            "message": text, "session_id": session_id, "platform": "telegram",
            "chat_id": chat_id,  # F098: the server routes background results by it
        }
        # 007.4: Pass user identity for episode tracking
        if user_id:
            payload["user_id"] = user_id
        if user_display_name:
            payload["user_display_name"] = user_display_name
        if attachments:
            payload["attachments"] = [
                {"filename": a.filename, "media_type": a.media_type,
                 "data_base64": a.data_base64, "size_bytes": a.size_bytes}
                for a in attachments
            ]

        streamer = StreamingMessage(self, chat_id)

        # Background task: send typing indicator every 4s while streaming
        typing_active = True

        async def _typing_loop():
            while typing_active:
                try:
                    await self._tg(
                        "sendChatAction",
                        params={"chat_id": chat_id, "action": "typing"},
                    )
                except Exception:
                    pass
                await asyncio.sleep(4)

        typing_task = asyncio.create_task(_typing_loop())

        try:
            # Override read timeout to None for the streaming call only.
            # The server emits SSE comment-line keepalives every
            # NOUS_SSE_PING_INTERVAL seconds (default 15s) so the socket
            # stays warm even during long pre_turn / compaction / tool
            # phases. The shared client's 300s read timeout would otherwise
            # cap turn duration arbitrarily. connect/write/pool timeouts
            # are still enforced to catch real network failures fast.
            stream_timeout = httpx.Timeout(
                connect=10, read=None, write=10, pool=10
            )
            async with self._http.stream(
                "POST",
                f"{self.nous_url}/chat/stream",
                json=payload,
                timeout=stream_timeout,
                **self._chat_headers(),
            ) as response:
                if response.status_code == 403:
                    await self._chat_refused(chat_id)
                    return
                if response.status_code != 200:
                    logger.error("chat stream refused with status %s", response.status_code)
                    await self._send(chat_id, CHAT_NOT_ACCEPTED if response.is_client_error else CHAT_NOT_ANSWERED)
                    return

                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])

                    if event.get("type") == "text_delta":
                        await streamer.append_text(event.get("text", ""))
                    elif event.get("type") == "thinking_start":
                        await streamer.start_thinking()
                    elif event.get("type") == "thinking_delta":
                        await streamer.append_thinking(event.get("text", ""))
                    elif event.get("type") == "redacted_thinking":
                        await streamer.start_thinking()
                    elif event.get("type") == "keepalive":
                        pass  # typing_loop handles indicators
                    elif event.get("type") == "waiting":
                        with contextlib.suppress(Exception):  # only a notice: its failure must not cost the answer
                            await self._send(chat_id, BEHIND_THE_APP)
                    elif event.get("type") == "tool_start":
                        await streamer.append_tool_indicator(event.get("tool_name", ""))
                    elif event.get("type") == "error":
                        logger.error("chat stream error event: %s", event.get("text"))
                        await self._chat_failed(chat_id, None, partial=bool(streamer._base_text))
                        return
                    elif event.get("type") == "done":
                        if event.get("usage"):
                            streamer.set_usage(event["usage"])
                        break

        except Exception as e:
            await self._chat_failed(chat_id, e, partial=bool(streamer._base_text))
        finally:
            typing_active = False
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass
            await streamer.finalize()

    async def _send(self, chat_id: int, text: str, parse_mode: str | None = None) -> dict:
        """Send a message to Telegram."""
        params: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if parse_mode:
            params["parse_mode"] = parse_mode
        return await self._tg("sendMessage", params=params)

    async def _send_owner(self, chat_id: int, text: str, *, html_fallback: str | None = None) -> dict:
        """An owner action's message (F099), and each chunk of ``_send_pre``. ``_tg``'s fallback for a send Telegram
        refuses strips the tags and unescapes, which would turn model text escaped inside ``<pre>`` into live text
        (a tappable ``/approve``). With ``html_fallback`` the text is HTML, and a refused send falls back to that
        fixed line instead. Without it the text is plain fixed words, which ``_tg`` never rewrites."""
        if html_fallback is None:
            return await self._send(chat_id, text)
        params: dict[str, Any] = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        return await self._tg("sendMessage", params=params, fallback_text=html_fallback)

    async def _send_pre(self, chat_id: int, text: str, *, fallback: str) -> None:
        """Plain text that carries model or memory text (``/debug``'s system prompt, ``/identity``), in ``<pre>``
        chunks that each fit one message (``pre_chunks``), each sent through the strict path: a chunk Telegram
        refuses becomes ``fallback``, a fixed line. ``_send_long`` would split inside the ``<pre>``, and the
        stripped fallback of the chat path would show a command in it as a live one."""
        for n, chunk in enumerate(pre_chunks(text)):
            if n:
                await asyncio.sleep(0.3)  # Rate limit, as _send_long
            await self._send_owner(chat_id, chunk, html_fallback=fallback)

    async def _send_long(
        self, chat_id: int, text: str, parse_mode: str | None = None
    ) -> None:
        """Send a long message, splitting if needed."""
        if len(text) <= TG_MAX_LEN:
            await self._send(chat_id, text, parse_mode=parse_mode)
            return

        # Split on newlines, respecting max length
        chunks: list[str] = []
        current = ""
        for line in text.split("\n"):
            if len(current) + len(line) + 1 > TG_MAX_LEN:
                if current:
                    chunks.append(current)
                current = line
            else:
                current = f"{current}\n{line}" if current else line
        if current:
            chunks.append(current)

        for chunk in chunks:
            await self._send(chat_id, chunk, parse_mode=parse_mode)
            await asyncio.sleep(0.3)  # Rate limit

    async def _get_last_bot_message_id(self, chat_id: int) -> int | None:
        """Best-effort: return None if we can't track it."""
        return None  # TODO: track sent message IDs

    async def _tg(
        self, method: str, params: dict[str, Any] | None = None, *, fallback_text: str | None = None
    ) -> Any:
        """Call Telegram Bot API with parse_mode fallback.

        If a request with parse_mode fails (e.g. malformed HTML from LLM output),
        retries without parse_mode using plain text as a fallback: the text with its
        tags stripped, or ``fallback_text`` when given (an owner message, ``_send_owner``).
        """
        url = TG_API.format(token=self.bot_token, method=method)
        response = await self._http.get(url, params=params)
        data = response.json()
        if not data.get("ok"):
            # Retry without parse_mode if formatting caused the error
            if params and "parse_mode" in params:
                logger.warning(
                    "Telegram API error with parse_mode=%s, retrying plain: %s",
                    params["parse_mode"],
                    data.get("description", ""),
                )
                fallback_params = {k: v for k, v in params.items() if k != "parse_mode"}
                if "text" in fallback_params:
                    fallback_params["text"] = (
                        _strip_html_tags(fallback_params["text"]) if fallback_text is None else fallback_text
                    )
                response = await self._http.get(url, params=fallback_params)
                data = response.json()
                if data.get("ok"):
                    return data.get("result", {})
            logger.warning("Telegram API error: %s", data)
            return data.get("result", [])
        return data.get("result", {})

    async def close(self) -> None:
        """Cleanup."""
        await self._http.aclose()


async def main() -> None:
    """Entry point."""
    configure_logging(logging.INFO)

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        print("Error: TELEGRAM_BOT_TOKEN not set", file=sys.stderr)
        sys.exit(1)

    nous_url = os.environ.get("NOUS_API_URL", "http://localhost:8000")

    allowed_str = os.environ.get("NOUS_ALLOWED_USERS", "")
    allowed_users = None
    if allowed_str:
        allowed_users = {int(uid.strip()) for uid in allowed_str.split(",") if uid.strip()}

    from nous.config import Settings
    _settings = Settings()
    bot = NousTelegramBot(
        bot_token, nous_url, allowed_users,
        attachments_enabled=_settings.attachments_enabled,
        owner_chat_id=parse_chat_id(_settings.telegram_chat_id),
        owner_route_secret=os.environ.get("NOUS_OWNER_ROUTE_SECRET"),
        member_chat_secret=os.environ.get("NOUS_MEMBER_CHAT_SECRET", "") if _settings.member_mode else None,
    )
    if _settings.member_mode:
        logger.info("Private member chat enabled")
    elif not bot.owner_route_secret:
        logger.warning(
            "F111: NOUS_OWNER_ROUTE_SECRET is not set, so the API will refuse /approve, /reject, /answer, "
            "/cancel_intention, /drop, /done and the Approve and Reject buttons"
        )
    elif len(bot.owner_route_secret) < 32:
        # The API keeps only an unsalted SHA-256 of it, which code in that process can read: a short value can be
        # guessed offline.
        logger.warning(
            "F111: NOUS_OWNER_ROUTE_SECRET is shorter than 32 characters; use a random value (openssl rand -hex 32)"
        )
    try:
        await bot.start()
    finally:
        await bot.close()


if __name__ == "__main__":
    asyncio.run(main())
