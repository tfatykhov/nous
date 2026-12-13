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
import logging
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Literal, NamedTuple, Protocol

logger = logging.getLogger(__name__)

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


def is_inverted(x: HasInterval) -> bool:
    """``valid_to`` before ``valid_from``: an anomaly. FactInput drops one on write; an old row may hold one."""
    return x.valid_from is not None and x.valid_to is not None and x.valid_to < x.valid_from


def is_span(x: HasInterval) -> bool:
    """A known interval longer than one day: a range, or open-ended. A one-day event is not a span."""
    return x.valid_from is not None and x.valid_to != x.valid_from


_MONTH = (
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december"
    r"|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)"
)
_YEAR = r"(?:19|20)\d\d"
# Event time only: a month or a year after "in", "during" or "throughout" ("in May 2026"),
# never a bare number ("USD 2026", "2000 users").
_EVENT_PERIOD = re.compile(
    rf"\b(?:in|during|throughout)\s+(?:(?:early|mid|late)[- ]?\s*)?(?:({_MONTH})\.?\s+)?({_YEAR})\b", re.IGNORECASE
)
# An ISO month or day ("2026-02", "2026-02-14"); a day counts as its month.
_ISO = rf"{_YEAR}-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?(?![\d-])"
_ISO_MONTH = re.compile(rf"\b({_YEAR})-(0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?(?![\d-])")
_FISCAL = re.compile(rf"\b(?:FY\s?|fiscal year\s+)({_YEAR})\b", re.IGNORECASE)
# Abstain: a state start ("since", "moved", "from May 2025") or end, or a range
# ("February-May 2026", "2024 to 2025", "2026-02 to 2026-05"), one interval, never separate dates.
_ABSTAIN = re.compile(
    rf"\b(?:since|as of|starting|started|starts|began|begins|moved|relocated|joined|opened)\b"
    rf"|\b(?:from|until|till)\s+(?:(?:early|mid|late)[- ]?\s*)?(?:{_MONTH}|{_YEAR})\b"
    rf"|\b(?:{_ISO}|{_MONTH}\.?(?:\s+{_YEAR})?|{_YEAR})\s*(?:-|\u2013|\u2014|to|until|through|thru|and)\s*"
    rf"(?:{_ISO}|{_MONTH}|{_YEAR})\b",
    re.IGNORECASE,
)


def _named_periods(text: str) -> dict[str, tuple[set[tuple[int, int]], set[int]]] | None:
    """Per kind ("cal", "fy"): the (year, month) periods and the bare years a text names; None to abstain."""
    if _ABSTAIN.search(text):
        return None
    found: dict[str, tuple[set[tuple[int, int]], set[int]]] = {}
    for month, year in _EVENT_PERIOD.findall(text):
        months, years = found.setdefault("cal", (set(), set()))
        if month:
            months.add((int(year), _MONTH_NUMBER[month[:3].lower()]))
        else:
            years.add(int(year))
    for year, month in _ISO_MONTH.findall(text):
        found.setdefault("cal", (set(), set()))[0].add((int(year), int(month)))
    for year in _FISCAL.findall(text):
        found.setdefault("fy", (set(), set()))[1].add(int(year))
    return found


_MONTH_NUMBER = {
    m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)
}


def exact_day_dates_on(settings: object) -> bool:
    """The one check for exact-day dates (#1067): the switch works only with temporal extraction and W on
    (`is True`: a duck-typed settings object never turns it on).

    shortcut: the switch applies after a restart (registry ``applies="restart"``), because a prompt and the filter
    of one operation read it on either side of an await; live switching waits for a per-episode policy snapshot."""
    return (
        getattr(settings, "temporal_extraction_enabled", False) is True
        and getattr(settings, "temporal_intervals_enabled", False) is True
        and getattr(settings, "temporal_exact_day_dates_enabled", False) is True
    )


def name_different_periods(
    a: str, b: str, a_interval: HasInterval | None = None, b_interval: HasInterval | None = None
) -> bool:
    """True only when both texts clearly name different event periods; False means no proof.

    Structured dates win: when both facts carry a ``valid_from`` the interval rules decide, and
    the text is not read. When one does, its interval stands for it, and the other's text periods
    must all fall outside it ("in February 2026" vs a state from 2026-05-12; not vs one from
    2026-01-15, which covers February).

    "in February 2026" and "in May 2026" differ; "in Feb 2026" and "in February 2026" do not,
    nor do "in February 2026" and "in 2026" (a year holds its months). Months win over a bare
    year in the same text, so an incidental shared year does not hide different months.
    Fiscal years compare only with fiscal years. Under W a month or a year is no longer a stored
    span, so this keeps two stays in different months apart in dedup and conflict handling.
    Abstains on state starts ("since", "from"), ranges and numbers outside an event phrase.
    shortcut: English month names and 4-digit years only ("in February" alone, "FY24" are not read);
    upgrade if undated repeats in other forms are seen merging.
    """
    a_dated = a_interval is not None and a_interval.valid_from is not None
    b_dated = b_interval is not None and b_interval.valid_from is not None
    if a_dated and b_dated:
        return False
    if a_dated or b_dated:
        return _text_outside_interval(b, a_interval) if a_dated else _text_outside_interval(a, b_interval)
    pa, pb = _named_periods(a), _named_periods(b)
    if pa is None or pb is None:
        return False
    shared = pa.keys() & pb.keys()
    if not shared:
        return False
    for kind in shared:
        (ma, ya), (mb, yb) = pa[kind], pb[kind]
        if ma and mb:
            overlap = not ma.isdisjoint(mb)
        else:  # a year on one side at least: compare years, a month counting as its year
            overlap = not ({y for y, _ in ma} | ya).isdisjoint({y for y, _ in mb} | yb)
        if overlap:
            return False
    return True


def _text_outside_interval(text: str, interval: HasInterval) -> bool:
    """The calendar periods ``text`` names (its months, else its years) all share no day with ``interval``."""
    found = _named_periods(text)
    if not found or "cal" not in found:
        return False
    months, years = found["cal"]
    spans = (
        [(date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])) for y, m in months]
        if months
        else [(date(y, 1, 1), date(y, 12, 31)) for y in years]
    )
    return all(end < interval.valid_from or start > _end(interval) for start, end in spans)


TemporalVerdict = Literal["confirm", "independent", "adjudicate"]


def period(x: HasInterval) -> Interval:
    """A fact's event interval; a row with only an ``event_date`` (not yet backfilled) is that day."""
    if x.valid_from is not None:
        return Interval(x.valid_from, x.valid_to)
    return Interval(getattr(x, "event_date", None), getattr(x, "event_date", None))


def compare_assertions(a: HasInterval, b: HasInterval, a_text: str = "", b_text: str = "") -> TemporalVerdict:
    """Exact-day dates: what two facts' dates alone say before one is folded into or judged against the other.

    - ``independent``: they cannot be one assertion; both are kept, never confirmed or judged against each
      other. A one-day event beside a span or beside another day's event, intervals that share no day, or a
      span beside an undated text naming a month or a year (a stay inside a state is still a stay).
    - ``adjudicate``: two overlapping spans with different starts. Never confirmed automatically: only a
      judged verdict says whether it is a move or a corrected start.
    - ``confirm``: the dates raise no objection (the same interval, or no comparable date). Never proof of
      sameness by itself.

    Equal-interval rule: two dated facts confirm only with one interval. The same start with another end is
    ``independent``, never ``adjudicate``: a judged move would close one the day before their shared start.
    An unknown end beside a known one is not taken as enrichment, since no confirm path copies the end over
    (only dedup, through ``restates``, confirms a same-slot restatement into the row that keeps the end).
    An inverted interval (``is_inverted``) is ``independent`` of everything: kept, never confirmed or judged.
    An unknown date is not a point: an undated fact compares only through a period its text names.
    """
    if is_inverted(a) or is_inverted(b):
        bad = a if is_inverted(a) else b
        logger.warning(
            "bi-temporal: inverted interval %s..%s on fact %s, kept and never compared",
            bad.valid_from,
            bad.valid_to,
            getattr(bad, "id", None),
        )
        return "independent"
    sa, sb = period(a).valid_from, period(b).valid_from
    if sa is not None and sb is not None:
        if is_span(a) != is_span(b) or interval_relation(a, b) == "coexist":
            return "independent"
        if sa == sb:
            return "confirm" if period(a) == period(b) else "independent"
        return "adjudicate" if is_span(a) else "independent"
    if sa is None and sb is None:
        return "confirm"
    dated, text = (a, b_text) if sa is not None else (b, a_text)
    found = _named_periods(text) if is_span(dated) else None
    return "independent" if found and "cal" in found else "confirm"


def one_interval(facts: list[HasInterval]) -> bool:
    """Positive interval evidence for a destructive fold (an F031 verdict, a merge): ``compare_assertions``
    confirms each pair and all share one ``period`` (all undated counts as one). For two dated rows the same as
    "confirm"; stricter only in refusing a dated row beside an undated one. Comparability, not sameness: F031
    asks more of each verdict (``FactManager.f031_refuses``)."""
    return all(compare_assertions(facts[0], f) == "confirm" and period(f) == period(facts[0]) for f in facts[1:])


def restates(stored: HasInterval, new: HasInterval, stored_text: str | None, new_text: str | None) -> bool:
    """``new`` restates ``stored`` with less: the same start, ``stored``'s end known (under S, a move the next one
    closed) and ``new``'s unknown, and positive evidence of one claim: when either row has a key, both share the
    full (subject_key, attribute_key) slot, and in every case the texts state the same claim (``same_value``).
    Missing keys are no evidence. Dedup may confirm it, keeping ``stored`` and its end: nothing is copied or
    shortened. Never a point, an inverted interval, two known ends, or an open ``stored`` beside a known end. A
    state a move closed on its first day (one day, no ``event_date``; a point carries its own) is not a point."""
    slots = [(getattr(x, "subject_key", None), getattr(x, "attribute_key", None)) for x in (stored, new)]
    keyed = any(k is not None for slot in slots for k in slot)
    one_day_state = stored.valid_from is not None and hasattr(stored, "event_date") and stored.event_date is None
    return (
        (is_span(stored) or one_day_state)
        and not is_inverted(stored)
        and stored.valid_to is not None
        and new.valid_to is None
        and new.valid_from == stored.valid_from
        and (not keyed or (all(slots[0]) and slots[0] == slots[1]))
        and same_value(stored_text, new_text)
    )


# A date phrase, dropped before a claim is read: "2026-04-01", "April 1, 2026", "1st of April", "Apr. 2026". A month
# name with no day or year beside it ("May opened a branch") is a word of the claim, never dropped.
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_DATE_PHRASE = re.compile(
    rf"\b{_ISO}|\b{_DAY}\s+(?:of\s+)?{_MONTH}\b\.?(?:,?\s+{_YEAR}\b)?"
    rf"|\b{_MONTH}\b\.?(?:\s+{_DAY}\b(?:,?\s+{_YEAR}\b)?|,?\s+{_YEAR}\b)",
    re.IGNORECASE,
)
# A paraphrase of one state, read as one marker "~": "moved to", "relocated to", "lives in", "has been on", "sits on".
# Never a negation or a direction ("not", "from", "left"): those stay words of the claim.
_PARAPHRASE = re.compile(
    r"\b(?:moved|relocated|lives|has been|sits)"
    r"(?:\s+(?:to|in|at|on))?\b",
    re.IGNORECASE,
)
# A sentence-case function word or pronoun opening a text: casefolded ("The" is "the"), never read as a value.
_OPENER = frozenset(
    "the a an this that these those it its i my we our you your he his she her they their in on at since".split()
)
# Sentence punctuation around a word; any other symbol ("$5", "<5", "C++", 5') stays part of the claim.
_PUNCT = ".,;:!?"
_NUMBER_WORD = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen"
    r"|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand"
    r"|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|thirteenth|fourteenth"
    r"|fifteenth|sixteenth|seventeenth|eighteenth|nineteenth|twentieth)\b",
    re.IGNORECASE,
)


def _claim(text: str) -> list[str]:
    """The whitespace-separated words of ``text`` in order (sentence punctuation stripped), its date phrases
    dropped, a paraphrase verb read as "~" and an opening function word casefolded."""
    chunks = _PARAPHRASE.sub(" ~ ", _DATE_PHRASE.sub(" ", text)).split()
    # A leading decimal point is part of the number: ".5 kg" is not "5 kg".
    words = [w for w in (c.rstrip(_PUNCT) if re.match(r"\.\d", c) else c.strip(_PUNCT) for c in chunks) if w]
    if words and words[0].casefold() in _OPENER:
        words[0] = words[0].casefold()
    return words


def same_value(a: str | None, b: str | None) -> bool:
    """Positive evidence that two texts state one claim: the same words in the same order once date phrases are
    dropped and the fixed paraphrase verbs of ``_PARAPHRASE`` read as one, with at least one value among them (a
    capitalised word other than an opening function word, a word with a digit, a number word or an ordinal).
    "moved to Lima" and "relocated to Lima" do; "Lima" and "Quito", "5 kg" and "5 mg", "+5%" and "-5%", "from
    Lima to Quito" and "from Quito to Lima", "to Lima" and "from Lima" or "not to Lima", "He" and "She", "$5" and
    "€5", or two texts with no value do not. Any other rewording or symbol keeps both."""
    words = _claim(a or "")
    return words == _claim(b or "") and any(_is_value(w) for w in words)


def _is_value(word: str) -> bool:
    return bool(word[:1].isupper() or any(c.isdigit() for c in word) or _NUMBER_WORD.fullmatch(word))


def claim_marks(text: str) -> set[str]:
    """The values of ``text``'s claim (as ``same_value`` reads them) and its paraphrase verb ("~"), casefolded."""
    return {w.casefold() for w in _claim(text) if w == "~" or _is_value(w)}


def displaces(old: HasInterval, new: HasInterval, *, corrected: bool, moves_on: bool) -> bool:
    """Exact-day dates: may ``new`` automatically deactivate or supersede the dated row ``old``?

    Only (a) a validated CORRECTION (``corrected``, the caller's ``_correction_ok``), or (b) under S (``moves_on``)
    the legal move: two states (spans, neither inverted) in one full (subject_key, attribute_key) slot, ``new``
    starting strictly after ``old``, so closing ``old`` the day before ``new`` starts can never invert it.
    Anything else keeps both: equal starts, an earlier start, a point, an undated row, no keys or two slots."""
    if corrected:
        return True
    a, b = period(old), period(new)
    slot = (getattr(old, "subject_key", None), getattr(old, "attribute_key", None))
    return (
        moves_on
        and all(slot)
        and slot == (getattr(new, "subject_key", None), getattr(new, "attribute_key", None))
        and is_span(a)
        and is_span(b)
        and not is_inverted(a)
        and not is_inverted(b)
        and b.valid_from > a.valid_from
    )


def close_before(start: date) -> date:
    """The ``valid_to`` that ends an interval the day before ``start``."""
    return start - timedelta(days=1)


def _day_pattern(day: date) -> str:
    month = rf"(?:{calendar.month_name[day.month]}|{calendar.month_abbr[day.month]})\.?"
    return rf"\b{month}\s+{day.day}(?!\d)|(?<!\d){day.day}(?:st|nd|rd|th)?\s+(?:of\s+)?{month}(?!\w)"


def names_day(text: str, day: date) -> bool:
    """``text`` names ``day``: "2026-01-15", "January 15", "Jan. 15" or "15th of January"."""
    return day.isoformat() in text or re.search(_day_pattern(day), text, re.IGNORECASE) is not None


def day_mentions(text: str, day: date) -> list[tuple[int, int | None]]:
    """Where ``text`` names ``day`` (as ``names_day``): each mention's start and the year written with it ("June 9,
    2026", "9 June 2026"; an ISO date carries its own), or None when no year follows."""
    found = [(m.start(), day.year) for m in re.finditer(re.escape(day.isoformat()), text)]
    year = r"(?:st|nd|rd|th)?,?\s+((?:19|20)\d\d)(?!\d)"
    for m in re.finditer(rf"(?:{_day_pattern(day)})(?:{year})?", text, re.IGNORECASE):
        found.append((m.start(), int(m.group(1)) if m.group(1) else None))
    return found


_MONTH_NUMBERS = {n.casefold(): i for i in range(1, 13) for n in (calendar.month_name[i], calendar.month_abbr[i])}
_MONTH_NAME = "|".join(sorted(_MONTH_NUMBERS, key=len, reverse=True))
_MONTH_DAY = re.compile(
    rf"\b({_MONTH_NAME})\.?\s+([1-9]\d?)(?!\d)|(?<!\d)([1-9]\d?)(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_NAME})\.?(?!\w)",
    re.IGNORECASE,
)


def named_days(text: str) -> tuple[set[date], set[str]]:
    """The days ``names_day`` finds in ``text``: ISO dates, and "MM-DD" for a day named by its month, any year."""
    isos: set[date] = set()
    for found in re.findall(r"\d{4}-\d\d-\d\d", text):
        try:
            isos.add(date.fromisoformat(found))
        except ValueError:
            pass
    pairs = _MONTH_DAY.findall(text)
    month_days = {f"{_MONTH_NUMBERS[(m1 or m2).casefold()]:02d}-{int(d1 or d2):02d}" for m1, d1, d2, m2 in pairs}
    return isos, month_days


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


class _DatedFact(HasInterval, Protocol):
    @property
    def event_date(self) -> date | None: ...

    @property
    def content(self) -> str: ...


# A relative time ("last Thursday", "yesterday", "two years ago"): an event or a state, never a stable fact.
# Read only by merge_safe_members; dedup and conflict rules read _named_periods, which abstains on none of these.
_RELATIVE_TIME = re.compile(
    r"\b(?:(?:last|next|this)\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|weekend|week|month"
    r"|year|spring|summer|autumn|fall|winter)|yesterday|today|tonight|tomorrow|ago|recently)\b",
    re.IGNORECASE,
)


def _dates(f: _DatedFact) -> tuple[date | None, date | None, date | None]:
    return (f.valid_from, f.valid_to, f.event_date)


def merge_safe_members[F: _DatedFact](facts: list[F]) -> list[F]:
    """The cluster members a destructive merge may fold: all of them when all are stable, or when all have the same
    dates and the same text (one assertion, one interval); otherwise only the stable ones.

    Stable: no structured date, and a text that names no event period, no state start or range and no relative
    time ("in May 2026", "moved", "since", "last Thursday"). Any other row is an event or a state of its own;
    folded into one fact with others, its interval is lost: dated moves, a visit and a stay starting the same
    day, different ends, an undated stay, one dated move beside stable facts.
    """
    stable = [
        f
        for f in facts
        if _dates(f) == (None, None, None) and _named_periods(f.content) == {} and not _RELATIVE_TIME.search(f.content)
    ]
    if len(stable) == len(facts):
        return list(facts)
    # One assertion: one interval, and beyond it the same raw dates and the same text.
    one_assertion = (
        one_interval(facts) and len({(_dates(f), " ".join(f.content.casefold().split())) for f in facts}) == 1
    )
    return list(facts) if not stable and one_assertion else stable
