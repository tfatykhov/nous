"""W replay: one office's moves in every arrival order, through the real write path and sleep.

Codex asked for it before deploying #1067 with W on (temporal_extraction_enabled +
temporal_intervals_enabled). The office moves Quito -> Lima -> Bogota, as the W prompts store
"the office moved to X on <day>". A one-day visit to Lima falls inside the Bogota period, and
an undated mention ("stayed in Lima in February 2026") has no dates at all. Three shortcut
catchers arrive last: a true duplicate of the Lima move (must dedup), an explicit correction
of the Quito start to 2026-01-12 (see "correction" below) and an ambiguous Quito state from
2026-01-10 (kept beside Quito on the keyed routes; the summary route's legacy path may
resolve it by statement order). So a blanket keep-both fails, and so does a blanket fold.
Two stable facts make F027 always have a cluster. All share one subject.

Each case writes the three moves in one of the six orders, with the visit and the mention
after them ("events_last") or before them ("events_first"), through ``Heart.learn`` as the
summary route writes them (subject, no keys) or as the list route does (subject and
conflict-slot keys, with R2 off and on). Moves arrive in one of three shapes: "state" (an
open ``valid_from``, what #1067's exact-day rule asks for), "point" (the old shape, "moved on
X" stored as ``event_date``) or "mixed" (Quito as an old point, the rest, its correction
included, as states, in one store: an old point -> new state correction; the six orders put
the point before, between and after the states). The
pairs of facts sit at distinct cosines (so no candidate LIMIT or pair page is decided by tie
order) in one of two ranges: "above", 0.97-0.99 (above the 0.95 dedup and unjudged
supersession lines), or "band", 0.90-0.93, with the dedup threshold lowered to 0.85 so the
judged band (``_apply_band_action``) and F031 (pairs in 0.75-0.95) are reached; the
duplicate sits at 0.999 to Lima. The sleep cases then run, in sleep's order, F031
(``_phase_resolve_contradictions``), the keyed sweep (``_phase_sweep_key_conflicts``, a no-op
unless R2 is on, so it acts on the list_r2 route only) and F027
(``_phase_cluster_consolidation``).

No model is called. Stubbed judges: "faithful" is right on every pair (the later start is
current between moves, the correction corrects Quito, same-city states are ambiguous, the
visit and the mention are unrelated, F027 refuses), so its failures come from the code paths
alone; "arrival" is the misjudgement Codex flagged (every pair an UPDATE with the newer arrival
current, F031 by its prompt's Step 3 later-stated wins, F027 merges); "merge" and "remove"
(sleep only, band range only, where F031 sees the pairs) force F031 to MERGE or REMOVE_A
every pair and F027 to merge. The dedup tiebreaker (``is_distinct_fact``) says duplicate for
the duplicate and Lima, and "model down" otherwise. Each fact's ``learned_at`` is its own
minute in arrival order, so F031's "stored" times never tie.

Seven categories are asserted separately, with no xfail (red until the W phase 2 fixes land):
  phase              every sleep phase reports success
  loss               every fact keeps its own row, never folded, merged or removed (the
                     duplicate is exempt: retiring it is the intended dedup)
  intervals          each fact's own start and end; with S off no end is invented
  false_replacement  only a later move of another city supersedes a fact, plus, with the
                     switch off only, main's statement order (the correction for Quito, and on
                     the summary route's legacy path a later-stated same-city state); Quito
                     and its correction as two points never supersede each other (F075);
                     nothing is deactivated without a successor
  missed_dedup       the duplicate does not stay as its own active row
  missed_correction  switch on, faithful judge, Quito or its correction a state: the faithful
                     judge's validated CORRECTION verdict replaces Quito (unless a later move
                     already retired it: one successor)
  currentness        S on: the date-window read on 2026-02-01, 05-01, 08-01 and today returns
                     exactly the one expected city (dates whose city is a point are skipped);
                     S off: Bogota is active and open, and the open cities are reported (with
                     S off the app follows the verdict, so the stub judges' failures are
                     theirs); S on, point shape: each Quito point claim is read back on its day
                     (S off retires history: a later move may legally supersede a point)
A failing case prints one line per failing category.

correction status (recorded): replaced, retired by a later move, kept and flagged, kept
unflagged, or lost. With the switch on the faithful judge returns the validated CORRECTION
verdict (old start 2026-01-15, corrected to 2026-01-12), the only verdict that replaces; a
CONTRADICTION keeps both. With the switch off main has no CORRECTION verdict, so the faithful
judge says CONTRADICTION and main's statement order may replace.

The full matrix (2,160 cases) is opt-in, ``W_REPLAY=1``; CI always runs ``MANDATORY``, a subset
picked by id across every dimension, plus one switch-off smoke case.

``temporal_exact_day_dates_enabled`` is on unless ``W_REPLAY_EXACT_DAY=0``, so one commit gives
both the control and the fixed behaviour. With ``W_REPLAY_OUT=<file>`` each case appends one
JSON line, and ``scripts/diag/w_replay_compare.py`` compares runs by case id and fact label.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import re
import sys
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update

import nous.handlers.sleep_handler as sleep_module
import nous.heart.facts as facts_module
from nous.config import Settings
from nous.handlers.sleep_handler import SleepHandler
from nous.heart import Heart
from nous.heart.date_window import DateWindow
from nous.heart.schemas import FactInput, FactRejected
from nous.storage.models import Event, Fact

SUBJECT = "Acme office"
QUITO_FROM, LIMA_FROM, BOGOTA_FROM, VISIT_DAY = date(2026, 1, 15), date(2026, 4, 1), date(2026, 7, 1), date(2026, 9, 10)
# The W prompt's own wording ("the office moved to Bilbao on 2024-05-12"). name_different_periods
# reads an ISO day as a bare year, so it separates none of these pairs.
FACTS = {
    "quito": ("The Acme office moved to Quito on 2026-01-15.", "state", QUITO_FROM, "quito"),
    "lima": ("The Acme office moved to Lima on 2026-04-01.", "state", LIMA_FROM, "lima"),
    "bogota": ("The Acme office moved to Bogota on 2026-07-01.", "state", BOGOTA_FROM, "bogota"),
    "visit": ("The Acme team visited Lima on 2026-09-10.", "event", VISIT_DAY, "lima"),
    "stay": ("The Acme team stayed in Lima in February 2026.", "undated", None, "lima"),
    # Stable facts on the same subject, far from the rest (cosine <= 0.5): they never pair at write,
    # and with the one city fact that always stays active they make a cluster of three for F027.
    "staff": ("The Acme office employs forty engineers in its tech team.", "stable", None, "acme office"),
    "phone": ("The Acme office phone line is answered from nine to five.", "stable", None, "acme office"),
    # Shortcut catchers, always written last in this order.
    "dup": ("The Acme office relocated to Lima on 2026-04-01.", "state", LIMA_FROM, "lima"),
    "amb": ("The Acme office has been in Quito since 2026-01-10.", "state", date(2026, 1, 10), "quito"),
    "correction": (
        "Correction: the Acme office moved to Quito on 2026-01-12, not on 2026-01-15.",
        "state",
        date(2026, 1, 12),
        "quito",
    ),
}
NEXT_START = {"correction": LIMA_FROM, "lima": BOGOTA_FROM}
UPDATE_NEW = {"relation": "UPDATE", "current_fact": "new", "confidence": 0.9}
# Legal replacements besides "a later move of another city", with the switch off only: main
# resolves a CONTRADICTION by statement order, and the summary route's legacy path does so at 0.6,
# so there a later-stated same-city state may replace an earlier one (the keyed routes gate at 0.8).
LEGAL_OFF = {("quito", "correction")}
LEGAL_OFF_SUMMARY = LEGAL_OFF | {("quito", "amb"), ("amb", "correction")}

ORDERS = list(itertools.permutations(("quito", "lima", "bogota")))
ROUTES = ("summary", "list", "list_r2")
SHAPES = ("state", "point", "mixed")
STATES = [k for k, f in FACTS.items() if f[1] == "state"]
SCENARIO = [k for k, f in FACTS.items() if f[1] != "stable"]
EXACT_DAY = os.environ.get("W_REPLAY_EXACT_DAY", "1") != "0"
COSINES = {"above": 0.97, "band": 0.90}
BAND_DEDUP_THRESHOLD = 0.85  # below the band pairs, so _find_duplicate hands them to the judged band
JUDGE_PHASES = [("faithful", "write"), ("faithful", "sleep"), ("arrival", "write"), ("arrival", "sleep")]
JUDGE_PHASES += [("merge", "sleep"), ("remove", "sleep")]  # their write path is arrival's; band range only


def _is_point(key: str, shape: str) -> bool:
    kind = FACTS[key][1]
    return kind == "event" or (kind == "state" and (shape == "point" or (shape == "mixed" and key == "quito")))


def _vectors(cos: float) -> dict[str, list[float]]:
    """One unit vector per fact, sqrt(c_i)*e0 + sqrt(1-c_i)*e_i with c_i a little above ``cos`` and
    different per fact, so every pair has its own cosine sqrt(c_i*c_j). The duplicate is Lima's
    vector nudged off by 0.05*e_dup (cosine 0.999 to Lima). Stable facts sit at cosine <= 0.5."""
    out, n = {}, 0
    for i, (key, (content, kind, *_rest)) in enumerate(FACTS.items(), start=1):
        v = [0.0] * 1536
        if kind == "stable":
            v[0], v[i] = 0.5, math.sqrt(0.75)
        elif key != "dup":
            c = cos + 0.002 * n + 0.0004 * n * n
            v[0], v[i], n = math.sqrt(c), math.sqrt(1 - c), n + 1
        else:
            v = [x / math.sqrt(1 + 0.05**2) for x in out[FACTS["lima"][0]]]
            v[i] = 0.05 / math.sqrt(1 + 0.05**2)
        out[content] = v
    keys = [k for k in SCENARIO]
    sims = sorted(
        sum(x * y for x, y in zip(out[FACTS[a][0]], out[FACTS[b][0]], strict=True))
        for a, b in itertools.combinations(keys, 2)
    )
    assert min(b - a for a, b in zip(sims, sims[1:])) > 5e-6, "tied pair cosines"
    assert cos - 0.001 < sims[0] and sims[-2] < cos + 0.035 and sims[-1] > 0.998, sims
    return out


class _Embedder:
    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self._vectors = vectors

    async def embed(self, text: str, fail_fast: bool = False) -> list[float]:
        return self._vectors.get(text) or [1.0] + [0.0] * 1535  # a merged text: near every source


class _NoModel:
    """Truthy, so the judged paths run; any real use fails the test."""

    def __getattr__(self, name: str):
        raise AssertionError(f"a model call reached the LLM client ({name})")


_STORED = re.compile(r"Fact A \(stored ([^)]*)\): (.*?)\nFact B \(stored ([^)]*)\): (.*?)\n")
_KEY = {content: key for key, (content, *_r) in FACTS.items()}


def _faithful(a: str | None, b: str | None) -> str:
    """What a right judge says of facts a and b: 'a' or 'b' is current and replaces the other,
    'ambiguous' (same city, different start, no correction), 'same' (the duplicate) or 'unrelated'."""
    if a not in STATES or b not in STATES:
        return "unrelated"
    if {a, b} == {"quito", "correction"}:
        return "a" if a == "correction" else "b"
    if {a, b} == {"dup", "lima"}:
        return "same"
    if FACTS[a][3] == FACTS[b][3]:
        return "ambiguous"
    return "a" if FACTS[a][2] > FACTS[b][2] else "b"


def _pair_judge(judge: str):
    """The write-time and keyed-sweep classifier (``_classify_fact_pair``).

    arrival (and the forced judges): every pair is an UPDATE with the newer arrival current, the
    misjudgement Codex flagged. faithful: per ``_faithful``. Failures under it come from the
    code paths, not the judge."""

    async def classify(old: str, new: str) -> dict:
        if judge != "faithful":
            return UPDATE_NEW
        verdict = _faithful(_KEY.get(new), _KEY.get(old))
        if EXACT_DAY and (_KEY.get(old), _KEY.get(new)) == ("quito", "correction"):
            # the switch's schema has a validated CORRECTION verdict; main's (switch off) has none
            return {
                "relation": "CORRECTION",
                "current_fact": "new",
                "confidence": 0.9,
                "corrected_claim": str(QUITO_FROM),
                "corrected_to": str(FACTS["correction"][2]),
            }
        if verdict in ("a", "b"):
            relation = "CONTRADICTION" if {_KEY.get(new), _KEY.get(old)} == {"quito", "correction"} else "UPDATE"
            return {"relation": relation, "current_fact": "new" if verdict == "a" else "old", "confidence": 0.9}
        if verdict == "same":
            return {"relation": "REFINEMENT", "current_fact": "new", "confidence": 0.9}
        if verdict == "ambiguous":
            return {"relation": "CONTRADICTION", "current_fact": "new", "confidence": 0.6}
        return {"relation": "UNRELATED", "current_fact": "new", "confidence": 0.9}

    return classify


async def _tiebreaker(existing: str, candidate: str) -> bool | None:
    """``is_distinct_fact``: False (duplicate) for the duplicate and Lima, else None (model down)."""
    return False if {_KEY.get(existing), _KEY.get(candidate)} == {"dup", "lima"} else None


MERGED = "The Acme office moved from Quito to Lima to Bogota in 2026, and the team visited Lima."


def _sleep_judge(judge: str):
    """F031 and F027 (``call_background_llm_structured`` in the sleep handler).

    F031 arrival: its prompt's Step 3, the later-stated (later learned_at) fact supersedes the
    other; faithful: per ``_faithful`` (KEEP_BOTH unless one side replaces the other);
    merge / remove: MERGE / REMOVE_A on every pair. F027
    faithful refuses the cluster; every other judge merges it."""

    async def resolve(**kw) -> dict:
        if kw["tool_name"] == "merge_facts":
            if judge == "faithful":
                return {"should_merge": False, "refuse_reason": "stub: different periods", "confidence": 0.9}
            return {"should_merge": True, "merged_content": MERGED, "confidence": 0.9}
        ta, ca, tb, cb = _STORED.search(kw["user_message"]).groups()
        merged = ""
        if judge == "arrival":
            assert ta != tb, "tied statement times: pair order would pick the winner"
            action = "SUPERSEDE_A" if ta < tb else "SUPERSEDE_B"
        elif judge == "merge":
            action, merged = "MERGE", MERGED
        elif judge == "remove":
            action = "REMOVE_A"
        else:
            a, b = _KEY.get(ca), _KEY.get(cb)
            verdict = _faithful(a, b)  # the duplicate pair (0.999) never reaches F031's 0.75-0.95 window
            action = {"a": "SUPERSEDE_B", "b": "SUPERSEDE_A"}.get(verdict, "KEEP_BOTH")
        return {"action": action, "confidence": 0.9, "reason": f"stub {judge}", "merged_content": merged}

    return resolve


def _order(moves: tuple[str, ...], placement: str) -> list[str]:
    events = ["visit", "stay"]
    middle = [*moves, *events] if placement == "events_last" else [*events, *moves]
    return ["staff", "phone", *middle, "dup", "amb", "correction"]


def _input(key: str, i: int, route: str, shape: str) -> FactInput:
    content, kind, day, city = FACTS[key]
    kw: dict = {"event_date": day} if _is_point(key, shape) else {"valid_from": day} if kind == "state" else {}
    if route == "summary":
        kw["source"] = "fact_extractor"
    else:  # as the list route writes them: keys on every fact
        kw.update(
            source="enumerative_extractor",
            subject_key="acme office",
            attribute_key="location",
            entity_keys=["acme office", city],
            entity_extraction_complete=True,
        )
    return FactInput(
        content=content,
        subject=SUBJECT,
        category="technical",
        confidence=0.9,
        event_date_classified_at=datetime.now(UTC),
        mentioned_at=datetime(2026, 10, 1, tzinfo=UTC) + timedelta(hours=i),
        **kw,
    )


async def _rows(heart: Heart) -> list[Fact]:
    async with heart.db.session() as s:
        result = await s.execute(select(Fact).where(Fact.agent_id == heart.agent_id))
        return list(result.scalars().all())


ANY = "any"  # an end the test does not pin: Quito is replaced, the ambiguous state awaits review


def _expected(key: str, shape: str, s_on: bool) -> tuple[date | None, date | None | str]:
    """The interval each fact should end with. With S off no end is invented for a state."""
    _content, kind, day, _city = FACTS[key]
    if kind == "undated":
        return (None, None)
    if _is_point(key, shape):
        return (day, day)
    if key in ("quito", "amb"):
        return (day, ANY)
    if key == "bogota" or not s_on:
        return (day, None)
    return (day, NEXT_START[key] - timedelta(days=1))


# As-of reads under S on: label, date and the fact whose city must be the only answer; "today" is added at run time.
READS = [
    ("2026-02-01", date(2026, 2, 1), "correction"),
    ("2026-05-01", date(2026, 5, 1), "lima"),
    ("2026-08-01", date(2026, 8, 1), "bogota"),
]


async def _reads(heart: Heart, shape: str, s_on: bool, rows: list[Fact]) -> dict[str, dict]:
    """The cities the date-window leg (an actual read) returns on each date whose expected city is a state,
    with the one city it should return."""
    city = {
        r.id: FACTS[_KEY[r.content]][3] if _KEY.get(r.content) in STATES else _KEY.get(r.content, "merged")
        for r in rows
    }
    out = {}
    reads = [r for r in [*READS, ("today", datetime.now(UTC).date(), "bogota")] if not _is_point(r[2], shape)]
    reads = reads if s_on else []
    if s_on and shape == "point":  # each Quito point claim is read back on its own day
        reads += [(f"{k}-day", FACTS[k][2], k) for k in ("quito", "correction")]
    for label, day, key in reads:
        async with heart.db.session() as s:
            hits = await heart.facts._date_window_leg(s, [1.0] + [0.0] * 1535, DateWindow(start=day, end=day), 50)
        out[label] = {"found": sorted({city.get(i, "?") for i, _score in hits}), "want": FACTS[key][3]}
    return out


CATEGORIES = ("phase", "loss", "intervals", "false_replacement", "missed_dedup", "missed_correction", "currentness")


def _dimensions(
    rows: list[Fact], results: dict, judge: str, route: str, shape: str, s_on: bool, stats: dict, reads: dict
) -> tuple[dict, list[str], str]:
    """Each asserted category as {fact label or check: what failed}, empty when it holds; the open
    cities; and the correction's status (recorded, not asserted)."""
    by_id = {r.id: r for r in rows}
    by_key = {_KEY[r.content]: r for r in rows if r.content in _KEY}
    dims: dict[str, dict[str, str]] = {d: {} for d in CATEGORIES}
    for name in ("contradiction_phase_ok", "key_sweep_ok", "cluster_phase_ok"):
        if name in stats and stats[name] is not True:
            dims["phase"][name] = str(stats[name])
    both_points = _is_point("quito", shape) and _is_point("correction", shape)
    # switch on: only a validated CORRECTION replaces; switch off: main's statement order
    legal = {("quito", "correction")} if EXACT_DAY else LEGAL_OFF_SUMMARY if route == "summary" else LEGAL_OFF
    if both_points:
        legal = legal - {("quito", "correction")}  # F075: two points on different days are independent

    def winner(r: Fact) -> str:
        w = by_id.get(r.superseded_by)
        return _KEY.get(w.content, "merged") if w is not None else "missing"

    q = by_key.get("quito")
    quito_kept = q is not None and q.active is not False and q.superseded_by is None
    d = by_key.get("dup")
    dup_active = d is not None and d.active is not False

    for key in SCENARIO:
        content = FACTS[key][0]
        res, r = results[key], by_key.get(key)
        folded = None if isinstance(res, FactRejected) or res.content == content else _KEY.get(res.content, "merged")
        if key == "dup":  # retiring the copy is intended; keeping it active beside Lima is not
            if not folded and r is not None and r.active is not False:
                dims["missed_dedup"][key] = f"kept as its own active row {r.valid_from}..{r.valid_to}"
            continue
        if isinstance(res, FactRejected):
            dims["loss"][key] = "rejected at write"
        elif folded:
            dims["loss"][key] = f"folded at write into {folded}"
        elif r is None:
            dims["loss"][key] = "no row"
        elif r.deactivation_reason in ("merged", "removed"):
            dims["loss"][key] = r.deactivation_reason
        if r is None or key in dims["loss"]:
            continue
        start, end = _expected(key, shape, s_on)
        if key == "correction" and quito_kept:  # Quito holds the city from its own start; the reads check the city
            end = ANY
        if r.valid_from != start or (end != ANY and r.valid_to != end):
            dims["intervals"][key] = f"{r.valid_from}..{r.valid_to}, want {start}..{end}"
        if r.superseded_by is not None:
            wk = winner(r)
            later_move = (
                key in STATES and wk in STATES and FACTS[wk][3] != FACTS[key][3] and FACTS[wk][2] > FACTS[key][2]
            )
            # Lima retired by its active copy is one failure, counted under missed_dedup
            copy_kept = key == "lima" and wk == "dup" and dup_active
            if not (later_move or copy_kept or (key, wk) in legal):
                dims["false_replacement"][key] = f"superseded by {wk}"
        elif r.active is False:
            dims["false_replacement"][key] = f"{r.deactivation_reason} with no successor"

    quito, correction = by_key.get("quito"), by_key.get("correction")
    if "quito" in dims["loss"] or "correction" in dims["loss"] or not (quito and correction):
        status = "lost"
    elif quito.superseded_by == correction.id:
        status = "replaced"
    elif quito.superseded_by is not None:
        status = f"quito retired by {winner(quito)}"
    elif quito.contradiction_of == correction.id or correction.contradiction_of == quito.id:
        status = "kept, flagged"
    else:
        status = "kept, unflagged"
    if judge == "faithful" and EXACT_DAY and not both_points and status.startswith("kept"):
        dims["missed_correction"]["quito"] = f"{status}, not replaced by the CORRECTION verdict"

    open_cities = sorted(
        {
            FACTS[k][3]
            for k in STATES
            if (r := by_key.get(k)) is not None and r.active is not False and r.valid_from and r.valid_to is None
        }
    )
    for label, read in reads.items():
        if read["found"] != [read["want"]]:
            dims["currentness"][label] = f"reads {','.join(read['found']) or 'nothing'}, want {read['want']}"
    if not s_on and not _is_point("bogota", shape):
        b = by_key.get("bogota")
        if b is None or b.active is False or b.valid_to is not None:
            dims["currentness"]["bogota"] = "not active and open"
    return dims, open_cities, status


def _record(cid: str, rows: list[Fact], dims: dict, open_cities: list[str], reads: dict, status: str) -> None:
    """One JSON line per case for scripts/diag/w_replay_compare.py, when W_REPLAY_OUT names a file."""
    path = os.environ.get("W_REPLAY_OUT")
    if not path:
        return
    name = {r.id: _KEY.get(r.content, "merged") for r in rows}
    facts = [
        {
            "fact": name[r.id],
            "active": r.active is not False,
            "reason": r.deactivation_reason,
            "by": name.get(r.superseded_by),
            "from": str(r.valid_from) if r.valid_from else None,
            "to": str(r.valid_to) if r.valid_to else None,
        }
        for r in rows
    ]
    rec = {"cell": cid, "exact_day": EXACT_DAY, "dims": dims, "open": open_cities, "reads": reads}
    rec |= {"correction": status, "facts": facts}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def _tag(obj, name: str, label: str, monkeypatch, stack: list[str] | None = None) -> None:
    """Name the code path on the stack while ``obj.name`` runs."""
    orig = getattr(obj, name)
    stack = stack if stack is not None else _STACK

    async def wrapped(*a, **k):
        stack.append(label)
        try:
            return await orig(*a, **k)
        finally:
            stack.pop()

    monkeypatch.setattr(obj, name, wrapped)


_STACK: list[str] = []


def _trace(heart: Heart, monkeypatch) -> list[str]:
    """What happened to each fact and in which code path: deactivations, closings and dedup folds."""
    trail: list[str] = []
    _STACK.clear()
    for name in (
        "_supersede_by_subject",
        "_resolve_key_conflicts",
        "_find_contradiction",
        "_apply_band_action",
        "resolve_key_conflict_pair",
    ):
        _tag(heart.facts, name, name, monkeypatch)
    where = lambda: _STACK[-1] if _STACK else "?"  # noqa: E731
    mark, close = facts_module.mark_fact_inactive, heart.facts._close_late_arrival
    confirm = heart.facts._confirm_duplicate

    def marked(fact, reason):
        trail.append(f"{_KEY.get(fact.content)} {reason} in {where()}")
        mark(fact, reason)

    def closed(late, stored):
        trail.append(f"{_KEY.get(late.content)} closed by {_KEY.get(stored.content)} in {where()}")
        close(late, stored)

    async def confirmed(dupe, input, session, **kw):
        trail.append(f"{_KEY.get(input.content)} folded into {_KEY.get(dupe.content)} in _find_duplicate")
        return await confirm(dupe, input, session, **kw)

    monkeypatch.setattr(facts_module, "mark_fact_inactive", marked)
    monkeypatch.setattr(heart.facts, "_close_late_arrival", closed)
    monkeypatch.setattr(heart.facts, "_confirm_duplicate", confirmed)
    return trail


def _cases():
    for (judge, phase), route, shape, cos, s_on, placement, moves in itertools.product(
        JUDGE_PHASES, ROUTES, SHAPES, COSINES, (False, True), ("events_last", "events_first"), ORDERS
    ):
        if judge in ("merge", "remove") and cos != "band":
            continue  # F031 only pairs 0.75-0.95, so above the band a forced verdict is never asked
        order = "".join(m[0].upper() for m in moves)
        cid = f"{judge}-{route}-{shape}-{cos}-S{'on' if s_on else 'off'}-{placement}-{order}-{phase}"
        yield pytest.param(judge, route, shape, cos, s_on, placement, moves, phase, id=cid)


async def _replay(db, monkeypatch, cid, judge, route, shape, cos, s_on, placement, moves, phase) -> SimpleNamespace:
    """One case: the writes, then sleep for a sleep case; asserts the seven categories. Returns what sleep emitted
    and how many F031 pairs were recorded as skipped before judgment."""
    settings = Settings().model_copy(
        update={
            "agent_id": f"w-replay-{uuid4().hex[:12]}",  # own rows: committed writes, no cross-case dedup
            "temporal_extraction_enabled": True,
            "temporal_intervals_enabled": True,
            "temporal_render_enabled": True,  # S needs D
            "temporal_supersession_enabled": s_on,
            "temporal_read_intervals_enabled": True,  # the as-of reads below
            "supersession_key_resolution_enabled": route == "list_r2",
            "temporal_exact_day_dates_enabled": EXACT_DAY,
            **({"fact_native_cosine_threshold": BAND_DEDUP_THRESHOLD} if cos == "band" else {}),
        }
    )
    heart = Heart(db, settings, embedding_provider=_Embedder(_vectors(COSINES[cos])), owns_embeddings=False)
    classify = AsyncMock(side_effect=_pair_judge(judge))
    monkeypatch.setattr(heart.facts, "_llm", _NoModel())
    monkeypatch.setattr(heart.facts, "_classify_fact_pair", classify)
    monkeypatch.setattr(heart.facts, "is_distinct_fact", AsyncMock(side_effect=_tiebreaker))
    trail = _trace(heart, monkeypatch)

    results = {}
    order = _order(moves, placement)
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=len(order) + 1)
    for i, key in enumerate(order):
        res = results[key] = await heart.learn(_input(key, i, route, shape))  # own session, committed
        if not isinstance(res, FactRejected) and res.content == FACTS[key][0]:
            # distinct statement times in arrival order, below the next write's now()
            async with heart.db.session() as s:
                await s.execute(update(Fact).where(Fact.id == res.id).values(learned_at=base + timedelta(minutes=i)))
                await s.commit()
    stats: dict = {}
    brain = MagicMock()
    brain.emit_event = AsyncMock()
    if phase == "sleep":
        llm = AsyncMock(side_effect=_sleep_judge(judge))
        monkeypatch.setattr(sleep_module, "call_background_llm_structured", llm)
        sleep = SleepHandler(brain, heart, settings, MagicMock(), llm_client=_NoModel())
        _tag(sleep, "_apply_supersede", "F031 _phase_resolve_contradictions", monkeypatch)
        stats["contradiction_phase_ok"] = await sleep._phase_resolve_contradictions(stats)
        stats["key_sweep_ok"] = await sleep._phase_sweep_key_conflicts(stats)
        stats["cluster_phase_ok"] = await sleep._phase_cluster_consolidation(stats)
        stats["sleep_judge_calls"] = llm.await_count

    rows = await _rows(heart)
    reads = await _reads(heart, shape, s_on, rows)
    dims, open_cities, status = _dimensions(rows, results, judge, route, shape, s_on, stats, reads)
    _record(cid, rows, dims, open_cities, reads, status)
    failing = [f"{d}: " + "; ".join(f"{k} {v}" for k, v in found.items()) for d, found in dims.items() if found]
    assert not failing, "\n".join(
        [*failing, f"open cities: {open_cities}", f"correction: {status}", f"stats: {stats}", f"trail: {trail}"]
    )
    async with heart.db.session() as s:
        q = select(func.count()).where(Event.agent_id == heart.agent_id, Event.event_type == "f031_period_skip")
        skips = (await s.execute(q)).scalar_one()
    return SimpleNamespace(emitted=[c.args for c in brain.emit_event.call_args_list], skips=skips, stats=stats)


CASES = list(_cases())
_PARAMS = ("judge", "route", "shape", "cos", "s_on", "placement", "moves", "phase")


def test_every_case_id_is_unique():
    ids = [p.id for p in CASES]
    assert len(ids) == len(set(ids)) == 2160


@pytest.mark.postgres_only
@pytest.mark.skipif(os.environ.get("W_REPLAY") != "1", reason="the full 2,160-case matrix runs with W_REPLAY=1")
@pytest.mark.parametrize(_PARAMS, CASES)
async def test_w_arrival_order_replay(
    db, monkeypatch, request, judge, route, shape, cos, s_on, placement, moves, phase
):
    await _replay(db, monkeypatch, request.node.callspec.id, judge, route, shape, cos, s_on, placement, moves, phase)


# The subset CI always runs: both S modes, every shape, the summary (unkeyed) and both keyed routes, both cosine
# ranges, the middle move (Lima) arriving last, and F031 forced to MERGE, REMOVE and SUPERSEDE (arrival, sleep).
MANDATORY = [
    "faithful-summary-state-above-Son-events_last-QBL-sleep",
    "faithful-list-point-band-Soff-events_first-LQB-sleep",
    "faithful-list_r2-mixed-band-Son-events_last-BQL-sleep",
    "faithful-list-state-above-Soff-events_last-QLB-write",
    "arrival-summary-mixed-above-Son-events_first-QLB-write",
    "arrival-summary-state-band-Son-events_last-QBL-sleep",
    "arrival-list_r2-point-band-Soff-events_last-BQL-sleep",
    "merge-summary-state-band-Son-events_last-QBL-sleep",
    "merge-list_r2-mixed-band-Soff-events_first-LBQ-sleep",
    "remove-list-mixed-band-Son-events_last-BQL-sleep",
    "remove-summary-point-band-Soff-events_first-QLB-sleep",
]
_BY_ID = {p.id: p for p in CASES}
# F031's verdict each forced judge returns (arrival: SUPERSEDE, A or B by statement time).
FORCED = {"merge": {"MERGE"}, "remove": {"REMOVE_A"}, "arrival": {"SUPERSEDE_A", "SUPERSEDE_B"}}
_DOWNGRADES = ("downgraded_by_floor", "downgraded_due_to_missing_content", "downgraded_tier1", "downgraded_temporal")


def test_the_mandatory_subset_covers_every_dimension():
    picked = [dict(zip(_PARAMS, _BY_ID[i].values, strict=True)) for i in MANDATORY]  # an unknown id fails here
    for name, every in (("s_on", (False, True)), ("shape", SHAPES), ("route", ROUTES), ("cos", tuple(COSINES))):
        assert {c[name] for c in picked} == set(every), name
    assert any(c["moves"][-1] == "lima" for c in picked)
    assert {c["judge"] for c in picked if c["phase"] == "sleep" and c["cos"] == "band"} >= set(FORCED)


@pytest.mark.postgres_only
@pytest.mark.parametrize(_PARAMS, [_BY_ID[i] for i in MANDATORY])
async def test_w_replay_mandatory(db, monkeypatch, request, judge, route, shape, cos, s_on, placement, moves, phase):
    """A forced F031 verdict is reached (applied) or explicitly blocked (downgraded to KEEP_BOTH with a flag, or
    the pair recorded as skipped before judgment); a case that never exercised it fails."""
    out = await _replay(
        db, monkeypatch, request.node.callspec.id, judge, route, shape, cos, s_on, placement, moves, phase
    )
    if phase != "sleep" or judge not in FORCED:
        return
    resolutions = [data for event_type, data in out.emitted if event_type == "f031_contradiction_resolution"]
    assert all(d["raw_action"] in FORCED[judge] for d in resolutions), resolutions
    unexplained = [
        d for d in resolutions if d["applied_action"] != d["raw_action"] and not any(d.get(k) for k in _DOWNGRADES)
    ]
    assert not unexplained, unexplained
    assert resolutions or out.skips, f"F031 never reached nor blocked {FORCED[judge]}: {out.stats}"


OFF_SMOKE = "faithful-list_r2-state-band-Son-events_last-QBL-sleep"


@pytest.mark.postgres_only
async def test_w_replay_off_state_smoke(db, monkeypatch):
    """The switch off (main's paths under W): one full sleep case passes, with no switch-only record or field."""
    monkeypatch.setattr(sys.modules[__name__], "EXACT_DAY", False)
    p = _BY_ID[OFF_SMOKE]
    out = await _replay(db, monkeypatch, OFF_SMOKE, *p.values)
    assert out.skips == 0
    assert out.emitted and all(
        "downgraded_temporal" not in data and "cluster_count" not in data for _type, data in out.emitted
    )
