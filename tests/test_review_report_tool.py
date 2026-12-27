"""The strict report tool of a team review role's run (nous.api.subtask_tools, nous.goals.review_judge), no database."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import jsonschema
import pytest

from nous import team_handoff, team_task, worker_options
from nous.api.anthropic_client import ApiResponse
from nous.api.runner import AgentRunner, Conversation, Message, report_format
from nous.api.subtask_tools import (
    SUBMIT_FINAL_REPORT_SCHEMA,
    build_submit_final_report_schema,
    build_typed_report_schema,
)
from nous.config import Settings
from nous.goals import review_judge as j
from nous.handlers import job_lessons, subtask_executor
from nous.heart.subtask_report import SubtaskReport
from nous.heart.subtask_validator import validate_report

DIGEST = "a" * 64
CITE = {"file": "out/app.py", "line": 2, "quote": "return a - b"}
SAID = "I read every file of the work and it does what the owner asked for."
IDS = ["F1", "F2", "F12"]


def finding(fid: str) -> dict:
    return {"id": fid, "severity": "P3", **CITE, "claim": "a note"}


def head(role: str, exchange: int = 1) -> dict:
    return {"role": role, "exchange": exchange, "digest": DIGEST}


def approve(*ids: str) -> dict:
    return {**head("reviewer"), "verdict": "approve", "findings": [finding(i) for i in ids], "responses": []}


def verdicts(*ids: str) -> dict:
    return {**head("critic"), "verdicts": [{"id": i, "verdict": "AGREE", "why": ""} for i in ids]}


TOOLS = {
    "reviewer": build_typed_report_schema("review", j.envelope_schema("reviewer", 1, DIGEST)),
    "critic": build_typed_report_schema("review", j.envelope_schema("critic", 1, DIGEST, IDS)),
    "critic of the approval": build_typed_report_schema("review", j.envelope_schema("critic", 1, DIGEST, [j.APPROVAL])),
    "reviewer, later": build_typed_report_schema("review", j.envelope_schema("reviewer", 2, DIGEST)),
    "reviewer, later, no new findings": build_typed_report_schema(
        "review", j.envelope_schema("reviewer", 2, DIGEST, new_findings=False)
    ),
}

# What the API's strict mode takes (docs: structured outputs, schema rules).
TAKEN = {
    "type",
    "description",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "pattern",
} | {"minItems"}


def optional_fields(node: dict) -> int:
    """Check ``node`` against the strict rules; how many optional fields it has."""
    if "anyOf" in node:  # beside annotations only
        assert set(node) <= {"anyOf", "description"}
        return sum(map(optional_fields, node["anyOf"]))
    assert set(node) <= TAKEN, set(node) - TAKEN
    assert isinstance(node["type"], str)
    for value in [*node.get("enum", ["x"]), node.get("const", "x")]:
        assert isinstance(value, str | int)
    assert node.get("enum", ["x"])  # an empty one is refused
    assert not any(part in node.get("pattern", "") for part in ("(?", "\\b", "\\B", "\\1", "{"))
    assert node.get("minItems", 0) in (0, 1)
    if node["type"] == "array":
        return optional_fields(node["items"])
    if node["type"] != "object":
        return 0
    assert node["additionalProperties"] is False and set(node["required"]) <= set(node["properties"])
    return len(node["properties"]) - len(node["required"]) + sum(map(optional_fields, node["properties"].values()))


@pytest.mark.parametrize("role", TOOLS)
def test_the_review_report_tool_keeps_to_the_strict_rules(role):
    tool = TOOLS[role]
    assert tool["strict"] is True and tool["name"] == SUBMIT_FINAL_REPORT_SCHEMA["name"]
    assert tool["input_schema"]["required"] == list(tool["input_schema"]["properties"]) == ["summary", "review"]
    shape = report_format(tool["input_schema"])  # the request for the report as JSON carries the tools too
    assert shape["schema"] == tool["input_schema"]
    assert optional_fields(tool["input_schema"]) + optional_fields(shape["schema"]) <= 24


def test_only_a_review_tool_is_strict_and_the_others_are_unchanged():
    assert build_submit_final_report_schema(False) == SUBMIT_FINAL_REPORT_SCHEMA
    assert "strict" not in SUBMIT_FINAL_REPORT_SCHEMA and "strict" not in build_submit_final_report_schema(True)
    assert "review" not in SUBMIT_FINAL_REPORT_SCHEMA["input_schema"]["properties"]
    assert SUBMIT_FINAL_REPORT_SCHEMA["input_schema"]["properties"]["summary"]["minLength"] == 50


@pytest.mark.parametrize(
    ("role", "review", "ok"),
    [
        ("reviewer", approve(), True),
        ("reviewer", approve("F1", "F99"), True),
        ("reviewer", approve("N1"), False),
        ("reviewer", approve("F0"), False),
        ("reviewer", approve() | {"digest": "b" * 64}, False),
        ("reviewer", approve() | {"exchange": 2}, False),
        ("reviewer", approve() | {"note": "x"}, False),
        ("critic", verdicts(*IDS), True),
        ("critic", verdicts(*IDS, j.APPROVAL), False),
        ("critic", verdicts("F3"), False),
        ("critic", verdicts(), False),
        ("critic of the approval", verdicts(j.APPROVAL), True),
    ],
)
def test_what_the_schema_takes_the_judge_takes_too(role, review, ok):
    report = {"summary": SAID, "review": review}
    assert jsonschema.Draft202012Validator(TOOLS[role]["input_schema"]).is_valid(report) is ok
    if ok:
        turn = j.parse(SAID, role=role.split()[0], exchange=1, digest=DIGEST, review=review)
        assert turn.model_dump(exclude_unset=True) == review


def test_an_answer_with_a_severity_and_a_citation_fits_both():
    answered = {"id": "F1", "action": "maintain", "why": "w", "severity": "P2", "cite": CITE}
    review = {**head("reviewer", 2), "verdict": "findings", "findings": [], "responses": [answered]}
    jsonschema.validate(review, j.envelope_schema("reviewer", 2, DIGEST))
    assert j.parse(SAID, role="reviewer", exchange=2, digest=DIGEST, review=review).responses[0].severity == "P2"
    disputed = {"id": "F1", "verdict": "DISAGREE_EVIDENCE", "why": "w", "severity": "P2", "cite": CITE}
    review = {**head("critic"), "verdicts": [disputed]}
    jsonschema.validate(review, j.envelope_schema("critic", 1, DIGEST, ["F1"]))
    assert j.parse(SAID, role="critic", exchange=1, digest=DIGEST, review=review).verdicts[0].cite.line == 2


def test_the_critics_ids_are_those_its_check_expects():
    state = j.State()
    j.apply(state, j.parse("", role="reviewer", exchange=1, digest=DIGEST, review=approve("F1", "F2")), FROZEN)
    schema = j.envelope_schema("critic", 1, DIGEST, j.to_judge(state))
    assert schema["properties"]["verdicts"]["items"]["properties"]["id"]["enum"] == j.to_judge(state) == ["F1", "F2"]


def test_a_later_review_names_only_new_findings_or_has_no_field():
    # G-0031 cycle 5: exchange 2's schema said "every finding goes here", and R listed F1-F5 again
    later = j.envelope_schema("reviewer", 2, DIGEST)["properties"]["findings"]["description"]
    assert "Only findings new in this review" in later and "Never list an earlier finding again" in later
    closed = j.envelope_schema("reviewer", 2, DIGEST, new_findings=False)
    assert "findings" not in closed["properties"] and closed["additionalProperties"] is False
    answered = {"id": "F3", "action": "maintain", "why": "w", "severity": "P1", "cite": CITE}
    review = {**head("reviewer", 2), "verdict": "findings", "responses": [answered]}
    jsonschema.validate(review, closed)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(review | {"findings": [finding("F3")]}, closed)
    turn = j.parse(SAID, role="reviewer", exchange=2, digest=DIGEST, review=review)
    assert turn.findings == [] and turn.model_dump(exclude_unset=True) == review
    assert "findings" in j.envelope_schema("reviewer", 1, DIGEST, new_findings=False)["properties"]  # exchange 1 lists


FROZEN = {"out/app.py": ["def add(a, b):", "    return a - b"]}


def test_parse_reads_the_field_first_and_the_block_without_one():
    block = f"Done.\n{j.MARKER}\n" + json.dumps(approve("F2"))
    asked = {"role": "reviewer", "exchange": 1, "digest": DIGEST}
    assert [f.id for f in j.parse(block, **asked, review=approve("F1")).findings] == ["F1"]
    assert [f.id for f in j.parse(block, **asked).findings] == ["F2"]
    with pytest.raises(j.Malformed, match=r"^the review field is not a valid reviewer envelope: findings\[0\].id 'N1'"):
        j.parse(block, **asked, review=approve("N1"))  # a bad field is never passed over for the block
    with pytest.raises(j.Malformed, match="the envelope says exchange 2"):
        j.parse("", **asked, review=approve() | {"exchange": 2})


def test_the_role_is_told_the_field_and_an_older_review_the_block():
    for role in ("reviewer", "critic"):
        new, old = (j.envelope_spec(role, 1, DIGEST, notes_enabled=on) for on in (True, False))
        assert "`review` field of submit_final_report" in new and j.MARKER not in new
        assert f"a line that says only {j.MARKER}" in old and "`review`" not in old


def test_a_review_field_is_stored_for_a_review_run_only():
    report = {"summary": SAID, "review": approve("F1")}
    assert validate_report(report, min_summary_chars=50).outcome == "validation_failed"
    taken = validate_report(report, min_summary_chars=50, review_accepted=True)
    assert taken.ok and taken.report.model_dump(mode="json")["review"] == approve("F1")
    assert "review" not in SubtaskReport(summary=SAID).model_dump()


# ---- the run ------------------------------------------------------------------------------------------------------


def a_run(**meta) -> SimpleNamespace:
    root = uuid4()
    return SimpleNamespace(
        id=uuid4(),
        task="review",
        frame_type="task",
        model="claude-sonnet-5-5",
        output_format=None,
        success_criteria=None,
        started_at=None,
        timeout_seconds=600,
        metadata_={
            "intention": {"id": str(uuid4()), "root_id": str(root), "authority": "internal_only"},
            **team_task.build_stamp(team_task.TeamTask(uuid4(), root, 3, 100_000)),
            **worker_options.build_stamp(None, ("read_goal_file",)),
            "max_attempts": 1,
            **meta,
        },
    )


REVIEW = {team_task.REVIEW_KEY: str(uuid4())}
TYPED = {**REVIEW, team_task.REVIEW_SCHEMA_KEY: j.envelope_schema("reviewer", 1, DIGEST)}


@pytest.fixture
def executed(monkeypatch):
    """``execute_hardened`` on a run whose model sends ``reports`` in turn: the tool it was offered, what each report
    was told, and what was stored."""

    async def nothing(*_a, **_k) -> str:
        return ""

    monkeypatch.setattr(worker_options, "worker_block", nothing)
    monkeypatch.setattr(team_task, "run_block", nothing)
    monkeypatch.setattr(job_lessons, "job_lessons_block", nothing)
    asked = AsyncMock(return_value=None)
    monkeypatch.setattr(team_task, "_review_hooks", (AsyncMock(), asked))

    async def execute(run, *reports):
        told, tools = [], []

        async def run_turn(**kwargs):
            tool, executor = kwargs["extra_tools"]["submit_final_report"]
            tools.append(tool)
            told.extend([await executor(**report) for report in reports])
            return "", None, {"input_tokens": 1, "output_tokens": 1, "tool_calls": 1}

        heart = MagicMock()
        heart.subtasks.complete, heart.subtasks.fail = AsyncMock(), AsyncMock()
        _, result = await subtask_executor.execute_hardened(
            run, "subtask-1", runner=SimpleNamespace(run_turn=run_turn), heart=heart, settings=Settings(_env_file=None)
        )
        stored = heart.subtasks.complete.await_args
        return tools[0], told, result, stored.kwargs["report_jsonb"] if stored else None, asked

    return execute


async def test_a_review_run_gets_the_strict_tool_and_its_envelope_is_stored(executed):
    tool, told, result, stored, asked = await executed(a_run(**TYPED), {"summary": SAID, "review": approve("F1")})
    assert tool == TOOLS["reviewer"] and result.ok, result
    assert told == [("Report received. Subtask will terminate.", False)]
    assert stored["review"] == approve("F1") and asked.await_args.args[1]["review"] == approve("F1")


async def test_a_short_or_incomplete_report_is_sent_again_in_the_same_run(executed):
    good = {"summary": SAID, "review": approve()}
    _, told, result, stored, asked = await executed(
        a_run(**TYPED), {"summary": "Approved.", "review": approve()}, {"summary": SAID}, good
    )
    assert "summary_too_short" in told[0][0] and "`review` field is missing" in told[1][0]
    assert [error for _, error in told] == [True, True, False]
    assert result.ok and stored["review"] == approve() and asked.await_count == 1


async def test_a_review_runs_prompt_never_sends_its_findings_to_the_summary():
    """Every other worker is told that its reader sees the summary only: a review role's notes would be lost there."""
    settings = Settings(_env_file=None, subtask_hardening_enabled=True)
    settings._worker_options_mode = "on"
    typed, older = [await worker_options.worker_block(None, settings, a_run(**meta)) for meta in (TYPED, REVIEW)]
    assert "`review` field" in typed and "incomplete" not in typed and "findings, with their sources" not in typed
    assert older == worker_options.render_block(None, ("read_goal_file",))
    assert "sees `summary` only" in older and "incomplete=true" in older
    assert (
        "numbered F1, F2"
        in TOOLS["reviewer"]["input_schema"]["properties"]["review"]["properties"]["findings"]["description"]
    )


@pytest.mark.parametrize("meta", [{}, REVIEW, {team_task.REVIEW_SCHEMA_KEY: TYPED[team_task.REVIEW_SCHEMA_KEY]}])
async def test_any_other_run_has_no_review_field(executed, meta):
    """A member's task, a role's run queued before the field, and a schema on a run that is not a review's."""
    plain = copy.deepcopy(SUBMIT_FINAL_REPORT_SCHEMA)
    tool, _, result, _, _ = await executed(a_run(**meta), {"summary": SAID, "review": approve()})
    assert tool == (plain if meta is REVIEW else team_handoff.schema(plain)) and result.outcome == "validation_failed"
    _, _, result, stored, _ = await executed(a_run(**meta), {"summary": SAID})
    assert result.ok and "review" not in stored


@pytest.mark.parametrize("reason", [False, True])
@pytest.mark.parametrize("in_words", [False, True])
async def test_strict_reaches_the_request_and_the_report_as_json_still_works(reason, in_words):
    """The tool as the API client is given it, beside another tool, with and without F108's reason field; and a run that
    ends twice in words is asked for the same schema as JSON, which comes back as the report."""
    other = {"name": "read_goal_file", "description": "d", "input_schema": {"type": "object", "properties": {}}}
    settings = Settings(
        _env_file=None,
        model="claude-sonnet-5-5",
        tool_reason_enabled=reason,
        compaction_enabled=False,
        api_background_streaming_enabled=False,
        execution_ledger_enabled=False,
        claim_verification_enabled=False,
    )
    runner = AgentRunner(cognitive=MagicMock(), brain=MagicMock(), heart=MagicMock(), settings=settings)
    runner._dispatcher = MagicMock()
    runner._dispatcher.available_tools = MagicMock(return_value=[other])
    report = {"summary": SAID, "review": approve("F1")}

    def words(text: str) -> ApiResponse:
        return ApiResponse(content=[{"type": "text", "text": text}], stop_reason="end_turn", usage={})

    call = {"type": "tool_use", "id": "t1", "name": "submit_final_report", "input": report}
    runner._api = AsyncMock()
    runner._api.call = AsyncMock(
        side_effect=[words("I approve."), words("I do."), words(json.dumps(report))]
        if in_words
        else [ApiResponse(content=[call], stop_reason="tool_use", usage={})]
    )
    got = []

    async def take(**kwargs):
        got.append(kwargs)
        return "Report received.", False

    conversation = Conversation(session_id="s")
    conversation.messages.append(Message(role="user", content="review"))
    context = replace(subtask_executor.ExecutionContext.for_subtask(a_run(**TYPED), "subtask-1"), worker_tools=None)
    await runner._tool_loop(
        system_prompt="sys",
        conversation=conversation,
        frame_id="task",
        is_subtask=True,
        extra_tools={"submit_final_report": (TOOLS["reviewer"], take)},
        context=context,
        token_cap=10**9,
    )
    assert got == [report]
    for sent in runner._api.call.await_args_list:
        tools = {t["name"]: t for t in sent.args[0]["tools"]}
        assert tools["submit_final_report"]["strict"] is True
        assert all("strict" not in t for name, t in tools.items() if name != "submit_final_report")
        optional_fields(tools["submit_final_report"]["input_schema"])
        assert ("reason" in tools["submit_final_report"]["input_schema"]["required"]) is reason
    if in_words:
        shape = runner._api.call.await_args.args[0]["output_config"]["format"]
        assert shape == {"type": "json_schema", "schema": TOOLS["reviewer"]["input_schema"]}


def test_the_client_hands_the_tool_on_as_it_is():
    from nous.api.anthropic_client import SdkAnthropicClient

    payload = {"model": "m", "max_tokens": 1, "system": [], "messages": [], "tools": [TOOLS["critic"]]}
    assert SdkAnthropicClient._payload_to_kwargs(None, payload)["tools"] == [TOOLS["critic"]]
