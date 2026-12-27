"""Every structured background call sends a strict tool where the API can express its schema, and checks the answer.

The API's own acceptance of the schemas cannot be tested here: each was sent once, live, before the merge.
"""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import test_f031_consolidation as f031
from test_review_report_tool import optional_fields

import nous
import nous.handlers as h
from nous.api.anthropic_client import ApiResponse, SdkAnthropicClient
from nous.api.strict_schema import report_format
from nous.cognitive import epistemic, promise_classifier
from nous.goals import assistance
from nous.handlers import enumerative_extractor, job_fixes, sleep_handler, strategy_card_distiller
from nous.heart import actionability, date_window, entity_profile, facts, profile_card
from nous.judge import brief_judge, instructions, model_judge

OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"

# Every schema given to the helper in nous/, by the module that gives it.
STRICT: dict[Any, list[dict[str, Any]]] = {
    epistemic: [epistemic._EPISTEMIC_TOOL["input_schema"]],
    promise_classifier: [
        promise_classifier.OUTPUT_SCHEMA,
        promise_classifier.BACKING_SCHEMA,
        promise_classifier.REPEAT_SCHEMA,
    ],
    assistance: [assistance.ADVICE],
    job_fixes: [job_fixes._CHANGE_REVIEW_SCHEMA],
    sleep_handler: [
        sleep_handler._REFLECTION_SCHEMA,
        sleep_handler._CONTRADICTION_RESOLUTION_SCHEMA,
        sleep_handler._CLUSTER_MERGE_SCHEMA,
        sleep_handler._CLUSTER_MERGE_SCHEMA_KEEP_DATES,
    ],
    strategy_card_distiller: [strategy_card_distiller._CARD_SCHEMA],
    actionability: [actionability._LLM_CLASSIFIER_SCHEMA],
    date_window: [date_window._WINDOW_SCHEMA],
    entity_profile: [entity_profile._PROFILE_SCHEMA],
    facts: [facts._SUPERSESSION_CLASSIFIER_SCHEMA, facts._CORRECTION_CLASSIFIER_SCHEMA, facts._DEDUP_TIEBREAKER_SCHEMA],
    profile_card: [profile_card._CARD_SCHEMA],
    brief_judge: [instructions.BRIEF_OUTPUT_SCHEMA],
    model_judge: [instructions.OUTPUT_SCHEMA, instructions.REPORT_OUTPUT_SCHEMA],
}
# Sent as they are, without strict: their types are lists (["string", "null"]).
NOT_STRICT = [
    enumerative_extractor._EXTRACTION_SCHEMA,
    enumerative_extractor._EXTRACTION_SCHEMA_INTERVALS,
    enumerative_extractor._EXTRACTION_SCHEMA_EXACT_DAYS,
]
SCHEMAS = [(f"{module.__name__}[{i}]", schema) for module, held in STRICT.items() for i, schema in enumerate(held)]


@pytest.mark.parametrize("schema", [s for _, s in SCHEMAS], ids=[name for name, _ in SCHEMAS])
def test_every_schema_keeps_to_the_strict_rules(schema):
    sent = report_format(schema)["schema"]
    assert 2 * optional_fields(sent) <= 24  # a request for JSON holds it twice: the tool and the format
    assert 2 * json.dumps(sent).count('"anyOf"') <= 16  # a list of types, the other union, is refused before this
    for values in _enums(sent):
        assert len({str(v).lower() for v in values}) == len(values), "values that differ only in case are one value"


def _enums(node: Any) -> list[list[Any]]:
    if isinstance(node, list):
        return [found for item in node for found in _enums(item)]
    if not isinstance(node, dict):
        return []
    here = [node["enum"]] if isinstance(node.get("enum"), list) else []
    return here + [found for item in node.values() for found in _enums(item)]


def test_the_extractors_schemas_are_sent_without_strict():
    assert [report_format(schema) for schema in NOT_STRICT] == [None] * 3


def test_every_module_that_calls_the_helper_is_listed_here():
    root = Path(nous.__file__).parent
    calling = {
        ".".join(("nous", *path.relative_to(root).with_suffix("").parts))
        for path in root.rglob("*.py")
        if "call_background_llm_structured" in (text := path.read_text("utf-8"))
        and any(
            isinstance(node, ast.Call) and getattr(node.func, "id", None) == "call_background_llm_structured"
            for node in ast.walk(ast.parse(text))
        )
    }
    assert calling == {module.__name__ for module in (*STRICT, enumerative_extractor)}


# ---- the helper -----------------------------------------------------------------------------------------------------

SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "enum": ["KEEP", "DROP"]},
        "score": {"type": "number", "minimum": 0, "maximum": 1},
        "lines": {
            "type": "array",
            "maxItems": 1,
            "items": {
                "type": "object",
                "properties": {"text": {"type": "string", "maxLength": 3}, "kind": {"type": "string", "enum": ["a"]}},
                "required": ["text"],
            },
        },
    },
    "required": ["label"],
}
GOOD = {"label": "KEEP", "score": 0.5, "lines": [{"text": "abc", "kind": "a"}]}
WORDS = {"type": "text", "text": "I would keep it."}


def said(*blocks: dict[str, Any], stop: str = "end_turn") -> ApiResponse:
    return ApiResponse(content=list(blocks), stop_reason=stop, usage={"input_tokens": 10, "output_tokens": 2})


def called(answer: Any) -> ApiResponse:
    return said({"type": "tool_use", "id": "t", "name": "judge", "input": answer}, stop="tool_use")


def as_json(answer: Any) -> ApiResponse:
    return said({"type": "text", "text": json.dumps(answer)})


class Client:
    supports_call_context = True

    def __init__(self, *replies: ApiResponse) -> None:
        self.replies, self.sent, self.contexts = list(replies), [], []

    async def call(self, payload, call_context=None):
        self.sent.append(payload)
        self.contexts.append(call_context)
        return self.replies.pop(0)


async def ask(client: Client, model: str = HAIKU, schema: dict[str, Any] = SCHEMA, **kwargs: Any):
    return await h.call_background_llm_structured(
        client, model, "You judge.", "A fact.", "judge", "Judge.", schema, **kwargs
    )


async def test_the_tool_is_strict_and_its_limits_are_the_callers():
    over = {**GOOD, "score": 7, "lines": [{"text": "far over three"}, {"text": "two"}]}
    client = Client(called(over))
    assert await ask(client) == over
    [payload] = client.sent
    assert payload["tools"] == [
        {"name": "judge", "description": "Judge.", "strict": True, "input_schema": report_format(SCHEMA)["schema"]}
    ]
    assert payload["tool_choice"] == {"type": "tool", "name": "judge"} and "output_config" not in payload


async def test_a_schema_strict_cannot_hold_is_sent_and_read_as_before():
    loose = {"type": "object", "properties": {"day": {"type": ["string", "null"], "enum": ["x", None]}}, "required": []}
    client = Client(called({"day": "y", "more": 1}))
    assert await ask(client, schema=loose) == {"day": "y", "more": 1}
    assert client.sent[0]["tools"] == [{"name": "judge", "description": "Judge.", "input_schema": loose}]


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ({**GOOD, "label": "SECRET"}, "schema: $.label breaks enum"),
        ({**GOOD, "score": "SECRET"}, "schema: $.score breaks type"),
        ({**GOOD, "lines": [{"kind": "a"}]}, "schema: $.lines[0] breaks required"),
        ({**GOOD, "lines": [{"text": "a", "kind": "SECRET"}]}, "schema: $.lines[0].kind breaks enum"),
        ({**GOOD, "SECRET": 1}, "schema: $ breaks additionalProperties"),
        ({"score": 1}, "stop_reason=tool_use, blocks=['tool_use'], missing=['label']"),
    ],
)
async def test_an_answer_outside_the_schema_is_no_answer_and_says_why_without_its_text(answer, why, caplog):
    failure: list[str] = []
    with caplog.at_level(logging.WARNING, logger="nous.handlers"):
        assert await ask(Client(called(answer)), failure_out=failure) is None
    assert failure == [why] and why in caplog.text and "SECRET" not in caplog.text


async def test_an_enums_value_in_another_case_is_the_listed_one():
    answer = {"label": "keep", "lines": [{"text": "KEEP", "kind": "A"}]}
    assert await ask(Client(called(answer))) == {"label": "KEEP", "lines": [{"text": "KEEP", "kind": "a"}]}


@pytest.mark.parametrize("model", [OPUS, SONNET])
async def test_a_model_that_only_writes_words_is_asked_once_more_for_json(model):
    client, usage = Client(said(WORDS), as_json(GOOD)), {}
    assert await ask(client, model, usage_out=usage) == GOOD
    asked, again = client.sent
    assert "tool_choice" not in asked and "output_config" not in asked
    assert again["tool_choice"] == {"type": "none"} and again["tools"] == asked["tools"]
    assert again["output_config"] == {"format": report_format(SCHEMA)}
    assert "cannot be called now" in again["system"][-1]["text"] and "Respond only by" not in str(again["system"])
    assert usage == {"requests": 2, "input_tokens": 20, "output_tokens": 4}
    assert len({context.group_id for context in client.contexts}) == 1 and client.contexts[1].is_fallback
    # The SDK backend hands both on as they are.
    kwargs = SdkAnthropicClient._payload_to_kwargs(None, again)
    assert (kwargs["tools"], kwargs["tool_choice"], kwargs["output_config"]) == (
        again["tools"],
        again["tool_choice"],
        again["output_config"],
    )


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (as_json({**GOOD, "label": "OTHER"}), "schema: $.label breaks enum"),
        (as_json([GOOD]), "schema: $ breaks type"),
        (said(WORDS), "as JSON: the text is no JSON"),
        (said({"type": "text", "text": json.dumps(GOOD)}, stop="max_tokens"), "as JSON: stop_reason=max_tokens"),
    ],
)
async def test_the_json_is_checked_as_the_tools_input_is(reply, why):
    failure: list[str] = []
    assert await ask(Client(said(WORDS), reply), SONNET, failure_out=failure) is None
    assert failure == [why]


@pytest.mark.parametrize(
    ("model", "first", "kwargs"),
    [
        (SONNET, said(WORDS), {"max_requests": 1}),
        (SONNET, said(WORDS, stop="max_tokens"), {}),
        (SONNET, said(WORDS, stop="refusal"), {}),
        (SONNET, called({**GOOD, "label": "OTHER"}), {}),
        (SONNET, said(WORDS), {"schema": NOT_STRICT[0]}),
        (HAIKU, said(WORDS), {}),
    ],
    ids=["no request left", "cut off", "refused", "bad value", "not strict", "a model that can be forced"],
)
async def test_nothing_else_is_asked_again(model, first, kwargs):
    client = Client(first)
    assert await ask(client, model, **kwargs) is None
    assert len(client.sent) == 1


@pytest.mark.parametrize(
    ("judge", "graded"),
    [(model_judge.BackgroundModelJudge, "failure"), (model_judge.BackgroundModelReportJudge, "not_supported")],
)
async def test_the_judges_take_the_answer_given_as_json_within_their_request_limit(judge, graded, monkeypatch):
    monkeypatch.setattr(model_judge, "render_record", lambda record: "{}")
    verdict = as_json({"verdict": graded, "confidence": 0.7})
    for limit, result in ((2, ("ok", graded, 2)), (None, ("ok", graded, 2)), (1, ("error", "cannot_tell", 1))):
        client = Client(said(WORDS), verdict)
        out = await judge(client, SONNET).grade(SimpleNamespace(subject_id="s"), timeout=5, max_calls=limit)
        assert (out.status, out.verdict, out.calls) == result and len(client.sent) == result[2]


async def test_the_brief_judge_takes_the_answer_given_as_json():
    payload = brief_judge.BriefPayload(
        goal_title="g", goal_done_when="d", member="m", title="t", done_when="dw", brief="Ring Ada on 555 0100."
    )
    detail = {"quote": "555 0100", "kind": "contact", "why": "not needed"}
    for answer, result in ((as_json({"details": [detail]}), "found"), (as_json({"details": []}), "clean")):
        out = await brief_judge.check_brief(Client(said(WORDS), answer), SONNET, payload)
        assert (out.result, out.calls) == (result, 2)
    out = await brief_judge.check_brief(Client(said(WORDS), said(WORDS)), SONNET, payload)
    assert (out.result, out.reason, out.calls) == ("unavailable", "malformed", 2)


# ---- the sleep cycle and the fact classifiers -----------------------------------------------------------------------

VERDICT = {"action": "SUPERSEDE_A", "confidence": 0.9, "reason": "SECRET"}


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ({**VERDICT, "action": "DELETE_BOTH"}, "schema: $.action breaks enum"),
        ({**VERDICT, "confidence": 85}, "confidence: not from 0 to 1"),
        ({"action": "SUPERSEDE_A"}, "missing=['confidence', 'reason']"),
        (None, "blocks=['text']"),
    ],
)
async def test_a_contradiction_with_no_usable_verdict_is_logged_and_counted(answer, why, caplog):
    ids = uuid4(), uuid4()
    pair = {"fact1_id": ids[0], "fact2_id": ids[1], "content1": "A", "content2": "B", "date1": "2026-03-01"}
    heart, _ = f031.TestContradictionResolution._heart_with_session(*ids, {**pair, "date2": "2026-03-15"})
    handler, *_ = f031._make_sleep_handler(
        heart=heart, llm_client=Client(said(WORDS) if answer is None else called(answer))
    )
    stats: dict[str, Any] = {}
    with caplog.at_level(logging.WARNING, logger="nous.handlers.sleep_handler"):
        assert await handler._phase_resolve_contradictions(stats) is True
    heart.facts.apply_supersession.assert_not_called()
    assert (stats["contradictions_found"], stats["contradictions_resolved"], stats["contradictions_skipped"]) == (
        1,
        0,
        1,
    )
    [line] = [r.getMessage() for r in caplog.records if r.name == "nous.handlers.sleep_handler"]
    assert why in line and all(str(i) in line for i in ids) and "SECRET" not in line


async def test_an_action_the_helper_let_through_is_still_checked(monkeypatch):
    monkeypatch.setattr(
        sleep_handler, "call_background_llm_structured", AsyncMock(return_value={**VERDICT, "action": "DELETE_BOTH"})
    )
    ids = uuid4(), uuid4()
    pair = {"fact1_id": ids[0], "fact2_id": ids[1], "content1": "A", "content2": "B", "date1": "x", "date2": "y"}
    heart, _ = f031.TestContradictionResolution._heart_with_session(*ids, pair)
    handler, *_ = f031._make_sleep_handler(heart=heart)
    stats: dict[str, Any] = {}
    assert await handler._phase_resolve_contradictions(stats) is True
    assert stats["contradictions_skipped"] == 1


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ({"should_merge": "SECRET", "confidence": 0.9}, "schema: $.should_merge breaks type"),
        ({"should_merge": True, "merged_content": "SECRET", "confidence": 85}, "confidence: not from 0 to 1"),
        ({"should_merge": True, "confidence": 0.9}, "should_merge is true without merged_content"),
        (None, "blocks=['text']"),
        ({"should_merge": False, "refuse_reason": "two people", "confidence": 0.9}, None),
    ],
)
async def test_a_merge_with_no_usable_answer_is_logged_and_counted(answer, why, caplog):
    rows = [SimpleNamespace(id=uuid4(), category="technical", content=f"SECRET {i}") for i in range(3)]

    def session(result: Any) -> MagicMock:
        opened = MagicMock()
        opened.execute = AsyncMock(return_value=result)
        manager = MagicMock()
        manager.__aenter__, manager.__aexit__ = AsyncMock(return_value=opened), AsyncMock(return_value=False)
        return manager

    clusters, members = MagicMock(), MagicMock()
    clusters.all.return_value = [("SECRET subject", 3, None)]
    members.scalars.return_value.all.return_value = rows
    heart = AsyncMock()
    heart.agent_id = "test"
    heart.db = MagicMock()
    heart.db.session.side_effect = [session(clusters), session(members)]
    handler, *_ = f031._make_sleep_handler(
        heart=heart, llm_client=Client(said(WORDS) if answer is None else called(answer))
    )
    events: list[dict[str, Any]] = []
    handler._emit_action_event = lambda name, data: events.append(data)
    stats: dict[str, Any] = {}
    with caplog.at_level(logging.WARNING, logger="nous.handlers.sleep_handler"):
        assert await handler._phase_cluster_consolidation(stats) is True, caplog.text
    heart.learn.assert_not_called()
    assert (stats["clusters_merged"], stats["cluster_merges_skipped"]) == (0, 0 if why is None else 1)
    assert [event["outcome"] for event in events] == ["llm_refused" if why is None else "llm_malformed"]
    lines = [r.getMessage() for r in caplog.records if r.name == "nous.handlers.sleep_handler"]
    if why is None:
        assert lines == []
    else:
        assert len(lines) == 1 and why in lines[0] and str(rows[0].id) in lines[0] and "SECRET" not in lines[0]


async def test_a_fact_classifier_still_fails_open_on_a_label_outside_its_schema():
    manager = facts.FactManager(db=MagicMock(), embeddings=None, agent_id="test")
    for answer in (called({"verdict": "MAYBE"}), called({}), said(WORDS)):
        manager.set_llm_client(Client(answer))
        assert await manager.is_distinct_fact("a", "b") is None
    good = {"relation": "UPDATE", "current_fact": "new", "confidence": 0.9}
    for answer, expected in (
        (good, good),
        ({**good, "relation": "SAME"}, None),
        ({**good, "confidence": "high"}, None),
    ):
        manager.set_llm_client(Client(called(answer)))
        assert await manager._classify_fact_pair("a", "b") == expected
