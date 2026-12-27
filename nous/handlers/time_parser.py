"""Natural language time parsing for schedule_task tool.

Provides two functions:
- parse_when: Parse one-shot time strings into UTC-aware datetimes
- parse_every: Parse recurring schedule strings into interval/cron pairs
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from dateutil import parser as dateutil_parser

# Common US timezone abbreviations → IANA zones. Abbreviations are inherently
# ambiguous (EST vs EDT), so we resolve to the IANA zone and let ZoneInfo pick
# the correct offset for the current date (DST-aware at parse time).
_TZ_ABBREV: dict[str, str] = {
    "UTC": "UTC", "GMT": "UTC", "Z": "UTC",
    "ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
    "CT": "America/Chicago", "CST": "America/Chicago", "CDT": "America/Chicago",
    "MT": "America/Denver", "MST": "America/Denver", "MDT": "America/Denver",
    "PT": "America/Los_Angeles", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
}


# Relative time: "in N hours/minutes/days/weeks"
_RELATIVE_RE = re.compile(
    r"in\s+(\d+)\s+(minute|hour|day|week)s?", re.IGNORECASE
)

_UNIT_SECONDS = {
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 604800,
}

# Simple interval: "N hours/minutes/days"
_INTERVAL_RE = re.compile(
    r"^(\d+)\s+(minute|hour|day|week)s?$", re.IGNORECASE
)

_DOW_MAP = {
    "monday": 1,
    "tuesday": 2,
    "wednesday": 3,
    "thursday": 4,
    "friday": 5,
    "saturday": 6,
    "sunday": 0,
}


# ---------------------------------------------------------------------------
# parse_when — one-shot time strings
# ---------------------------------------------------------------------------


def parse_when(when: str) -> datetime:
    """Parse a one-shot time string into a UTC-aware datetime.

    Supported formats:
    - ISO 8601: "2026-03-10T09:00:00-05:00"
    - Relative: "in 2 hours", "in 30 minutes", "in 3 days"
    - Natural: "tomorrow 9am", "next monday 8am EST" (via dateutil fallback)

    Raises:
        ValueError: If the time is in the past or unparseable.

    Returns:
        UTC-aware datetime.
    """
    when = when.strip()
    now = datetime.now(UTC)

    # Try relative time first
    m = _RELATIVE_RE.match(when)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        delta = timedelta(seconds=amount * _UNIT_SECONDS[unit])
        return now + delta

    # Try ISO 8601 / natural language via dateutil
    try:
        dt = dateutil_parser.parse(when, fuzzy=True)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"Cannot parse time: {when!r}") from exc

    # Make timezone-aware (assume UTC if naive)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)

    # Reject past times
    if dt <= now:
        raise ValueError(f"Time is in the past: {dt.isoformat()}")

    return dt


# ---------------------------------------------------------------------------
# parse_every — recurring schedule strings
# ---------------------------------------------------------------------------


_TIME = re.compile(
    r"(daily|weekdays|every\s+[\w ,]+?)\s+at\s+([0-9]{1,2})(?::([0-9]{2}))?\s*(am|pm)?(?:\s+(\S+))?",
    re.IGNORECASE,
)
_INVALID = "Cannot parse recurring schedule. Try 'daily at 14:45 UTC' or 'every Monday at 9:30am'."


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(_TZ_ABBREV.get(name.upper(), name))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError(_INVALID) from None


def next_fire_text(when: datetime | None, owner_zone: str) -> str:
    """A display preference never changes the scheduled instant or invalidates a successful create."""
    if when is None:
        return "N/A"
    utc = when.astimezone(UTC)
    text = f"{utc.isoformat()} UTC"
    if owner_zone and owner_zone.upper() not in ("UTC", "GMT", "Z"):
        try:
            local = utc.astimezone(_zone(owner_zone))
        except ValueError:
            return text
        text += f" ({local.isoformat()} {owner_zone})"
    return text


def _weekdays(words: str) -> str:
    words = " ".join(words.lower().split())
    if words in ("daily", "every day"):
        return "*"
    if words in ("weekdays", "every weekday"):
        return "1-5"
    names = re.split(r"\s*,\s*(?:and )?| and ", words.removeprefix("every "))
    if any(name not in _DOW_MAP for name in names):
        raise ValueError(_INVALID)
    return ",".join(str(day) for day in sorted({_DOW_MAP[name] for name in names}))


def _field(values: set[int], size: int) -> str:
    if len(values) == size:
        return "*"
    if len(values) > 2 and max(values) - min(values) + 1 == len(values):
        return f"{min(values)}-{max(values)}"
    return ",".join(map(str, sorted(values)))


def _utc_cron(fields: list[str], zone: str | None) -> str:
    """Use today's fixed offset. Local firing time can drift by an hour when daylight saving changes."""
    expr = " ".join(fields)
    # Only numbers, operators and three-letter month or weekday names. Croniter also
    # supports random times and special calendar rules that cannot simply be shifted.
    if len(expr) > 200 or not all(re.fullmatch(r"(?:[0-9*/,-]|[a-zA-Z]{3})+", field) for field in fields):
        raise ValueError(_INVALID)
    try:
        cron = croniter(expr, datetime.now(UTC))
        cron.get_next(datetime)  # also reject impossible dates before staging a proposal
    except (ValueError, OverflowError, KeyError):
        raise ValueError(_INVALID) from None
    if not zone:
        return expr
    offset = datetime.now(_zone(zone)).utcoffset() // timedelta(minutes=1)
    if not offset:
        return expr

    mins, hours, dates, months, days = cron.expanded
    # A single cron represents a Cartesian product. Refuse a shift that would add unintended runs.
    times = {
        divmod(h * 60 + m - offset, 1440)
        for h in (range(24) if hours == ["*"] else hours)
        for m in (range(60) if mins == ["*"] else mins)
    }
    shifts = {shift for shift, _ in times}
    utc_hours = {minute // 60 for _, minute in times}
    utc_mins = {minute % 60 for _, minute in times}
    if len(utc_hours) * len(utc_mins) != len(times):
        raise ValueError(_INVALID)
    fields[0], fields[1] = _field(utc_mins, 60), _field(utc_hours, 24)
    if shifts != {0}:
        if len(shifts) > 1 and (dates, months, days) != (["*"], ["*"], ["*"]):
            raise ValueError(_INVALID)
        shift = min(shifts)
        if dates != ["*"] or months != ["*"]:
            # A month boundary can change which dates exist. Never guess the next calendar date.
            if days != ["*"] or dates == ["*"] or not all(1 <= d <= 28 and 1 <= d + shift <= 28 for d in dates):
                raise ValueError(_INVALID)
            fields[2] = ",".join(str(d + shift) for d in dates)
        if days != ["*"]:
            fields[4] = _field({(day + shift) % 7 for day in days}, 7)
    result = " ".join(fields)
    if len(result) > 200:
        raise ValueError(_INVALID)
    return result


def parse_every(every: str) -> tuple[int | None, str | None]:
    """Return a positive whole-minute interval or one five-field UTC cron."""
    if not isinstance(every, str):
        raise ValueError(_INVALID)
    every = every.strip()
    if m := _INTERVAL_RE.fullmatch(every):
        seconds = int(m[1]) * _UNIT_SECONDS[m[2].lower()]
        if seconds <= 0:
            raise ValueError("Interval must be positive. " + _INVALID)
        return seconds, None

    if m := _TIME.fullmatch(every):
        days, hour, minute, meridiem, zone = m.groups()
        h, mins = int(hour), int(minute or 0)
        if meridiem:
            if not 1 <= h <= 12:
                raise ValueError(_INVALID)
            h = h % 12 + (12 if meridiem.lower() == "pm" else 0)
        elif minute is None or h > 23:
            raise ValueError(_INVALID)
        if mins > 59:
            raise ValueError(_INVALID)
        return None, _utc_cron([str(mins), str(h), "*", "*", _weekdays(days)], zone)

    parts = every.split()
    if len(parts) not in (5, 6):
        raise ValueError(_INVALID)
    return None, _utc_cron(parts[:5], parts[5] if len(parts) == 6 else None)
