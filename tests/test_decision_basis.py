"""Explicit, per-turn decision evidence from memory through retirement."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from test_runner_authorization import _run_loop
from test_tool_call_recording import PATHS, _drive, _runner, _scripted_api

from nous.api.execution_context import ExecutionContext, TurnModel
from nous.api.retrieval_pipeline import PipelineResult, PipelineStats, _decisions_to_pipeline
from nous.api.runner import _show_tool_facts
from nous.api.tools import ToolDispatcher, _format_pipeline_text, create_programmatic_tools, register_nous_tools
from nous.brain.brain import Brain
from nous.brain.decision_basis import match_basis, move_basis
from nous.brain.schemas import RecordInput
from nous.cognitive.context import ContextEngine
from nous.handlers.sleep_handler import SleepHandler
from nous.heart.facts import mark_fact_inactive
from nous.storage.models import Decision, Fact, GraphEdge

CHOICE = dict(description="Use the coastal railway", confidence=0.8, stakes="low", category="process")
RAIL = "The railway runs twice a day."
PORT = "The port is closed until Tuesday."


def test_exact_unique_capped():
    ids = [uuid4() for _ in range(8)]
    shown = [(str(key), f"Station number {i}", True) for i, key in enumerate(ids)]
    shown += [(str(ids[7]), "xyz", True), (str(ids[6]), "partial", False), shown[0]]
    assert match_basis(["Station number", "station number 1", "Station", "partial", "7", "   "], shown) == []
    assert match_basis([" xyz ", "Station\n number 0", "Station number 0"], shown) == [ids[7], ids[0]]
    assert match_basis(["not there", *(row[1] for row in shown)], shown) == ids[:5]


@pytest.mark.parametrize("whole_lines", [True, False])
def test_only_visible_content(settings, whole_lines):
    engine = ContextEngine(None, None, settings.model_copy(update={"fact_format_max_chars": 20}))
    facts = [SimpleNamespace(id=uuid4(), content=body, subject="Long station name") for body in [RAIL, PORT]]
    shown = []
    text = engine._format_facts(facts, shown=shown, whole_lines=whole_lines, budget_tokens=16)
    assert PORT not in text and "twice a day" not in text
    assert match_basis(["The railway runs"], shown) == [facts[0].id]
    assert match_basis([PORT, RAIL, "Long station name", "confidence: 1.00"], shown) == []
    shown = []
    engine._format_facts(facts, shown=shown, whole_lines=whole_lines, budget_tokens=10, full_top_n=1)
    assert match_basis(["The railway runs"], shown) == []
    assert match_basis(["The railway run"], shown) == [facts[0].id]
    assert match_basis([RAIL], shown) == []


def test_delivery_filter():
    model = TurnModel()
    rows = [(str(uuid4()), PORT), (str(uuid4()), RAIL)]
    _show_tool_facts(model, [{"is_error": True, "content": PORT}, {"content": RAIL}], {0: rows, 1: rows})
    assert model.shown_facts == [(*rows[1], True)]


def register(dispatcher, settings):
    brain = MagicMock()
    brain.agent_id = settings.agent_id
    brain.record = AsyncMock(
        side_effect=lambda data: SimpleNamespace(
            id=uuid4(), quality_score=1, category=data.category, stakes=data.stakes, _basis_count=len(data._basis_ids)
        )
    )
    heart = MagicMock(_residual_activator=None)
    heart.db.session.return_value.__aenter__.return_value.execute = AsyncMock(return_value=MagicMock())
    register_nous_tools(dispatcher, brain, heart, settings)
    tool = create_programmatic_tools(brain, heart, settings)["run_python"]
    dispatcher.register("run_python", tool, {"type": "object", "properties": {"code": {"type": "string"}}})
    return brain.record


async def test_cannot_inject_evidence_or_block_save(settings):
    dispatcher = ToolDispatcher()
    record = register(dispatcher, settings)
    for invalid in [RAIL, [RAIL, None, {}, 12]]:
        args = dict(CHOICE, based_on=invalid, _shown_facts=[(str(uuid4()), RAIL, True)])
        result, error = await dispatcher.dispatch("record_decision", args, context=ExecutionContext(kind="interactive"))
        assert not error and "Facts linked: 0" in result, result
        assert record.await_args.args[0]._basis_ids == []
    assert not RecordInput(**CHOICE, _basis_ids=[uuid4()])._basis_ids


@pytest.mark.parametrize("path", PATHS)
async def test_runner_previous_round_only(path, monkeypatch):
    runner, _ = _runner()
    runner._dispatcher.unregister("recall_deep")
    record = register(runner._dispatcher, runner._settings)
    memory, tool = uuid4(), uuid4()
    runner._cognitive.preset.shown_facts = [(str(memory), PORT, True)]
    runner._cognitive.preset.system_prompt += PORT
    pipeline = AsyncMock(return_value=([PipelineResult(tool, "fact", RAIL, 1.0)], PipelineStats()))
    monkeypatch.setattr("nous.api.retrieval_pipeline.run_recall_pipeline", pipeline)
    args = dict(CHOICE, based_on=[RAIL, PORT])
    await _drive(
        runner,
        path,
        [
            [("read", "recall_deep", {"query": "rail"}), ("a", "record_decision", args)],
            [("b", "record_decision", dict(args, description="Book the morning train"))],
        ],
    )
    assert [call.args[0]._basis_ids for call in record.await_args_list] == [[memory], [tool, memory]]
    assert runner._cognitive.preset.shown_facts == [(str(memory), PORT, True)]


async def test_background_only_what_the_script_prints(monkeypatch):
    runner, _ = _runner()
    runner._dispatcher.unregister("recall_deep")
    record = register(runner._dispatcher, runner._settings)
    results = [PipelineResult(uuid4(), "fact", body, 1.0, metadata={"active": True}) for body in (PORT, RAIL)]
    pipeline = AsyncMock(return_value=(results, PipelineStats()))
    monkeypatch.setattr("nous.api.retrieval_pipeline.run_recall_pipeline", pipeline)
    runner._call_api, sent = _scripted_api(
        [
            [("read", "run_python", {"code": 'result = recall_deep("travel")[1]["content"]'})],
            [("save", "record_decision", dict(CHOICE, based_on=[RAIL, PORT]))],
        ]
    )
    context = ExecutionContext(kind="subtask", session_id="s1")
    context.turn_model.shown_facts.append((str(results[0].id), PORT, True))
    await _run_loop(runner, is_background=True, context=context)
    assert record.await_args.args[0]._basis_ids == [results[1].id], sent
    assert "Facts linked: 1" in str(sent[-1])


@pytest.mark.postgres_only
async def test_retirement_prune_and_read(db, session, settings):
    brain = Brain(database=db, settings=settings)
    facts = [Fact(agent_id=brain.agent_id, content=s) for s in [RAIL, PORT, "Merged", "Revised", "Stale", "Guess"]]
    foreign = Fact(agent_id="another-agent", content="Foreign")
    session.add_all([*facts, foreign])
    await session.flush()
    rail, port, merged, revised, stale, guess = facts
    choice = RecordInput(**CHOICE)
    choice._basis_ids = [rail.id, port.id, stale.id, foreign.id]
    d = await brain.record(choice, session=session)
    assert d._basis_count == 3

    def guessed(f):
        return GraphEdge(
            source_id=f.id,
            target_id=d.id,
            source_type="fact",
            target_type="decision",
            agent_id=brain.agent_id,
            relation="evidence_for",
            extraction_method="inferred",
            auto_linked=True,
        )

    session.add_all([guessed(merged), guessed(guess)])
    rail.superseded_by = merged.id
    mark_fact_inactive(rail, "merged")
    await move_basis(session, brain.agent_id, rail.id, merged.id)
    mark_fact_inactive(stale, "stale")
    mark_fact_inactive(guess, "user")
    await session.flush()
    assert not (await brain.get(d.id, session=session)).basis_changes
    merged.superseded_by = revised.id
    mark_fact_inactive(merged, "user")
    mark_fact_inactive(port, "user")
    await session.flush()

    @asynccontextmanager
    async def same_session():
        yield session

    heart = MagicMock()
    heart.db.session = same_session
    sleep = SleepHandler(brain, heart, settings, MagicMock(), AsyncMock())
    assert await sleep._phase_prune_dead_edges({})
    edges = list(await session.scalars(select(GraphEdge).where(GraphEdge.target_id == d.id)))
    assert {e.source_id for e in edges} == {merged.id, port.id, stale.id}
    assert all(not e.auto_linked and e.extraction_method == "deterministic" for e in edges)
    detail = await brain.get(d.id, session=session)
    assert {(c.old_fact, c.new_fact) for c in detail.basis_changes} == {("Merged", "Revised"), (PORT, None)}
    assert detail.description == CHOICE["description"] and detail.outcome == "pending"
    decisions = await brain.query("coastal", session=session)
    assert next(row for row in decisions if row.id == d.id).basis_changes == detail.basis_changes
    prompt = ContextEngine(brain, heart, settings)._format_decisions(decisions)
    output = _format_pipeline_text(_decisions_to_pipeline(decisions), PipelineStats(), ["decision"])
    for rendered in [prompt, output]:
        assert "Basis changed: Merged → Revised" in rendered and f"{PORT} → (removed)" in rendered

    # A turn can start before a merge and record its decision just after.
    late = RecordInput(**dict(CHOICE, description="Reserve the morning train for the Monday crossing"))
    late._basis_ids = [rail.id, merged.id]
    second = await brain.record(late, session=session)
    assert second._basis_count == 1
    assert [c.old_fact for c in (await brain.get(second.id, session=session)).basis_changes] == ["Merged"]

    row = await session.get(Decision, d.id)
    row.superseded_by = second.id
    await session.flush()
    assert not (await brain.get(d.id, session=session)).basis_changes
    row.superseded_by = None
    for outcome in [None, "partial", "success", "failure", "noise", "superseded"]:
        row.outcome = outcome
        await session.flush()
        assert bool((await brain.get(d.id, session=session)).basis_changes) == (outcome in (None, "partial", "success"))
    await brain.close()


@pytest.mark.postgres_only
async def test_a_learned_replacement_counts_and_shows_the_newest_fact(db, session, settings):
    brain = Brain(database=db, settings=settings)
    first, second, third = facts = [Fact(agent_id=brain.agent_id, content=s) for s in ["Pool", "No pool", "New pool"]]
    session.add_all(facts)
    await session.flush()
    choice = RecordInput(**CHOICE)
    choice._basis_ids = [first.id]
    d = await brain.record(choice, session=session)

    async def shown():
        await session.flush()
        return [(c.old_fact, c.new_fact) for c in (await brain.get(d.id, session=session)).basis_changes]

    assert await shown() == []
    first.superseded_by = second.id
    mark_fact_inactive(first, "superseded")
    assert await shown() == [("Pool", "No pool")]
    second.superseded_by = third.id
    mark_fact_inactive(second, "superseded")
    assert await shown() == [("Pool", "New pool")]
    mark_fact_inactive(third, "user")
    assert await shown() == [("Pool", None)]
    await brain.close()
