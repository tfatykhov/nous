"""The heartbeat's messages say in one plain sentence what happened. All numbers and names here are invented."""

from __future__ import annotations

import importlib
import pkgutil
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import nous.heartbeat
from nous.heartbeat.checks import BehaviorDriftCheck
from nous.heartbeat.dynamic import DynamicCheck
from nous.heartbeat.finding_store import FindingStore
from nous.heartbeat.plain_words import CHECKS, METRICS, check_label, open_findings_message, sentence, urgent_message
from nous.heartbeat.registry import BaseCheck, CheckRegistry
from nous.heartbeat.runner import HeartbeatRunner
from nous.heartbeat.schemas import Finding, TrackedFinding
from nous.observability.drift import Anomaly, DriftDetector


def drift(metric: str, now: float, usual: float, z: float | None = 4.0, by: str | None = None) -> Finding:
    raw = {"metric": metric, "current": now, "mean": usual, "z_score": z, "residualized_by": by, "raw_current": None}
    return Finding(
        source="drift",
        summary=f"{metric}: {now} from {usual}",
        urgency="high",
        raw_data=raw,
        check_name="behavior_drift",
    )


def other(summary: str, check: str = "email") -> Finding:
    return Finding(source=check, summary=summary, urgency="high", check_name=check)


def test_every_drift_metric_has_a_plain_name():
    assert set(METRICS) == set(DriftDetector.THRESHOLDS)
    assert {m for m, (_, _, unexplained) in METRICS.items() if unexplained} == set(DriftDetector.RESIDUALIZE)
    for metric in METRICS:
        for by in (None, "explained"):
            text = sentence(drift(metric, 1234.0, 7.25, by=by))
            assert "_" not in text and len(text) <= 80, text


def test_every_check_has_a_plain_name():
    for module in pkgutil.iter_modules(nous.heartbeat.__path__):
        importlib.import_module(f"nous.heartbeat.{module.name}")
    built_in = {
        c.name for c in BaseCheck.__subclasses__() if c.__module__.startswith("nous.") and c is not DynamicCheck
    }
    assert built_in == set(CHECKS)
    assert check_label("water_the-plants") == "Water the plants"


@pytest.mark.parametrize(
    ("finding", "expected"),
    [
        (drift("active_censor_count", 40, 90.32), "Active censors fell to 40, usually about 90"),
        (drift("active_censor_delta", -50.0, 0.01), "50 fewer active censors since the last check, usually none"),
        (drift("active_censor_delta", 1, -2.5), "1 more active censor since the last check, usually about 2.5 fewer"),
        (drift("fact_count_delta", 0, 310.4), "0 more facts since the last check, usually about 310 more"),
        (
            drift("fact_count_delta", -1250, 0, by="inactive_fact_delta"),
            "Clean-up aside, 1,250 fewer facts since the last check, usually none",
        ),
        (drift("admission_rate", 0.4, 0.92), "New facts accepted fell to 40%, usually about 92%"),
        (drift("handler_error_rate", 0.0417, 0.0), "Internal steps that failed rose to 4.2%, usually 0%"),
        (drift("handler_error_count", 4.2, 4.18), "Internal errors rose to 4.2, usually about 4.18"),
        (
            drift("facts_pruned", 75, 0, by="sleep_prune_count"),
            "Facts retired outside sleep clean-up rose to 75, usually 0",
        ),
    ],
)
def test_the_sentence_names_the_number_now_and_the_usual_one(finding, expected):
    assert sentence(finding) == expected


def test_a_count_and_its_change_are_one_finding_and_the_original_lines_stay():
    findings = [drift("active_censor_delta", -50, 0, 30), drift("active_censor_count", 40, 90, 5)]

    title, text = urgent_message(findings)

    assert title == "Active censors fell to 40, usually about 90"
    assert text == (
        "Active censors fell to 40, usually about 90\n\nOriginal message\n[Heartbeat] Urgent findings:\n"
        "- [drift] active_censor_delta: -50 from 0\n- [drift] active_censor_count: 40 from 90"
    )


def test_a_change_the_other_way_is_a_finding_of_its_own():
    title, _ = urgent_message([drift("active_censor_delta", -9, 0), drift("active_censor_count", 95, 60)])
    assert title.endswith(" (and 1 more)")


def test_several_findings_start_with_the_most_important_one():
    findings = [drift("events_dropped", 14, 0.2, 3.5), drift("facts_pruned", 300, 0, None), other("Bill is due today")]

    title, text = urgent_message(findings)
    assert title == "Bill is due today (and 2 more)"
    assert text.split("\n\n")[0].splitlines() == [
        "- Bill is due today (check: Email)",
        "- Facts retired since the last check rose to 300, usually 0",
        "- Lost internal events rose to 14, usually 0",
    ]
    assert text.count("Bill is due today") == 1  # already a sentence: not said twice
    assert urgent_message(findings[:2])[0] == "Facts retired since the last check rose to 300, usually 0 (and 1 more)"


def test_a_long_summary_is_cut_after_a_word():
    title, text = urgent_message([other("The **garden** gate " + "stays open " * 12), other("Second")])
    assert title == "The garden gate stays open stays open stays open stays open stays… (and 1 more)"
    assert "stays open " * 11 in text
    title, _ = urgent_message([other("x" * 200)])
    assert title == "x" * 79 + "…"


def test_too_many_open_findings_names_the_check():
    title, text = open_findings_message(
        "behavior_drift", [drift("active_censor_delta", -50, 0), drift("active_censor_count", 40, 90)]
    )
    assert title == "Too many open findings: Unusual changes in Nous"
    assert text == (
        "Too many open findings: Unusual changes in Nous (2)\n- Active censors fell to 40, usually about 90\n\n"
        "Original message\n[Heartbeat] Accumulation alert: behavior_drift (2 findings)\n"
        "- active_censor_delta: -50 from 0\n- active_censor_count: 40 from 90"
    )


async def test_the_drift_check_through_the_runner_keeps_summary_and_fingerprint():
    """The real check's findings: the message is plain, the finding itself is as before."""
    check = BehaviorDriftCheck(heart=MagicMock(), brain=MagicMock(), settings=SimpleNamespace())
    check._capture_snapshot = AsyncMock(return_value=object())
    check._load_baseline = AsyncMock(return_value=[object()])
    check._store_snapshot = AsyncMock()
    check._last_counts_ok = True
    check._detector = MagicMock()
    check._detector.detect.return_value = [Anomaly("events_dropped", 14.0, 0.2, 0.5, 27.6, "up", "alert")]
    registry = CheckRegistry()
    registry.register(check)
    store = FindingStore()
    store._startup_time -= timedelta(seconds=600)
    settings = MagicMock(heartbeat_daily_token_budget=50_000)
    runner = HeartbeatRunner(settings, registry, AsyncMock(), AsyncMock(), MagicMock(), None, None, store)
    runner._send_telegram = AsyncMock()
    runner._cognitive_triage = AsyncMock()

    (finding,) = await runner._tick()

    raw = "events_dropped: 14.0 (up from 0.2 +/- 0.5)"
    assert finding.summary == raw
    assert store.get_tracked(finding.fingerprint()) is not None
    runner._send_telegram.assert_awaited_once_with(
        "Lost internal events rose to 14, usually 0\n\nOriginal message\n"
        f"[Heartbeat] Urgent findings:\n- [drift] {raw}",
        title="Lost internal events rose to 14, usually 0",
    )


async def test_daily_digest_explains_changes_and_repeats_without_changing_the_finding():
    finding = drift("handler_error_rate", 0.125, 0.04)
    fingerprint = finding.fingerprint()
    items = [
        TrackedFinding(finding, fingerprint, first_seen=datetime.now(UTC) - timedelta(hours=10), seen_count=3),
        *(TrackedFinding(other(f"Gate {i} is open", "garden_gate"), str(i)) for i in range(6)),
    ]
    store = MagicMock()
    store.get_digest_items.return_value = items
    runner = HeartbeatRunner(MagicMock(), CheckRegistry(), AsyncMock(), AsyncMock(), MagicMock(), None, None, store)
    runner._send_telegram = AsyncMock()

    await runner._daily_digest()

    text = runner._send_telegram.await_args.args[0]
    assert "Unusual changes in Nous (1)" in text
    assert "Internal steps that failed rose to 12%, usually about 4%" in text
    assert "High priority" in text and "Seen 3 times" in text and "Due for review soon" in text
    assert "Garden gate (6)" in text and "Gate 4 is open" in text and "Gate 5" not in text
    assert "1 more" in text
    assert "_" not in text and "⬆" not in text and "[Heartbeat]" not in text
    assert finding.fingerprint() == fingerprint


def test_failed_follow_up_stays_plain_in_later_alerts():
    finding = Finding(
        source="dynamic-callback:garden_gate",
        check_name="garden_gate",
        summary="on_complete callback failed after 2 attempts for check 'garden_gate'",
    )
    before = finding.fingerprint()
    for title, text in (urgent_message([finding]), open_findings_message("garden_gate", [finding])):
        assert "Garden gate" in title and "Garden gate" in text
        assert "failed twice" in text
        assert "callback" not in text and "_" not in text
    assert finding.fingerprint() == before
