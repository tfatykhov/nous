"""Dev-only eval: do the fact extraction routes keep the effective dates of state changes?

Tier 1, no database. Each labeled conversation goes through the production path an
episode takes when it closes, mirroring ``EpisodeSummarizer.handle`` ->
``episode_summarized`` -> ``FactExtractor.handle``:

1. ``EpisodeSummarizer.summarize_episode`` (real prompt, real parsing);
2. ``FactExtractor.extract_and_store`` with the summary's candidate facts, which
   routes to the list extractor (``EnumerativeExtractor.process_transcript``) when
   its gate admits the transcript, else stores the candidates
   (``_store_candidate_facts``), else runs the fallback extractor
   (``_extract_facts`` + ``_store_extracted_facts``).

Only storage is replaced: a capture heart records every ``FactInput`` instead of
writing it (an empty memory: no dedup hits, no admission). The reference time is
the case's ``episode_started_at``, read through ``Heart.get_episode`` as in prod.

shortcut: Tier 2 (scratch Postgres, real Heart.learn + dedup, metric 3) is not built; add it when keys are forwarded.

Usage:
    uv run python -m nous_eval.handlers.extraction_dates --dry-run
    uv run python -m nous_eval.handlers.extraction_dates --env-file E:/path/.env \\
        --out runs/dates.jsonl --report runs/dates.md
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from nous.api.anthropic_client import create_client
from nous.api.models import ApiResponse
from nous.config import Settings
from nous.handlers import _rejects_forced_tool_choice
from nous.handlers.enumerative_extractor import is_enumerable
from nous.handlers.episode_summarizer import EpisodeSummarizer
from nous.handlers.fact_extractor import FactExtractor
from nous.heart.schemas import FactInput
from nous.observability.model_calls import context_kwargs

logger = logging.getLogger(__name__)

_DEFAULT_CASES = Path("tests/fixtures/extraction_dates/cases.json")
# FactInput.source -> route name.
ROUTES = {"episode_summarizer": "summary", "fact_extractor": "fallback", "enumerative_extractor": "list"}
# Flags the routes need. Admission and dedup live in Heart.learn, which the capture heart replaces.
FORCED = {
    "temporal_extraction_enabled": True,
    "temporal_intervals_enabled": True,
    "temporal_exact_day_dates_enabled": True,  # the rule under measurement; off, the W prompts are main's
    "extraction_enumerative_enabled": True,
    "enumerative_classifier": "heuristic",
    "exemplar_extraction_enabled": False,  # would divert label streams before any route
    "episode_chunks_enabled": False,  # storage-only side effect of the summarizer
    "admission_control_enabled": False,
}
# Non-secret values that shape the prompts or the routing; printed so a run can be compared with prod.
SHOWN = (
    "background_model", "api_backend", "extraction_coverage_broadened", "extraction_input_hardening_enabled",
    "episode_open_threads", "enumerative_density_threshold", "episode_chunk_size", "episode_chunk_overlap",
    "transcript_max_chars", "transcript_message_max_chars", "episode_summary_max_chunks",
    "episode_summary_max_tokens", "candidate_facts_stable_limit",
)
VERDICTS = ("exact", "missing", "wrong", "invented", "point_as_state", "not_found")
_DATED_RANK = ("exact", "point_as_state", "wrong", "missing")


# --------------------------------------------------------------------------- settings, transcript


def build_settings(model: str | None, env_file: str | None) -> Settings:
    base = Settings(_env_file=env_file)
    return base.model_copy(update={**FORCED, "background_model": model or base.background_model})


def build_transcript(messages: list[dict[str, str]], settings: Settings) -> str:
    """As cognitive/layer.py builds it: "User: ..." / "Assistant: ..." turns joined by a blank line."""
    cap = settings.transcript_message_max_chars
    return "\n\n".join(
        f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content'][:cap]}" for m in messages
    )


# --------------------------------------------------------------------------- fakes


class _CaptureHeart:
    """The heart surface the three routes touch; ``learn`` records instead of writing."""

    _embeddings = None  # the list route then embeds nothing

    def __init__(self, started_at: datetime) -> None:
        self.agent_id = "nous-eval-extraction-dates"
        self._started_at = started_at
        self.captured: list[FactInput] = []

    async def get_episode(self, episode_id: Any, session: Any = None) -> SimpleNamespace:
        return SimpleNamespace(started_at=self._started_at, structured_summary=None)

    async def update_episode_summary(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def find_similar_facts(self, *args: Any, **kwargs: Any) -> list:
        return []

    async def learn(self, fact_input: FactInput, **kwargs: Any) -> SimpleNamespace:
        self.captured.append(fact_input)
        return SimpleNamespace(id=uuid4())


class _CountingClient:
    """Wraps the model client: counts calls and tokens by purpose and records failures,
    which every handler swallows (a 429 would otherwise score as a missed date)."""

    supports_call_context = True

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.begin_case(None)

    def begin_case(self, case: dict | None) -> None:
        self.calls: Counter[str] = Counter()
        self.tokens: defaultdict[str, Counter[str]] = defaultdict(Counter)
        self.errors: list[str] = []
        self.cut: list[str] = []  # replies cut at max_tokens or refused: no exception, but no full answer
        if isinstance(self.inner, ScriptedClient):
            self.inner.case = case

    async def call(self, payload: dict[str, Any], *, call_context: Any = None) -> Any:
        purpose = call_context.purpose if call_context is not None else "unlabelled"
        self.calls[purpose] += 1
        kwargs = context_kwargs(self.inner, call_context) if call_context is not None else {}
        try:
            response = await self.inner.call(payload, **kwargs)
        except Exception as e:
            if not _rejects_forced_tool_choice(e):  # that one is retried without forcing, by design
                self.errors.append(f"{purpose}: {type(e).__name__}: {str(e)[:200]}")
            raise
        if getattr(response, "stop_reason", None) in ("max_tokens", "refusal"):
            self.cut.append(f"{purpose}: {response.stop_reason}")
        for key, value in (getattr(response, "usage", None) or {}).items():
            if isinstance(value, int) and not isinstance(value, bool):
                self.tokens[purpose][key] += value
        return response


class ScriptedClient:
    """--dry-run model: answers from the case's gold, in each route's real output shape.
    The summarizer offers all gold as candidates when any item is dated; else none, so the
    fallback runs and returns the gold undated (its prompt has no date fields); the list route returns all."""

    supports_call_context = True

    def __init__(self) -> None:
        self.case: dict | None = None
        self.prompts: list[tuple[str, str]] = []

    async def call(self, payload: dict[str, Any], *, call_context: Any = None) -> ApiResponse:
        purpose = call_context.purpose if call_context is not None else "unlabelled"
        self.prompts.append((purpose, payload["messages"][0]["content"][0]["text"]))
        gold = self.case["gold"] if self.case else []
        usage = {"input_tokens": 0, "output_tokens": 0}

        def fact(g: dict) -> dict:
            dates = {k: g[k] for k in ("event_date", "valid_from", "valid_to") if g.get(k)}
            return {"subject": "eval", "content": f"Eval fact about {g['match']}.", "category": "technical", **dates}

        if purpose == "enumerative_extractor":
            facts = [{**fact(g), "subject_key": "eval", "attribute_key": "fact", "entities": []} for g in gold]
            block = {"type": "tool_use", "id": "stub", "name": payload["tools"][0]["name"], "input": {"facts": facts}}
            return ApiResponse(content=[block], stop_reason="tool_use", usage=usage)
        if purpose == "episode_summarizer":
            body: Any = {
                "title": "stub", "summary": "Scripted summary.", "key_points": [g["match"] for g in gold],
                "candidate_facts": [fact(g) for g in gold] if any(g["kind"] != "undated" for g in gold) else [],
            }
        else:  # fact_extractor
            body = [{**fact(g), "confidence": 0.9} for g in gold]
        return ApiResponse(content=[{"type": "text", "text": json.dumps(body)}], stop_reason="end_turn", usage=usage)


# --------------------------------------------------------------------------- one case


def _fact_row(fi: FactInput) -> dict[str, Any]:
    iso = lambda v: v.isoformat() if v is not None else None  # noqa: E731
    return {
        "route": ROUTES.get(fi.source or "", fi.source), "source": fi.source, "content": fi.content,
        "subject": fi.subject, "category": fi.category, "subject_key": fi.subject_key,
        "attribute_key": fi.attribute_key, "event_date": iso(fi.event_date), "valid_from": iso(fi.valid_from),
        "valid_to": iso(fi.valid_to), "mentioned_at": iso(fi.mentioned_at),
    }


async def run_case(case: dict, settings: Settings, client: _CountingClient) -> dict[str, Any]:
    client.begin_case(case)
    started_at = datetime.fromisoformat(case["episode_started_at"])
    heart = _CaptureHeart(started_at)
    episode_id = uuid4()
    transcript = build_transcript(case["messages"], settings)
    # Fresh handlers per case: FactExtractor caches its list extractor, and with it the heart.
    summarizer = EpisodeSummarizer(heart=heart, brain=None, settings=settings, bus=None, llm_client=client)
    extractor = FactExtractor(heart=heart, settings=settings, bus=None, llm_client=client)
    status = "ok"
    summary = await summarizer.summarize_episode(episode_id=episode_id, transcript=transcript)
    if summary is None:
        # prod emits no episode_summarized, so no route runs
        status = "too_short" if len(transcript) < 50 else "summary_failed"
    else:
        try:  # what FactExtractor.handle passes from the episode_summarized event
            await extractor.extract_and_store(
                summary=summary, episode_id=str(episode_id), transcript=transcript,
                candidate_facts=summary.get("candidate_facts", []), session_id=None,
            )
        except Exception as e:
            client.errors.append(f"extract_and_store: {type(e).__name__}: {str(e)[:200]}")
    if client.errors:
        status = "errored"
    facts = [_fact_row(fi) for fi in heart.captured]
    return {
        "case_id": case["id"], "route_hint": case.get("route_hint"), "category": case.get("category"),
        "negative": bool(case.get("negative")), "status": status,
        "list_gate": is_enumerable(transcript, settings.enumerative_density_threshold),
        "list_admitted": client.calls["enumerative_extractor"] > 0,
        "fallback_ran": client.calls["fact_extractor"] > 0,
        "calls": dict(client.calls), "tokens": {p: dict(c) for p, c in client.tokens.items()},
        "errors": list(client.errors), "cut_replies": list(client.cut), "facts": facts,
        "gold": score_case(case["gold"], facts),
    }


# --------------------------------------------------------------------------- scoring


def _dates(d: dict) -> tuple:
    """(valid_from, valid_to, event_date) after FactInput's own normalisation, so a point
    event reads the same whether written as event_date alone or as a one-day interval."""
    fi = FactInput(content="_", **{k: d.get(k) for k in ("event_date", "valid_from", "valid_to")})
    return fi.valid_from, fi.valid_to, fi.event_date


def fact_verdict(gold: dict, fact: dict) -> str:
    """One stored fact against one gold item. ``mentioned_at`` is never a date here."""
    g, s = _dates(gold), _dates(fact)
    undated = gold["kind"] == "undated" or not any(g)
    if not any(s):
        return "exact" if undated else "missing"
    if undated:
        return "invented"
    if s == g:
        return "exact"
    if gold["kind"] == "point_event" and s[0] is not None and s[1] is None and s[2] is None:
        return "point_as_state"
    return "wrong"


def gold_verdict(gold: dict, facts: list[dict]) -> str:
    """Over the facts that mention it: an invented date on any of them wins (target zero);
    otherwise the best one (a second, vaguer fact beside an exact one is no miss)."""
    verdicts = [fact_verdict(gold, f) for f in facts]
    if not verdicts:
        return "not_found"
    if "invented" in verdicts:
        return "invented"
    return min(verdicts, key=_DATED_RANK.index)


def _mentions(gold: dict, fact: dict) -> bool:
    return gold["match"].lower() in (fact["content"] or "").lower()


def score_case(gold_items: list[dict], facts: list[dict]) -> list[dict[str, Any]]:
    """A fact naming two gold items ("moved from Oslo to Riga effective May 12") carries
    the dates of one of them: for the other it counts as dateless (row flagged ``shared``)."""
    rows = []
    for g in gold_items:
        by_route: defaultdict[str, list[dict]] = defaultdict(list)
        shared = False
        for f in filter(lambda f: _mentions(g, f), facts):
            fd = _dates(f)
            # the move itself may be stored as a one-day event on the new state's start: same start day counts
            if any(fd) and fd != _dates(g) and any(
                h is not g and _mentions(h, f) and (fd[0] or fd[2]) == (_dates(h)[0] or _dates(h)[2])
                for h in gold_items
            ):
                f, shared = {**f, "event_date": None, "valid_from": None, "valid_to": None}, True
            by_route[f["route"]].append(f)
        matched = [f for fs in by_route.values() for f in fs]
        rows.append({
            "match": g["match"], "kind": g["kind"], "verdict": gold_verdict(g, matched), "shared": shared,
            "routes": {r: gold_verdict(g, fs) for r, fs in sorted(by_route.items())},
        })
    return rows


# --------------------------------------------------------------------------- report


def _table(title: str, groups: dict[str, Counter]) -> list[str]:
    lines = [f"### {title}", "", "| group | n | " + " | ".join(VERDICTS) + " |",
             "|---|---:|" + "---:|" * len(VERDICTS)]
    for name in sorted(groups):
        c = groups[name]
        lines.append(f"| {name} | {sum(c.values())} | " + " | ".join(str(c[v]) for v in VERDICTS) + " |")
    return lines + [""]


def render_report(results: list[dict], settings: Settings, dry_run: bool) -> str:
    scored = [r for r in results if r["status"] != "errored"]
    by_route: defaultdict[str, Counter] = defaultdict(Counter)
    by_category: defaultdict[str, Counter] = defaultdict(Counter)
    by_polarity: defaultdict[str, Counter] = defaultdict(Counter)
    for r in scored:
        for g in r["gold"]:
            by_category[r["category"] or "?"][g["verdict"]] += 1
            by_polarity["negative" if r["negative"] else "positive"][g["verdict"]] += 1
            for route, v in (g["routes"] or {f"(none, {r['route_hint']} hint)": "not_found"}).items():
                by_route[route][v] += 1
    calls: Counter[str] = Counter()
    tokens: defaultdict[str, Counter] = defaultdict(Counter)
    for r in results:
        calls.update(r["calls"])
        for p, c in r["tokens"].items():
            tokens[p].update(c)
    errored = [r for r in results if r["status"] == "errored"]
    lines = [
        "# Extraction dates eval (Tier 1)", "",
        f"_Generated {datetime.now():%Y-%m-%d %H:%M}, {'DRY RUN (scripted model)' if dry_run else 'live model'}_", "",
        f"- cases: {len(results)}, scored: {len(scored)}, errored (excluded): {len(errored)}, "
        f"no summary, so no route ran: too short {sum(r['status'] == 'too_short' for r in results)}, "
        f"summary failed {sum(r['status'] == 'summary_failed' for r in results)}",
        f"- replies cut at max_tokens or refused: {sum(len(r['cut_replies']) for r in results)}"
        + "".join(f"; {r['case_id']} {', '.join(r['cut_replies'])}" for r in results if r["cut_replies"]),
        f"- list route admitted: {sum(r['list_admitted'] for r in results)} "
        f"(list-hinted cases: {sum(r['route_hint'] == 'list' for r in results)}, "
        f"list-hinted but gate closed: {sum(r['route_hint'] == 'list' and not r['list_gate'] for r in results)}, "
        f"prose-hinted but gate open: {sum(r['route_hint'] == 'prose' and r['list_gate'] for r in results)})",
        f"- fallback ran: {sum(r['fallback_ran'] for r in results)}",
        "- verdicts: per gold item over the facts whose content contains `match`; an undated item is "
        "`invented` if ANY matched fact has a date (`exact` there means correctly no date), except a date "
        "that belongs to another gold item the same fact names (row marked shared); `mentioned_at` is never "
        "a date.", "",
    ]
    if errored:
        lines += ["## ERRORED CASES (model or handler failure, excluded from the tables)", ""]
        lines += [f"- {r['case_id']}: {'; '.join(r['errors'])}" for r in errored] + [""]
    lines += ["## Verdicts", ""]
    lines += _table("By route (a gold item counts once per route that stored it)", by_route)
    lines += _table("By category", by_category)
    lines += _table("Positives vs negatives", by_polarity)
    lines += ["## Model calls", "", "| purpose | calls | " + " | ".join(
        ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) + " |",
        "|---|---:|---:|---:|---:|---:|"]
    for p in sorted(calls):
        t = tokens[p]
        lines.append(f"| {p} | {calls[p]} | {t['input_tokens']} | {t['output_tokens']} | "
                     f"{t['cache_read_input_tokens']} | {t['cache_creation_input_tokens']} |")
    lines += [f"| total | {sum(calls.values())} | | | | |", "", "## Settings (forced + prompt-shaping)", ""]
    lines += [f"- {k} = {getattr(settings, k)}" for k in (*FORCED, *SHOWN)]
    lines += ["", "## Per gold item", "", "| case | route_hint | category | neg | match | kind | verdict | by route |",
              "|---|---|---|---|---|---|---|---|"]
    for r in results:
        for g in r["gold"]:
            routes = ", ".join(f"{k}:{v}" for k, v in g["routes"].items()) or "-"
            lines.append(f"| {r['case_id']} | {r['route_hint']} | {r['category']} | {r['negative']} | "
                         f"{g['match']} | {g['kind']} | {g['verdict']}{' (shared)' if g['shared'] else ''}"
                         f"{' (errored)' if r['status'] == 'errored' else ''}"
                         f" | {routes} |")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- CLI


async def run(cases: list[dict], settings: Settings, client: _CountingClient) -> list[dict]:
    return [await run_case(c, settings, client) for c in cases]


async def _main_async(args: argparse.Namespace) -> int:
    if not args.dry_run and not Path(args.env_file).is_file():
        # Settings ignores a missing env file and would run on defaults without credentials.
        sys.stderr.write(f"--env-file {args.env_file} not found; a live run needs the deployment's env file.\n")
        return 2
    settings = build_settings(args.model, args.env_file)
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
    if args.limit:
        cases = cases[: args.limit]
    inner: Any = ScriptedClient() if args.dry_run else create_client(settings)
    if not args.dry_run:
        await inner.start()
    try:
        results = await run(cases, settings, _CountingClient(inner))
    finally:
        if not args.dry_run:
            await inner.close()
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            for r in results:
                fh.write(json.dumps(r) + "\n")
    report = render_report(results, settings, args.dry_run)
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(report, encoding="utf-8", newline="\n")
    sys.stdout.write(report)
    return 1 if any(r["status"] == "errored" for r in results) else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m nous_eval.handlers.extraction_dates")
    p.add_argument("--cases", default=str(_DEFAULT_CASES), help=f"Labeled cases JSON (default {_DEFAULT_CASES}).")
    p.add_argument("--model", default=None, help="Model for every route (default: Settings.background_model).")
    p.add_argument("--dry-run", action="store_true", help="Scripted model built from the gold; no API calls.")
    p.add_argument("--limit", type=int, default=0, help="Run only the first N cases.")
    p.add_argument("--out", default=None, help="JSONL: captured FactInputs, calls and verdicts per case.")
    p.add_argument("--report", default=None, help="Markdown report path (always printed to stdout too).")
    p.add_argument("--env-file", default=".env", help="Settings env file (default .env in the working directory).")
    p.add_argument("--log-level", default="WARNING")
    args = p.parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
