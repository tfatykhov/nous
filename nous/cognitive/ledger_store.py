"""Durable execution ledger (harness-autonomy roadmap, Phase 1b).

The in-memory F026 ExecutionLedger stays the per-session prompt aid. This
store is the durable record of side-effecting tool calls: a row is written
'pending' BEFORE dispatch and closed after, so "did it happen?" is a query.

The store RAISES on write failure (LedgerWriteError, carrying the
client-generated id — the COMMIT may have landed even when the wait timed
out). The RUNNER decides what a failure means: Phase 1b fails open; Phase 2b
makes keyed sends fail closed. Rows never hold free text: an argument value
is kept only when its shape proves it is not free text (or it is the call's
target path), and tool output is stored only as its shape, plus a redacted excerpt
of an error's message (durable_key_args, _summary). The exception is detail
capture (migration 086, off by default): the call's input and output are then
stored too, masked by this process's own secret values and by redact_error_text
and capped (detail_text). An unlabeled value in free text that is not one of
this process's own secrets can still pass that redaction.

Deployment assumption: ONE Nous process per (database, agent_id). The startup
sweep marks every 'pending' row 'unknown' because only a dead process can
have left one behind.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import google_tool
from nous.cognitive.execution_ledger import (
    _B64_BLOB,
    _ERROR_REDACT_PATTERNS,
    _REDACT_PATTERNS,
    _mask_blob,
    bash_exit_code,
    classify_side_effect,
    is_shell_call,
    observed_status,
    redact_error_text,
    redact_text,
)
from nous.resource_link_privacy import diagnostic_copy
from nous.storage.models import LEDGER_STATUSES, CompensationSnapshot, ExecutionLedgerEntry

logger = logging.getLogger(__name__)

KEY_ARG_CHARS = 200
RESULT_SUMMARY_CHARS = 500
ERROR_EXCERPT_CHARS = 300
_ERROR_EXCERPT_SCAN_CHARS = 2000
# Detail capture (migration 086): the caps on a stored input / output, and how
# far past each cut the redaction scans so a secret across the cut stays masked.
DETAIL_INPUT_CHARS = 16000
DETAIL_OUTPUT_CHARS = 16000
_DETAIL_SCAN_PAD = 256
_SECRET_NAME = re.compile(r"(?i)(key|token|secret|passw|credential|private|service_account)")
_SECRET_MIN_CHARS = 8
SECRET_MASK = "[REDACTED_SECRET]"
_CLOSABLE = ("pending", "unknown")
# Harness Phase 2b: the statuses that HOLD an idempotency key -- the partial
# unique index's predicate (migration 075), one definition for the lookups.
KEY_HOLDING_STATUSES = ("pending", "success", "unknown")
# Why the harness refused a call. A code, never prose: the ActionGate model's
# reason is written from a prompt that carries the call's arguments, so it can
# echo a subject, a body or a bare key.
REFUSAL_CODES = frozenset(
    {
        "offered_set",
        "action_gate",
        "context_policy",
        "duplicate",
        "internal_only",
        "root_cancelled",
        "tool_guard",
        "worker_tools",
    }
)
_TERMINAL = frozenset(s for s in LEDGER_STATUSES if s != "pending")

# Per-tool durable argument policy. Pattern redaction cannot be trusted with
# free text -- a bare `sk-...` key matches no pattern -- so nothing is kept
# because it "looks safe". A value is kept only when its SHAPE proves it holds
# no free text (a UUID, a lowercase enum word, validated recipients, a URL cut
# to scheme://host), or when it is the call's target path, which is what the
# row records. Every other value -- and any value that fails its shape -- is
# stored as sha256 + length. A tool not listed here stores its argument NAMES
# only.
_WORD, _UUID, _EMAILS, _CHAT, _PATH, _SOURCE, _HASH = (
    "word", "uuid", "emails", "chat", "path", "source", "hash",
)
# A UUID, or a short hex id prefix: the one `dag_manage list` prints and dag_manage accepts, or the task id
# prefix cancel_task accepts.
_DAG_ID = "dag_id"
# resolve_decisions' items, each kept as `<decision uuid>:<outcome>` while every item has both shapes.
_RESOLUTIONS = "resolutions"
_DURABLE_ARGS: dict[str, dict[str, str]] = {
    # A bash command is code: hashed like run_python's, never kept.
    "bash": {"command": _HASH},
    "box_run": {"command": _HASH},
    "write_file": {"path": _PATH, "content": _HASH},
    "run_python": {"code": _HASH},
    "send_email": {"to": _EMAILS, "cc": _EMAILS, "subject": _HASH, "body": _HASH, "html_body": _HASH,
                   "body_file": _PATH, "html_body_file": _PATH},
    "send_file": {"file_path": _PATH, "chat_id": _CHAT, "caption": _HASH},
    "learn_fact": {"category": _WORD, "subject": _HASH, "content": _HASH},
    "learn_skill": {"source": _SOURCE, "content": _HASH},
    "record_decision": {"category": _WORD, "stakes": _WORD, "description": _HASH},
    "create_censor": {"domain": _WORD, "action": _WORD, "reason": _HASH, "trigger_pattern": _HASH},
    "spawn_task": {"frame_type": _WORD, "task": _HASH},
    "spawn_sync": {"frame_type": _WORD, "task": _HASH},
    "schedule_task": {"frame_type": _WORD, "every": _HASH, "when": _HASH, "task": _HASH},
    "cancel_task": {"task_id": _DAG_ID},
    "heartbeat_check_create": {"name": _HASH, "prompt": _HASH},
    "heartbeat_check_manage": {"action": _WORD, "name": _HASH},
    "dag_create": {"name": _HASH, "nodes": _HASH},
    "dag_manage": {"action": _WORD, "dag_id": _DAG_ID, "node_name": _HASH},
    "push_surface": {"template": _WORD, "dedup_key": _HASH, "params": _HASH},
    "publish_page": {"dedup_key": _HASH},
    "compose_surface": {"archetype": _WORD, "dedup_key": _HASH, "intent": _HASH, "data_sources": _HASH},
    "resolve_decisions": {"resolutions": _RESOLUTIONS},
    "ingest_document": {"source_ref": _SOURCE, "episode_id": _UUID, "content": _HASH},
    "store_identity": {"section": _WORD, "content": _HASH},
}

_WORD_SHAPE = re.compile(r"[a-z][a-z_]{0,31}")
_MAX_ARG_NAMES = 16
_EMAIL_SHAPE = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[A-Za-z]{2,}")
_CHAT_SHAPE = re.compile(r"-?\d{1,20}")
# An id prefix as dag_manage and cancel_task take it: hex with optional hyphens, at most a UUID's 36 characters,
# with at least _ID_PREFIX_MIN_HEX hex digits.
_ID_PREFIX_SHAPE = re.compile(r"[0-9a-fA-F-]{1,36}")
_ID_PREFIX_MIN_HEX = 6
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _digest(value: Any) -> tuple[str, int]:
    text = value if isinstance(value, str) else repr(value)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16], len(text)


def _shaped(kind: str, value: Any) -> str | None:
    """``value`` in durable form if its shape proves it is not free text, else None."""
    if kind == _EMAILS:
        items = value if isinstance(value, list) else re.split(r"[,;]", str(value))
        parts = [str(v).strip() for v in items if str(v).strip()]
        if parts and all(_EMAIL_SHAPE.fullmatch(v) for v in parts):
            return ",".join(parts)[:KEY_ARG_CHARS]
        return None
    if kind == _RESOLUTIONS:
        return _shaped_resolutions(value)
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    if kind == _WORD:
        return text if _WORD_SHAPE.fullmatch(text) else None
    if kind in (_UUID, _DAG_ID):
        try:
            return str(UUID(text))
        except ValueError:
            pass
        if kind == _DAG_ID and _ID_PREFIX_SHAPE.fullmatch(text) and len(text.replace("-", "")) >= _ID_PREFIX_MIN_HEX:
            return text.lower()
        return None
    if kind == _CHAT:
        return text if _CHAT_SHAPE.fullmatch(text) else None
    if kind == _PATH:
        # Kept, not hashed: the target path is what the row records. Too long
        # or carrying control characters and it is not a path worth trusting.
        if len(text) > KEY_ARG_CHARS or _CONTROL_CHARS.search(text) or "://" in text:
            return None
        return redact_text(text)
    if kind == _SOURCE:
        if text == "inline":
            return text
        parts = urlsplit(text)
        if parts.scheme in ("http", "https") and parts.hostname:
            return f"{parts.scheme}://{parts.hostname}"
        return None
    return None


def _shaped_resolutions(value: Any) -> str | None:
    """resolve_decisions' items as `<uuid>:<outcome>,...`, or None (hashed) unless every item has both shapes.
    Whole items only: past the cap, ``+N`` counts the items left out. The notes are never kept."""
    if not isinstance(value, list):
        return None
    parts: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            return None
        decision_id, outcome = _shaped(_UUID, item.get("decision_id")), _shaped(_WORD, item.get("outcome"))
        if decision_id is None or outcome is None:
            return None
        parts.append(f"{decision_id}:{outcome}")
    kept: list[str] = []
    for part in parts:
        if len(",".join([*kept, part])) > KEY_ARG_CHARS - 8:  # room for ",+<count>"
            break
        kept.append(part)
    left_out = len(parts) - len(kept)
    return ",".join([*kept, f"+{left_out}"] if left_out else kept)


def durable_key_args(tool_name: str, args: dict[str, Any]) -> dict[str, str]:
    """What the durable ledger may keep about a call's arguments (see _DURABLE_ARGS)."""
    policy = _DURABLE_ARGS.get(tool_name)
    if policy is None:
        # The keys are model-controlled too: kept only while every one is a
        # lowercase word and there are few of them.
        names = sorted(str(k) for k in args)
        if len(names) <= _MAX_ARG_NAMES and all(_WORD_SHAPE.fullmatch(n) for n in names):
            return {"arg_names": ",".join(names)}
        sha, _ = _digest(",".join(names))
        return {"arg_count": str(len(names)), "arg_names_sha256": sha}
    out: dict[str, str] = {}
    if tool_name in {"bash", "run_python"} and isinstance(args.get("keys"), list):
        from nous.integrations.command_keys import NAME

        names = [key for key in args["keys"] if isinstance(key, str) and NAME.fullmatch(key)]
        if names:
            out["keys"] = ",".join(names)
    for name, kind in policy.items():
        value = args.get(name)
        if value is None:
            continue
        try:
            kept = _shaped(kind, value) if kind != _HASH else None
        except Exception:  # unparseable (`http://[`) is not a shape: hash it
            kept = None
        if kept is not None:
            out[name] = kept
        # A source keeps its full hash beside the host, so a later match on
        # the exact value is still possible.
        if kept is None or (kind == _SOURCE and kept != "inline"):
            sha, length = _digest(value)
            out[f"{name}_sha256"] = sha
            out[f"{name}_len"] = str(length)
    return out


@lru_cache(maxsize=1)
def _own_secrets() -> tuple[str, ...]:
    """This process's secret values, longest first.

    A command can still read them (``run_python`` runs in this process), and a raw
    value printed that way matches no pattern. Cached once; tests call ``_own_secrets.cache_clear()``.
    """
    values: set[str] = set()
    for k, v in os.environ.items():
        if _SECRET_NAME.search(k) and len(v) >= _SECRET_MIN_CHARS:
            values.update(_spellings(v))
    return tuple(sorted(values, key=len, reverse=True))


def _spellings(value: str) -> tuple[str, ...]:
    """A secret value as text can carry it: a tool input is stored as JSON, and run_python can print a repr, so the
    escaped spellings of a value must be masked too."""
    return (value, json.dumps(value, ensure_ascii=False)[1:-1], json.dumps(value)[1:-1], repr(value)[1:-1])


# Secret values this process holds that are not in its environment (an API key the owner saved on the dashboard),
# masked like the environment's own. Each value is counted: registered twice, it stays masked until it is forgotten
# twice. The spellings are an immutable tuple, replaced under the lock and read once per redaction call, so a call in
# another thread sees every value registered before it began.
_registered_lock = threading.Lock()
_registered_counts: dict[str, int] = {}
_registered_spellings: tuple[str, ...] = ()


def _publish_registered() -> None:
    """Rebuild the registered spellings, longest first (the caller holds the lock)."""
    global _registered_spellings
    values = {spelling for value in _registered_counts for spelling in _spellings(value)}
    _registered_spellings = tuple(sorted(values, key=len, reverse=True))


def register_own_secret(value: str) -> None:
    """Mask ``value`` and its escaped spellings from now on, wherever this module redacts (ledger rows, tool input and
    output, ``db_query`` results, the outside judge's record). Register a value before it is stored or used. Refuses
    a value that is not a string of at least 8 characters (``ValueError``, without the value)."""
    if not isinstance(value, str) or len(value) < _SECRET_MIN_CHARS:
        raise ValueError("a registered secret must be a string of at least 8 characters")
    with _registered_lock:
        _registered_counts[value] = _registered_counts.get(value, 0) + 1
        _publish_registered()


def forget_own_secret(value: str) -> None:
    """Undo one ``register_own_secret(value)``; the value is no longer masked once every registration is undone.
    Forget a value only after nothing that used it runs any more. A value not registered is ignored."""
    with _registered_lock:
        count = _registered_counts.get(value, 0)
        if count == 0:
            return
        if count == 1:
            del _registered_counts[value]
        else:
            _registered_counts[value] = count - 1
        _publish_registered()


def _secrets_now() -> tuple[str, ...]:
    """The environment's secret values and the registered ones, each read once."""
    registered = _registered_spellings
    return _own_secrets() + registered if registered else _own_secrets()


@lru_cache(maxsize=1024)
def _period(value: str) -> int:
    """The smallest p with ``value[i] == value[i + p]`` for every i (from the KMP failure function); computed once
    per own secret that is found."""
    fail = [0] * len(value)
    k = 0
    for i in range(1, len(value)):
        while k and value[i] != value[k]:
            k = fail[k - 1]
        if value[i] == value[k]:
            k += 1
        fail[i] = k
    return len(value) - fail[-1] if value else 1


def _own_secret_spans(text: str) -> list[tuple[int, int]]:
    """The stretches ``[start, end)`` of ``text`` that occurrences of this process's own secrets cover, any spelling:
    sorted, merged where they overlap or touch.

    Every occurrence counts, overlapping ones too, so whether a character is covered depends only on the text
    within one secret's length of it, never on where a scan starts. ``str.replace`` masks non-overlapping matches
    from the left instead: a window that starts inside a run of a self-overlapping secret (``'s3cr3t! ' * 8``,
    repeated) masks the run at another alignment and leaves a raw stretch of it, at the window's end or wherever the
    run ends, and even a whole text keeps the part of a run that only an overlapping occurrence covers.

    Linear per spelling: from an occurrence, the next one a whole number of periods on needs only its new last
    characters checked (any multiple of the period up to the secret's length is a period too), so a run of
    overlapping occurrences is walked once, in strides as long as the secret allows, and the next search starts one
    past the last occurrence."""
    spans: list[tuple[int, int]] = []
    for secret in _secrets_now():
        size = len(secret)
        at = text.find(secret)
        while at != -1:
            period = _period(secret)
            end = at + size
            for step in (size - size % period, period):
                last = secret[size - step :]
                while text.startswith(last, end):
                    end += step
            spans.append((at, end))
            at = text.find(secret, end - size + 1)
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _masked(text: str, spans: list[tuple[int, int]]) -> str:
    """``text`` with each of the sorted, disjoint stretches in ``spans`` replaced by one mask."""
    parts: list[str] = []
    at = 0
    for start, end in spans:
        parts += (text[at:start], SECRET_MASK)
        at = end
    parts.append(text[at:])
    return "".join(parts)


def _redact_detail(text: str) -> str:
    """Own secret values first (every stretch their occurrences cover, ``_own_secret_spans``), then the reviewed
    pattern redaction."""
    return redact_error_text(_masked(text, _own_secret_spans(text)))


def redact_output(text: str) -> str:
    """The ledger's redaction for text shown back to the agent (``db_query`` results).

    The public face of ``_redact_detail``: this process's own secret values and
    their escaped spellings, then the reviewed patterns. It does not bound the
    text; a caller that cuts it uses ``redaction_scan_pad`` as ``detail_text`` does.
    """
    return _redact_detail(text)


def secret_matches(text: str) -> list[re.Match[str] | None]:
    """What ``redact_output`` would mask in ``text``, each rule run on the text as given: None for a value of this
    process's own secrets, else the match of the pattern that masks it (a base64 run that reads as a path is none).
    For a caller that must judge each match (the team's brief check)."""
    found: list[re.Match[str] | None] = [None] if _own_secret_spans(text) else []
    for pattern, _ in (*_REDACT_PATTERNS, *_ERROR_REDACT_PATTERNS):
        found += pattern.finditer(text)
    return found + [m for m in _B64_BLOB.finditer(text) if _mask_blob(m) != m.group(0)]


def redact_structure(value: Any, cap: int | None = None) -> Any:
    """A copy of ``value`` with every string in it redacted, at any depth of dicts, lists and tuples (a tuple comes
    back as a list, the same JSON): through ``redact_output``, or with ``cap`` through ``detail_text(s, cap)``, which
    also bounds the scan (head and tail kept). Dict keys and anything not a string are kept as they are.

    Redact a structure BEFORE serialising it: in JSON, a string that itself holds JSON (a curl body in a tool input,
    a tool result) has its quotes escaped, and the patterns keyed on a name (``"password": "..."``) no longer match.
    A string alone carries no key, so callers still redact the serialised text too: that masks a credential-named
    key of the structure itself."""
    if isinstance(value, str):
        return redact_output(value) if cap is None else detail_text(value, cap)
    if isinstance(value, dict):
        return {k: redact_structure(v, cap) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact_structure(v, cap) for v in value]
    return value


def redaction_scan_pad() -> int:
    """How many characters at a cut edge redaction cannot vouch for: a secret
    split by the cut matches nothing (the longest own secret, at least the scan
    pad). A cut text's scans reach this far past what they keep (``_settled_side``)."""
    return max([_DETAIL_SCAN_PAD, *map(len, _secrets_now())])


def _settled_side(text: str, half: int, pad: int, tail: bool) -> str:
    """Up to ``half`` characters of one side of the redacted ``text`` (the head, or with ``tail`` the tail) that text
    past the scanned window cannot change. Each scan is a window from this side's end of ``text`` inward: ``near``
    ``half`` characters long, ``far`` a pad longer, and a third a pad longer still. ``text`` must be at least
    ``half`` + 2 * pad long.

    Own secrets, by position. Their stretches (``_own_secret_spans``) are found once, over the third window, and
    each scan masks the stretches that fall in it, cut at its edge. An own secret is at most pad long (pad is at
    least the longest spelling). The third window runs to the text's own end on one side and a pad past ``far``'s
    edge on the other, so it holds every occurrence that covers a character of ``near`` or ``far``, and in those two
    every such character is masked, wherever a run of a periodic secret begins or ends. Only the third window's
    inner edge can hold part of one, and that scan is only compared against.

    The patterns, by agreement. Two scans a pad apart keep only the start they agree on: a token the shorter one's
    edge cuts, the longer one sees whole and masks, so they differ from its start. When that leaves less than
    ``half`` (masks shrank it, or a token runs across the edge), ``far`` is settled against the third scan the same
    way and the longer result is kept. Both are prefixes of ``far``, so the kept side is always a prefix of ``far``:
    it holds no character of an own secret, and nothing ``far``'s redaction masks. ``far`` is the window the code
    before #874 redacted for each side (``half`` + pad), so nothing it masked is shown now."""
    reach = half + 2 * pad
    region = text[max(0, len(text) - reach) :] if tail else text[:reach]
    spans = _own_secret_spans(region)

    def scan(size: int) -> str:
        # the redacted ``size`` characters at this side's end, read from that end inward
        if tail:
            start = max(0, len(region) - size)
            cut = [(max(s, start) - start, e - start) for s, e in spans if e > start]
            return redact_error_text(_masked(region[start:], cut))[::-1]
        return redact_error_text(_masked(region[:size], [(s, min(e, size)) for s, e in spans if s < size]))

    near, far = scan(half), scan(half + pad)
    kept = os.path.commonprefix([near, far])
    if len(kept) < half:
        kept = max(kept, os.path.commonprefix([far, scan(half + 2 * pad)]), key=len)
    kept = kept[:half]
    return kept[::-1] if tail else kept


def redacted_head(text: str, chars: int, *, complete: bool = True) -> str:
    """At most ``chars`` characters from the start of ``text``, redacted, every secret the redaction finds masked
    BEFORE the cut. A ``complete`` text of at most ``chars`` + 2 * pad characters is redacted whole, then cut; a
    longer one is settled as ``detail_text``'s head is (``_settled_side``), so the regexes see at most
    3 * ``chars`` + 3 * pad characters and masks that shrink it cannot empty it (``detail_text`` names the one case
    that can).

    ``complete`` False: ``text`` is a window someone else cut from a longer value (``db_query``'s server-side cut),
    and its end may split a secret. Two scans: the WHOLE window, and the window less its last pad characters; the
    kept head is the start they agree on, cut to ``chars``. Own secrets are masked by position in both, from
    stretches found over the whole window.

    - It is a prefix of both scans. The shorter one's raw window is what the code before #874 fetched and redacted
      (for ``db_query``, four clips and a pad), so nothing that redaction masked is shown; the whole-window scan
      sees a pad further, so a pattern whose closing context lies anywhere in the fetched window is masked too.
    - It holds nothing from the window's last pad characters: the shorter scan has none of them, and a token that
      runs into them is seen whole only by the longer scan, so the two differ from its start. A secret split by the
      cut lies within those characters (no own secret is longer than the pad).
    - It holds no character of an own secret: it is a prefix of the shorter scan, which ends a pad before the
      window's end, so its every own-secret character is masked.
    - Masks shrink both scans alike, so dense masking does not empty it. The regexes see 2 * ``len(text)``
      characters; the caller bounds the window.
    - A window that is one hex run, ended by a letter inside its last pad, gives an empty head: the whole window
      leaves the run raw (no word boundary before the letter) and the shorter scan masks it, so they differ from
      the start. That is safe: nothing is shown."""
    pad = redaction_scan_pad()
    if complete and len(text) <= chars + 2 * pad:
        return _redact_detail(text)[:chars]
    if not complete:
        if len(text) <= pad:
            return ""
        spans = _own_secret_spans(text)
        inner = len(text) - pad
        whole = redact_error_text(_masked(text, spans))
        shorter = redact_error_text(_masked(text[:inner], [(s, min(e, inner)) for s, e in spans if s < inner]))
        return os.path.commonprefix([whole, shorter])[:chars]
    return _settled_side(text, chars, pad, tail=False)


def detail_text(text: str, cap: int) -> str:
    """``text`` redacted and bounded to about ``cap`` characters.

    Over the cap, the head and the tail are kept with a marker between. Every
    secret the redaction finds is masked BEFORE the cut, so the cut never
    keeps part of one. The regexes never see more than 3 * (``cap`` + 2 * pad)
    characters of any text, where pad (``redaction_scan_pad``) covers the
    longest own secret. Two paths:

    - Up to ``cap`` + 2 * pad characters, the whole text is redacted once and
      the redacted text is cut: half of the cap from each end, or none of it
      cut when masking brought it within the cap.
    - Longer, each side is redacted over its ``cap // 2`` characters and over
      those plus pad characters further in, and only what the two agree on is
      kept (``_settled_side``); a third scan, another pad in, runs only when
      that is short. So the pad is dropped in raw characters, not redacted
      ones: a side can be shorter than ``cap // 2`` where masks shrank it,
      and an own secret (at most pad long) can never empty it. A pattern run
      longer than ``cap // 2`` + pad at the text's very edge keeps its mask
      alone (a hex run gives ``[REDACTED_HEX]``). A side is empty only when
      that run is base64-like and the blob rule's path exception (3+ slashes
      and no ``+``: left raw) flips across the three scans: masked, raw,
      masked.

    The windowed path cannot vouch for a labelled secret value longer than
    the pad that no self-identifying rule (hex, base64 blob, key prefix)
    matches, such as ``password=`` and 3,500 lowercase letters and digits.
    When the label lies outside a side's scans (the tail's windows start
    inside the value, or the value runs past both window edges), both scans
    see the same unmasked text, agree, and keep it raw; whole-text redaction
    would mask it. This is not a regression: the pad-drop rule this replaced
    had the same blind spot.

    ``redact_structure`` cuts every string through this.
    """
    if len(text) <= cap:
        return _redact_detail(text)
    half = cap // 2
    pad = redaction_scan_pad()
    if len(text) <= cap + 2 * pad:
        redacted = _redact_detail(text)
        if len(redacted) <= cap:
            return redacted
        return f"{redacted[:half]}\n…[middle cut]…\n{redacted[len(redacted) - half :]}"
    head = _settled_side(text, half, pad, tail=False)
    return f"{head}\n…[middle cut]…\n{_settled_side(text, half, pad, tail=True)}"


def detail_input(tool_name: str, tool_input: dict[str, Any]) -> str:
    """The text the model sent for a call, redacted and bounded."""
    if tool_name == "publish_page":
        return "{}"
    code = None
    if is_shell_call(tool_name):
        code = tool_input.get("command") or tool_input.get("cmd")
    elif tool_name == "run_python":
        code = tool_input.get("code")
    if not isinstance(code, str):
        # The strings first, then the JSON text (redact_structure says why).
        structure = redact_structure(tool_input, DETAIL_INPUT_CHARS)
        code = json.dumps(structure, ensure_ascii=False, indent=2, sort_keys=True, default=str)
    return detail_text(code, DETAIL_INPUT_CHARS)


def effective_orphan_threshold(settings: Any) -> float:
    """Never sweep a row whose call may legitimately still be running."""
    longest = max(
        getattr(settings, "dag_node_max_timeout", 0) or 0,
        getattr(settings, "subtask_max_timeout", 0) or 0,
        getattr(settings, "tool_timeout", 0) or 0,
    )
    return float(max(settings.execution_ledger_pending_unknown_after_seconds, longest + 600))


class LedgerWriteError(Exception):
    """A ledger write failed or timed out. ``entry_id`` may exist if the COMMIT landed."""

    def __init__(self, entry_id: UUID, cause: BaseException) -> None:
        super().__init__(f"execution ledger write failed for {entry_id}: {cause!r}")
        self.entry_id = entry_id


@dataclass(frozen=True)
class HeldKey:
    """The live row that holds an idempotency key (harness Phase 2b)."""

    entry_id: UUID
    status: str
    external_ref: str | None
    created_at: datetime
    dispatched_at: datetime | None
    key_args: dict


class DuplicateSend(Exception):
    """A keyed call whose key a live row already holds: never dispatched.

    Distinct from LedgerWriteError on purpose -- a duplicate is a DECISION
    (suppress the repeat), an outage is a failure (refuse the send)."""

    def __init__(self, held: HeldKey) -> None:
        super().__init__(f"idempotency key held by {held.entry_id} ({held.status})")
        self.held = held


# bash_tool always appends this trailer; it is the authoritative wrapper status.
_BASH_TIMEOUT = re.compile(r"\ACommand timed out after \d+s\.")


def _summary(
    text: str | None, output_of: str | None = None, status: str | None = None,
    output_stored: bool = False,
) -> str | None:
    """Durable form of a result.

    ``output_of`` names the tool when ``text`` is that tool's output. Output is
    stored as its shape only: handlers echo their arguments back (a fact's
    subject, a subtask's answer, a quoted email body) and bash / run_python
    print whatever the code prints (`cat .env; touch x` is a write whose
    output is a secrets file). None of that is vettable by pattern redaction,
    and the arguments are already hashed in key_args. The shape is its length,
    plus bash's authoritative exit-code trailer and timeout line, and the job
    status a `runner.sh status` prints (one word of a fixed set). The one
    exception is a call that closed ``error``: its first ERROR_EXCERPT_CHARS
    characters are kept after ``redact_error_text``, so a diagnostics job can
    see why it failed. That redaction cannot recognize an unlabeled value, so
    an error that repeats an argument can still carry it.
    Harness-authored notes (outcome unknown, refusals) are kept, redacted.
    That is the default. With detail capture on (``output_stored``) the output
    itself is in ``output_text`` -- redacted and capped by ``detail_text`` --
    and the note just says how long it was.
    """
    if not text:
        return None
    if output_of is not None:
        parts: list[str] = []
        body = text
        if output_of == "bash":
            # The timeout error echoes the command, which key_args only hashes.
            body = body.split("\nCommand:", 1)[0]
            if timeout := _BASH_TIMEOUT.match(text):
                parts.append(timeout.group(0))
                body = body[timeout.end():]
            if (exit_code := bash_exit_code(text)) is not None:
                parts.append(f"exit code {exit_code}")
            # one word of runner.sh's status set, read by a fixed pattern (from whatever command
            # printed it; the verifier decides whether it was a runner read): never output text
            if (status_word := observed_status(body)) is not None:
                parts.append(f"status {status_word}")
        elif is_shell_call(output_of) and (exit_code := bash_exit_code(text)) is not None:
            parts.append(f"exit code {exit_code}")
        excerpt = ""
        if status == "error":
            # Redact the whole scan window, then cut: a secret across the cut stays masked.
            excerpt = _redact_detail(body.strip()[:_ERROR_EXCERPT_SCAN_CHARS])[:ERROR_EXCERPT_CHARS]
        if excerpt:
            parts.append(f"{len(text)} chars of output, error excerpt: {excerpt}")
        else:
            parts.append(f"{len(text)} chars of output" + ("" if output_stored else ", not stored"))
        return "; ".join(parts)
    return redact_text(text)[:RESULT_SUMMARY_CHARS]


class LedgerStore:
    """Writes ``nous_system.execution_ledger`` (migration 074)."""

    def __init__(
        self, database: Any, agent_id: str, *, write_timeout_seconds: float = 2.0,
        keyed_write_timeout_seconds: float = 10.0,
        detail_enabled: bool = False,
    ) -> None:
        self._db = database
        self._agent_id = agent_id
        self._timeout = write_timeout_seconds
        # Phase 2b: a keyed send fails CLOSED on a ledger failure, so its
        # writes wait longer than an ordinary row's.
        self._keyed_timeout = keyed_write_timeout_seconds
        self._detail = detail_enabled

    async def open_entry(
        self, *, context: ExecutionContext, tool_name: str,
        tool_input: dict[str, Any], turn: int | None,
        idempotency_key: str | None = None,
    ) -> UUID | None:
        """Insert a 'pending' row. ``None`` only when the call is not side-effecting.

        With an ``idempotency_key`` (Phase 2b), raises ``DuplicateSend`` when a
        live row already holds the key -- after freeing a holder that is stale
        and was never dispatched -- and ``LedgerWriteError`` on any failure.
        """
        return await self._insert(context, tool_name, tool_input, turn, "pending", None,
                                  idempotency_key=idempotency_key)

    async def claim_dispatch(self, entry_id: UUID) -> bool:
        """Mark a keyed row as about to be dispatched (Phase 2b).

        True only for the one caller whose conditional UPDATE matched: the row
        is still 'pending' and not yet dispatched. The stale-holder free runs
        the same condition, so exactly one of the two wins.
        """
        async def _claim() -> int:
            async with self._db.session() as s:
                result = await s.execute(
                    update(ExecutionLedgerEntry)
                    .where(ExecutionLedgerEntry.id == entry_id)
                    .where(ExecutionLedgerEntry.agent_id == self._agent_id)
                    .where(ExecutionLedgerEntry.status == "pending")
                    .where(ExecutionLedgerEntry.dispatched_at.is_(None))
                    .values(dispatched_at=func.now())
                )
                await s.commit()
                return result.rowcount or 0

        try:
            return await asyncio.wait_for(_claim(), timeout=self._keyed_timeout) == 1
        except Exception as exc:
            raise LedgerWriteError(entry_id, exc) from exc

    async def record_blocked(
        self, *, context: ExecutionContext, tool_name: str,
        tool_input: dict[str, Any], turn: int | None, refused_by: str,
        idempotency_key: str | None = None,
    ) -> None:
        """A side-effecting call the harness refused: one terminal row.

        ``refused_by`` is a code from REFUSAL_CODES -- the refusal's prose
        stays in the session, never in the durable row. A suppressed repeat
        (``duplicate``) carries its key; a 'blocked' row is outside the unique
        index's predicate, so it can never conflict.
        """
        if refused_by not in REFUSAL_CODES:
            raise ValueError(f"unknown refusal code {refused_by!r}")
        await self._insert(
            context, tool_name, tool_input, turn, "blocked", f"refused by {refused_by}",
            idempotency_key=idempotency_key, conflict_free=True,
        )

    async def close_entry(
        self, entry_id: UUID, *, status: str, result_summary: str | None,
        output_of: str | None = None, external_ref: str | None = None, keyed: bool = False,
    ) -> None:
        """Move a row out of 'pending' (or a sweep-set 'unknown') to ``status``.

        Pass ``output_of`` (the tool name) when ``result_summary`` is the
        tool's raw output, so it is stored in the form that tool allows.
        ``external_ref`` identifies the delivery (SMTP Message-ID, Telegram
        message_id or chat:<file id>). ``keyed`` waits the keyed-send timeout.
        """
        if status not in _TERMINAL:
            raise ValueError(f"cannot close a ledger row as {status!r}")
        # Harness notes (output_of None) are not tool output: never in output_text.
        if google_tool(output_of):
            result_summary = ""
        if output_of == "read_email":
            from nous.api.tool_record import mail_preview

            result_summary = mail_preview(result_summary)
        result_summary = diagnostic_copy(result_summary)
        store_output = self._detail and output_of is not None and bool(result_summary)
        values: dict[str, Any] = {
            "status": status,
            "result_summary": _summary(result_summary, output_of, status, output_stored=store_output),
            "completed_at": func.now(),
        }
        if store_output:
            values["output_text"] = detail_text(result_summary, DETAIL_OUTPUT_CHARS)
        if external_ref is not None:
            values["external_ref"] = external_ref

        async def _close() -> None:
            async with self._db.session() as s:
                await s.execute(
                    update(ExecutionLedgerEntry)
                    .where(ExecutionLedgerEntry.id == entry_id)
                    .where(ExecutionLedgerEntry.agent_id == self._agent_id)
                    .where(ExecutionLedgerEntry.status.in_(_CLOSABLE))
                    .values(**values)
                )
                await s.commit()

        try:
            await asyncio.wait_for(_close(), timeout=self._keyed_timeout if keyed else self._timeout)
        except Exception as exc:
            raise LedgerWriteError(entry_id, exc) from exc

    async def mark_orphans_unknown(self, *, older_than_seconds: float | None) -> int:
        """Pending rows → 'unknown'. ``None`` = every pending row (process startup).

        Phase 2b: a KEYED row still pending and never dispatched was certainly
        not sent, so it becomes 'error' instead -- freeing its key. A keyed row
        that was dispatched may have been delivered: 'unknown' holds its key.
        """
        cutoff = (datetime.now(UTC) - timedelta(seconds=older_than_seconds)
                  if older_than_seconds is not None else None)

        def _pending():
            stmt = (
                update(ExecutionLedgerEntry)
                .where(ExecutionLedgerEntry.agent_id == self._agent_id)
                .where(ExecutionLedgerEntry.status == "pending")
            )
            return stmt if cutoff is None else stmt.where(ExecutionLedgerEntry.created_at < cutoff)

        async with self._db.session() as s:
            never_sent = await s.execute(
                _pending()
                .where(ExecutionLedgerEntry.idempotency_key.is_not(None))
                .where(ExecutionLedgerEntry.dispatched_at.is_(None))
                .values(
                    status="error",
                    result_summary="never dispatched — outcome certain: not sent",
                    completed_at=func.now(),
                )
            )
            rest = await s.execute(_pending().values(
                status="unknown",
                result_summary="no report back from the call — outcome unknown",
                completed_at=func.now(),
            ))
            await s.commit()
            return (never_sent.rowcount or 0) + (rest.rowcount or 0)

    async def prune(self, *, retention_days: int, detail_retention_days: int = 0) -> int:
        """Delete this agent's CLOSED rows older than ``retention_days``.

        ``retention_days`` 0 deletes nothing. ``detail_retention_days`` > 0
        clears ``input_text`` / ``output_text`` of closed rows older than that
        and keeps the rows.

        Never a 'pending' row: retention and the call timeouts are configured
        independently, so a live long-running call can be older than the
        window, and deleting its row would make the call vanish -- the owner's
        close would then update nothing. The orphan sweep closes a genuinely
        dead 'pending' row first; retention takes it after that.
        """
        deleted = 0
        if retention_days > 0:
            deleted = await self._prune_rows(retention_days)
        if detail_retention_days > 0:
            await self._clear_detail(detail_retention_days)
        return deleted

    async def _clear_detail(self, detail_retention_days: int) -> None:
        """Clear the stored input / output of closed rows older than the window."""
        cutoff = datetime.now(UTC) - timedelta(days=detail_retention_days)
        async with self._db.session() as s:
            await s.execute(
                update(ExecutionLedgerEntry)
                .where(ExecutionLedgerEntry.agent_id == self._agent_id)
                .where(ExecutionLedgerEntry.status != "pending")
                .where(ExecutionLedgerEntry.created_at < cutoff)
                .where(or_(ExecutionLedgerEntry.input_text.is_not(None),
                           ExecutionLedgerEntry.output_text.is_not(None)))
                .values(input_text=None, output_text=None)
            )
            await s.commit()

    async def _prune_rows(self, retention_days: int) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        # Phase 2b: a keyed row that HOLDS its key ('success' = sent, 'unknown'
        # = maybe delivered) is the only thing standing between a late retry
        # -- a retry_node after the window -- and a second delivery. It is not
        # deleted but reduced to a tombstone: the key, its status, the
        # provider id and the context ids stay; the recipients, the summary
        # and the stored input / output go, so retention still applies to what
        # the row held.
        holds_key = (ExecutionLedgerEntry.idempotency_key.is_not(None)
                     & ExecutionLedgerEntry.status.in_(("success", "unknown")))
        async with self._db.session() as s:
            await s.execute(
                update(ExecutionLedgerEntry)
                .where(ExecutionLedgerEntry.agent_id == self._agent_id)
                .where(ExecutionLedgerEntry.created_at < cutoff)
                .where(holds_key)
                .values(key_args={}, result_summary=None, input_text=None, output_text=None)
            )
            result = await s.execute(
                delete(ExecutionLedgerEntry)
                .where(ExecutionLedgerEntry.agent_id == self._agent_id)
                .where(ExecutionLedgerEntry.status != "pending")
                .where(ExecutionLedgerEntry.created_at < cutoff)
                .where(~holds_key)
            )
            # Phase 2.8: a compensation snapshot (up to 1 MiB of prior file
            # contents) lives exactly as long as its ledger row -- once the row
            # is gone nothing can resolve a revert to it. Past the same cutoff
            # only, so a snapshot whose ledger insert is still landing is kept.
            await s.execute(
                delete(CompensationSnapshot)
                .where(CompensationSnapshot.agent_id == self._agent_id)
                .where(CompensationSnapshot.created_at < cutoff)
                .where(~exists().where(ExecutionLedgerEntry.id == CompensationSnapshot.ledger_entry_id))
            )
            await s.commit()
            return result.rowcount or 0

    async def _held(self, tool_name: str, idempotency_key: str) -> HeldKey | None:
        """The live row holding a key, or None (freed since the conflict)."""
        async with self._db.session() as s:
            row = (await s.execute(
                select(
                    ExecutionLedgerEntry.id, ExecutionLedgerEntry.status,
                    ExecutionLedgerEntry.external_ref, ExecutionLedgerEntry.created_at,
                    ExecutionLedgerEntry.dispatched_at, ExecutionLedgerEntry.key_args,
                )
                .where(ExecutionLedgerEntry.agent_id == self._agent_id)
                .where(ExecutionLedgerEntry.tool_name == tool_name)
                .where(ExecutionLedgerEntry.idempotency_key == idempotency_key)
                .where(ExecutionLedgerEntry.status.in_(KEY_HOLDING_STATUSES))
                .limit(1)
            )).first()
        if row is None:
            return None
        return HeldKey(row[0], row[1], row[2], row[3], row[4], dict(row[5] or {}))

    async def _free_if_stale_undispatched(self, entry_id: UUID) -> bool:
        """Free a holder that is still 'pending', was never dispatched, and is
        older than the keyed timeout -- its owner died between the insert and
        the claim. The staleness test is IN the UPDATE (Python computes only
        the cutoff), on the same condition as ``claim_dispatch``: exactly one
        of the two wins."""
        cutoff = datetime.now(UTC) - timedelta(seconds=self._keyed_timeout)
        async with self._db.session() as s:
            result = await s.execute(
                update(ExecutionLedgerEntry)
                .where(ExecutionLedgerEntry.id == entry_id)
                .where(ExecutionLedgerEntry.agent_id == self._agent_id)
                .where(ExecutionLedgerEntry.status == "pending")
                .where(ExecutionLedgerEntry.dispatched_at.is_(None))
                .where(ExecutionLedgerEntry.created_at < cutoff)
                .values(status="error", result_summary="never dispatched", completed_at=func.now())
            )
            await s.commit()
            return (result.rowcount or 0) == 1

    async def _insert(
        self, context: ExecutionContext, tool_name: str, tool_input: dict[str, Any],
        turn: int | None, status: str, result_summary: str | None,
        *, idempotency_key: str | None = None, conflict_free: bool = False, _retry: bool = False,
    ) -> UUID | None:
        entry_id = uuid4()
        keyed = idempotency_key is not None and not conflict_free
        conflict: IntegrityError | None = None
        try:
            if not isinstance(tool_input, dict):
                raise TypeError(f"tool_input must be a dict, got {type(tool_input).__name__}")
            side_effect = classify_side_effect(tool_name, tool_input)
            if side_effect == "none":
                return None
            private = tool_name == "read_email" or context.mail.private_call(tool_name)
            tool_input = {} if private else diagnostic_copy(tool_input)
            result_summary = diagnostic_copy(result_summary)
            row = ExecutionLedgerEntry(
                id=entry_id,
                agent_id=self._agent_id,
                session_id=context.session_id,
                parent_session_id=context.parent_session_id,
                context_kind=context.kind,
                subtask_id=context.subtask_id,
                dag_id=context.dag_id,
                dag_node_id=context.dag_node_id,
                turn=turn,
                tool_name=tool_name,
                side_effect_type=side_effect,
                key_args=durable_key_args(tool_name, tool_input),
                status=status,
                result_summary=_summary(result_summary),
                input_text=detail_input(tool_name, tool_input) if self._detail else None,
                idempotency_key=idempotency_key,
                completed_at=None if status == "pending" else datetime.now(UTC),
            )

            async def _write() -> None:
                async with self._db.session() as s:
                    s.add(row)
                    await s.commit()

            # any row that carries a key (a keyed send, or its suppressed repeat)
            # waits the keyed timeout; only a keyed SEND resolves a conflict
            await asyncio.wait_for(
                _write(), timeout=self._keyed_timeout if idempotency_key is not None else self._timeout,
            )
        except IntegrityError as exc:
            if not keyed:
                raise LedgerWriteError(entry_id, exc) from exc
            conflict = exc  # resolved below, outside this except clause
        except Exception as exc:
            raise LedgerWriteError(entry_id, exc) from exc
        if conflict is None:
            return entry_id
        # A keyed insert conflicted. Decide by LOOKUP, never by the error's
        # text (it differs per database): a live holder is a duplicate; a
        # holder freed since, or stale and never dispatched (freed just now),
        # gets one more insert. Nothing raised while resolving escapes raw.
        try:
            held = await asyncio.wait_for(self._held(tool_name, idempotency_key), timeout=self._keyed_timeout)
            freed = held is None or (not _retry and await asyncio.wait_for(
                self._free_if_stale_undispatched(held.entry_id), timeout=self._keyed_timeout))
            if freed:
                if _retry:
                    raise LedgerWriteError(entry_id, conflict)
                return await self._insert(context, tool_name, tool_input, turn, status, result_summary,
                                          idempotency_key=idempotency_key, _retry=True)
        except (DuplicateSend, LedgerWriteError):
            raise
        except Exception as exc:
            raise LedgerWriteError(entry_id, exc) from exc
        raise DuplicateSend(held) from conflict
