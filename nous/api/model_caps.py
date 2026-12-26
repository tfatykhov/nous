"""What a model accepts, decided by its version rather than by the word "haiku".

All of Nous's background code was written for models that do not think unless
asked: a request with no ``thinking`` field got a plain answer. Claude Haiku 5.5
thinks by default, so the same request spends much of a small ``max_tokens``
on thinking. It also accepts ``thinking: {"type": "disabled"}``, adaptive
thinking and the effort parameter, all of which Haiku 4.5 rejects with a 400.
Sonnet 5.5, Opus 5.5 and their 5.6 successors reject ``{"type": "disabled"}``, so it
is never sent to them.
"""

from __future__ import annotations

import re
from typing import Any

# claude-haiku-4-5, claude-haiku-4-5-20251001, claude-haiku-5-5
_FAMILY_FIRST = re.compile(r"claude-haiku-(\d+)")
# claude-3-5-haiku-20241022, claude-3-haiku-20240307
_VERSION_FIRST = re.compile(r"claude-(\d+)(?:-\d+)?-haiku")
# Effort levels Haiku 5.5 refuses with thinking disabled ("Use effort 'high' or below, or enable thinking").
_EFFORT_ABOVE_HIGH = frozenset({"xhigh", "max"})
# Models whose API default effort is medium (Anthropic's effort page, read 2026-11-29), dated ids included.
_MEDIUM_EFFORT_DEFAULT = re.compile(r"claude-(?:(?:opus|haiku)-5-5|(?:opus|sonnet)-5-6)(?!\d)")
# Documented to answer 400 to thinking sent back after a changed prefix (the 5.5 models: a possible 400).
_STRICT_THINKING_PREFIX = re.compile(r"claude-(?:opus|sonnet)-5-6(?!\d)")


def checks_thinking_prefix(model: str) -> bool:
    """True for Opus 5.6 and Sonnet 5.6, documented to refuse thinking sent back after its prefix changed."""
    return bool(_STRICT_THINKING_PREFIX.search(model.lower()))


def _haiku_major(model: str) -> int | None:
    """The major version of a Haiku model id, or None when the id names no version."""
    lowered = model.lower()
    match = _FAMILY_FIRST.search(lowered) or _VERSION_FIRST.search(lowered)
    return int(match.group(1)) if match else None


def is_legacy_haiku(model: str) -> bool:
    """True for a Haiku below major version 5: no thinking, no adaptive thinking, no effort parameter.

    ``claude-haiku-4-5``, ``claude-haiku-4-5-20251001`` and ``claude-3-5-haiku-...``
    are legacy; ``claude-haiku-5-5`` is not. A Haiku id that names no version is
    treated as legacy, which keeps the runner's behavior for it as it was before
    Haiku 5: no ``thinking`` and no effort sent.
    """
    if "haiku" not in model.lower():
        return False
    major = _haiku_major(model)
    return major is None or major < 5


def disables_thinking_by_default(model: str) -> bool:
    """True for a Haiku of major version 5 or later.

    It is the only family known both to think when a request has no ``thinking``
    field and to accept ``{"type": "disabled"}``. Nous's background requests were
    written for models that do not think unless asked, so they get thinking
    disabled on these models instead of losing their token budget to it.
    """
    if "haiku" not in model.lower():
        return False
    major = _haiku_major(model)
    return major is not None and major >= 5


def default_effort(model: str) -> str:
    """The effort the API uses when a request names none: ``medium`` on Opus 5.5, Haiku 5.5, Opus 5.6 and Sonnet
    5.6, else ``high``."""
    return "medium" if _MEDIUM_EFFORT_DEFAULT.search(model.lower()) else "high"


def runner_effort(model: str, host: str) -> str | None:
    """Original runner behavior for jobs without a saved choice."""
    if is_legacy_haiku(model) or host == default_effort(model) == "high":
        return None
    if re.search(r"claude-(?:sonnet-4-5|opus-4-1)", model):  # The API refuses effort on these.
        return None
    return host


def with_default_thinking(payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` itself, or a copy with ``thinking`` disabled when its model would otherwise think unasked.

    A payload that already has a ``thinking`` key is returned unchanged, so an
    explicit choice (adaptive, enabled, disabled) always stands. So is a payload
    for any model other than Haiku 5 and later: those requests stay byte-identical.
    So is one asking for effort above ``high``: Haiku 5.5 answers 400 to thinking
    disabled at ``xhigh`` or ``max`` effort, and accepts the request without a
    ``thinking`` field (measured 2026-10-18).
    """
    if "thinking" in payload or not disables_thinking_by_default(payload.get("model") or ""):
        return payload
    effort = (payload.get("output_config") or {}).get("effort")
    if effort in _EFFORT_ABOVE_HIGH:
        return payload
    return {**payload, "thinking": {"type": "disabled"}}
