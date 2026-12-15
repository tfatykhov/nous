"""The review gate's inert foundation (migration 150, nous/goals/review.py): the pure helpers, the records' constraints,
and that no live goal can reach it (task_assign refuses a review argument and offers none)."""

from __future__ import annotations

import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from test_goal_teams_assign import assign, refused, rows, tools, world

from nous.goals import review
from nous.goals.review import Observation, ReviewRefused, validate_verdict
from nous.goals.store import JOURNAL_MAX_CHARS
from nous.goals.team_tools import TASK_ASSIGN_SCHEMA, TEAM_STATUS_SCHEMA
from nous.storage.models import (
    GoalReview,
    GoalReviewCycle,
    GoalReviewDispatch,
    GoalReviewItem,
    GoalReviewObservation,
    TeamTask,
)

SHA = "a" * 64
REVIEW, RUN, OTHER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


# ---- the candidate -----------------------------------------------------------------------------------------------


def test_the_report_is_frozen_as_the_journal_keeps_it_and_an_overlong_one_is_refused():
    assert review.report_body("  done\x00 ​now\n ") == "done now"
    assert len(review.report_body("x" * JOURNAL_MAX_CHARS)) == JOURNAL_MAX_CHARS
    with pytest.raises(ReviewRefused, match="4001 characters"):
        review.report_body("x" * (JOURNAL_MAX_CHARS + 1))
    with pytest.raises(ReviewRefused, match="empty"):
        review.report_body(" \x00\n")


def _item(name: str, data: bytes, role: str = "deliverable", **producer) -> dict:
    return {"name": name, "role": role, "sha256": hashlib.sha256(data).hexdigest(), "producer": producer}


def test_the_digest_is_stable_changes_on_one_byte_and_ignores_where_an_item_came_from():
    a, b = _item("app.zip", b"zip bytes"), _item("report", b"the report", role="report")
    one = review.candidate_digest([a, b], {"lang": "en"}, [{"case_id": "req-1"}], "rev-1")
    assert one == review.candidate_digest([b, a], {"lang": "en"}, [{"case_id": "req-1"}], "rev-1")
    courier = {**a, "producer": {"task": 7, "run": "x"}, "path": "elsewhere/app.zip"}
    assert one == review.candidate_digest([courier, b], {"lang": "en"}, [{"case_id": "req-1"}], "rev-1")
    for changed in (
        ([_item("app.zip", b"zip byteS"), b], {"lang": "en"}, [{"case_id": "req-1"}], "rev-1"),
        ([_item("App.zip", b"zip bytes"), b], {"lang": "en"}, [{"case_id": "req-1"}], "rev-1"),
        ([a, b], {"lang": "de"}, [{"case_id": "req-1"}], "rev-1"),
        ([a, b], {"lang": "en"}, [{"case_id": "req-2"}], "rev-1"),
        ([a, b], {"lang": "en"}, [{"case_id": "req-1"}], "rev-2"),
    ):
        assert review.candidate_digest(*changed) != one


def _settings(*models: str) -> SimpleNamespace:
    return SimpleNamespace(
        worker_options_mode="on",
        subtask_hardening_enabled=True,
        worker_models=list(models),
        background_model="claude-sonnet-5-5",
        model="claude-opus-5-5",
    )


@pytest.mark.parametrize(
    ("requirements", "names", "lines", "large"),
    [
        (7, ["a.md"] * 14, 2999, False),
        (8, ["a.md"], 10, True),
        (1, ["a.md"] * 15, 10, True),
        (1, ["a.md"], 3000, True),
        (1, ["bundle.zip", "bundle.zip/src/Main.PY"], 10, True),  # code counted from the entries, any case
    ],
)
def test_the_model_rule(requirements, names, lines, large):
    model, why = review.review_model(_settings(), requirements=requirements, names=names, lines=lines)
    assert model == (review.LARGE_MODEL if large else review.SMALL_MODEL)
    assert why.startswith("large" if large else "small")


def test_a_model_the_owner_does_not_allow_is_refused():
    with pytest.raises(ReviewRefused, match="not on the owner's model list"):
        review.review_model(_settings("claude-haiku-5-5"), requirements=1, names=["a.md"], lines=1)


# ---- the cases ---------------------------------------------------------------------------------------------------


def test_cases_take_the_runtimes_and_limits_of_the_done_text_once_each_in_a_stable_order():
    done = "Works on Python 3.13 and python3.11; ROUND n>=25. Also Python 3.11 again."
    cases = review.build_cases(["3.12", "py3.11"], ["n >= 25"], done, ["sums", "rounds"])
    assert [c["case_id"] for c in cases] == [
        "runtime-3.11",
        "runtime-3.12",
        "runtime-3.13",
        "limit-1",
        "req-1",
        "req-2",
    ]
    assert cases[3]["value"] == "n>=25"
    assert cases == review.build_cases(["py3.11", "3.12"], ["n>=25"], done, ["sums", "rounds"])


def test_the_done_text_alone_gives_its_runtimes_and_limits_also_at_a_sentence_end():
    done = "Runs on Python 3.11. Tested on python3.11/3.13 and Python 3.11, 3.12 and 3.13. ROUND n>=25. Took 3.14 s."
    cases = review.build_cases([], [], done, [])
    assert [c["value"] for c in cases] == ["3.11", "3.12", "3.13", "n>=25"]


def test_thirteen_cases_are_refused_and_thirteen_that_dedupe_to_twelve_are_not():
    with pytest.raises(ReviewRefused, match="13 cases"):
        review.build_cases(["3.11"], [], "", [f"r{i}" for i in range(12)])
    assert len(review.build_cases(["3.11", "3.11"], [], "python 3.11", [f"r{i}" for i in range(11)])) == 12
    with pytest.raises(ReviewRefused, match="major.minor"):
        review.build_cases(["latest"], [], "", [])


# ---- strict decoding -----------------------------------------------------------------------------------------------


def test_a_duplicate_key_is_a_decode_error_with_a_constant_message():
    assert review.strict_loads('{"a": {"b": 1}}') == {"a": {"b": 1}}
    with pytest.raises(json.JSONDecodeError) as caught:
        review.strict_loads('{"x": 1, "secret-key": 1, "secret-key": 2}')
    assert isinstance(caught.value, review.DuplicateKeyError) and caught.value.msg == "duplicate key"
    assert "secret" not in str(caught.value)


# ---- the verdict -----------------------------------------------------------------------------------------------

CASES = review.build_cases(["3.11", "3.13"], [], "", ["sums 3000 terms"])  # runtime-3.11, runtime-3.13, req-1


def obs(n: int, *, exit_code=0, ended=None, out="", review_id=REVIEW, run_id=RUN, try_=1) -> Observation:
    return Observation(review_id, run_id, try_, n, exit_code, ended, out)


def check(check_id: str, case_id: str, result="pass", **extra) -> dict:
    return {"check_id": check_id, "case_id": case_id, "result": result, **extra}


GOOD = [
    obs(1, out="NOUS_RUNTIME=3.11\n"),
    obs(2, out="noise 3.12\nNOUS_RUNTIME=3.13\r\n"),
    obs(3, out="3 passed"),
]
ALL_PASS = [
    check("c1", "runtime-3.11", ref="obs-1"),
    check("c2", "runtime-3.13", ref="obs-2"),
    check("c3", "req-1", ref="obs-3"),
]


def judge(payload, *, observations=GOOD, code=True, prior=(), sources=None, cases=CASES):
    raw = {"verdict": "pass", "checks": payload} if isinstance(payload, list) else payload
    return validate_verdict(
        raw,
        review_id=REVIEW,
        run_id=RUN,
        try_=1,
        cases=cases,
        observations=observations,
        sources=sources or {},
        code=code,
        prior=prior,
    )


def test_a_verdict_backed_by_this_tries_runs_passes():
    out = judge(ALL_PASS)
    assert out.state == "pass" and out.reasons == ()


def test_an_omitted_case_is_derived_not_run_and_gives_findings():
    out = judge(ALL_PASS[:1] + ALL_PASS[2:])  # 3.12 is not a case, 3.13 not covered
    assert out.state == "findings"
    assert {
        "check_id": "derived-runtime-3.13",
        "case_id": "runtime-3.13",
        "result": "not_run",
        "reason": "not covered",
    } in out.checks


@pytest.mark.parametrize(
    ("checks", "observations"),
    [
        ([*ALL_PASS[:2], check("c3", "req-1", ref="obs-1")], GOOD),  # a run cited twice
        ([*ALL_PASS[:2], check("c3", "req-1", ref="obs-9")], GOOD),  # no such run
        (ALL_PASS, [*GOOD[:2], obs(3, try_=0)]),  # an earlier try of the same run
        (ALL_PASS, [*GOOD[:2], obs(3, run_id=OTHER)]),  # another run
        (ALL_PASS, [*GOOD[:2], obs(3, review_id=OTHER)]),  # another review
        (ALL_PASS, [*GOOD[:2], obs(3, exit_code=1)]),  # a pass on a failed run
        (ALL_PASS, [*GOOD[:2], obs(3, ended="timeout")]),  # a pass on a run the box ended
        (ALL_PASS, [obs(1, out="python3.11 -m pytest"), *GOOD[1:]]),  # a runtime named only in the command's echo
        (ALL_PASS, [obs(1, out="NOUS_RUNTIME=3.11\nNOUS_RUNTIME=3.12"), *GOOD[1:]]),  # two markers prove nothing
        (ALL_PASS, [obs(1, out="NOUS_RUNTIME=3.1"), *GOOD[1:]]),  # 3.1 is not 3.11
        ([*ALL_PASS[:2], check("c3", "req-1", result="not_run", reason="x", ref="obs-3")], GOOD),
        ([*ALL_PASS[:2], check("c3", "req-1", result="not_run")], GOOD),  # not_run with no reason
        ([*ALL_PASS[:2], check("c3", "req-1")], GOOD),  # no evidence
        ([*ALL_PASS[:2], check("c3", "req-9", ref="obs-3")], GOOD),  # no such case
        ([*ALL_PASS, check("c3", "req-1", result="fail", reason="again")], GOOD),  # a check id twice
    ],
)
def test_fabricated_or_misplaced_evidence_is_invalid(checks, observations):
    assert judge(checks, observations=observations).state == "invalid"


def test_a_failed_run_cited_as_a_failure_is_findings():
    checks = [*ALL_PASS[:2], check("c3", "req-1", result="fail", ref="obs-3")]
    assert judge(checks, observations=[*GOOD[:2], obs(3, exit_code=1)]).state == "findings"


def test_code_with_no_run_cannot_pass():
    cases = review.build_cases([], [], "", ["it works"])
    out = judge([check("c1", "req-1", result="not_run", reason="the sandbox is off")], cases=cases)
    assert out.state == "findings"
    assert any(c["check_id"] == "derived-run" for c in out.checks)
    quoted = check("c1", "req-1", source="notes.md", quote="it works")
    assert judge([quoted], cases=cases, sources={"notes.md": "yes it works"}).state == "invalid"


def test_a_report_check_needs_a_true_quote_from_a_frozen_source():
    cases = review.build_cases([], [], "", ["names the price"])
    sources = {"pricing.html": "Tool A costs 12 EUR a month."}
    ok = check("c1", "req-1", source="pricing.html", quote="costs 12 EUR")
    assert judge([ok], cases=cases, code=False, sources=sources).state == "pass"
    for bad in ({"quote": "costs 13 EUR"}, {"quote": " "}, {"source": "other.html"}):
        assert judge([{**ok, **bad}], cases=cases, code=False, sources=sources).state == "invalid"


def test_an_open_or_missing_earlier_finding_blocks_pass():
    fixed = {"finding_id": "f1", "status": "fixed", "check_id": "c3"}
    base = {"verdict": "pass", "checks": ALL_PASS}
    assert judge({**base, "dispositions": [fixed]}, prior=["f1"]).state == "pass"
    assert judge(base, prior=["f1"]).state == "findings"
    assert judge({**base, "dispositions": [{**fixed, "status": "open"}]}, prior=["f1"]).state == "findings"
    assert judge({**base, "dispositions": [{**fixed, "check_id": "c9"}]}, prior=["f1"]).state == "findings"
    both = [fixed, {**fixed, "status": "open"}]
    assert judge({**base, "dispositions": both}, prior=["f1"]).state == "findings"


def test_the_reviewers_findings_are_findings_and_a_bad_payload_is_invalid():
    assert judge({"verdict": "findings", "checks": ALL_PASS}).state == "findings"
    assert judge({"verdict": "pass", "checks": ALL_PASS, "extra": 1}).state == "invalid"
    assert judge({"verdict": "maybe", "checks": ALL_PASS}).state == "invalid"
    assert judge(json.dumps({"verdict": "pass", "checks": ALL_PASS})).state == "pass"
    duplicated = '{"verdict": "findings", "verdict": "pass", "checks": []}'
    assert judge(duplicated).reasons == ("the verdict is not valid JSON",)


# ---- the records -------------------------------------------------------------------------------------------------


async def _refused_row(w, *rows) -> None:
    async with w.db.session() as s:
        s.add_all(rows)
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()


async def _add(w, *rows) -> None:
    async with w.db.session() as s:
        s.add_all(rows)
        await s.commit()


def _cycle(w, n=1, **over) -> GoalReviewCycle:
    return GoalReviewCycle(**{"agent_id": w.agent, "goal_id": w.goal.id, "n": n, "opened_by": "test", **over})


def _review(w, round_=1, cycle_n=1, **over) -> GoalReview:
    values = {"agent_id": w.agent, "goal_id": w.goal.id, "cycle_n": cycle_n, "round": round_, "session_id": w.row.id}
    return GoalReview(**{**values, "request_hash": "h", **over})


@pytest.mark.postgres_only
async def test_one_current_cycle_per_goal_and_ownership(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await _refused_row(w, _cycle(w, agent_id="someone-else"))  # the goal is another agent's
    await _add(w, _cycle(w))
    await _refused_row(w, _cycle(w, 2))  # the old flag is not cleared
    await _refused_row(w, _cycle(w, 2, state="held"))  # held needs a reason
    async with w.db.session() as s:
        await s.execute(
            text("UPDATE brain.goal_review_cycles SET current = false, state = 'closed' WHERE goal_id = :g"),
            {"g": w.goal.id},
        )
        s.add(_cycle(w, 2, sched_date=None, day_key="2026-12-15"))
        await s.commit()
    await _refused_row(w, _cycle(w, 3, current=False, state="closed", day_key="2026-12-15"))  # one per day key


@pytest.mark.postgres_only
async def test_rounds_queued_rows_and_one_live_round(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await _add(w, _cycle(w))
    await _refused_row(w, _review(w, 3))
    await _refused_row(w, _review(w, agent_id="someone-else"))  # the cycle is not that agent's
    await _refused_row(w, _review(w, cycle_n=2))  # no such cycle
    await _refused_row(w, _review(w, state="frozen"))  # frozen needs its digest, model and cases
    first = _review(w)  # queued: no task, run, digest or model yet
    await _add(w, first)
    await _refused_row(w, _review(w, 2))  # a second live round in the cycle
    await _refused_row(w, _review(w, 1, state="invalid"))  # round 1 twice
    async with w.db.session() as s:
        await s.execute(text("UPDATE brain.goal_reviews SET state = 'invalid' WHERE id = :i"), {"i": first.id})
        await s.commit()
    second = _review(w, 2)
    await _add(w, second)
    item = dict(agent_id=w.agent, review_id=second.id, role="deliverable", snapshot_path="s", sha256=SHA, size=1)
    await _add(w, GoalReviewItem(name="Report.pdf", **item))
    await _refused_row(w, GoalReviewItem(name="report.pdf", **item))  # the same name in another case
    await _refused_row(w, GoalReviewItem(**{**item, "agent_id": "someone-else", "name": "x"}))
    seen = dict(agent_id=w.agent, review_id=second.id, run_id=RUN, tool="box_run")
    await _add(w, GoalReviewObservation(try_=1, call_id="a", n=1, **seen))
    await _add(w, GoalReviewObservation(try_=2, call_id="a", n=1, **seen))  # another try
    await _refused_row(w, GoalReviewObservation(try_=1, call_id="b", n=1, **seen))  # obs-1 twice in a try


@pytest.mark.postgres_only
async def test_dispatches_bind_their_attempt_and_their_cycle(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await _add(w, _cycle(w))
    first = _review(w)
    await _add(w, first)
    base = dict(agent_id=w.agent, goal_id=w.goal.id, cycle_n=1, item_name="a.zip", sha256=SHA, delivery_key="k")
    seq = uuid.uuid4().int % 2**62  # journal sequences are global
    await _add(w, GoalReviewDispatch(kind="designated", attempt_id=uuid.uuid4(), authority="switch_off", **base))
    await _add(
        w, GoalReviewDispatch(kind="claim", journal_seq=seq, authority="review", review_id=first.id, digest=SHA, **base)
    )
    await _refused_row(w, GoalReviewDispatch(kind="ordinary", authority="switch_off", **base))  # no key
    await _refused_row(w, GoalReviewDispatch(kind="ordinary", idempotency_key="i", authority="review", **base))
    # one claim per journal entry
    await _refused_row(w, GoalReviewDispatch(kind="claim", journal_seq=seq, authority="switch_off", **base))
    await _refused_row(
        w, GoalReviewDispatch(**{**base, "cycle_n": 2}, kind="claim", journal_seq=seq + 1, authority="switch_off")
    )


# ---- inert ---------------------------------------------------------------------------------------------------------


def test_no_live_schema_offers_a_review():
    assert review.REVIEW_ACTIVE is False
    for schema in (TASK_ASSIGN_SCHEMA, TEAM_STATUS_SCHEMA):
        assert "review" not in schema["input_schema"]["properties"]
        assert "review" not in json.dumps(schema).lower()


@pytest.mark.postgres_only
@pytest.mark.parametrize("value", [None, {}, True, {"outputs": [{"name": "a.zip"}]}])
async def test_task_assign_refuses_a_review_argument_and_writes_nothing(runner_env, tmp_path, value):  # noqa: F811
    w = await world(runner_env, tmp_path)
    status = await tools(w).team_status()
    await refused(w, "task_assign has no argument named review", review=value)
    assert await rows(w) == [] and await tools(w).team_status() == status
    text_, is_error = await assign(w)  # the same call without it starts as before
    assert not is_error, text_
    async with w.db.session() as s:
        made = (await s.execute(select(TeamTask).where(TeamTask.agent_id == w.agent))).scalar_one()
    assert (made.purpose, made.cycle_n) == ("build", None)
