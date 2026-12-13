"""Compare W replay runs case by case and fact by fact.

Each run is the JSON-lines file tests/test_w_arrival_order_replay.py writes with
W_REPLAY_OUT=<file>; each line carries the case id and, per category (phase, loss, intervals,
false_replacement, missed_dedup, missed_correction, currentness), what failed keyed by fact or check, and the
correction's status (recorded, not asserted). Per S x move shape it
prints, for every run, the cases failing each dimension, the facts lost (loss) and,
with S off, how many cities are open. Then, for every later run against the first, cases
matched by case id and facts by label (database ids differ between runs): per dimension the
cases (and facts) newly failing and recovered, and every case that newly loses or recovers a
fact. A run with a duplicated case id, or runs whose case ids differ, are rejected.

Usage: py -I scripts/diag/w_replay_compare.py off=run_off.jsonl on=run_on.jsonl [combined=run_c.jsonl]

A run (2160 cases) in six parallel shards on a scratch database, about 15 minutes. -k also
matches the test name, which contains "arrival", hence the "not faithful" forms:
  i=0; for k in "faithful and write" "faithful and sleep" "write and not faithful" \\
      "sleep and not faithful and not merge and not remove" "merge" "remove"; do i=$((i+1))
    NOUS_TEST_DB=postgres DB_NAME=w2_replay W_REPLAY_EXACT_DAY=1 W_REPLAY_OUT=on_$i.jsonl \\
      uv run pytest tests/test_w_arrival_order_replay.py -q -p no:cacheprovider --tb=no -k "$k" &
  done; wait; cat on_?.jsonl > run_on.jsonl
"""

from __future__ import annotations

import collections
import json
import sys

DIMS = ("phase", "loss", "intervals", "false_replacement", "missed_dedup", "missed_correction", "currentness")


def _group(cell: str) -> str:
    """'S<on|off> <shape> <faithful|stub>' from a case id judge-route-shape-cos-S-placement-order-phase.
    The stub judges (arrival, merge, remove) are wrong on purpose, so their cases are kept apart."""
    parts = cell.split("-")
    return f"{parts[4]} {parts[2]} {'faithful' if parts[0] == 'faithful' else 'stub'}"


def _load(path: str) -> dict[str, dict]:
    with open(path, encoding="utf-8") as f:
        cases = [json.loads(line) for line in f if line.strip()]
    by_cell = {c["cell"]: c for c in cases}
    if len(by_cell) != len(cases):
        dupes = [cell for cell, n in collections.Counter(c["cell"] for c in cases).items() if n > 1]
        sys.exit(f"{path}: {len(dupes)} duplicated case ids, e.g. {dupes[:3]}")
    return by_cell


def _report(label: str, cases: dict[str, dict]) -> None:
    by = collections.defaultdict(list)
    for cell, case in cases.items():
        by[_group(cell)].append(case)
        by["total"].append(case)
    print(f"\n{label}: cases failing each dimension (facts lost = loss entries)")
    print(f"{'group':21} {'cases':>5} " + " ".join(f"{d:>17}" for d in DIMS) + "  facts lost  open cities (S off)")
    for g in sorted(by):
        cs = by[g]
        fails = " ".join(f"{sum(bool(c['dims'][d]) for c in cs):>17}" for d in DIMS)
        lost = sum(len(c["dims"]["loss"]) for c in cs)
        opens = collections.Counter(len(c["open"]) for c in cs if "Soff" in c["cell"])
        dist = " ".join(f"{n}:{opens[n]}" for n in sorted(opens))
        print(f"{g:21} {len(cs):>5} {fails}  {lost:>10}  {dist}")
    for s in ("Soff", "Son"):
        n = collections.Counter(f for c, case in cases.items() if f"-{s}-" in c for f in case["dims"]["loss"])
        print(f"{s} losses by fact: " + " ".join(f"{f}:{k}" for f, k in sorted(n.items())))
    status = collections.Counter((_group(c), case["correction"]) for c, case in cases.items())
    for g in sorted({g for g, _ in status}):
        print(f"correction {g}: " + ", ".join(f"{st} {k}" for (gg, st), k in sorted(status.items()) if gg == g))


def _diff(base: str, other: str, a: dict[str, dict], b: dict[str, dict]) -> None:
    matched = sorted(a)
    print(f"\n{other} vs {base}: {len(matched)} matched cases")
    print("per dimension: newly failing cases (facts) / recovered cases (facts)")
    by = collections.defaultdict(lambda: {d: [0, 0, 0, 0] for d in DIMS})
    changes = []
    for cell in matched:
        for g in (_group(cell), "total"):
            for d in DIMS:
                fa, fb = set(a[cell]["dims"][d]), set(b[cell]["dims"][d])
                row = by[g][d]
                row[0] += bool(fb) and not fa
                row[1] += len(fb - fa)
                row[2] += bool(fa) and not fb
                row[3] += len(fa - fb)
        was, now = (set(x[cell]["dims"]["loss"]) for x in (a, b))
        if now - was:
            changes.append(f"  new loss  {cell}: {sorted(now - was)}")
        if was - now:
            changes.append(f"  recovered {cell}: {sorted(was - now)}")
    print(f"{'group':21} " + " ".join(f"{d:>17}" for d in DIMS))
    for g in sorted(by):
        print(f"{g:21} " + " ".join(f"{f'+{r[0]}({r[1]}) -{r[2]}({r[3]})':>17}" for r in by[g].values()))
    print(f"cases that newly lose or recover a fact ({len(changes)}):")
    print("\n".join(changes))


def main(args: list[str]) -> None:
    runs = {label: _load(path) for label, path in (arg.split("=", 1) for arg in args)}
    (base, a), *rest = runs.items()
    for label, b in rest:
        if a.keys() != b.keys():
            sys.exit(f"{label} and {base} differ: {len(b.keys() - a.keys())} extra, {len(a.keys() - b.keys())} missing")
    for label, cases in runs.items():
        _report(label, cases)
    for label, b in rest:
        _diff(base, label, a, b)


if __name__ == "__main__":
    main(sys.argv[1:])
