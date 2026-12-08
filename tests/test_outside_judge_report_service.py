"""F118: finished task reports in the outside judge's service (real Postgres, stub judges, no model).

``submit_report`` is synchronous, never raises and never waits; a service without a report judge takes no report. The
worker judges a report with the report judge only, as it stood at the task's completion (the claim's time is the
completion, whenever it was handed in), and writes one ``task_report`` row under the report judge's name and version.
A task that did not finish as completed with a report is never judged. The daily limit is per judge name, decisions
and reports together. ``JudgeSet`` hands a report to the first judge only. With the owner's switch
``outside_judge_reports_mode`` off no task row is ever changed; on, a sure ``not_supported`` verdict flags the task's
finish check and tells the owner once.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text

from nous.config import Settings
from nous.judge import service as service_module
from nous.judge.service import JudgeSet, OutsideJudge
from nous.judge.slot import JudgeInput, JudgeOutput

pytestmark = pytest.mark.postgres_only

FAST = {"settle_seconds": 0.0, "timeout_seconds": 2.0}
REPORT = {"summary": "Fixed the link and deployed the site.", "findings": [], "confidence": 0.9}


class StubJudge:
    """A judge that answers, raises or hangs, and records what it was given."""

    def __init__(
        self,
        behaviour: str = "ok",
        *,
        name: str = "stub",
        version: str = "stub-r1",
        verdict: str = "not_supported",
        confidence: float | None = 0.7,
        labels: tuple[str, ...] = ("error_in_evidence",),
    ) -> None:
        self.confidence = confidence
        self.labels = labels
        self.name = name
        self.version = version
        self.model = "stub-model"
        self.behaviour = behaviour
        self.verdict = verdict
        self.records: list[JudgeInput] = []
        self.max_calls: list[int | None] = []

    async def grade(self, record: JudgeInput, *, timeout: float, max_calls: int | None = None) -> JudgeOutput:
        self.records.append(record)
        self.max_calls.append(max_calls)
        if self.behaviour == "raise":
            raise RuntimeError("the stub judge broke")
        if self.behaviour == "hang":
            await asyncio.sleep(3600)
        if self.behaviour == "error":
            return JudgeOutput(status="error", verdict="cannot_tell", calls=1)
        return JudgeOutput(
            status="ok",
            verdict=self.verdict,
            confidence=self.confidence,
            labels=self.labels,
            reason="The deploy command failed.",
            model="stub-model",
            tokens_in=900,
            tokens_out=30,
            calls=1,
        )


@pytest_asyncio.fixture
async def agent(db):
    name = f"test-f118-rsv-{uuid.uuid4().hex[:8]}"
    yield name
    async with db.session() as session:
        for table in (
            "heart.subtasks",
            "nous_system.tool_call_log",
            "nous_system.judge_verdicts",
            "brain.decisions",
            "heart.result_inbox",
        ):
            await session.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": name})
        await session.commit()


def _settings(agent: str, **over) -> Settings:
    return Settings(_env_file=None, agent_id=agent, outside_judge_mode="shadow", **over)


def _service(db, agent: str, report_judge=None, judge=None, **over) -> OutsideJudge:
    return OutsideJudge(
        db,
        _settings(agent),
        judge or StubJudge(name="stub", version="stub-d1", verdict="success"),
        report_judge=report_judge,
        **{**FAST, **over},
    )


async def _task(
    db,
    agent: str,
    *,
    status: str = "completed",
    final_outcome: str | None = "completed",
    with_call: bool = True,
    completed_at: datetime | None = None,
) -> tuple[uuid.UUID, datetime]:
    task_id = uuid.uuid4()
    done = completed_at or datetime.now(UTC) - timedelta(minutes=1)
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO heart.subtasks (id, agent_id, task, status, final_outcome, report_jsonb, metadata, "
                "created_at, completed_at) VALUES (:id, :a, 'Fix the link and deploy', :st, :fo, CAST(:r AS jsonb), "
                "CAST(:m AS jsonb), :c, :d)"
            ),
            {
                "id": task_id,
                "a": agent,
                "st": status,
                "fo": final_outcome,
                "r": json.dumps(REPORT),
                "m": json.dumps({"finish_check": {"verdict": "clean", "failed": []}}),
                "c": done - timedelta(minutes=5),
                "d": done,
            },
        )
        if with_call:
            await session.execute(
                text(
                    "INSERT INTO nous_system.tool_call_log (agent_id, session_id, subtask_id, call_index, work_kind, "
                    "tool_name, tool_name_called, outcome, is_error, input_text, result_preview, error_text, "
                    "started_at) VALUES (:a, :s, :id, 0, 'subtask', 'bash', 'bash', 'error', true, "
                    "'{\"command\": \"./deploy.sh\"}', '', 'login failed', :t)"
                ),
                {"a": agent, "s": f"subtask-{task_id.hex[:8]}", "id": task_id, "t": done - timedelta(minutes=2)},
            )
        await session.commit()
    return task_id, done


async def _rows(db, agent: str) -> list[dict]:
    async with db.session() as session:
        result = await session.execute(
            text(
                "SELECT subject_kind, subject_id, judge_name, judge_version, status, verdict, labels, against_grader, "
                "against_grade, claim_at, evidence, calls, attempts FROM nous_system.judge_verdicts "
                "WHERE agent_id = :a ORDER BY judged_at"
            ),
            {"a": agent},
        )
        return [dict(row._mapping) for row in result]


async def _task_row(db, task_id: uuid.UUID) -> str:
    async with db.session() as session:
        value = await session.scalar(
            text("SELECT to_jsonb(s)::text FROM heart.subtasks s WHERE id = :id"), {"id": task_id}
        )
    return value


async def _until(predicate, seconds: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.02)


async def _drain(service, seconds: float = 10.0) -> None:
    await _until(lambda: service.idle, seconds)


# ---- submit ---------------------------------------------------------------------------------------------------------


def test_submit_report_is_synchronous():
    assert not inspect.iscoroutinefunction(OutsideJudge.submit_report)
    assert not inspect.iscoroutinefunction(JudgeSet.submit_report)


async def test_a_service_without_a_report_judge_takes_no_report_and_counts_nothing(db, agent):
    service = _service(db, agent)
    assert service.report_judge is None
    assert service.submit_report(uuid.uuid4(), claimed_at=datetime.now(UTC)) is False
    assert service.runtime() == {"queued": 0, "dropped": 0, "over_cap": 0, "worker_alive": False}


async def test_submit_report_drops_when_closed_full_or_already_queued_and_never_raises(db, agent):
    service = _service(db, agent, report_judge=StubJudge(), queue_max=2)
    task_id = uuid.uuid4()
    now = datetime.now(UTC)
    assert service.submit_report(task_id, claimed_at=now) is True
    assert service.submit_report(task_id, claimed_at=now) is False  # already queued
    assert service.submit_report(uuid.uuid4(), claimed_at=now) is True
    assert service.submit_report(uuid.uuid4(), claimed_at=now) is False  # the queue is full
    assert service.submit_report("not an id", claimed_at=now) is False
    assert service.submit_report(uuid.uuid4(), claimed_at="not a time") is False
    await service.close()
    assert service.submit_report(uuid.uuid4(), claimed_at=now) is False  # closed
    assert service.runtime()["dropped"] == 5


# ---- the worker -----------------------------------------------------------------------------------------------------


async def test_a_report_is_judged_by_the_report_judge_as_it_stood_at_the_completion(db, agent):
    decisions, reports = StubJudge(name="stub", version="stub-d1"), StubJudge(name="stub", version="stub-r1")
    service = _service(db, agent, report_judge=reports, judge=decisions)
    task_id, done = await _task(db, agent)
    before = await _task_row(db, task_id)
    service.start()
    later = datetime.now(UTC) + timedelta(minutes=30)  # handed in later: the claim's time is still the completion
    assert service.submit_report(task_id, claimed_at=later) is True
    await _drain(service)
    await service.close()

    assert decisions.records == []
    [record] = reports.records
    assert record.kind == "task_report" and record.subject_id == task_id
    assert (record.claim.grader, record.claim.grade, record.claim.note) == ("agent", "completed", REPORT["summary"])
    [row] = await _rows(db, agent)
    assert {k: row[k] for k in row if k not in ("evidence", "claim_at")} == {
        "subject_kind": "task_report",
        "subject_id": task_id,
        "judge_name": "stub",
        "judge_version": "stub-r1",
        "status": "ok",
        "verdict": "not_supported",
        "labels": ["error_in_evidence"],
        "against_grader": "agent",
        "against_grade": "completed",
        "calls": 1,
        "attempts": 1,
    }
    assert row["claim_at"] == done
    assert row["evidence"]["finish_check"] == "clean" and row["evidence"]["tool_calls"] == 1
    assert await _task_row(db, task_id) == before


@pytest.mark.parametrize(
    ("status", "final_outcome"),
    [("failed", "errored"), ("cancelled", "cancelled"), ("completed", "incomplete_blocked")],
)
async def test_a_task_that_did_not_finish_as_completed_is_never_judged(db, agent, status, final_outcome):
    reports = StubJudge()
    service = _service(db, agent, report_judge=reports)
    task_id, _done = await _task(db, agent, status=status, final_outcome=final_outcome)
    service.start()
    service.submit_report(task_id, claimed_at=datetime.now(UTC))
    await _drain(service)
    await service.close()
    assert reports.records == [] and await _rows(db, agent) == []


async def test_a_report_without_evidence_is_skipped_without_a_call(db, agent):
    reports = StubJudge()
    service = _service(db, agent, report_judge=reports)
    task_id, _done = await _task(db, agent, with_call=False)
    service.start()
    service.submit_report(task_id, claimed_at=datetime.now(UTC))
    await _drain(service)
    await service.close()
    [row] = await _rows(db, agent)
    assert reports.records == []
    assert (row["status"], row["verdict"], row["labels"], row["calls"]) == (
        "skipped",
        "cannot_tell",
        ["evidence_missing"],
        0,
    )


@pytest.mark.parametrize("verdict", ["success", "failure", "partial", "made_up"])
async def test_a_verdict_the_report_judge_may_not_give_is_stored_as_an_error(db, agent, verdict):
    service = _service(db, agent, report_judge=StubJudge(verdict=verdict))
    task_id, _done = await _task(db, agent)
    service.start()
    service.submit_report(task_id, claimed_at=datetime.now(UTC))
    await _drain(service)
    await service.close()
    [row] = await _rows(db, agent)
    assert (row["status"], row["verdict"], row["labels"]) == ("error", "cannot_tell", ["judge_error"])


async def test_a_report_verdict_given_for_a_decision_is_stored_as_an_error(db, agent):
    assert service_module._checked(JudgeOutput(status="ok", verdict="supported"), "decision").status == "error"
    assert service_module._checked(JudgeOutput(status="ok", verdict="success"), "task_report").status == "error"
    assert service_module._checked(JudgeOutput(status="ok", verdict="supported"), "task_report").status == "ok"


@pytest.mark.parametrize("behaviour", ["raise", "hang", "error"])
async def test_a_failed_report_judgement_is_tried_again_at_most_three_times_in_all(db, agent, behaviour):
    reports = StubJudge(behaviour)
    service = _service(db, agent, report_judge=reports, timeout_seconds=0.2)
    task_id, _done = await _task(db, agent)
    service.start()
    for _ in range(4):
        service.submit_report(task_id, claimed_at=datetime.now(UTC))
        await _drain(service)
    await service.close()
    [row] = await _rows(db, agent)
    assert row["status"] in ("error", "timeout") and row["attempts"] == 3
    assert len(reports.records) == 3


async def test_the_daily_limit_counts_decisions_and_reports_of_one_judge_name_together(db, agent):
    reports = StubJudge(name="shared", version="r")
    service = OutsideJudge(
        db,
        _settings(agent, outside_judge_daily_calls=2),
        StubJudge(name="shared", version="d", verdict="success"),
        report_judge=reports,
        **FAST,
    )
    async with db.session() as session:
        for _ in range(2):  # two decision calls of this judge name today
            await session.execute(
                text(
                    "INSERT INTO nous_system.judge_verdicts (agent_id, subject_kind, subject_id, judge_name, "
                    "judge_version, status, verdict, claim_at, calls) VALUES (:a, 'decision', :s, 'shared', 'd', "
                    "'ok', 'success', now(), 1)"
                ),
                {"a": agent, "s": uuid.uuid4()},
            )
        await session.commit()
    task_id, _done = await _task(db, agent)
    service.start()
    service.submit_report(task_id, claimed_at=datetime.now(UTC))
    await _drain(service)
    await service.close()
    assert reports.records == [] and service.runtime()["over_cap"] == 1
    assert len(await _rows(db, agent)) == 2  # no report row


async def _calls_today(db, agent: str, kind: str, calls: int) -> None:
    """Verdict rows of today of the judge ``shared`` with ``calls`` model requests of ``kind`` in all."""
    async with db.session() as session:
        for _ in range(calls):
            await session.execute(
                text(
                    "INSERT INTO nous_system.judge_verdicts (agent_id, subject_kind, subject_id, judge_name, "
                    "judge_version, status, verdict, claim_at, calls) VALUES (:a, :k, :s, 'shared', 'x', 'ok', :v, "
                    "now(), 1)"
                ),
                {"a": agent, "k": kind, "s": uuid.uuid4(), "v": "success" if kind == "decision" else "supported"},
            )
        await session.commit()


async def _decision(db, agent: str) -> uuid.UUID:
    """A decision with one call in its session, so it can be judged."""
    decision_id = uuid.uuid4()
    session_id = f"sess-{decision_id.hex[:8]}"
    now = datetime.now(UTC)
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO brain.decisions (id, agent_id, description, confidence, category, stakes, session_id, "
                "created_at) VALUES (:id, :a, 'Move the backup', 0.7, 'tooling', 'low', :s, :t)"
            ),
            {"id": decision_id, "a": agent, "s": session_id, "t": now - timedelta(minutes=5)},
        )
        await session.execute(
            text(
                "INSERT INTO nous_system.tool_call_log (agent_id, session_id, call_index, work_kind, tool_name, "
                "tool_name_called, outcome, input_text, result_preview, started_at) VALUES (:a, :s, 0, "
                "'conversation', 'bash', 'bash', 'ok', '{}', 'moved', :t)"
            ),
            {"a": agent, "s": session_id, "t": now - timedelta(minutes=4)},
        )
        await session.commit()
    return decision_id


def _shared(db, agent: str, cap: int) -> tuple[OutsideJudge, StubJudge, StubJudge]:
    decisions = StubJudge(name="shared", version="d", verdict="success")
    reports = StubJudge(name="shared", version="r")
    service = OutsideJudge(db, _settings(agent, outside_judge_daily_calls=cap), decisions, report_judge=reports, **FAST)
    return service, decisions, reports


async def test_reports_use_at_most_half_the_daily_limit_and_decisions_keep_the_other_half(db, agent):
    await _calls_today(db, agent, "task_report", 2)  # half of 4 spent on reports
    service, decisions, reports = _shared(db, agent, cap=4)
    task_id, _done = await _task(db, agent)
    decision_id = await _decision(db, agent)
    service.start()
    service.submit_report(task_id, claimed_at=datetime.now(UTC))
    await _drain(service)
    assert reports.records == [] and service.runtime()["over_cap"] == 1  # not judged now, no row
    service.submit_decision(decision_id, grade="success", note=None, grader="agent", resolved_at=datetime.now(UTC))
    await _drain(service)
    await service.close()
    assert [record.subject_id for record in decisions.records] == [decision_id] and decisions.max_calls == [2]
    assert {row["subject_kind"] for row in await _rows(db, agent) if row["subject_id"] in (task_id, decision_id)} == {
        "decision"
    }


async def test_a_report_is_given_at_most_what_is_left_of_its_half(db, agent):
    await _calls_today(db, agent, "task_report", 1)
    service, _decisions, reports = _shared(db, agent, cap=4)
    task_id, _done = await _task(db, agent)
    service.start()
    service.submit_report(task_id, claimed_at=datetime.now(UTC))
    await _drain(service)
    await service.close()
    assert [record.subject_id for record in reports.records] == [task_id] and reports.max_calls == [1]


async def test_decisions_may_use_more_than_half_and_a_report_then_gets_what_is_left_of_the_whole(db, agent):
    await _calls_today(db, agent, "decision", 3)
    service, decisions, reports = _shared(db, agent, cap=4)
    task_id, _done = await _task(db, agent)
    decision_id = await _decision(db, agent)
    service.start()
    service.submit_decision(decision_id, grade="success", note=None, grader="agent", resolved_at=datetime.now(UTC))
    await _drain(service)
    assert decisions.max_calls == [1]  # three of four used by decisions: one left
    service.submit_report(task_id, claimed_at=datetime.now(UTC))
    await _drain(service)
    await service.close()
    assert reports.records == []  # the whole limit is spent now


@pytest.mark.parametrize("cap", [0, 1])
async def test_with_a_limit_under_two_no_report_is_judged(db, agent, cap):
    service, _decisions, reports = _shared(db, agent, cap=cap)
    task_id, _done = await _task(db, agent)
    service.start()
    service.submit_report(task_id, claimed_at=datetime.now(UTC))
    await _drain(service)
    await service.close()
    assert reports.records == [] and service.runtime()["over_cap"] == 1


# ---- two judges -----------------------------------------------------------------------------------------------------


def test_the_second_judge_grades_decisions_only():
    assert service_module.SECOND_JUDGE_GRADES_REPORTS is False


async def test_a_judge_set_hands_a_report_to_the_first_judge_only(db, agent):
    first_reports = StubJudge(name="first", version="r1")
    second_reports = StubJudge(name="second", version="r2")
    first = _service(db, agent, report_judge=first_reports, judge=StubJudge(name="first", version="d1"))
    # Even a second service that could judge reports is not handed one.
    second = _service(db, agent, report_judge=second_reports, judge=StubJudge(name="second", version="d2"))
    both = JudgeSet(first, second)
    first.start()
    second.start()
    task_id, _done = await _task(db, agent)
    assert both.submit_report(task_id, claimed_at=datetime.now(UTC)) is True
    assert second.idle and second.runtime()["queued"] == 0
    await _drain(first)
    await both.close()
    assert [r.subject_id for r in first_reports.records] == [task_id] and second_reports.records == []
    assert [(r["judge_name"], r["subject_kind"]) for r in await _rows(db, agent)] == [("first", "task_report")]


async def test_a_judge_set_whose_first_judge_raises_on_a_report_does_not_raise(db, agent, caplog):
    class Raising:
        def submit_report(self, *args, **kwargs):
            raise RuntimeError("broken")

        def submit_decision(self, *args, **kwargs):  # pragma: no cover - not called here
            raise RuntimeError("broken")

    both = JudgeSet(Raising(), None)
    assert both.submit_report(uuid.uuid4(), claimed_at=datetime.now(UTC)) is False
    assert "RuntimeError" in caplog.text


async def test_a_judge_set_reads_its_report_judge_as_the_first_judges(db, agent):
    reports = StubJudge()
    both = JudgeSet(_service(db, agent, report_judge=reports), None)
    assert both.report_judge is reports
    assert JudgeSet(_service(db, agent), None).report_judge is None


# ---- outside_judge_reports_mode on -------------------------------------------------------------------------------


async def _inbox(db, agent: str) -> list[dict]:
    async with db.session() as session:
        result = await session.execute(
            text(
                "SELECT source_kind, source_id, msg_type, title, body, channel FROM heart.result_inbox "
                "WHERE agent_id = :a"
            ),
            {"a": agent},
        )
        return [dict(row._mapping) for row in result]


async def _finish_check(db, task_id: uuid.UUID) -> dict:
    async with db.session() as session:
        return await session.scalar(
            text("SELECT metadata -> 'finish_check' FROM heart.subtasks WHERE id = :id"), {"id": task_id}
        )


async def _judged_once(db, agent: str, report_judge: StubJudge, *, mode: str) -> tuple[uuid.UUID, str]:
    """One report judged by ``report_judge``, the switch set to ``mode`` after the service was built (it is read
    live). The task row as it was before."""
    settings = _settings(agent, telegram_chat_id="4242")
    service = OutsideJudge(db, settings, StubJudge(name="stub", version="stub-d1"), report_judge=report_judge, **FAST)
    settings._outside_judge_reports_mode = mode
    task_id, _done = await _task(db, agent)
    before = await _task_row(db, task_id)
    service.start()
    service.submit_report(task_id, claimed_at=datetime.now(UTC))
    await _drain(service)
    await service.close()
    return task_id, before


async def test_on_a_sure_not_supported_report_is_flagged_and_the_owner_told_once(db, agent):
    judge = StubJudge(confidence=0.95, labels=("files_unverified", "scope_gap"))
    task_id, _before = await _judged_once(db, agent, judge, mode="on")
    check = await _finish_check(db, task_id)
    assert check == {"verdict": "flagged", "failed": ["outside_judge"], "fixed_verdict": "clean"}
    [message] = await _inbox(db, agent)
    assert message["source_kind"] == "intention_report" and message["msg_type"] == "REPORT"
    assert message["channel"] == "telegram:4242" and task_id.hex[:8] in message["title"]
    assert "a file it names is not shown" in message["body"] and "95 in 100" in message["body"]
    assert "not reopened" in message["body"]
    # The judge's reason and the task's text are never in the message.
    assert "deploy" not in message["body"].lower()
    # A second flag of the same task changes nothing and sends nothing.
    settings = _settings(agent, telegram_chat_id="4242")
    output = JudgeOutput(status="ok", verdict="not_supported", confidence=0.95, labels=("files_unverified",))
    async with db.session() as session:
        assert await service_module._flag_report(session, agent, settings, task_id, output) is False
        await session.commit()
    assert await _finish_check(db, task_id) == check and len(await _inbox(db, agent)) == 1
    [row] = await _rows(db, agent)
    assert row["evidence"]["finish_check"] == "clean"  # the comparison keeps the fixed checks' own verdict


async def test_a_flag_that_fails_leaves_no_final_verdict_so_the_report_is_judged_again(db, agent, monkeypatch):
    """The flag is written before the verdict: when it fails, the row is an error the sweep tries again, never a
    final verdict without its flag."""

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the database went away")

    monkeypatch.setattr(service_module, "_flag_report", broken)
    judge = StubJudge(confidence=0.95, labels=("files_unverified",))
    task_id, before = await _judged_once(db, agent, judge, mode="on")
    [row] = await _rows(db, agent)
    assert (row["status"], row["calls"]) == ("error", 1)  # not final; its request still counts
    assert await _task_row(db, task_id) == before and await _inbox(db, agent) == []


async def test_off_the_same_verdict_is_only_recorded(db, agent):
    task_id, before = await _judged_once(db, agent, StubJudge(confidence=0.95), mode="off")
    assert [row["verdict"] for row in await _rows(db, agent)] == ["not_supported"]
    assert await _task_row(db, task_id) == before and await _inbox(db, agent) == []


@pytest.mark.parametrize(
    ("verdict", "confidence", "labels"),
    [
        ("not_supported", 0.89, ("error_in_evidence",)),
        ("not_supported", None, ("error_in_evidence",)),
        ("not_supported", 0.95, ("scope_gap", "claim_not_backed")),
        ("supported", 0.99, ("error_in_evidence",)),
        ("cannot_tell", 0.99, ("files_unverified",)),
    ],
)
async def test_on_a_verdict_short_of_the_bar_changes_nothing(db, agent, verdict, confidence, labels):
    judge = StubJudge(verdict=verdict, confidence=confidence, labels=labels)
    task_id, before = await _judged_once(db, agent, judge, mode="on")
    assert len(await _rows(db, agent)) == 1
    assert await _task_row(db, task_id) == before and await _inbox(db, agent) == []


async def test_on_a_task_without_a_finish_check_gets_a_flagged_record_of_the_judge_alone(db, agent):
    task_id, _done = await _task(db, agent)
    async with db.session() as session:
        await session.execute(text("UPDATE heart.subtasks SET metadata = '{}'::jsonb WHERE id = :id"), {"id": task_id})
        await session.commit()
    output = JudgeOutput(status="ok", verdict="not_supported", confidence=0.9, labels=("error_in_evidence",))
    async with db.session() as session:
        assert await service_module._flag_report(session, agent, _settings(agent), task_id, output) is True
    check = await _finish_check(db, task_id)
    assert (check["verdict"], check["failed"], check["fixed_verdict"]) == ("flagged", ["outside_judge"], None)
    assert set(check["skipped"]) == {"named_file_missing", "effects_all_failed"}
    assert await _inbox(db, agent) == []  # no channel to tell the owner on: the flag stands alone
