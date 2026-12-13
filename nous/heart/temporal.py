"""Bi-temporal facts: how two facts' event-time intervals relate.

A fact's interval is ``valid_from`` .. ``valid_to`` (days, inclusive). No
``valid_to`` means it is still true, or its end is unknown. No ``valid_from``
means its time is unknown, and an unknown time is never compared.

Supersession on time (flag S, ``temporal_supersession_enabled``) uses these
rules, Graphiti's: non-overlapping intervals coexist, and when they overlap the
later start is current, so a late-arriving fact that started earlier is closed
by the stored one rather than replacing it.

Reading and rendering (PR3) add ``as_date``, ``format_span`` (the date label a
reader sees) and ``sort_dated`` (date order that leaves undated items in place).
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Literal, NamedTuple, Protocol

IntervalRelation = Literal["unknown", "coexist", "new_later", "old_later", "tie"]


class HasInterval(Protocol):
    @property
    def valid_from(self) -> date | None: ...

    @property
    def valid_to(self) -> date | None: ...


class Interval(NamedTuple):
    """An interval on its own, for a fact whose row is not at hand."""

    valid_from: date | None
    valid_to: date | None


def _end(x: HasInterval) -> date:
    return x.valid_to if x.valid_to is not None else date.max


def interval_relation(old: HasInterval, new: HasInterval) -> IntervalRelation:
    """How ``new`` relates to ``old`` in event time.

    - ``unknown``: either start is unknown. Callers fall back to today's logic.
    - ``coexist``: the intervals share no day (adjacent days included), so both
      can be true. Two one-day events on different days always coexist.
    - ``new_later`` / ``old_later``: they overlap and that fact started later.
    - ``tie``: they overlap and started the same day.
    """
    if old.valid_from is None or new.valid_from is None:
        return "unknown"
    if _end(old) < new.valid_from or _end(new) < old.valid_from:
        return "coexist"
    if new.valid_from > old.valid_from:
        return "new_later"
    if new.valid_from < old.valid_from:
        return "old_later"
    return "tie"


def is_span(x: HasInterval) -> bool:
    """A known interval longer than one day: a range, or open-ended. A one-day event is not a span."""
    return x.valid_from is not None and x.valid_to != x.valid_from


_MONTH_YEAR = re.compile(
    r"\b(since\s+)?(?:(january|february|march|april|may|june|july|august|september|october|november|december"
    r"|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)\.?\s+)?((?:19|20)\d\d)\b",
    re.IGNORECASE,
)


def name_different_periods(a: str, b: str) -> bool:
    """Both texts name a month or a year, and none of one's can be one of the other's.

    "in February 2026" and "in May 2026" do; "Feb 2026" and "February 2026" do not, nor do
    "February 2026" and "2026" (a bare year holds every month). Under W a month or a year is
    no longer a stored span, so this keeps two stays in different months out of dedup. A period
    after "since" is a state start, not read: two starts overlapped as spans too, so a corrected
    start still reaches dedup and the conflict checks.
    shortcut: English month names before a 4-digit year only ("in February" alone is not read),
    and any 19xx/20xx number counts as a year ("2000 users"); upgrade if either misfires.
    """

    def periods(text: str) -> set[tuple[str | None, str]]:
        return {(m[:3].lower() or None, y) for since, m, y in _MONTH_YEAR.findall(text) if not since}

    pa, pb = periods(a), periods(b)
    return bool(pa and pb) and not any(
        ya == yb and (ma is None or mb is None or ma == mb) for ma, ya in pa for mb, yb in pb
    )


def close_before(start: date) -> date:
    """The ``valid_to`` that ends an interval the day before ``start``."""
    return start - timedelta(days=1)


def as_date(value: object) -> date | None:
    """``value`` as a date: a date as is, a datetime's date, an ISO date or datetime string parsed; else None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).date()
        except ValueError:
            return None
    return None


def format_span(valid_from: date | None, valid_to: date | None, event_date: date | None = None) -> str:
    """The date label a reader sees: ``[2024-03-10]``, ``[2026-02]``, ``[2024-01-05 to 2024-06-01]``,
    ``[since 2024-01-05]``, or ``""`` when no date is known (``event_date`` for a row not yet backfilled)."""
    if valid_from is None:
        return f"[{event_date.isoformat()}]" if event_date is not None else ""
    if valid_to is None:
        return f"[since {valid_from.isoformat()}]"
    if valid_to == valid_from:
        return f"[{valid_from.isoformat()}]"
    last_day = calendar.monthrange(valid_from.year, valid_from.month)[1]
    if valid_from.day == 1 and valid_to == valid_from.replace(day=last_day):
        return f"[{valid_from:%Y-%m}]"
    return f"[{valid_from.isoformat()} to {valid_to.isoformat()}]"


def format_said(mentioned_at: object) -> str:
    """The label of when an undated fact was said, its conversation's UTC day: ``[said 2026-11-03]``, or ``""``
    when unknown. Never an event date: the fact's own date, when it has one, is ``format_span``'s."""
    if isinstance(mentioned_at, str):
        try:
            mentioned_at = datetime.fromisoformat(mentioned_at)
        except ValueError:
            return ""
    if isinstance(mentioned_at, datetime) and mentioned_at.tzinfo is not None:
        mentioned_at = mentioned_at.astimezone(UTC)
    day = as_date(mentioned_at)
    return f"[said {day.isoformat()}]" if day is not None else ""


def sort_dated[T](items: list[T], date_of: Callable[[T], date | None]) -> list[T]:
    """``items`` with the dated ones in date order, each in a slot a dated item held; undated items keep their
    places. Stable: items with the same date keep their order."""
    slots = [i for i, item in enumerate(items) if date_of(item) is not None]
    if len(slots) < 2:
        return list(items)
    ordered = sorted((items[i] for i in slots), key=lambda item: date_of(item))  # type: ignore[arg-type,return-value]
    out = list(items)
    for slot, item in zip(slots, ordered, strict=True):
        out[slot] = item
    return out
