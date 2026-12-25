"""The heartbeat's messages to the owner in plain sentences: fixed words, no model call.

Only the message is reworded. ``Finding.summary`` stays as the check wrote it: its fingerprint is computed from it.
"""

from __future__ import annotations

import textwrap

from nous.heart.owner_updates import plain
from nous.heartbeat.schemas import Finding

TITLE_CHARS = 80  # what owner_updates.title_of keeps

# Every metric of DriftDetector.THRESHOLDS: kind, name, and the name once the explained part is taken out (RESIDUALIZE).
# "level" is a number now, "share" a rate from 0 to 1, "change" a signed difference to the last check.
METRICS: dict[str, tuple[str, str, str | None]] = {
    "fact_count_delta": ("change", "facts", "Clean-up aside, "),
    "admission_rate": ("share", "New facts accepted", None),
    "active_censor_count": ("level", "Active censors", None),
    "active_censor_delta": ("change", "active censors", None),
    "handler_error_rate": ("share", "Internal steps that failed", None),
    "handler_error_count": ("level", "Internal errors", None),
    "events_dropped": ("level", "Lost internal events", None),
    "facts_pruned": ("level", "Facts retired since the last check", "Facts retired outside sleep clean-up"),
    "sleep_prune_count": ("level", "Facts retired by sleep clean-up", None),
    "findings_created": ("level", "New findings", None),
    "episodes_compacted": ("level", "Conversations condensed", None),
    "contradictions_resolved": ("level", "Contradictions resolved", None),
}

CHECKS = {
    "health": "Memory upkeep",
    "self_initiated": "Open promises and deadlines",
    "email": "Email",
    "drive": "Google Drive",
    "behavior_drift": "Unusual changes in Nous",
    "process_fault_detector": "Nightly sleep jobs",
    "retrieval_canary": "Memory search",
    "memory_write_health": "Memory writes",
    "work_queue": "Work queue",
}


def check_label(name: str) -> str:
    """The plain name of a check. The agent's own checks keep their name, without underscores."""
    label = " ".join(name.replace("_", " ").replace("-", " ").split())
    return CHECKS.get(name) or label[:1].upper() + label[1:]


def shorten(text: str, limit: int = TITLE_CHARS) -> str:
    """One line of at most ``limit`` characters, cut after a word where there is one."""
    text = plain(text)
    short = textwrap.shorten(text, limit, placeholder="…")
    return short if short != "…" else text[: limit - 1] + "…"


def _numbers(now: float, usual: float) -> tuple[str, str]:
    """Both rounded alike, with as many decimals as it takes to tell them apart (at most three)."""
    texts = ("", "")
    for digits in range(0 if max(abs(now), abs(usual)) >= 10 else 1, 4):
        texts = tuple(f"{n:,.{digits}f}" for n in (now, usual))
        texts = tuple(t.rstrip("0").rstrip(".") if "." in t else t for t in texts)
        if texts[0] != texts[1]:
            break
    return texts


def _is_drift(finding: Finding) -> bool:
    return finding.source == "drift" and finding.raw_data.get("metric") in METRICS


def failed_follow_up(name: str) -> str:
    return f"The follow-up for {check_label(name)} failed twice. Please check it."


def stuck_workflows(seconds: float) -> tuple[str, str]:
    """Title and text when the job that moves all workflows on does not return. The log has the details."""
    minutes = max(1, round(seconds / 60))
    return "Workflows are stuck", (
        f"Workflows are stuck: none has moved on for {minutes} {'minute' if minutes == 1 else 'minutes'}. "
        "If they do not go on by themselves, restart Nous. The details are in its log."
    )


def sentence(finding: Finding) -> str:
    """What happened, the number now and the usual one. Other checks already write a sentence: their summary."""
    if finding.source.startswith("dynamic-callback:"):
        return failed_follow_up(finding.check_name or finding.source.removeprefix("dynamic-callback:"))
    if not _is_drift(finding):
        return finding.summary
    data = finding.raw_data
    kind, name, unexplained = METRICS[data["metric"]]
    now, usual = data["current"], data["mean"]
    if kind == "change":
        more, usual_more = ("fewer" if n < 0 else "more" for n in (now, usual))
        # Told apart with their signs, shown without them.
        now_text, usual_text = (t.lstrip("-") for t in _numbers(now, usual))
        usually = "none" if usual_text == "0" else f"about {usual_text} {usual_more}"
        lead = unexplained if data.get("residualized_by") else ""
        name = name.removesuffix("s") if now_text == "1" else name
        return f"{lead}{now_text} {more} {name} since the last check, usually {usually}"
    if data.get("residualized_by") and unexplained:
        name = unexplained
    unit = ""
    if kind == "share":
        now, usual, unit = now * 100, usual * 100, "%"
    now_text, usual_text = _numbers(now, usual)
    about = "" if usual_text == "0" else "about "
    return f"{name} {'rose' if now > usual else 'fell'} to {now_text}{unit}, usually {about}{usual_text}{unit}"


def _one_per_event(findings: list[Finding]) -> list[Finding]:
    """The most important first: other checks in their order, then drift by how unusual it is. A count and its own
    change that moved the same way are one event, told by the count."""
    others = [f for f in findings if not _is_drift(f)]
    drift = [f for f in findings if _is_drift(f)]
    # No z-score: the number had never moved before.
    drift.sort(
        key=lambda f: float("inf") if f.raw_data["z_score"] is None else abs(f.raw_data["z_score"]), reverse=True
    )
    events: dict[tuple[str, bool], Finding] = {}
    for f in drift:
        metric = f.raw_data["metric"]
        key = (metric.removesuffix("_delta").removesuffix("_count"), f.raw_data["current"] > f.raw_data["mean"])
        if key not in events or metric.endswith("_count"):
            events[key] = f
    return others + list(events.values())


def _with_original(text: str, header: str, findings: list[Finding], lines: list[str]) -> str:
    """Keep the original drift measurements below the explanation, without internal callback instructions."""
    reworded = [line for f, line in zip(findings, lines, strict=True) if _is_drift(f)]
    return "\n".join([text, "", "Original message", header, *reworded]) if reworded else text


def urgent_message(findings: list[Finding]) -> tuple[str, str]:
    """Title and text for the urgent findings of one tick (at least one)."""
    events = _one_per_event(findings)
    more = f" (and {len(events) - 1} more)" if len(events) > 1 else ""
    title = shorten(sentence(events[0]), TITLE_CHARS - len(more)) + more
    lines = [
        sentence(f) if sentence(f) != f.summary else f"{f.summary} (check: {check_label(f.check_name or f.source)})"
        for f in events
    ]
    text = "\n".join(f"- {line}" for line in lines) if more else lines[0]
    original = [f"- [{f.source}] {f.summary}" for f in findings]
    return title, _with_original(text, "[Heartbeat] Urgent findings:", findings, original)


def open_findings_message(check_name: str, findings: list[Finding]) -> tuple[str, str]:
    """Title and text for a check with too many open findings. Lists the first ten."""
    title = shorten(f"Too many open findings: {check_label(check_name)}")
    shown = findings[:10]
    lines = [f"{title} ({len(findings)})", *(f"- {shorten(sentence(f))}" for f in _one_per_event(shown))]
    header = f"[Heartbeat] Accumulation alert: {check_name} ({len(findings)} findings)"
    return title, _with_original("\n".join(lines), header, shown, [f"- {f.summary[:80]}" for f in shown])
