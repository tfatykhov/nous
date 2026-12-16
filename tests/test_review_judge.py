"""The adversarial review's rules (nous.goals.review_judge), with no database."""

from __future__ import annotations

import json

import pytest

from nous.goals import review_judge as j

DIGEST = "a" * 64
FROZEN = {"out/app.py": ["def add(a, b):", "    return a - b", ""], "out/README.md": ["# Adder", "Adds two numbers."]}
BUG = {"file": "out/app.py", "line": 2, "quote": "return a - b"}
GOOD = {"file": "out/README.md", "line": 2, "quote": "Adds two numbers."}


def env(role: str, exchange: int, **body) -> str:
    return f"Report text.\n{j.MARKER}\n" + json.dumps({"role": role, "exchange": exchange, "digest": DIGEST, **body})


def finding(fid: str = "F1", **cite) -> dict:
    return {"id": fid, "severity": "P1", "claim": "subtracts", **(cite or BUG)}


def run(*texts: str) -> tuple[j.State, j.Next]:
    """Each text, as the turn ``decide`` asks for, in order; the state and what comes next."""
    state, done = j.State(), []
    for text in texts:
        nxt = j.decide(state, done)
        assert nxt.kind == "run", nxt
        j.apply(state, j.parse(text, role=nxt.role, exchange=nxt.exchange, digest=DIGEST), FROZEN)
        done.append((nxt.role, nxt.exchange))
    return state, j.decide(state, done)


def test_first_pass_approve_and_immediate_agree_pass():
    _, nxt = run(
        env("reviewer", 1, verdict="approve"),
        env("critic", 1, verdicts=[{"id": "approval", "verdict": "AGREE"}]),
    )
    assert nxt.kind == "pass"


def test_agree_on_a_defect_upholds_it():
    state, nxt = run(
        env("reviewer", 1, verdict="findings", findings=[finding()]),
        env("critic", 1, verdicts=[{"id": "F1", "verdict": "AGREE"}]),
    )
    assert nxt.kind == "findings" and state.upheld == ["F1"]


def test_withdrawal_after_a_concern_needs_a_citation():
    texts = [
        env("reviewer", 1, verdict="findings", findings=[finding()]),
        env("critic", 1, verdicts=[{"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "speculative"}]),
    ]
    state, nxt = run(*texts)
    assert nxt == j.Next("run", "reviewer", 2)
    bare = env("reviewer", 2, verdict="approve", responses=[{"id": "F1", "action": "withdraw", "why": "ok"}])
    with pytest.raises(j.Malformed, match="needs a citation"):
        j.apply(state, j.parse(bare, role="reviewer", exchange=2, digest=DIGEST), FROZEN)


def test_withdrawn_after_evidence_then_approval_agreed_passes():
    _, nxt = run(
        env("reviewer", 1, verdict="findings", findings=[finding()]),
        env("critic", 1, verdicts=[{"id": "F1", "verdict": "DISAGREE_EVIDENCE", "why": "doc", "cite": GOOD}]),
        env("reviewer", 2, verdict="approve", responses=[{"id": "F1", "action": "withdraw", "why": "fair"}]),
        env("critic", 2, verdicts=[{"id": "approval", "verdict": "AGREE"}]),
    )
    assert nxt.kind == "pass"


def test_out_of_scope_drops_the_finding_and_r_must_still_approve():
    state, nxt = run(
        env("reviewer", 1, verdict="findings", findings=[finding()]),
        env("critic", 1, verdicts=[{"id": "F1", "verdict": "OUT_OF_SCOPE", "why": "not asked"}]),
    )
    assert nxt == j.Next("run", "reviewer", 2) and state.dropped == ["F1"]


@pytest.mark.parametrize(
    ("text", "match"),
    [
        (
            env("reviewer", 1, verdict="findings", findings=[finding(file="out/app.py", line=1, quote="return")]),
            "quote",
        ),
        (env("reviewer", 1, verdict="findings", findings=[finding(file="out/x.py", line=1, quote="x")]), "not a file"),
        (env("reviewer", 1, verdict="findings", findings=[finding(file="out/app.py", line=9, quote="x")]), "3 lines"),
        (env("reviewer", 1, verdict="approve", findings=[finding()]), "approve means"),
        (env("reviewer", 1, verdict="findings", findings=[finding(), finding()]), "twice"),
    ],
)
def test_a_first_review_untrue_to_the_frozen_work_is_malformed(text, match):
    with pytest.raises(j.Malformed, match=match):
        j.apply(j.State(), j.parse(text, role="reviewer", exchange=1, digest=DIGEST), FROZEN)


def test_a_new_finding_in_a_response_and_a_wrong_id_are_malformed():
    state, _ = run(
        env("reviewer", 1, verdict="findings", findings=[finding()]),
        env("critic", 1, verdicts=[{"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "why?"}]),
    )
    added = env("reviewer", 2, verdict="findings", findings=[finding("F2")], responses=[])
    with pytest.raises(j.Malformed, match="may add findings only after"):
        j.apply(state, j.parse(added, role="reviewer", exchange=2, digest=DIGEST), FROZEN)
    wrong = env(
        "reviewer", 2, verdict="findings", responses=[{"id": "F9", "action": "maintain", "why": "x", "cite": BUG}]
    )
    with pytest.raises(j.Malformed, match="exactly F1"):
        j.apply(state, j.parse(wrong, role="reviewer", exchange=2, digest=DIGEST), FROZEN)
    critic_extra = env("critic", 1, verdicts=[{"id": "F2", "verdict": "AGREE"}])
    with pytest.raises(j.Malformed, match="exactly"):
        j.apply(j.State(to_audit=["F1"]), j.parse(critic_extra, role="critic", exchange=1, digest=DIGEST), FROZEN)


def test_the_cap_at_exchange_three_is_unresolved():
    concern = [{"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "doubt"}]
    keep = [{"id": "F1", "action": "maintain", "why": "see", "cite": BUG}]
    _, nxt = run(
        env("reviewer", 1, verdict="findings", findings=[finding()]),
        env("critic", 1, verdicts=concern),
        env("reviewer", 2, verdict="findings", responses=keep),
        env("critic", 2, verdicts=concern),
        env("reviewer", 3, verdict="findings", responses=keep),
        env("critic", 3, verdicts=concern),
    )
    assert nxt.kind == "unresolved"


DISPUTED = (
    env("reviewer", 1, verdict="approve"),
    env("critic", 1, verdicts=[{"id": "approval", "verdict": "DISAGREE_EVIDENCE", "why": "it subtracts", "cite": BUG}]),
)
WITHDRAW = {"id": "approval", "action": "withdraw", "why": "the critic is right"}


def test_a_disputed_approval_goes_back_to_r_who_may_raise_findings_c_then_judges():
    _, nxt = run(*DISPUTED)
    assert nxt == j.Next("run", "reviewer", 2)
    state, nxt = run(*DISPUTED, env("reviewer", 2, verdict="findings", findings=[finding()], responses=[WITHDRAW]))
    assert nxt == j.Next("run", "critic", 2) and state.to_audit == ["F1"]
    state, nxt = run(
        *DISPUTED,
        env("reviewer", 2, verdict="findings", findings=[finding()], responses=[WITHDRAW]),
        env("critic", 2, verdicts=[{"id": "F1", "verdict": "AGREE"}]),
    )
    assert nxt.kind == "findings" and state.upheld == ["F1"]


def test_a_disputed_approval_kept_with_a_citation_is_judged_again_and_passes_only_on_agree():
    keep = {"id": "approval", "action": "maintain", "why": "the README says so", "cite": GOOD}
    state, nxt = run(*DISPUTED, env("reviewer", 2, verdict="approve", responses=[keep]))
    assert nxt == j.Next("run", "critic", 2) and state.to_audit == ["approval"]
    _, nxt = run(
        *DISPUTED,
        env("reviewer", 2, verdict="approve", responses=[keep]),
        env("critic", 2, verdicts=[{"id": "approval", "verdict": "AGREE"}]),
    )
    assert nxt.kind == "pass"


@pytest.mark.parametrize(
    "answer",
    [
        env("reviewer", 2, verdict="findings", responses=[WITHDRAW]),  # withdrawn with nothing raised
        env("reviewer", 2, verdict="approve", responses=[{"id": "approval", "action": "maintain", "why": "no"}]),
        env(
            "reviewer",
            2,
            verdict="approve",
            findings=[finding()],
            responses=[{"id": "approval", "action": "maintain", "why": "x", "cite": GOOD}],
        ),
    ],
)
def test_what_r_may_not_answer_to_a_disputed_approval(answer):
    state, nxt = run(*DISPUTED)
    with pytest.raises(j.Malformed):
        j.apply(state, j.parse(answer, role="reviewer", exchange=2, digest=DIGEST), FROZEN)


def test_an_approval_still_disputed_after_c3_is_unresolved():
    keep = {"id": "approval", "action": "maintain", "why": "the README says so", "cite": GOOD}
    no = {"id": "approval", "verdict": "DISAGREE_CONCERN", "why": "still too quick"}
    _, nxt = run(
        *DISPUTED,
        env("reviewer", 2, verdict="approve", responses=[keep]),
        env("critic", 2, verdicts=[no]),
        env("reviewer", 3, verdict="approve", responses=[keep]),
        env("critic", 3, verdicts=[no]),
    )
    assert nxt.kind == "unresolved"


@pytest.mark.parametrize(
    "text",
    [
        "no envelope at all",
        f"{j.MARKER}\nnot json",
        f'{j.MARKER}\n{{"role": "reviewer", "role": "reviewer"}}',
        env("reviewer", 2, verdict="approve"),
        env("reviewer", 1, verdict="approve", extra=1),
        env("reviewer", 1, verdict="approve").replace(DIGEST, "b" * 64),
        env("critic", 1, verdicts=[]),
    ],
)
def test_parse_is_strict(text):
    with pytest.raises(j.Malformed):
        j.parse(text, role="reviewer", exchange=1, digest=DIGEST)


def test_parse_takes_a_fenced_block():
    text = (
        f"Done.\n{j.MARKER}\n```json\n"
        + json.dumps({"role": "reviewer", "exchange": 1, "digest": DIGEST, "verdict": "approve"})
        + "\n```"
    )
    assert j.parse(text, role="reviewer", exchange=1, digest=DIGEST).verdict == "approve"
