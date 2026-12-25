"""Long text checks should cost about as much per character at both sizes."""

from time import thread_time
from timeit import Timer
from types import SimpleNamespace

import pytest

from nous.cognitive.ledger_store import redact_output, secret_matches
from nous.observability.tool_calls import ToolCallRecord, ToolCallRecorder
from nous.security.secrets import scan_secrets


def _cost(check, part, length):
    text = (part * (length // len(part) + 1))[:length]
    # Measure a batch because the Windows thread clock can round one call to zero.
    calls, elapsed = Timer(lambda: check(text), timer=thread_time).autorange()
    return elapsed / calls


@pytest.mark.parametrize("part", ["ab.", "eyJ-"])
def test_scan_time_tracks_length(part):
    assert _cost(scan_secrets, part, 16_000) < 10 * _cost(scan_secrets, part, 4_000)


@pytest.mark.parametrize("part", ["X", "://u:", "mysql ", "eyJ-", "token:"])
def test_redaction_time_tracks_length(part):
    assert _cost(redact_output, part, 16_000) < 10 * _cost(redact_output, part, 4_000)


def test_recorder_time_tracks_length_within_the_full_result_limit():
    settings = SimpleNamespace(tool_input_max_chars=2000, tool_result_preview_chars=1000, tool_reason_max_chars=256)
    writer = SimpleNamespace(submit=lambda *args, **kwargs: True)
    recorder = ToolCallRecorder(writer, None, "test", settings)

    def record(text):
        recorder.record(ToolCallRecord(0, "work", "read", "read", "ok", result_preview=text))

    assert _cost(record, "X", 16_000) < 10 * _cost(record, "X", 4_000)
    assert recorder.stats.dropped_error == 0


def test_independent_starts_and_overlapping_prefixes():
    key = "eyJ" + "a" * 10
    token = ".".join((key, key, "z" * 8))
    for text in ("bad.scheme " + "z://u:" + "abc@host", "bad." + token, key + "." + token, "eyJ-" + token):
        assert scan_secrets(text)
    assert not scan_secrets("word" + token)
    assert not scan_secrets("3word://u:" + "abc@host")
    assert scan_secrets("3word.x://u:" + "abc@host")
    assert redact_output("eyJ-" + token) == "[REDACTED_JWT]"
    second = " y://u:" + "q@z"
    assert redact_output("x://u:" + "a@b@host" + second) == "x://[REDACTED]@host y://[REDACTED]@z"
    assert redact_output("x://u:part" + second) == "x://u:part y://[REDACTED]@z"
    assert redact_output("aAA=" + "1 X=2") == "a[REDACTED_ENV] X=2"
    text = "mysql quiet; mysql mysql -p" + "a mysql -p" + "b"
    assert redact_output(text) == "mysql quiet; mysql mysql -p[REDACTED] mysql -p[REDACTED]"
    assert [(m.span(), m.groups()) for m in secret_matches(text)] == [
        ((13, 28), ("mysql mysql -p",)),
        ((29, 38), ("mysql -p",)),
    ]


@pytest.mark.parametrize("label", ["token: ", "Token :", "token':", 'token": ', "token:"])
def test_numbered_value_after_repeated_labels(label):
    prefix = "token:" * 12 + label
    assert redact_output(prefix + "'a1'") == prefix + "[REDACTED]"
    assert redact_output(prefix + "'none'") == prefix + "'none'"
