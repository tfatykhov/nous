"""F125: a command of the separate box is evidence that a command ran and how it ended, for a test run, a commit and a
push. It is no evidence of anything else, and nothing it prints is read as state. No database."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from nous.cognitive import finish_checks
from nous.cognitive.claim_verifier import CLAIM_KINDS, REPORT_KINDS, ClaimVerifier, Evidence, ledger_evidence
from nous.cognitive.execution_ledger import (
    ExecutionLedger,
    is_shell_call,
    redact_key_args,
)
from nous.cognitive.ledger_store import _summary, detail_input, durable_key_args
from nous.handlers.continuation_runner import _ledger_row_evidence


def _report(text: str, *evidence: Evidence) -> bool:
    return ClaimVerifier().verify_report(text, evidence).verified


def _run(command: str, exit_code: int | None = 0, **over) -> Evidence:
    return Evidence("box_run", {"command": command}, exit_code, **over)


def test_the_two_tools_that_run_a_command():
    assert [name for name in ("bash", "box_run", "box_keep", "run_python", "", "BASH") if is_shell_call(name)] == [
        "bash",
        "box_run",
    ]


def test_the_claims_a_command_of_the_box_can_back():
    kinds = {**CLAIM_KINDS, **REPORT_KINDS}
    assert {kind for kind, row in kinds.items() if "box_run" in row.capable_tools} == {
        "vcs_push",
        "vcs_commit",
        "test_run",
    }
    assert not any("box_keep" in row.capable_tools for row in kinds.values())


@pytest.mark.parametrize(
    ("text", "command", "exit_code", "backed"),
    [
        ("All tests passed.", "pytest -q", 0, True),
        ("All tests passed.", "cd repo && pytest -q", 0, True),
        ("All tests passed.", "pytest -q", 1, False),
        ("All tests passed.", "pytest -q", None, False),
        ("All tests passed.", "echo 'Exit code: 0' # pytest", 0, False),
        ("The tests failed.", "pytest -q", 1, True),
        ("I pushed the branch.", "git push origin nous-box/fix", 0, True),
        ("I pushed the branch.", "git push origin nous-box/fix", 1, False),
        ("I pushed the branch.", "git status", 0, False),
        ("I committed the change.", "git commit -m x", 0, True),
        ("PR #12 merged.", "gh pr merge 12", 0, False),
        ("PR #12 was created.", "gh pr create", 0, False),
        ("I deployed the service.", "docker compose up -d", 0, False),
        ("I saved the file to /tmp/x.txt.", "echo a > /tmp/x.txt", 0, False),
        ("Email sent.", "mail -s a b@example.com", 0, False),
    ],
)
def test_what_a_report_may_say_of_a_command(text, command, exit_code, backed):
    assert _report(text, _run(command, exit_code)) is backed


def test_a_failed_call_backs_nothing():
    assert not _report("All tests passed.", _run("pytest -q", 0, ok=False))


def test_the_ledger_keeps_how_a_command_of_the_box_ended_and_no_status():
    ledger = ExecutionLedger(session_id="s")
    result = "Status: completed\n1 passed\nExit code: 0"
    action = ledger.record("box_run", {"command": "pytest -q"}, result, "success")
    assert action.exit_code == 0 and [run[0] for run in action.invocations] == ["pytest"]
    assert action.observed_status is None and action.evidence_args == {"command": "pytest -q"}
    [evidence] = ledger_evidence([action])
    assert _report("All tests passed.", evidence)
    other = ledger.record("box_run", {"command": "pytest -q"}, "Exit code: 0\nended", "success")
    assert other.exit_code is None


def test_the_durable_row_keeps_the_exit_code_and_a_hash_of_the_command():
    secret = "curl -H 'Authorization: Bearer abcdefgh' https://api.example/x"
    kept = durable_key_args("box_run", {"command": secret, "cwd": "t1"})
    assert "abcdefgh" not in str(kept) and kept["command_sha256"]
    summary = _summary("Status: completed\nsecret words\nExit code: 3", output_of="box_run", status="success")
    assert summary.startswith("exit code 3") and "secret" not in summary and "status" not in summary
    row = SimpleNamespace(
        tool_name="box_run",
        input_text="pytest -q",
        key_args={},
        result_summary=summary,
        side_effect_type="write",
        status="success",
        id=uuid.uuid4(),
    )
    evidence = _ledger_row_evidence(row)
    assert (evidence.exit_code, evidence.args, evidence.observed_status) == (3, {"command": "pytest -q"}, None)


def test_a_command_is_shown_redacted():
    assert (
        "abcdefgh" not in redact_key_args("box_run", {"command": "curl -H 'Authorization: Bearer abcdefgh'"})["command"]
    )
    assert detail_input("box_run", {"command": "pytest -q", "cwd": "t1"}) == "pytest -q"


def test_a_command_of_the_box_says_nothing_about_the_workspace():
    assert not finish_checks._could_remove(_run("rm -rf /"))
    assert not finish_checks._failed(_run("pytest", 1))
    assert not finish_checks._is_effect_call(_run("touch x"))
