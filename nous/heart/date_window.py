"""F075 Layer 3: parse a date window from a query for the date-window retrieval leg."""
from __future__ import annotations

import asyncio
import datetime
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Only an explicit date pattern is worth a Haiku parse; a miss skips the LLM
# entirely (hot-path guard). The parse runs before retrieval and adds up to the
# parser timeout, so words that are only vague on their own ("when", "after",
# "since", "this", "last", "may") do not trigger it unless they sit next to a
# date or a period. Every pattern below contains a word the earlier, wider
# trigger matched, except the past/previous/coming and season branches: those
# are explicit periods it missed ("past few weeks", "in the spring"). So a
# query with no date in it never gains an LLM call.
_MONTHS_NOT_MAY = (
    r"jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|jun(e)?|jul(y)?|"
    r"aug(ust)?|sep(tember)?|oct(ober)?|nov(ember)?|dec(ember)?"
)
_WEEKDAYS = r"monday|tuesday|wednesday|thursday|friday|saturday|sunday"
_PERIODS = (
    r"day|week|weekend|month|quarter|year|night|morning|afternoon|evening|"
    r"spring|summer|autumn|fall|winter|" + _WEEKDAYS
)
_COUNT = r"\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|few|several|couple(\s+of)?"
_TEMPORAL_RE = re.compile(
    r"\b(" + _MONTHS_NOT_MAY + r")\b"
    # "May" is a month only beside a day, a year or a date preposition.
    r"|\bmay\s+\d"
    r"|\b(in|early|mid|late|since|before|after|during|until|of|by|from|last|this|next|around)[\s-]+may\b"
    r"|\d(st|nd|rd|th)?\s+(of\s+)?may\b"
    r"|\b(19|20)\d{2}\b"  # 4-digit year
    r"|\d{4}-\d{2}-\d{2}"  # ISO date
    r"|\b(yesterday|today|tomorrow)\b"
    # "this week", "last 3 months", "next tuesday", "recent weeks" (codex P2)
    r"|\b(last|this|next|recent)\s+((" + _COUNT + r")\s+)?(" + _PERIODS + r")s?\b"
    r"|\b(past|previous|coming)\s+((" + _COUNT + r")\s+)?(" + _PERIODS + r")s?\b"
    r"|\b(in|during)\s+(the\s+)?(spring|summer|autumn|fall|winter)\b"
    r"|\b(" + _COUNT + r")\s+(day|week|month|quarter|year)s?\s+ago\b"
    r"|\b(since|before|after|during|around)\s+(" + _WEEKDAYS + r")\b",
    re.IGNORECASE,
)

# Hard cap: evict oldest entry when this limit is reached (OrderedDict.popitem(last=False)).
_CACHE_MAX_ENTRIES = 2048


@dataclass(frozen=True, slots=True)
class DateWindow:
    start: datetime.date
    end: datetime.date


def has_temporal_signal(query: str) -> bool:
    """Cheap pre-gate: True when the query plausibly references a time period."""
    return bool(_TEMPORAL_RE.search(query or ""))


_WINDOW_SCHEMA = {
    "type": "object",
    "properties": {
        "has_date": {"type": "boolean"},
        "start_date": {"type": "string", "description": "YYYY-MM-DD or empty"},
        "end_date": {"type": "string", "description": "YYYY-MM-DD or empty"},
    },
    "required": ["has_date"],
    "additionalProperties": False,
}


def _prompt(query: str, today: datetime.date) -> str:
    return (
        f"Today is {today.isoformat()}. Read the question and extract the TIME "
        "PERIOD it asks about. If it references a date/month/period, has_date=true "
        "and give start_date/end_date (YYYY-MM-DD) that generously bound it: "
        "'late April 2026'->2026-04-20..2026-04-30; 'mid-May 2026'->2026-05-10.."
        "2026-05-20; 'April 2026'->2026-04-01..2026-04-30; 'around June 25 2026'->"
        "2026-06-22..2026-06-28. If no time reference, has_date=false.\n\n"
        f"Question: {query}"
    )


def _parse_iso(x: object) -> datetime.date | None:
    # datetime.fromisoformat also takes a plain date, and it takes the
    # "2026-04-20T00:00:00Z" shape the model sometimes emits, which
    # date.fromisoformat rejects (the window was then cached as no-date).
    try:
        return datetime.datetime.fromisoformat(str(x).strip()).date()
    except (ValueError, TypeError):
        return None


class DateWindowParser:
    """Parse a padded DateWindow from a query. Fail-open, budgeted, cached."""

    def __init__(self, llm_client, settings) -> None:
        self._client = llm_client
        self._settings = settings
        # OrderedDict maps query -> (insertion_monotonic, DateWindow | None).
        # Size-bounded at _CACHE_MAX_ENTRIES (evict oldest) and TTL-gated via
        # date_leg_cache_ttl_days. ttl_days <= 0 means "never cache".
        self._cache: OrderedDict[str, tuple[float, DateWindow | None]] = OrderedDict()
        self._budget_lock = asyncio.Lock()
        self._calls: list[float] = []  # unix timestamps within the trailing hour

    async def _within_budget(self) -> bool:
        cap = int(getattr(self._settings, "date_leg_max_per_hour", 500))
        now = time.monotonic()
        async with self._budget_lock:
            self._calls = [t for t in self._calls if now - t < 3600.0]
            if len(self._calls) >= cap:
                return False
            self._calls.append(now)
            return True

    def _cache_get(self, key: str) -> tuple[bool, DateWindow | None]:
        """Return (hit, value). Treats expired entries as misses (fail-open)."""
        try:
            ttl_days = int(getattr(self._settings, "date_leg_cache_ttl_days", 30))
            if ttl_days <= 0:
                return False, None  # "never cache" mode
            entry = self._cache.get(key)
            if entry is None:
                return False, None
            inserted_at, value = entry
            if time.monotonic() - inserted_at > ttl_days * 86400:
                del self._cache[key]
                return False, None
            return True, value
        except Exception:
            return False, None

    def _cache_put(self, key: str, value: DateWindow | None) -> None:
        """Insert into cache, evicting oldest when at cap (fail-open on error)."""
        try:
            ttl_days = int(getattr(self._settings, "date_leg_cache_ttl_days", 30))
            if ttl_days <= 0:
                return  # "never cache" mode
            cap = _CACHE_MAX_ENTRIES
            while len(self._cache) >= cap:
                self._cache.popitem(last=False)  # evict oldest-inserted entry
            self._cache[key] = (time.monotonic(), value)
        except Exception:
            pass

    async def parse(self, query: str, today: datetime.date) -> DateWindow | None:
        if not query or not has_temporal_signal(query):
            return None
        # Cache key includes `today` so relative-date queries ("yesterday",
        # "last week") don't return a stale window across day boundaries (codex P2):
        # the same phrase resolves to a different window on a different day.
        # The padding is applied before the window is cached, so it is part of the key: a changed pad_days must
        # not be answered from a window padded the old way.
        pad_days = int(getattr(self._settings, "date_leg_pad_days", 2))
        cache_key = f"{today.isoformat()}\x00{pad_days}\x00{query}"
        hit, cached_value = self._cache_get(cache_key)
        if hit:
            return cached_value
        if not await self._within_budget():
            logger.warning("date-leg parser budget exhausted; failing open")
            return None
        cacheable, window = await self._parse_llm(query, today)
        # Only cache CONFIRMED parses (a window, or a genuine has_date=false /
        # malformed response). A transient timeout/client error must NOT be cached,
        # or one blip suppresses the leg for this query/day until the TTL (codex P2).
        if cacheable:
            self._cache_put(cache_key, window)
        return window

    async def _parse_llm(self, query: str, today: datetime.date) -> tuple[bool, DateWindow | None]:
        """Returns (cacheable, window). cacheable=False signals a transient
        failure (timeout / client error) that must not be cached."""
        # Reuse the heart-layer structured-call helper (adds the Claude Code
        # preamble + cache_control, extracts the tool_use block, and returns
        # None on any client error). Wrap in wait_for for the timeout.
        from nous.handlers import call_background_llm_structured
        try:
            data = await asyncio.wait_for(
                call_background_llm_structured(
                    client=self._client,
                    model=self._settings.date_leg_model,
                    # Non-empty system prompt: the helper wraps this in a cached
                    # text block, and Anthropic rejects empty cached blocks (400),
                    # which would fail every parse open to None (codex P1).
                    system_prompt="You extract the specific time period a natural-language question refers to.",
                    user_message=_prompt(query, today),
                    tool_name="emit_window",
                    tool_description="Extract the time period a question asks about.",
                    output_schema=_WINDOW_SCHEMA,
                    max_tokens=256,
                    purpose="date_window",
                ),
                timeout=float(self._settings.date_leg_timeout_seconds),
            )
        except (asyncio.TimeoutError, Exception):  # fail-open on timeout/any error
            logger.warning("date-leg parse failed; failing open", exc_info=True)
            return False, None  # transient — do not cache
        if data is None:
            # Helper returned None = client/helper failure (transient) — do not cache.
            return False, None
        if not data.get("has_date"):
            return True, None  # confirmed no-date — cacheable
        start, end = _parse_iso(data.get("start_date")), _parse_iso(data.get("end_date"))
        if start is None or end is None or start > end:
            return True, None  # confirmed but malformed dates — cacheable
        try:
            pad = datetime.timedelta(days=int(getattr(self._settings, "date_leg_pad_days", 2)))
            return True, DateWindow(start=start - pad, end=end + pad)
        except OverflowError:
            return True, None  # confirmed but unusable — cacheable
