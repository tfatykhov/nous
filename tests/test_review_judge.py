"""The adversarial review's rules (nous.goals.review_judge), with no database."""

from __future__ import annotations

import json

import pytest

from nous.goals import review_judge as j
from nous.goals import review_runs
from nous.storage.models import GoalReview

DIGEST = "a" * 64
FROZEN = {
    "out/app.py": ["def add(a, b):", "    return a - b", ""],
    "out/README.md": ["# Adder", "Adds two numbers."],
    "out/two.py": ["a = 1", "", "b = 2"],
    "INTENT": ["Title: Adder", "Done when:", "add returns the sum of two numbers"],
}
BUG = {"file": "out/app.py", "line": 2, "quote": "return a - b"}
GOOD = {"file": "out/README.md", "line": 2, "quote": "Adds two numbers."}
SCOPE = {"file": "INTENT", "line": 3, "quote": "add returns the sum of two numbers"}
MADE_UP = {"file": "out/app.py", "line": 1, "quote": "def multiply(a, b):"}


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
        env("critic", 1, verdicts=[{"id": "F1", "verdict": "OUT_OF_SCOPE", "why": "not asked", "cite": SCOPE}]),
    )
    assert nxt == j.Next("run", "reviewer", 2) and state.dropped == ["F1"]


@pytest.mark.parametrize(
    ("verdict", "match"),
    [
        ({"id": "F1", "verdict": "OUT_OF_SCOPE", "why": "not asked"}, "needs a citation"),  # an ungrounded dismissal
        ({"id": "F1", "verdict": "OUT_OF_SCOPE", "why": "not asked", "cite": GOOD}, "cites INTENT"),
        ({"id": "F1", "verdict": "OUT_OF_SCOPE", "why": "not asked", "cite": {**SCOPE, "file": "nope"}}, "is not one"),
        ({"id": "F1", "verdict": "AGREE", "cite": MADE_UP}, "AGREE on F1: an invalid"),  # made up, though not needed
        ({"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "doubt", "cite": GOOD}, "has no citation"),
    ],
)
def test_every_citation_the_critic_gives_is_checked(verdict, match):
    state, _ = run(env("reviewer", 1, verdict="findings", findings=[finding()]))
    with pytest.raises(j.Malformed, match=match):
        j.apply(state, j.parse(env("critic", 1, verdicts=[verdict]), role="critic", exchange=1, digest=DIGEST), FROZEN)


def test_a_made_up_citation_on_an_agreed_approval_or_a_withdrawn_one_is_malformed():
    state, _ = run(env("reviewer", 1, verdict="approve"))
    agree = env("critic", 1, verdicts=[{"id": "approval", "verdict": "AGREE", "why": "fine", "cite": MADE_UP}])
    with pytest.raises(j.Malformed, match="the quote"):
        j.apply(state, j.parse(agree, role="critic", exchange=1, digest=DIGEST), FROZEN)
    state, _ = run(*DISPUTED)
    withdraw = env("reviewer", 2, verdict="findings", findings=[finding()], responses=[{**WITHDRAW, "cite": MADE_UP}])
    with pytest.raises(j.Malformed, match="withdrawing the approval"):
        j.apply(state, j.parse(withdraw, role="reviewer", exchange=2, digest=DIGEST), FROZEN)


def test_a_harness_finding_blocks_a_pass_whatever_r_and_c_say():
    missing = j.Finding.model_construct(id="H1", severity="P1", claim="not pushed", **GOOD)
    state, done = j.replay([], FROZEN, [missing]), []
    for text in (
        env("reviewer", 1, verdict="approve"),
        env("critic", 1, verdicts=[{"id": "approval", "verdict": "AGREE"}]),
    ):
        nxt = j.decide(state, done)
        j.apply(state, j.parse(text, role=nxt.role, exchange=nxt.exchange, digest=DIGEST), FROZEN)
        done.append((nxt.role, nxt.exchange))
    assert j.decide(state, done).kind == "findings" and state.forced == ["H1"] and state.findings["H1"] is missing


@pytest.mark.parametrize(
    ("text", "match"),
    [
        (
            env("reviewer", 1, verdict="findings", findings=[finding(file="out/app.py", line=1, quote="return")]),
            "quote",
        ),
        (env("reviewer", 1, verdict="findings", findings=[finding(file="out/x.py", line=1, quote="x")]), "is not one"),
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


@pytest.mark.parametrize(
    ("turns", "ids"),
    [
        (
            [
                env(
                    "reviewer",
                    1,
                    verdict="approve",
                    findings=[finding(f"F{n}") | {"severity": "P3"} for n in (1, 2, 3)],
                )
            ],
            ["F1", "F2", "F3"],
        ),
        ([env("reviewer", 1, verdict="approve")], ["approval"]),
        # settled, and the critic is sent back to finish reading
        (
            [
                env("reviewer", 1, verdict="approve"),
                env("critic", 1, verdicts=[{"id": "approval", "verdict": "AGREE"}]),
            ],
            ["approval"],
        ),
    ],
)
def test_the_critics_brief_names_the_verdicts_its_check_expects(turns, ids):
    state, _ = run(*turns)
    intent = {"title": "T", "objective": "o", "done_when": "d"}
    request = {"summary": "s", "intent": intent, "reader": review_runs.READER}
    said = review_runs.brief(GoalReview(request=request, digest=DIGEST), [], "critic", 1, judge=j.to_judge(state))
    assert f"Judge exactly these: {', '.join(ids)}." in said
    assert ("Give no verdict with id approval." in said) == ("approval" not in ids)

    def answer(*judged: str) -> j.Turn:
        verdicts = [{"id": fid, "verdict": "AGREE"} for fid in judged]
        return j.parse(env("critic", 1, verdicts=verdicts), role="critic", exchange=1, digest=DIGEST)

    with pytest.raises(j.Malformed, match=f"the critic must judge exactly {', '.join(ids)}$"):
        j.apply(state, answer(*ids, "F9" if "approval" in ids else "approval"), FROZEN)
    with pytest.raises(j.Malformed, match=f"{', '.join(ids)}; {ids[0]} is judged twice$"):  # no schema can refuse it
        j.apply(state, answer(*ids, ids[0]), FROZEN)
    with pytest.raises(j.Malformed, match=f"{', '.join(ids)}$"):  # an id it was not given is not said back
        j.apply(state, answer("MADE-UP", "MADE-UP"), FROZEN)
    j.apply(state, answer(*ids), FROZEN)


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


@pytest.mark.parametrize(
    ("text", "why"),
    [
        (
            env("reviewer", 1, verdict="approve", findings=[finding("N1") | {"severity": "P3"}]),
            "findings[0].id 'N1' must be F followed by a number (F1, F2, …)",
        ),
        (
            env("reviewer", 1, verdict="findings", findings=[finding("SECRET words")]),
            "findings[0].id must be F followed by a number (F1, F2, …)",
        ),
        (env("reviewer", 1, verdict="findings", findings=[BUG]), "findings[0].id: Field required; findings[0]."),
        (env("reviewer", 1, verdict="approve", SECRET=1), "it has a field that is not allowed"),
        (env("reviewer", 1, verdict="SECRET"), "verdict: Input should be 'approve' or 'findings'"),
        (f'{j.MARKER}\n{{"role":\n SECRET}}', "it is not valid JSON at line 2, column 2"),
        (f'{j.MARKER}\n{{"SECRET": 1, "SECRET": 2}}', "an object in it has the same field twice"),
        (f"{j.MARKER}\n[1]", "it: Input should be"),
    ],
)
def test_a_malformed_envelope_says_what_failed_and_none_of_its_text(text, why):
    with pytest.raises(j.Malformed) as e:
        j.parse(text, role="reviewer", exchange=1, digest=DIGEST)
    assert str(e.value).startswith(f"the {j.MARKER} block is not a valid reviewer envelope: {why}")
    assert "SECRET" not in str(e.value)


def test_what_failed_in_an_envelope_is_capped():
    notes = [finding(f"N{n}") | {"severity": "P3"} for n in range(1, j.FINDINGS_MAX + 1)]
    with pytest.raises(j.Malformed) as e:
        j.parse(env("reviewer", 1, verdict="approve", findings=notes), role="reviewer", exchange=1, digest=DIGEST)
    said = str(e.value)
    assert "findings[0].id 'N1'" in said and "; and " in said and said.endswith(" more")
    assert len(said) < 500  # what a retry's brief shows of it


def test_the_reviewer_is_told_to_number_its_notes_too():
    request = {"summary": "s", "intent": {"title": "T", "objective": "o", "done_when": "d"}}
    row = GoalReview(request={**request, "reader": review_runs.READER}, digest=DIGEST)
    line = "Number every finding F1, F2, …, P3 notes too"
    assert review_runs.brief(row, [], "reviewer", 1).count(line) == 2  # its words and the spec
    assert line in j.envelope_spec("reviewer", 1, DIGEST)
    # mutant: a later review told to number every finding, so it lists the earlier ones again (G-0031 cycle 5)
    for adds in (True, False):
        later = review_runs.brief(row, [], "reviewer", 2, new_findings=adds)
        assert line not in later and "Never list an earlier finding again" in later
        assert ('"findings": [' in later) is adds and ("has no findings field" in later) is not adds
    owed = review_runs.brief(row, [], "reviewer", 2, judge=["F3"])
    assert "Answer exactly these in responses: F3." in owed and "Judge exactly" not in owed
    assert "Number every finding" not in review_runs.brief(row, [], "critic", 2, judge=["F1"])


@pytest.mark.parametrize(
    ("cite", "ok"),
    [
        ({"file": "out/app.py", "line": 2, "quote": "turn a - b"}, False),  # a word cut in two
        ({"file": "out/app.py", "line": 2, "quote": "a - b"}, True),
        ({"file": "out/two.py", "line": 1, "quote": "a = 1\n\nb = 2"}, True),  # the blank line is one of the lines
        ({"file": "out/two.py", "line": 1, "quote": "a = 1\nb = 2"}, False),  # not the lines from line 1 on
        ({"file": "out/two.py", "line": 1, "quote": "1\n\nb"}, True),  # ends its first line, starts its last
        ({"file": "out/two.py", "line": 1, "quote": "a\n\nb = 2"}, False),  # not the end of its first line
        ({"file": "out/two.py", "line": 2, "quote": "a = 1"}, False),
    ],
)
def test_a_quote_is_compared_line_by_line(cite, ok):
    assert (j.cite_problem(j.Citation(**cite), FROZEN) is None) is ok


def test_the_marker_counts_only_on_a_line_of_its_own():
    body = json.dumps({"role": "reviewer", "exchange": 1, "digest": DIGEST, "verdict": "approve"})
    with pytest.raises(j.Malformed, match="no line"):
        j.parse(f"I end with {j.MARKER} {body}", role="reviewer", exchange=1, digest=DIGEST)
    claim = {**finding(), "claim": f"says {j.MARKER} in a string"}
    text = env("reviewer", 1, verdict="findings", findings=[claim])
    assert j.parse(text, role="reviewer", exchange=1, digest=DIGEST).findings[0].claim.endswith("in a string")


def test_parse_takes_a_fenced_block():
    text = (
        f"Done.\n{j.MARKER}\n```json\n"
        + json.dumps({"role": "reviewer", "exchange": 1, "digest": DIGEST, "verdict": "approve"})
        + "\n```"
    )
    assert j.parse(text, role="reviewer", exchange=1, digest=DIGEST).verdict == "approve"


def test_a_note_cannot_resolve_a_disputed_blocker_but_survives_its_withdrawal():
    note = {**finding("F2"), "severity": "P3", "claim": "typo"}
    turns = [
        env("reviewer", 1, verdict="findings", findings=[finding(), note]),
        env(
            "critic",
            1,
            verdicts=[
                {"id": "F1", "verdict": "DISAGREE_EVIDENCE", "why": "doc", "cite": GOOD},
                {"id": "F2", "verdict": "AGREE"},
            ],
        ),
    ]
    state, nxt = run(*turns)
    assert nxt == j.Next("run", "reviewer", 2)
    assert j.decide(state, [("critic", j.EXCHANGES)]).kind == "unresolved"
    state, nxt = run(
        *turns,
        env("reviewer", 2, verdict="approve", responses=[{"id": "F1", "action": "withdraw", "why": "fair"}]),
        env("critic", 2, verdicts=[{"id": "approval", "verdict": "AGREE"}]),
    )
    assert nxt.kind == "pass" and state.upheld == ["F2"] and state.dropped == ["F1"]


def test_only_disputed_note_at_cap_passes():
    note = {**finding(), "severity": "P3"}
    state, _ = run(
        env("reviewer", 1, verdict="findings", findings=[note]),
        env("critic", 1, verdicts=[{"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "Spelling is fine"}]),
    )
    assert j.decide(state, [("critic", j.EXCHANGES)]).kind == "pass"


def test_critic_can_challenge_a_p3_as_too_low():
    note = {**finding(), "severity": "P3"}
    challenge = {"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "A wrong result is P1"}
    state, nxt = run(
        env("reviewer", 1, verdict="approve", findings=[note]),
        env("critic", 1, verdicts=[challenge]),
    )
    assert nxt == j.Next("run", "reviewer", 2)
    reply = {"id": "F1", "action": "maintain", "why": "Raised to P1", "cite": BUG, "severity": "P1"}
    j.apply(
        state,
        j.parse(env("reviewer", 2, verdict="findings", responses=[reply]), role="reviewer", exchange=2, digest=DIGEST),
        FROZEN,
    )
    assert state.findings["F1"].severity == "P1"


def test_severity_challenge_must_be_raised_or_withdrawn():
    challenge = {"id": "F1", "verdict": "DISAGREE_CONCERN", "severity": "P1", "why": "Wrong result"}
    turns = [
        env("reviewer", 1, verdict="approve", findings=[{**finding(), "severity": "P3"}]),
        env("critic", 1, verdicts=[challenge]),
    ]
    keep = {"id": "F1", "action": "maintain", "why": "Wrong result", "cite": BUG}
    with pytest.raises(j.Malformed, match="raise or withdraw"):
        run(*turns, env("reviewer", 2, verdict="approve", responses=[keep]))
    raised = env("reviewer", 2, verdict="findings", responses=[{**keep, "severity": "P1"}])
    state, nxt = run(*turns, raised, env("critic", 2, verdicts=[{"id": "F1", "verdict": "AGREE"}]))
    assert state.findings["F1"].severity == "P1" and nxt.kind == "findings"
    withdraw = {**keep, "action": "withdraw", "why": "Refuted"}
    state, nxt = run(*turns, env("reviewer", 2, verdict="approve", responses=[withdraw]))
    assert state.dropped == ["F1"] and nxt == j.Next("run", "critic", 2)


@pytest.mark.parametrize(("role", "field"), [("reviewer", "responses"), ("critic", "verdicts")])
def test_example_shows_optional_severity(role, field):
    sample = j.envelope_spec(role, 2, DIGEST).split(f'"{field}":')[1]
    assert '"severity"' in sample and '"P1"' in sample and '"P2"' in sample
    old = j.envelope_spec(role, 2, DIGEST, notes_enabled=False).split(f'"{field}":')[1]
    assert '"severity"' not in old


def _stored_after(state: j.State, text: str, role: str, exchange: int) -> dict:
    """``text`` applied as the review stores it: the parsed turn, dumped after ``apply`` (review_runs.advance)."""
    turn = j.parse(text, role=role, exchange=exchange, digest=DIGEST)
    j.apply(state, turn, FROZEN)
    return turn.model_dump(exclude_unset=True)


def test_a_severity_on_an_agree_is_dropped_and_a_replay_gives_the_same_state():
    # mutant: refused as before, which held G-0031 twice / kept and stored, so a later step reads it
    first = env("reviewer", 1, verdict="approve", findings=[{**finding(), "severity": "P3"}])
    agree = env("critic", 1, verdicts=[{"id": "F1", "verdict": "AGREE", "severity": "P2", "why": "P3 holds"}])
    state, _ = run(first)
    stored = _stored_after(state, agree, "critic", 1)
    assert stored["verdicts"] == [{"id": "F1", "verdict": "AGREE", "why": "P3 holds"}]
    assert state.upheld == ["F1"] and state.findings["F1"].severity == "P3" and not state.disputed
    replayed, nxt = run(first, f"Report text.\n{j.MARKER}\n" + json.dumps(stored))
    assert replayed == state and nxt.kind == j.decide(state, [("reviewer", 1), ("critic", 1)]).kind


def test_a_severity_on_the_approval_or_on_a_finding_that_already_blocks_is_dropped():
    state, nxt = run(
        env("reviewer", 1, verdict="approve"),
        env("critic", 1, verdicts=[{"id": "approval", "verdict": "AGREE", "severity": "P1"}]),
    )
    assert nxt.kind == "pass" and state.approval_agreed
    state, _ = run(env("reviewer", 1, verdict="findings", findings=[finding()]))  # a P1
    stored = _stored_after(
        state,
        env("critic", 1, verdicts=[{"id": "F1", "verdict": "DISAGREE_CONCERN", "severity": "P2", "why": "x"}]),
        "critic",
        1,
    )
    assert "severity" not in stored["verdicts"][0] and state.disputed["F1"].severity is None


def test_a_disagreement_on_a_p3_still_proposes_its_severity():
    state, nxt = run(
        env("reviewer", 1, verdict="approve", findings=[{**finding(), "severity": "P3"}]),
        env(
            "critic",
            1,
            verdicts=[{"id": "F1", "verdict": "DISAGREE_EVIDENCE", "severity": "P2", "why": "Wrong sum", "cite": BUG}],
        ),
    )
    assert state.disputed["F1"].severity == "P2" and nxt == j.Next("run", "reviewer", 2)


def test_a_severity_on_a_withdraw_is_dropped():
    # mutant: "only a maintained P3 can be raised" refuses a copied example field
    challenge = {"id": "F1", "verdict": "DISAGREE_CONCERN", "severity": "P1", "why": "Wrong result"}
    state, _ = run(
        env("reviewer", 1, verdict="approve", findings=[{**finding(), "severity": "P3"}]),
        env("critic", 1, verdicts=[challenge]),
    )
    gone = {"id": "F1", "action": "withdraw", "why": "Refuted", "cite": BUG, "severity": "P2"}
    stored = _stored_after(state, env("reviewer", 2, verdict="approve", responses=[gone]), "reviewer", 2)
    assert stored["responses"] == [{"id": "F1", "action": "withdraw", "why": "Refuted", "cite": BUG}]
    assert state.dropped == ["F1"]


@pytest.mark.parametrize(
    ("role", "when"), [("reviewer", "only to raise a P3 you maintain"), ("critic", "only on a DISAGREE_* of a P3")]
)
def test_the_example_says_when_a_severity_belongs(role, when):
    assert f'"severity": "P1" or "P2" ({when}; otherwise leave it out)' in j.envelope_spec(role, 2, DIGEST)


def _raised_f3() -> tuple[list[str], j.State, dict]:
    """G-0031 cycle 5: five findings, the critic raises the P3 F3 to P1 with evidence and agrees on the rest."""
    notes = [{**finding(f"F{n}"), "severity": "P3", "claim": f"note {n}"} for n in range(1, 6)]
    challenge = {"id": "F3", "verdict": "DISAGREE_EVIDENCE", "severity": "P1", "why": "Wrong sum", "cite": BUG}
    agree = [{"id": f"F{n}", "verdict": "AGREE"} for n in (1, 2, 4, 5)]
    turns = [env("reviewer", 1, verdict="approve", findings=notes), env("critic", 1, verdicts=[challenge, *agree])]
    state, nxt = run(*turns)
    assert nxt == j.Next("run", "reviewer", 2) and not j.new_findings_allowed(state)
    return turns, state, {"id": "F3", "action": "maintain", "why": "Raised to P1", "cite": BUG, "severity": "P1"}


def test_a_later_review_that_lists_earlier_findings_again_passes_and_stores_none():
    # mutant: refused as "may add findings only after a disputed approval", which held G-0031 twice
    turns, state, raise_f3 = _raised_f3()
    again = [{**finding(f"F{n}"), "severity": "P1" if n == 3 else "P3", "claim": f"reworded {n}"} for n in range(1, 6)]
    text = env("reviewer", 2, verdict="findings", findings=again, responses=[raise_f3])
    stored = _stored_after(state, text, "reviewer", 2)
    assert stored["findings"] == [] and stored["responses"] == [raise_f3]
    assert state.findings["F3"].severity == "P1" and state.findings["F1"].claim == "note 1"
    replayed, nxt = run(*turns, f"Report text.\n{j.MARKER}\n" + json.dumps(stored))
    assert replayed == state and nxt == j.decide(state, [("reviewer", 1), ("critic", 1), ("reviewer", 2)])


def test_a_restated_finding_is_no_answer_and_a_new_one_still_needs_a_disputed_approval():
    _, state, raise_f3 = _raised_f3()
    restated = {**finding("F3"), "severity": "P1", "claim": "now P1"}
    with pytest.raises(j.Malformed, match="must answer exactly F3"):
        j.apply(
            state,
            j.parse(
                env("reviewer", 2, verdict="findings", findings=[restated]), role="reviewer", exchange=2, digest=DIGEST
            ),
            FROZEN,
        )
    new = {**finding("F6"), "claim": "another"}
    text = env("reviewer", 2, verdict="findings", findings=[new], responses=[raise_f3])
    with pytest.raises(j.Malformed, match="may add findings only after"):
        j.apply(state, j.parse(text, role="reviewer", exchange=2, digest=DIGEST), FROZEN)
    assert state.findings["F3"].severity == "P3" and "F6" not in state.findings  # refused: nothing changed


# ---- a check of the fixes ----------------------------------------------------------------------------------------

EARLIER = j.Finding.model_construct(id="E1", severity="P2", claim="subtracts", **BUG)


def fix_check(*texts: str, scope=frozenset({"out/app.py"})) -> tuple[j.State, j.Next]:
    """``run`` for a fix check carrying EARLIER, where a new P2 blocks only in ``scope``."""
    state, done = j.replay([], FROZEN, carried=[EARLIER], scope=scope), []
    for text in texts:
        nxt = j.decide(state, done)
        assert nxt.kind == "run", nxt
        j.apply(state, j.parse(text, role=nxt.role, exchange=nxt.exchange, digest=DIGEST), FROZEN)
        done.append((nxt.role, nxt.exchange))
    return state, j.decide(state, done)


FIXED = {"id": "E1", "action": "withdraw", "why": "fixed", "cite": GOOD}


@pytest.mark.parametrize(
    "responses, match",
    [
        ([], "answers exactly E1"),
        ([{"id": "E1", "action": "withdraw", "why": "fixed"}], "withdraw of E1 needs a citation"),
        ([{"id": "E1", "action": "maintain", "why": "still", "cite": MADE_UP}], "invalid citation"),
    ],
)
def test_the_first_review_of_a_fix_check_answers_each_earlier_finding_with_a_citation(responses, match):
    with pytest.raises(j.Malformed, match=match):
        fix_check(env("reviewer", 1, verdict="approve", responses=responses))


def test_a_fix_claimed_never_passes_on_the_reviewer_alone():
    state, nxt = fix_check(env("reviewer", 1, verdict="approve", responses=[FIXED]))
    assert (nxt.role, nxt.exchange) == ("critic", 1) and j.to_judge(state) == ["E1", "approval"]
    agree = [{"id": "E1", "verdict": "AGREE"}, {"id": "approval", "verdict": "AGREE"}]
    state, nxt = fix_check(env("reviewer", 1, verdict="approve", responses=[FIXED]), env("critic", 1, verdicts=agree))
    assert nxt.kind == "pass" and state.dropped == ["E1"] and state.upheld == []


NEW_P1 = finding("F1", **GOOD)
DOUBT = {"id": "E1", "verdict": "DISAGREE_CONCERN", "why": "still subtracts"}


def test_the_critic_audits_a_fix_claimed_beside_new_findings():
    """G-0031 gap: R withdrew E1 as fixed and also returned findings, so C never judged the withdrawal."""
    note = {**finding("F1", **GOOD), "severity": "P3"}
    for new in (NEW_P1, note):
        state, nxt = fix_check(env("reviewer", 1, verdict="findings", findings=[new], responses=[FIXED]))
        assert (nxt.role, nxt.exchange) == ("critic", 1) and j.to_judge(state) == ["E1", "F1"]
        assert "E1" not in state.dropped  # not taken as fixed before C agrees
    state, nxt = fix_check(
        env("reviewer", 1, verdict="findings", findings=[note], responses=[FIXED]),
        env("critic", 1, verdicts=[{"id": "E1", "verdict": "AGREE"}, {"id": "F1", "verdict": "AGREE"}]),
    )
    assert nxt.kind == "pass" and state.dropped == ["E1"] and state.upheld == ["F1"]


def test_a_disputed_fix_goes_back_to_the_reviewer_and_stays_disputed_at_the_cap():
    r1 = env("reviewer", 1, verdict="findings", findings=[NEW_P1], responses=[FIXED])
    c1 = env("critic", 1, verdicts=[{"id": "F1", "verdict": "AGREE"}, DOUBT])
    state, nxt = fix_check(r1, c1)
    assert (nxt.role, nxt.exchange) == ("reviewer", 2) and list(state.disputed) == ["E1"]
    bare = {"id": "E1", "action": "withdraw", "why": "fixed"}
    with pytest.raises(j.Malformed, match="withdraw of E1 needs a citation"):  # even after DISAGREE_EVIDENCE
        evidence = {"id": "E1", "verdict": "DISAGREE_EVIDENCE", "why": "no", "cite": BUG}
        fix_check(
            r1,
            env("critic", 1, verdicts=[{"id": "F1", "verdict": "AGREE"}, evidence]),
            env("reviewer", 2, verdict="findings", responses=[bare]),
        )
    again = env("reviewer", 2, verdict="findings", responses=[FIXED])
    state, nxt = fix_check(r1, c1, again)
    assert (nxt.role, nxt.exchange) == ("critic", 2) and j.to_judge(state) == ["E1"]
    turns = [r1, c1]
    for exchange in (2, 3):
        turns += [
            env("reviewer", exchange, verdict="findings", responses=[FIXED]),
            env("critic", exchange, verdicts=[DOUBT]),
        ]
    state, nxt = fix_check(*turns)
    # F1 blocks, so the review has findings; E1 is still disputed, never dropped as fixed, and is carried on.
    assert nxt.kind == "findings" and list(state.disputed) == ["E1"] and "E1" not in state.dropped


def test_a_disputed_fix_with_nothing_else_open_is_unresolved_at_the_cap():
    agree_approval = {"id": "approval", "verdict": "AGREE"}
    turns = [
        env("reviewer", 1, verdict="approve", responses=[FIXED]),
        env("critic", 1, verdicts=[DOUBT, agree_approval]),
    ]
    for exchange in (2, 3):
        turns += [
            env("reviewer", exchange, verdict="approve", responses=[FIXED]),
            env("critic", exchange, verdicts=[DOUBT]),
        ]
    state, nxt = fix_check(*turns)
    assert nxt.kind == "unresolved" and state.approval_agreed and "E1" not in state.dropped


def test_a_fix_the_reviewer_concedes_is_judged_as_a_finding():
    still = {"id": "E1", "action": "maintain", "why": "still", "cite": BUG}
    state, nxt = fix_check(
        env("reviewer", 1, verdict="approve", responses=[FIXED]),
        env("critic", 1, verdicts=[DOUBT, {"id": "approval", "verdict": "AGREE"}]),
        env("reviewer", 2, verdict="findings", responses=[still]),
    )
    assert j.to_judge(state) == ["E1"] and state.fixed == []
    j.apply(
        state,
        j.parse(
            env("critic", 2, verdicts=[{"id": "E1", "verdict": "AGREE"}]), role="critic", exchange=2, digest=DIGEST
        ),
        FROZEN,
    )
    assert j.outcome(state).kind == "findings" and state.upheld == ["E1"]


def test_an_approval_kept_beside_a_fix_claimed_again_is_audited_with_it():
    state, nxt = fix_check(
        env("reviewer", 1, verdict="approve", responses=[FIXED]),
        env("critic", 1, verdicts=[DOUBT, {"id": "approval", "verdict": "DISAGREE_CONCERN", "why": "E1"}]),
        env(
            "reviewer",
            2,
            verdict="approve",
            responses=[FIXED, {"id": "approval", "action": "maintain", "why": "fixed", "cite": GOOD}],
        ),
    )
    assert j.to_judge(state) == ["E1", "approval"]


def test_an_earlier_finding_maintained_is_judged_and_blocks():
    still = {"id": "E1", "action": "maintain", "why": "still", "cite": BUG}
    state, nxt = fix_check(
        env("reviewer", 1, verdict="findings", responses=[still]),
        env("critic", 1, verdicts=[{"id": "E1", "verdict": "AGREE"}]),
    )
    assert nxt.kind == "findings" and state.upheld == ["E1"]


@pytest.mark.parametrize(
    "severity, cite, blocks",
    [("P1", GOOD, True), ("P2", GOOD, False), ("P2", BUG, True), ("P3", BUG, False)],
)
def test_where_a_new_finding_blocks_in_a_fix_check(severity, cite, blocks):
    state = j.replay([], FROZEN, carried=[EARLIER], scope=frozenset({"out/app.py"}))
    f = j.Finding(id="F1", severity=severity, claim="x", **cite)
    assert state.would_block(f) is blocks
    assert j.State().would_block(f) is (severity != "P3")  # a full review: every P1 and P2 blocks


def test_a_critic_may_raise_an_out_of_scope_p2_to_p1_and_nothing_else():
    state = j.replay([], FROZEN, carried=[EARLIER], scope=frozenset({"out/app.py"}))
    state.findings["F1"] = j.Finding(id="F1", severity="P2", claim="x", **GOOD)
    assert state.raises("F1", "P1") and not state.raises("F1", "P2") and not state.raises("E1", "P1")
    full = j.State(findings={"F1": j.Finding(id="F1", severity="P2", claim="x", **GOOD)})
    assert not full.raises("F1", "P1")  # a full review: a P2 already blocks, as before


def test_a_fix_checks_first_review_schema_answers_only_the_carried_ids():
    schema = j.envelope_schema("reviewer", 1, DIGEST, carried=["E1", "E2"])
    assert schema["properties"]["responses"]["items"]["properties"]["id"] == {"type": "string", "enum": ["E1", "E2"]}
    plain = j.envelope_schema("reviewer", 1, DIGEST)
    assert plain["properties"]["responses"]["items"]["properties"]["id"]["pattern"] == "^(F[1-9][0-9]?|approval)$"
    assert "answer exactly the earlier findings E1, E2" in j.envelope_spec("reviewer", 1, DIGEST, carried=["E1", "E2"])


def _f(fid: str, severity: str = "P1") -> dict:
    return {"id": fid, "severity": severity, "claim": "x", **BUG}


def test_a_fix_check_carries_every_serious_finding_still_disputed_too():
    verdict = {
        "upheld": [_f("F1"), _f("F3", "P3"), _f("H1")],
        "unresolved": [_f("F2", "P2"), _f("F4", "P3"), _f("F1")],
        "notes": [_f("F3", "P3")],
        "dropped": ["F5"],
    }
    # F1 upheld, F2 still disputed: both carried with their severity. F3 a note, F4 a P3 whose raise was disputed,
    # F5 withdrawn and H1 the harness's own (checked again) are not.
    assert [(f["id"], f["severity"]) for f in review_runs.still_open(verdict)] == [("F1", "P1"), ("F2", "P2")]


def test_a_fix_check_with_as_many_findings_as_it_carries_can_be_judged_whole():
    carried = [j.Finding.model_construct(id=f"E{n}", severity="P1", claim="x", **BUG) for n in range(1, 21)]
    state = j.replay([], FROZEN, carried=carried, scope=frozenset({"out/app.py"}))
    kept = [{"id": f"E{n}", "action": "maintain", "why": "still", "cite": BUG} for n in range(1, 21)]
    new = [finding(f"F{n}") for n in range(1, 21)]
    j.apply(
        state,
        j.parse(
            env("reviewer", 1, verdict="findings", findings=new, responses=kept),
            role="reviewer",
            exchange=1,
            digest=DIGEST,
        ),
        FROZEN,
    )
    assert len(j.to_judge(state)) == 40
    verdicts = [{"id": fid, "verdict": "AGREE"} for fid in j.to_judge(state)]
    j.apply(state, j.parse(env("critic", 1, verdicts=verdicts), role="critic", exchange=1, digest=DIGEST), FROZEN)
    assert j.decide(state, [("reviewer", 1), ("critic", 1)]).kind == "findings" and len(state.upheld) == 40


def test_an_approval_the_reviewer_took_back_never_passes_the_work():
    """C agreed with the approval and disputed the fix; R then says E1 is still there. C puts E1 out of scope: R must
    approve again, and C audits that approval."""
    doubt = [
        {"id": "E1", "verdict": "DISAGREE_CONCERN", "why": "not sure"},
        {"id": "approval", "verdict": "AGREE"},
    ]
    still = {"id": "E1", "action": "maintain", "why": "still", "cite": BUG}
    out = {"id": "E1", "verdict": "OUT_OF_SCOPE", "why": "not asked", "cite": SCOPE}
    turns = [
        env("reviewer", 1, verdict="approve", responses=[FIXED]),
        env("critic", 1, verdicts=doubt),
        env("reviewer", 2, verdict="findings", responses=[still]),
        env("critic", 2, verdicts=[out]),
    ]
    _, nxt = fix_check(*turns)
    assert (nxt.kind, nxt.role, nxt.exchange) == ("run", "reviewer", 3)
    state, nxt = fix_check(*turns, env("reviewer", 3, verdict="approve"))
    assert (nxt.kind, nxt.role) == ("run", "critic") and state.to_audit == ["approval"]


def test_every_earlier_finding_is_in_the_brief_however_many():
    carried = tuple(
        j.Finding.model_construct(id=f"E{n}", severity="P1", claim=f"claim {n} " + "x" * 400, **BUG)
        for n in range(1, j.FINDINGS_MAX + 1)
    )
    basis = review_runs.FixBasis(1, carried, frozenset({"out/app.py"}), {})
    for role in ("reviewer", "critic"):
        said = review_runs.fix_words(basis, role, 1, {"out/app.py": ["x"]})
        assert all(f"- E{n} (P1) out/app.py" in said and f"claim {n} " in said for n in range(1, j.FINDINGS_MAX + 1))


def test_a_new_p2_blocks_in_a_file_either_role_did_not_read_whole_before():
    spec = f"{j.ATTACHMENTS}spec.md"  # the owner's words, as INTENT is
    work = {name: ["one", "two"] for name in ("a.py", "b.py", "c.py", "d.py", spec)}
    whole = [(0, review_runs.ends_of(["one", "two"])[-1])]
    read = {
        "reviewer": {"b.py": whole, "c.py": whole, "d.py": [(0, 2)], spec: whole},  # d.py only in part
        "critic": {"b.py": whole, "d.py": whole, spec: whole},  # c.py not at all
    }
    basis = review_runs.FixBasis(1, (), frozenset({"a.py"}), read)
    assert review_runs.unread_before(work, basis) == {"c.py", "d.py"}
    scope = review_runs.fix_scope(work, basis)
    assert scope == {"a.py", "c.py", "d.py", "INTENT", "SUMMARY", spec}  # b.py: both read it whole
    left_out = j.Finding(id="F1", severity="P2", claim="the report lacks the totals", **SCOPE)
    assert j.replay([], FROZEN, carried=[EARLIER], scope=scope).would_block(left_out)  # nothing in the work to cite
    assert "not read whole then by both roles: c.py, d.py" in review_runs.fix_words(basis, "critic", 1, work)
    assert review_runs.fix_scope(work, review_runs.FixBasis(1, (), None, {})) is None  # every file


@pytest.mark.parametrize("path", [40, 80, 150])
def test_the_brief_of_the_largest_fix_check_fits_its_task(path):
    """team_tasks.brief takes 20,000 characters: a longer one could not be written, and the review would never start."""
    names = [f"out/{n:03}".ljust(path - 3, "x") + ".py" for n in range(200)]
    work = {name: ["one", "two"] for name in names}
    carried = tuple(
        j.Finding.model_construct(id=f"E{n}", severity="P1", file=names[n], line=1, quote="one", claim="y" * 400)
        for n in range(1, j.FINDINGS_MAX + 1)
    )
    basis = review_runs.FixBasis(1, carried, frozenset(names[:100]), {})
    intent = {"title": "T", "objective": "o " * 1900, "done_when": "d " * 900}
    request = {"summary": "s " * 900, "intent": intent, "reader": review_runs.READER}
    row = GoalReview(request=request, digest=DIGEST)
    for role, exchange in (("reviewer", 1), ("reviewer", 2), ("critic", 1)):
        judge = [f.id for f in carried]
        said = review_runs.brief(row, names, role, exchange, "r" * 600, frozen=work, judge=judge, fix=basis)
        assert len(said) <= review_runs.BRIEF_CHARS, (role, exchange, len(said))
        assert all(f"- E{n} (P1)" in said for n in range(1, j.FINDINGS_MAX + 1)) and " more files: list them" in said
