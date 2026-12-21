"""The review gate's inert foundation (migration 150, nous/goals/review.py): the pure helpers, the records' constraints,
and that no live goal can reach it (task_assign refuses a review argument and offers none)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import active, set_goal, started
from goals_support import world as goal_world
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from team_support import team_task
from test_goal_teams_assign import FOUND, OUT, Client, assign, rows, tools, world

from nous.goals import pacing, review
from nous.goals.review import Observation, ReviewRefused, validate_verdict
from nous.goals.store import JOURNAL_MAX_CHARS
from nous.goals.team_tools import TASK_ASSIGN_SCHEMA, TEAM_STATUS_SCHEMA
from nous.storage.migrator import _split_sql_statements
from nous.storage.models import (
    GoalReview,
    GoalReviewCycle,
    GoalReviewDispatch,
    GoalReviewItem,
    GoalReviewObservation,
    GoalReviewTurn,
    GoalSession,
    IntentionProposal,
    TelegramDelivery,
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
        background_model="claude-sonnet-5-6",
        model="claude-opus-5-6",
    )


@pytest.mark.parametrize(
    ("requirements", "names", "lines", "large"),
    [
        (7, ["a.md"] * 14, 2999, False),
        (8, ["a.md"], 10, True),
        (1, ["a.md"] * 15, 10, True),
        (1, ["a.md"], 3000, True),
        (4, ["a.py"], 1499, False),  # code alone is not large
        (5, ["a.py"], 10, True),
        (1, ["a.py"], 1500, True),
        (5, ["a.md"], 1500, False),  # the code edges need code
        (5, ["bundle.zip", "bundle.zip/src/Main.PY"], 10, True),  # code counted from the entries, any case
    ],
)
def test_the_model_rule(requirements, names, lines, large):
    model, why = review.review_model(_settings(), requirements=requirements, names=names, lines=lines)
    assert model == (review.LARGE_MODEL if large else review.SMALL_MODEL)
    assert why.startswith("large" if large else "small")


def test_a_model_the_owner_does_not_allow_is_refused():
    with pytest.raises(ReviewRefused, match="not on the owner's model list"):
        review.review_model(_settings("claude-haiku-5-5"), requirements=1, names=["a.md"], lines=1)
    with pytest.raises(ReviewRefused, match="'claude-opus-5-6' is not on the owner's model list"):
        review.review_model(_settings("claude-sonnet-5-5"), requirements=8, names=["a.md"], lines=1)


def test_an_owners_list_of_the_5_5_models_reviews_with_them():
    # mutant: refused, so every review stops while the owner's list still names the 5.5 models
    listed = _settings("claude-sonnet-5-5", "claude-opus-5-5")
    assert review.review_model(listed, requirements=1, names=["a.md"], lines=1)[0] == "claude-sonnet-5-5"
    assert review.review_model(listed, requirements=8, names=["a.md"], lines=1)[0] == "claude-opus-5-5"
    both = _settings("claude-sonnet-5-5", "claude-sonnet-5-6")
    assert review.review_model(both, requirements=1, names=["a.md"], lines=1)[0] == "claude-sonnet-5-6"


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


def obs(n: int | str, *, exit_code=0, ended=None, out="", review_id=REVIEW, run_id=RUN, try_=1) -> Observation:
    return Observation(review_id, run_id, try_, str(n), exit_code, ended, out)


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


DIGEST = "d" * 64  # the frozen candidate


def judge(payload, *, observations=GOOD, code=True, prior=(), sources=None, cases=CASES):
    if isinstance(payload, list):
        payload = {"verdict": "pass", "checks": payload}
    if isinstance(payload, dict):
        payload = {"candidate_digest": DIGEST, **payload}
    return validate_verdict(
        payload,
        review_id=REVIEW,
        run_id=RUN,
        try_=1,
        digest=DIGEST,
        cases=cases,
        observations=observations,
        sources=sources or {},
        code=code,
        prior=prior,
    )


def test_a_verdict_backed_by_this_tries_runs_passes():
    out = judge(ALL_PASS)
    assert out.state == "pass" and out.reasons == ()
    real = [*ALL_PASS[:2], check("c3", "req-1", ref="obs-toolu_01Ab-c")]  # a tool call id is the ref
    assert judge(real, observations=[*GOOD[:2], obs("toolu_01Ab-c")]).state == "pass"


def test_one_run_cannot_back_two_checks_by_another_spelling_of_its_ref():
    cases = review.build_cases([], [], "", ["parses the file", "sums the terms"])  # req-1, req-2
    for again in ("obs-1", "obs-1\n"):
        two = [check("c1", "req-1", ref="obs-1"), check("c2", "req-2", ref=again)]
        assert judge(two, cases=cases, observations=[obs(1, out="ok")]).state == "invalid"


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
    fixed = {"finding": "f1", "status": "fixed", "check_id": "c3"}
    base = {"verdict": "pass", "checks": ALL_PASS}
    assert judge({**base, "dispositions": [fixed]}, prior=["f1"]).state == "pass"
    assert judge(base, prior=["f1"]).state == "findings"
    assert judge({**base, "dispositions": [{**fixed, "status": "open"}]}, prior=["f1"]).state == "findings"
    assert judge({**base, "dispositions": [{**fixed, "check_id": "c9"}]}, prior=["f1"]).state == "findings"
    both = [fixed, {**fixed, "status": "open"}]
    assert judge({**base, "dispositions": both}, prior=["f1"]).state == "findings"


def test_a_contradictory_or_foreign_verdict_is_invalid():
    base = {"verdict": "pass", "checks": ALL_PASS}
    assert judge({**base, "candidate_digest": "e" * 64}).reasons == ("the verdict is about another candidate",)
    no_digest = {"verdict": "pass", "checks": ALL_PASS}
    assert (
        validate_verdict(
            no_digest,
            review_id=REVIEW,
            run_id=RUN,
            try_=1,
            digest=DIGEST,
            cases=CASES,
            observations=GOOD,
            sources={},
            code=True,
        ).state
        == "invalid"
    )
    assert judge({**base, "findings": ["the sum overflows"]}).state == "invalid"  # a pass with findings
    assert judge({"verdict": "findings", "checks": ALL_PASS, "findings": ["the sum overflows"]}).state == "findings"
    opened = {"finding": "f9", "status": "open"}
    assert judge({**base, "dispositions": [opened]}).state == "invalid"  # no earlier findings at all
    assert judge({**base, "dispositions": [opened]}, prior=["f1"]).state == "invalid"  # not one of them
    fixed = {"finding": "f9", "status": "fixed", "check_id": "c3"}
    assert judge({**base, "dispositions": [fixed]}, prior=["f1"]).state == "invalid"


def test_the_reviewers_findings_are_findings_and_a_bad_payload_is_invalid():
    assert judge({"verdict": "findings", "checks": ALL_PASS}).state == "findings"
    assert judge({"verdict": "pass", "checks": ALL_PASS, "extra": 1}).state == "invalid"
    assert judge({"verdict": "maybe", "checks": ALL_PASS}).state == "invalid"
    assert judge(json.dumps({"candidate_digest": DIGEST, "verdict": "pass", "checks": ALL_PASS})).state == "pass"
    duplicated = f'{{"candidate_digest": "{DIGEST}", "verdict": "findings", "verdict": "pass", "checks": []}}'
    assert judge(duplicated).reasons == ("the verdict is not valid JSON",)


# ---- the records -------------------------------------------------------------------------------------------------


async def _refused_row(w, code: str, name: str, *rows) -> None:
    """``rows`` are refused with SQLSTATE ``code`` by the constraint ``name`` (the column, for a NOT NULL)."""
    async with w.db.session() as s:
        s.add_all(rows)
        with pytest.raises(IntegrityError) as refused:
            await s.flush()
        await s.rollback()
    why = refused.value.orig.__cause__
    assert (why.sqlstate, why.constraint_name or why.column_name) == (code, name)


async def _add(w, *rows) -> None:
    async with w.db.session() as s:
        s.add_all(rows)
        await s.commit()


async def _sql(w, statement: str, **values) -> None:
    async with w.db.session() as s:
        await s.execute(text(statement), values)
        await s.commit()


def _cycle(w, n=1, **over) -> GoalReviewCycle:
    return GoalReviewCycle(**{"agent_id": w.agent, "goal_id": w.goal.id, "n": n, "opened_by": "test", **over})


def _review(w, round_=1, cycle_n=1, **over) -> GoalReview:
    values = {"agent_id": w.agent, "goal_id": w.goal.id, "cycle_n": cycle_n, "round": round_}
    return GoalReview(**{**values, "request_hash": "h", **over})


FROZEN = {"digest": SHA, "model": "claude-sonnet-5-5", "rev": 0, "cases": [], "frozen_at": datetime.now(UTC)}


@pytest.mark.postgres_only
async def test_one_current_cycle_per_goal_one_per_day_and_ownership(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await _refused_row(
        w, "23503", "fk_goal_review_cycles_goal", _cycle(w, agent_id="someone-else")
    )  # the goal is another agent's
    await _add(w, _cycle(w, sched_date=date(2026, 12, 15)))
    await _refused_row(w, "23505", "uq_goal_review_cycles_current", _cycle(w, 2))  # the old flag is not cleared
    await _refused_row(
        w, "23514", "chk_goal_review_cycles_held", _cycle(w, 2, current=False, state="held")
    )  # held needs a reason
    await _sql(
        w, "UPDATE brain.goal_review_cycles SET current = false, state = 'closed' WHERE goal_id = :g", g=w.goal.id
    )
    await _refused_row(
        w, "23505", "uq_goal_review_cycles_day", _cycle(w, 2, sched_date=date(2026, 12, 15))
    )  # one cycle per goal day
    await _refused_row(
        w,
        "23514",
        "goal_review_cycles_hold_reason_check",
        _cycle(w, 2, current=False, state="held", hold_reason="round 2"),
    )  # 150's free text is no longer a reason (migration 152)
    await _add(w, _cycle(w, 2, sched_date=date(2026, 12, 16), state="held", hold_reason="two_failed_reviews"))
    async with w.db.session() as s:
        made = await s.get(GoalReviewCycle, (w.goal.id, 2))
    assert (made.version, made.rev, made.notice_sent, made.carried, made.activated_at) == (0, 0, False, [], None)


@pytest.mark.postgres_only
async def test_rounds_queued_rows_and_one_live_round(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await _add(w, _cycle(w))
    await _refused_row(w, "23514", "goal_reviews_round_check", _review(w, 3))
    await _refused_row(
        w, "23503", "fk_goal_reviews_cycle", _review(w, agent_id="someone-else")
    )  # the cycle is not that agent's
    await _refused_row(w, "23503", "fk_goal_reviews_cycle", _review(w, cycle_n=2))  # no such cycle
    await _refused_row(
        w, "23514", "chk_goal_reviews_frozen", _review(w, state="frozen", **{**FROZEN, "rev": None})
    )  # frozen needs its rev
    first = _review(w)  # queued: no task, run, digest, model or rev yet
    await _add(w, first)
    await _refused_row(w, "23505", "uq_goal_reviews_live", _review(w, 2, generation=2))  # a second live review
    await _refused_row(
        w, "23505", "uq_goal_reviews_generation", _review(w, 1, state="invalid")
    )  # candidate 1 twice (migration 152)
    await _sql(w, "UPDATE brain.goal_reviews SET state = 'invalid', recovered_at = now() WHERE id = :i", i=first.id)
    second = _review(w, 2, state="frozen", generation=2, **FROZEN)
    await _add(w, second)
    item = dict(agent_id=w.agent, review_id=second.id, role="deliverable", snapshot_path="s", sha256=SHA, size=1)
    await _add(w, GoalReviewItem(name="Report.pdf", original_path="out/Report.pdf", **item))
    await _refused_row(
        w, "23505", "uq_goal_review_items_name", GoalReviewItem(name="report.pdf", **item)
    )  # the same name in another case
    await _refused_row(
        w, "23503", "fk_goal_review_items_review", GoalReviewItem(**{**item, "agent_id": "someone-else", "name": "x"})
    )
    seen = dict(agent_id=w.agent, review_id=second.id, run_id=RUN, tool="box_run", runtime_marker="3.11")
    await _add(w, GoalReviewObservation(try_=1, call_id="toolu_01Ab-c", **seen))
    await _add(w, GoalReviewObservation(try_=2, call_id="toolu_01Ab-c", **seen))  # another try
    await _refused_row(
        w, "23505", "goal_review_observations_pkey", GoalReviewObservation(try_=1, call_id="toolu_01Ab-c", **seen)
    )  # the same call twice
    await _refused_row(
        w,
        "23503",
        "fk_goal_review_observations_review",
        GoalReviewObservation(**{**seen, "agent_id": "someone-else"}, try_=3, call_id="x"),
    )


@pytest.mark.postgres_only
async def test_a_skill_pin_is_whole_and_a_turn_names_its_reviews_goal_cycle_and_agent_and_a_task_of_them(
    runner_env,  # noqa: F811
    tmp_path,
):
    w = await world(runner_env, tmp_path)
    other = await active(w, title="Another goal")
    await _add(w, _cycle(w), _cycle(w, 2, current=False))
    await _add(w, GoalReviewCycle(agent_id=w.agent, goal_id=other.id, n=1, opened_by="test"))
    first = _review(w)
    await _add(w, first)
    pin = {"skill_id": uuid.uuid4(), "skill_version": 3, "skill_hash": SHA}
    for missing in pin:  # a NULL hash once passed: the check was unknown
        await _refused_row(
            w, "23514", "chk_goal_reviews_skill", _review(w, 2, generation=2, state="invalid", **{**pin, missing: None})
        )
    await _refused_row(
        w,
        "23514",
        "chk_goal_reviews_skill",
        _review(w, 2, generation=2, state="invalid", **{**pin, "skill_hash": "A" * 64}),
    )
    await _add(w, _review(w, 2, generation=2, state="invalid", **pin))
    mine = team_task(w, w.goal, w.row, uuid.uuid4(), 1, cycle_n=1, purpose="review")
    elsewhere = team_task(w, other, w.row, uuid.uuid4(), 2, cycle_n=1, purpose="review")
    later = team_task(w, w.goal, w.row, uuid.uuid4(), 3, cycle_n=2, purpose="review")  # same owner, cycle 2
    no_cycle = team_task(w, w.goal, w.row, uuid.uuid4(), 4, purpose="review")
    await _add(w, mine, elsewhere, later, no_cycle)

    def turn(**over) -> GoalReviewTurn:
        values = {"agent_id": w.agent, "review_id": first.id, "goal_id": w.goal.id, "cycle_n": 1}
        return GoalReviewTurn(**{**values, "exchange": 1, "role": "reviewer", **over})

    for wrong in ({"goal_id": other.id}, {"cycle_n": 2}, {"agent_id": "someone-else"}):
        await _refused_row(w, "23503", "fk_goal_review_turns_review", turn(**wrong))  # not the review's
    for task in (elsewhere, later, no_cycle):
        await _refused_row(w, "23503", "fk_goal_review_turns_task", turn(task_id=task.id))  # not of the review's cycle
    await _add(w, turn(task_id=mine.id, run_id=RUN))
    async with w.db.session() as s:
        keys = dict(
            (
                await s.execute(
                    text(
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname IN ('fk_goal_review_turns_review', 'fk_goal_review_turns_task')"
                    )
                )
            ).all()
        )
    assert keys == {
        "fk_goal_review_turns_review": "FOREIGN KEY (review_id, agent_id, goal_id, cycle_n) "
        "REFERENCES brain.goal_reviews(id, agent_id, goal_id, cycle_n)",
        "fk_goal_review_turns_task": "FOREIGN KEY (task_id, agent_id, goal_id, cycle_n) "
        "REFERENCES brain.team_tasks(id, agent_id, goal_id, cycle_n)",
    }


MIGRATION_152 = Path(__file__).parents[1] / "sql" / "migrations" / "152_goal_review_flow.sql"


@pytest.mark.postgres_only
async def test_migration_152_keeps_a_150_history_and_applies_twice(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    back_to_150 = (  # the parts of 152 that 150's rows meet, taken off inside a transaction that is rolled back
        "ALTER TABLE brain.goal_review_cycles DROP CONSTRAINT goal_review_cycles_hold_reason_check",
        "ALTER TABLE brain.goal_review_cycles DROP COLUMN hold_reason_legacy",
        # The column stays for the other tests' rows: the 150 rows below have none, as when 152 adds it.
        "ALTER TABLE brain.goal_reviews DROP CONSTRAINT uq_goal_reviews_generation",
        "ALTER TABLE brain.goal_reviews ALTER COLUMN generation DROP NOT NULL",
        "ALTER TABLE brain.goal_reviews ALTER COLUMN generation DROP DEFAULT",
    )
    held = {2: "round 2", 3: " Unresolved ", 4: "some old note", 5: "no_capacity"}
    statements = _split_sql_statements(MIGRATION_152.read_text(encoding="utf-8"))
    async with w.db.session() as s:
        for statement in back_to_150:
            await s.execute(text(statement))
        for n in range(1, 6):
            await s.execute(
                text(
                    "INSERT INTO brain.goal_review_cycles (agent_id, goal_id, n, current, state, hold_reason, "
                    "opened_by) VALUES (:a, :g, :n, :current, :state, :why, 'test')"
                ),
                dict(
                    a=w.agent,
                    g=w.goal.id,
                    n=n,
                    current=n == 5,
                    state="closed" if n in (1, 4) else "held",
                    why=held.get(n),
                ),
            )
        old = [uuid.uuid4(), uuid.uuid4()]  # two rounds of one cycle: 152 once gave both generation 1
        for round_, (id_, state) in enumerate(zip(old, ("invalid", "stale"), strict=True), 1):
            await s.execute(
                text(
                    "INSERT INTO brain.goal_reviews (id, agent_id, goal_id, cycle_n, round, request_hash, state) "
                    "VALUES (:i, :a, :g, 1, :r, 'h', :s)"
                ),
                dict(i=id_, a=w.agent, g=w.goal.id, r=round_, s=state),
            )
        later = uuid.uuid4()
        for run in (1, 2):
            for statement in statements:
                await s.execute(text(statement))
            reviews = (
                await s.execute(
                    text("SELECT id, round, generation FROM brain.goal_reviews WHERE goal_id = :g ORDER BY generation"),
                    dict(g=w.goal.id),
                )
            ).all()
            cycles = (
                await s.execute(
                    text(
                        "SELECT n, state, hold_reason, hold_reason_legacy FROM brain.goal_review_cycles "
                        "WHERE goal_id = :g ORDER BY n"
                    ),
                    dict(g=w.goal.id),
                )
            ).all()
            kept = [(old[0], 1, 1), (old[1], 2, 2)] + ([(later, 1, 3)] if run == 2 else [])
            assert [tuple(r) for r in reviews] == kept
            assert [tuple(c) for c in cycles] == [
                (1, "closed", None, None),
                (2, "held", "reviewer_unavailable", "round 2"),  # held still, and no failed review made up
                (3, "held", "unresolved", " Unresolved "),
                (4, "closed", None, "some old note"),
                (5, "held", "no_capacity", None),
            ]
            if run == 1:  # a later candidate, which the second run must keep
                await s.execute(
                    text(
                        "INSERT INTO brain.goal_reviews (id, agent_id, goal_id, cycle_n, round, generation, "
                        "request_hash, state) VALUES (:i, :a, :g, 1, 1, 3, 'h', 'stale')"
                    ),
                    dict(i=later, a=w.agent, g=w.goal.id),
                )
        await s.rollback()


def _send(w, kind="send_ordinary", **over) -> GoalReviewDispatch:
    values = dict(
        agent_id=w.agent,
        goal_id=w.goal.id,
        cycle_n=1,
        kind=kind,
        authority="switch_off",
        rev=0,
        logical_key="slot-1",
        item_name="a.zip",
        sha256=SHA,
        resolved_chat="chat-1",
        outcome="pending",
    )
    return GoalReviewDispatch(**{**values, **over})


def _claim(w, seq: int, **over) -> GoalReviewDispatch:
    values = dict(agent_id=w.agent, goal_id=w.goal.id, cycle_n=1, kind="claim", authority="switch_off", rev=0)
    return GoalReviewDispatch(**{**values, "journal_seq": seq, "body_sha": SHA, **over})


@pytest.mark.postgres_only
async def test_dispatches_bind_their_kind_their_attempt_their_slot_and_their_cycle(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await _add(w, _cycle(w))
    first = _review(w)
    await _add(w, first)
    attempt, seq = uuid.uuid4(), uuid.uuid4().int % 2**62  # journal sequences are global
    switch_off = {"required_set_id": "r1", "items": ["a.zip"], "recipients": ["chat-1"], "owner_token": "t"}
    sent = _send(w, attempt_ref=attempt, outcome="sent", detail=switch_off)
    await _add(w, sent)
    async with w.db.session() as s:
        assert (await s.get(GoalReviewDispatch, sent.id)).detail == switch_off
    # the slot holds one live send: a second is refused until the first is refused
    await _refused_row(w, "23505", "uq_goal_review_dispatches_live_slot", _send(w))
    await _sql(w, "UPDATE brain.goal_review_dispatches SET outcome = 'refused' WHERE id = :i", i=sent.id)
    await _add(w, _send(w), _send(w, "send_designated", logical_key="slot-2", attempt_ref=attempt))  # kinds apart
    await _refused_row(
        w, "23505", "uq_goal_review_dispatches_attempt", _send(w, logical_key="slot-3", attempt_ref=attempt)
    )  # one ledger entry, one attempt
    for missing in ("outcome", "logical_key", "item_name", "sha256", "resolved_chat"):
        await _refused_row(
            w, "23514", "chk_goal_review_dispatches_kind", _send(w, **{"logical_key": "slot-4", missing: None})
        )
    await _refused_row(
        w, "23514", "goal_review_dispatches_outcome_check", _send(w, logical_key="slot-4", outcome="lost")
    )
    await _refused_row(
        w, "23514", "chk_goal_review_dispatches_kind", _send(w, logical_key="slot-4", journal_seq=seq)
    )  # a send has no journal entry
    await _refused_row(
        w, "23514", "chk_goal_review_dispatches_review", _send(w, logical_key="slot-4", authority="review")
    )  # reviewed needs its review and digest
    await _add(w, _send(w, logical_key="slot-4", authority="review", review_id=first.id, digest=SHA))
    await _refused_row(
        w, "23503", "fk_goal_review_dispatches_cycle", _send(w, logical_key="slot-5", cycle_n=2)
    )  # no such cycle
    # claims: the journal entry, body hash and rev, no outcome, chat or attempt, outside the slot index
    await _add(w, _claim(w, seq), _claim(w, seq + 1, authority="review", review_id=first.id, digest=SHA))
    await _refused_row(w, "23505", "uq_goal_review_dispatches_claim", _claim(w, seq))  # one claim per journal entry
    await _refused_row(w, "23514", "chk_goal_review_dispatches_kind", _claim(w, seq + 2, body_sha=None))
    await _refused_row(w, "23502", "rev", _claim(w, seq + 2, rev=None))
    for fake in ({"outcome": "sent"}, {"resolved_chat": "chat-1"}, {"attempt_ref": uuid.uuid4()}):
        await _refused_row(w, "23514", "chk_goal_review_dispatches_kind", _claim(w, seq + 2, **fake))
    await _refused_row(w, "23514", "chk_goal_review_dispatches_kind", _claim(w, seq + 2, kind="other"))


def test_the_session_day_is_the_pacing_zones_date_or_utcs():
    at = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    assert pacing.session_day(SimpleNamespace(), at) == date(2026, 12, 15)
    zoned = SimpleNamespace(goals_pacing_enabled=True, goals_timezone="Pacific/Kiritimati")  # UTC+14
    assert pacing.session_day(zoned, at) == date(2026, 12, 16)


@pytest.mark.postgres_only
async def test_the_driver_deletes_a_session_that_never_started_and_its_cycle_stays(runner_env):  # noqa: F811
    w = await goal_world(runner_env)
    goal, ghost = await active(w), uuid.uuid4()
    async with w.db.session() as s:
        row = GoalSession(agent_id=w.agent, goal_id=goal.id, n=1, trigger="timer", first_subtask_id=ghost)
        s.add(row)
        await s.commit()
    await _add(w, GoalReviewCycle(agent_id=w.agent, goal_id=goal.id, n=1, opened_by="test", producer_session_id=row.id))
    assert await w.driver._undo_start(row.id, ghost) is True
    async with w.db.session() as s:
        cycle = (await s.execute(select(GoalReviewCycle).where(GoalReviewCycle.goal_id == goal.id))).scalar_one()
        assert await s.get(GoalSession, row.id) is None
    assert (cycle.agent_id, cycle.n, cycle.producer_session_id) == (w.agent, 1, None)


@pytest.mark.postgres_only
async def test_a_daily_session_stores_its_day_and_older_ones_are_filled_once(runner_env):  # noqa: F811
    w = await goal_world(runner_env)
    daily, once = await active(w), await active(w, title="Once")
    await set_goal(w, daily, daily_at_minute=540)
    _root, row = await started(w, daily)
    _root, other = await started(w, once)
    assert row.sched_date == pacing.session_day(w.env.settings, row.started_at) and other.sched_date is None
    noon = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    await _sql(
        w, "UPDATE brain.goal_sessions SET sched_date = NULL, started_at = :t WHERE goal_id = :g", t=noon, g=daily.id
    )
    # a session after migration 150 of a goal made daily later is not filled: only older sessions are
    await _sql(
        w, "UPDATE brain.goal_sessions SET started_at = :t WHERE goal_id = :g", t=noon.replace(hour=14), g=once.id
    )
    await set_goal(w, once, daily_at_minute=540)
    zoned = SimpleNamespace(goals_pacing_enabled=True, goals_timezone="Pacific/Kiritimati")
    before = noon.replace(hour=13)
    assert await review.backfill_session_days(w.db, zoned, "another-agent", before=before) == 0
    assert await review.backfill_session_days(w.db, zoned, w.agent, before=before) == 1
    assert await review.backfill_session_days(w.db, SimpleNamespace(), w.agent, before=before) == 0  # never again
    async with w.db.session() as s:
        days = {g: d for g, d in (await s.execute(select(GoalSession.goal_id, GoalSession.sched_date)))}
    assert days[daily.id] == date(2026, 12, 16) and days[once.id] is None
    async with w.db.session() as s:
        made = await s.scalar(
            text(
                "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'brain' AND (table_name, "
                "column_name) IN (('team_tasks', 'purpose'), ('team_tasks', 'cycle_n'), "
                "('telegram_deliveries', 'dispatch_id'), ('goal_sessions', 'sched_date'))"
            )
        )
    assert made == 4


async def _session(w, goal_id, agent=None) -> uuid.UUID:
    """An ended session row of ``goal_id`` (of ``agent``, the world's by default)."""
    sid = uuid.uuid4()
    await _sql(
        w,
        "INSERT INTO brain.goal_sessions (id, agent_id, goal_id, n, trigger, first_subtask_id, ended_at, outcome) "
        "VALUES (:i, :a, :g, :n, 'timer', gen_random_uuid(), now(), 'no_step')",
        i=sid,
        a=agent or w.agent,
        g=goal_id,
        n=uuid.uuid4().int % 2**30,
    )
    return sid


@pytest.mark.postgres_only
async def test_a_cycles_session_a_reviews_task_and_a_receipts_dispatch_are_of_the_same_goal_and_agent(
    runner_env,  # noqa: F811
    tmp_path,
):
    w = await world(runner_env, tmp_path)
    other = await active(w, title="Another goal")
    # the producing session: another goal's, another agent's
    session = "23503", "fk_goal_review_cycles_session"
    await _refused_row(w, *session, _cycle(w, producer_session_id=await _session(w, other.id)))
    await _refused_row(w, *session, _cycle(w, producer_session_id=await _session(w, w.goal.id, "someone-else")))
    await _add(w, _cycle(w, producer_session_id=w.row.id), _cycle(w, 2, current=False))
    await _add(w, GoalReviewCycle(agent_id=w.agent, goal_id=other.id, n=1, opened_by="test"))
    # the review's task: of this goal, this agent and this cycle
    mine = team_task(w, w.goal, w.row, uuid.uuid4(), 1, cycle_n=1, purpose="review")
    elsewhere = team_task(w, other, w.row, uuid.uuid4(), 2, cycle_n=1, purpose="review")
    later = team_task(w, w.goal, w.row, uuid.uuid4(), 3, cycle_n=2, purpose="review")  # same owner, cycle 2
    no_cycle = team_task(w, w.goal, w.row, uuid.uuid4(), 4, purpose="review")
    await _add(w, mine, elsewhere, later, no_cycle)
    for task in (elsewhere, later, no_cycle):
        await _refused_row(w, "23503", "fk_goal_reviews_task", _review(w, task_id=task.id))
    # Another agent's task cannot share the goal and cycle: fk_team_tasks_cycle ties its agent to the cycle's,
    # so the agent is compared by both keys, as their column lists show.
    foreign = team_task(w, w.goal, w.row, uuid.uuid4(), 5, cycle_n=1, agent_id="someone-else", purpose="review")
    await _refused_row(w, "23503", "fk_team_tasks_cycle", foreign)
    async with w.db.session() as s:
        keys = dict(
            (
                await s.execute(
                    text(
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname IN ('fk_goal_reviews_task', 'fk_team_tasks_cycle')"
                    )
                )
            ).all()
        )
    assert keys == {
        "fk_goal_reviews_task": "FOREIGN KEY (task_id, agent_id, goal_id, cycle_n) "
        "REFERENCES brain.team_tasks(id, agent_id, goal_id, cycle_n)",
        "fk_team_tasks_cycle": "FOREIGN KEY (agent_id, goal_id, cycle_n) "
        "REFERENCES brain.goal_review_cycles(agent_id, goal_id, n)",
    }
    await _add(w, _review(w, task_id=mine.id))
    # the receipt's dispatch
    dispatch = _send(w, logical_key="slot-r")
    theirs = _send(w, goal_id=other.id, logical_key="slot-r")
    await _add(w, dispatch, theirs)

    def receipt(goal_id, dispatch_id, agent=None) -> TelegramDelivery:
        return TelegramDelivery(
            goal_id=goal_id,
            agent_id=agent or w.agent,
            step_id="s1",
            path="a.zip",
            producer_root_id=uuid.uuid4(),
            chat_id="chat-1",
            sha256=SHA,
            attempt_id=uuid.uuid4(),
            state="refused",
            dispatch_id=dispatch_id,
        )

    await _refused_row(
        w, "23503", "fk_telegram_deliveries_dispatch", receipt(w.goal.id, theirs.id)
    )  # another goal's dispatch
    await _refused_row(
        w, "23503", "fk_telegram_deliveries_dispatch", receipt(w.goal.id, dispatch.id, "someone-else")
    )  # another agent's receipt
    await _add(w, receipt(w.goal.id, dispatch.id), receipt(w.goal.id, None))  # a legacy receipt has none


# ---- inert ---------------------------------------------------------------------------------------------------------


def test_no_live_schema_offers_a_review():
    for schema in (TASK_ASSIGN_SCHEMA, TEAM_STATUS_SCHEMA):
        assert "review" not in schema["input_schema"]["properties"]
        assert '"review"' not in json.dumps(schema).lower()  # no key at any depth; the word may be in prose


@pytest.mark.postgres_only
async def test_task_assign_refuses_a_review_argument_before_it_writes_or_asks_anything(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    on = tools(w, client=Client(FOUND))
    await assign(w, OUT, on=on)
    await assign(w, OUT, on=on, task=1)  # stopped twice: the next call asks the owner about it
    asked = []

    async def ask_owner(arguments, why):
        asked.append(arguments)

    on.ask_owner = ask_owner
    status = await tools(w).team_status()
    for value in (True, False, None, {}, {"outputs": [{"name": "a.zip"}]}):
        text_, is_error = await on.task_assign(**OUT, review=value)
        assert is_error and text_ == "Error: task_assign has no argument named review. Nothing was started."
    assert asked == [] and len(await rows(w)) == 1 and await tools(w).team_status() == status
    async with w.db.session() as s:
        assert await s.scalar(select(func.count()).where(IntentionProposal.agent_id == w.agent)) == 0
    await on.task_assign(**{**OUT, "title": ""})  # any other refusal still asks, as before
    assert [a["task"] for a in asked] == [1]
