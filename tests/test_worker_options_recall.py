"""F123: the prompt of a task whose tool list holds a tool that sends things out is built without stored memory; each
other turn's is as before. The prompt itself (the cognitive layer), then each way it starts (a real runner)."""

from __future__ import annotations

import inspect
import re
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import worker_options_baseline as baseline
from f099_support import ScriptedModel, env_factory, use  # noqa: F401
from sqlalchemy import select, text

from nous import team_task, worker_options
from nous.api.execution_context import ExecutionContext
from nous.api.runner import AgentRunner
from nous.api.tools import ToolDispatcher, register_dag_tools, register_subtask_tools
from nous.brain.brain import Brain
from nous.brain.schemas import ReasonInput, RecordInput
from nous.cognitive import context as context_module
from nous.cognitive.context import MEMORY_FREE_IDENTITY, MEMORY_FREE_SECTIONS
from nous.cognitive.layer import CognitiveLayer
from nous.dag.orchestrator import DAGOrchestrator
from nous.dag.store import DAGStore
from nous.handlers.subtask_worker import SubtaskWorkerPool
from nous.heart.schemas import CensorInput, EpisodeInput, FactInput, ProcedureInput
from nous.identity.manager import SECTIONS
from nous.storage.models import DAGNode, ExecutionDAG, Subtask

HARD = {"subtask_hardening_enabled": True, "subtask_payload_schema_enabled": True}
ASK = "Compare the two snow reports of the valley"
WEB, PRIVATE = ["web_search", "cache_retrieve"], ["recall_deep", "read_file"]


@pytest.fixture
async def stored(env_factory):  # noqa: F811
    """An environment whose agent has stored memory of every kind about the question, and a cognitive layer on it."""
    env = await env_factory(**HARD, ANTHROPIC_API_KEY="test-key", proc_catalog_enabled=True)
    baseline.options_on(env.settings, models=())
    env.brain = Brain(database=env.db, settings=env.settings)
    heart = env.heart
    await heart.learn(
        FactInput(
            content="Prefers snow reports in kestrelprofile units",
            subject="user",
            category="preference",
            confidence=0.95,
            source="user",
        )
    )
    await heart.learn(
        FactInput(content=f"{ASK}: kestrelfact", subject="snow", category="technical", confidence=0.9, source="user")
    )
    await env.brain.record(
        RecordInput(
            description=f"{ASK}: kestreldecision",
            confidence=0.8,
            category="architecture",
            stakes="medium",
            reasons=[ReasonInput(type="analysis", text="x")],
        )
    )
    await heart.store_procedure(
        ProcedureInput(name="kestrelskill", description=ASK, core_patterns=[ASK], tags=["skill"], domain="snow")
    )
    episode = await heart.start_episode(EpisodeInput(summary=f"{ASK}: kestrelepisode", trigger="user_message"))
    await heart.end_episode(episode.id, outcome="success")
    await heart.add_censor(CensorInput(trigger_pattern="avalanche", reason="kestrelrule", action="steer"))
    env.identity = {name: f"kestrel-{name}" for name in SECTIONS}
    env.cognitive = CognitiveLayer(
        env.brain,
        heart,
        env.settings,
        identity_prompt="You are Nous.",
        identity_manager=SimpleNamespace(
            is_initiated=AsyncMock(return_value=True),
            get_current=AsyncMock(side_effect=lambda **_: dict(env.identity)),
            assemble_prompt=lambda sections: "\n".join(sections.values()),
        ),
    )
    yield env
    await env.brain.close()


async def _prompt(env, *, session_id="subtask-1", **kwargs) -> tuple[str, object]:
    ctx = await env.cognitive.pre_turn(env.agent, session_id, ASK, is_subtask=True, skip_episode=True, **kwargs)
    tiers = "\n".join(ctx.sections_by_tier.values())
    return f"{ctx.system_prompt}\n{tiers}", ctx


RECALLED = ("kestrelprofile", "kestrelfact", "kestreldecision", "kestrelskill", "kestrelepisode")


async def test_the_prompt_is_built_without_stored_memory(stored):
    plain, plain_ctx = await _prompt(stored, session_id="subtask-a")
    for word in RECALLED:
        assert word in plain, word  # each kind is in an ordinary task's prompt
    bare, ctx = await _prompt(stored, session_id="subtask-b", without_memory=True)
    for word in RECALLED:
        assert word not in bare, word
    assert not (ctx.recalled_fact_ids or ctx.recalled_decision_ids or ctx.recalled_episode_ids)
    assert not ctx.recalled_procedure_ids and not ctx.recalled_content_map
    assert plain_ctx.recalled_fact_ids
    # what it keeps: the agent's own identity, its rules, the frame
    for kept in ("## Identity", "## Current Frame", "## Context Safety", "## Active Censors", "kestrelrule"):
        assert kept in bare and kept in plain, kept


async def test_the_list_of_rules_is_left_out_of_a_team_members_run_that_goes_online_only(stored):
    plain, _ctx = await _prompt(stored, session_id="subtask-a", without_memory=True)
    bare, _ctx = await _prompt(stored, session_id="subtask-b", without_memory=True, without_rules=True)
    assert "## Active Censors" in plain and "kestrelrule" in plain
    assert "## Active Censors" not in bare and "kestrelrule" not in bare
    for kept in ("## Identity", "## Current Frame", "## Context Safety"):
        assert kept in bare, kept


async def test_no_memory_store_is_read_for_it(stored, monkeypatch):
    stored.settings.profile_intent_leg_enabled = True  # a read with a budget of its own
    reads = []

    def watch(owner, name):
        real = getattr(owner, name)

        def note(*args, **kwargs):
            reads.append(name)
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, note)

    for name in ("search_facts", "search_episodes", "list_episodes", "list_facts_by_category", "search_procedures"):
        watch(stored.heart, name)
    watch(stored.brain, "query")
    await _prompt(stored, session_id="subtask-a")
    assert {"search_facts", "query", "list_episodes", "search_episodes"} <= set(reads)
    reads.clear()
    await _prompt(stored, session_id="subtask-b", without_memory=True)
    assert reads == []


async def test_the_notice_on_the_memory_graph_is_left_out(stored, monkeypatch):
    monkeypatch.setattr(stored.settings, "graph_hub_autosurface_enabled", True)
    monkeypatch.setattr(stored.cognitive, "_compute_hub_shift_notice", AsyncMock(return_value="kestrelhub"))
    plain, plain_ctx = await _prompt(stored, session_id="subtask-a")
    assert plain_ctx.system_prompt.count("kestrelhub") == 1 and plain.count("kestrelhub") == 2  # both forms
    bare, _ctx = await _prompt(stored, session_id="subtask-b", without_memory=True)
    assert "kestrelhub" not in bare and "## Identity" in bare


async def test_a_second_turn_of_the_session_holds_nothing_either(stored):
    for _ in range(2):
        bare, _ctx = await _prompt(stored, session_id="subtask-b", without_memory=True)
        for word in RECALLED:
            assert word not in bare, word
    memory = await stored.heart.get_working_memory("subtask-b")
    assert memory is not None and not memory.items
    for _ in range(2):
        plain, _ctx = await _prompt(stored, session_id="subtask-a")
    assert (await stored.heart.get_working_memory("subtask-a")).items and "kestrelfact" in plain


async def test_the_identity_keeps_the_sections_about_the_agent(stored):
    stored.identity["a_new_section"] = "kestrel-a_new_section"
    plain, _ctx = await _prompt(stored, session_id="subtask-a")
    bare, _ctx = await _prompt(stored, session_id="subtask-b", without_memory=True)
    assert MEMORY_FREE_IDENTITY == {"character", "protocols", "boundaries"}
    for name in stored.identity:
        assert f"kestrel-{name}" in plain
        assert (f"kestrel-{name}" in bare) is (name in MEMORY_FREE_IDENTITY), name


async def test_with_no_stored_identity_the_configured_one_stays(stored):
    stored.identity = {}
    bare, _ctx = await _prompt(stored, session_id="subtask-b", without_memory=True)
    assert "You are Nous." in bare
    stored.identity = {"values": "kestrel-values"}  # only a section that is left out
    bare, _ctx = await _prompt(stored, session_id="subtask-c", without_memory=True)
    assert "You are Nous." in bare and "kestrel-values" not in bare


# Every section the context engine can write, judged one by one: a new one must be put on one side.
LEFT_OUT = {
    "Procedure Catalog",
    "Procedure Awareness",  # written in place of the catalog
    "User Profile",
    "Related Decisions",
    "Relevant Facts",
    "Session Profile",
    "Memory Retrieval Notice",
    "Recommended Procedures",
    "Known Procedures",
    "Recent Conversations",
    "Past Episodes",
    "Retrieval Failures",
    "Entity Profiles",
}


def test_every_section_is_judged():
    labels = set(re.findall(r'label="([^"]+)"', inspect.getsource(context_module)))
    assert labels == MEMORY_FREE_SECTIONS | LEFT_OUT and not MEMORY_FREE_SECTIONS & LEFT_OUT


async def test_a_section_that_is_not_listed_is_left_out(stored, monkeypatch):
    monkeypatch.setattr(context_module, "MEMORY_FREE_SECTIONS", MEMORY_FREE_SECTIONS - {"Current Frame"})
    bare, _ctx = await _prompt(stored, session_id="subtask-b", without_memory=True)
    assert "## Current Frame" not in bare and "## Identity" in bare
    plain, _ctx = await _prompt(stored, session_id="subtask-a")
    assert "## Current Frame" in plain


# ---- every way such a task starts -------------------------------------------------------------------------------


REPORT = {"summary": "Both reports say forty centimetres fell overnight (https://example.com).", "confidence": 0.9}


class _Model(ScriptedModel):
    """Answers every call with the report; the first ``silent`` calls with text only."""

    def __init__(self, silent: int = 0) -> None:
        async def step(_kwargs):
            if len(self.calls) <= silent:
                return [{"type": "text", "text": "Looking."}]
            return [use("submit_final_report", **REPORT)]

        super().__init__(*[step] * 12)


def _build(env, silent: int = 0):
    """A real runner on the environment's cognitive layer, its tools, its workflows and its worker."""
    env.model = _Model(silent)
    env.runner = AgentRunner(env.cognitive, env.brain, env.heart, env.settings)
    env.runner._call_api = env.model
    env.dispatcher = ToolDispatcher()
    register_subtask_tools(env.dispatcher, env.heart, env.settings, runner=env.runner, bus=env.bus)
    env.runner.set_dispatcher(env.dispatcher)
    env.store = DAGStore(env.db, env.agent, env.settings)
    env.orch = DAGOrchestrator(
        store=env.store,
        subtask_mgr=env.heart.subtasks,
        dynamic_loader=AsyncMock(),
        settings=env.settings,
        persona_resolver=partial(worker_options.resolve_persona, env.heart, env.settings),
    )
    env.orch.clock_wired = True
    register_dag_tools(env.dispatcher, env.store, env.orch, settings=env.settings)
    env.pool = SubtaskWorkerPool(env.runner, env.heart, env.settings)


async def _call(env, tool, **args):
    said, is_error = await env.dispatcher.dispatch(tool, args)
    assert not is_error, said


async def _rows(env) -> list[Subtask]:
    async with env.db.session() as session:
        rows = await session.execute(
            select(Subtask).where(Subtask.agent_id == env.agent).order_by(Subtask.created_at.desc())
        )
        return list(rows.scalars())


async def _sql(env, statement):
    async with env.db.session() as session:
        await session.execute(text(statement), {"agent": env.agent})
        await session.commit()


async def _run_newest(env):
    await env.pool._execute_subtask((await _rows(env))[0])


def _options(tools):
    return {} if tools is None else {"only_tools": tools}


async def _background(env, tools):
    await _call(env, "spawn_task", task=ASK, **_options(tools))
    await _run_newest(env)


async def _inline(env, tools):
    await _call(env, "spawn_task", task=ASK, await_result=True, **_options(tools))


async def _sync(env, tools):
    await _call(env, "spawn_sync", task=ASK, **_options(tools))


async def _reclaimed(env, tools):
    await _call(env, "spawn_task", task=ASK, **_options(tools))
    await _sql(
        env,
        "UPDATE heart.subtasks SET status = 'running', worker_id = 'w', started_at = now() - interval '1 day' "
        "WHERE agent_id = :agent",
    )
    assert await env.heart.subtasks.reclaim_stale() == 1
    await env.pool._execute_subtask(await env.heart.subtasks.dequeue("worker-2"))


async def _node(env, tools, *more, **kwargs) -> Subtask:
    nodes = [{"name": "n0", "type": "subtask", "instructions": ASK, **_options(tools)}, *more]
    await _call(env, "dag_create", name="snow", nodes=nodes, **kwargs)
    return (await _rows(env))[0]


async def _step(env, tools):
    await _node(env, tools)
    await _run_newest(env)


async def _retried(env, tools):
    first = await _node(env, tools)
    await env.heart.subtasks.fail(first.id, "gone", final_outcome="errored")
    await env.orch.tick()
    async with env.db.session() as session:
        dag_id = await session.scalar(select(ExecutionDAG.id).where(ExecutionDAG.agent_id == env.agent))
    await env.orch.retry_node(dag_id, "n0")
    await env.orch.tick()
    assert (await _rows(env))[0].id != first.id
    await _run_newest(env)


async def _fixed(env, tools):
    fix = {"name": "n1", "type": "fix", "parent_node": "n0", "fix_actions": ["retry_as_is"], "instructions": "x"}
    edges = [{"from_node": "n0", "to_node": "n1", "edge_type": "on_failure"}]
    first = await _node(env, tools, fix, edges=edges)
    await env.heart.subtasks.fail(first.id, "gone", final_outcome="incomplete_no_terminal")
    await env.orch.tick()
    assert (await _rows(env))[0].id != first.id
    await _run_newest(env)


async def _relaunched(env, tools):
    first = await _node(env, tools)
    await _sql(
        env,
        "UPDATE nous_system.dag_nodes SET status = 'pending', subtask_id = NULL "
        "WHERE dag_id = (SELECT id FROM nous_system.execution_dags WHERE agent_id = :agent)",
    )
    _build(env)  # as a tick after a restart
    await env.orch.tick()
    assert (await _rows(env))[0].id != first.id
    await _run_newest(env)


async def _second_attempt(env, tools):
    _build(env, silent=1)
    await _background(env, tools)
    assert len(env.model.calls) >= 2


STARTS = [_background, _inline, _sync, _reclaimed, _step, _retried, _fixed, _relaunched, _second_attempt]


@pytest.mark.parametrize("start", STARTS, ids=lambda start: start.__name__.strip("_"))
@pytest.mark.parametrize(("tools", "recalled"), [(WEB, False), (PRIVATE, True), (None, True)], ids=["web", "own", "no"])
async def test_only_a_list_that_sends_things_out_leaves_memory_out(stored, start, tools, recalled):
    _build(stored)
    await start(stored, tools)
    assert stored.model.calls
    for call in stored.model.calls:
        sent = str(call)
        assert ASK in sent  # the task's own text
        for word in ("kestrelprofile", "kestrelfact", "kestrelskill"):
            assert (word in sent) is recalled, (word, start.__name__)
        assert "kestrel-character" in sent and ("kestrel-environment" in sent) is recalled
    assert (await _rows(stored))[0].status == "completed"


def _ctx(tools) -> ExecutionContext:
    return ExecutionContext(kind="subtask", session_id="subtask-9", worker_tools=frozenset(tools))


async def _run(env, ctx) -> str:
    _build(env, silent=9)
    await env.runner.run_turn("subtask-9", ASK, is_background=True, is_subtask=True, context=ctx)
    return str(env.model.calls[0])


async def test_solo_sandbox_worker_prompt_has_no_private_memory_or_rules(stored):
    run, root = uuid4(), uuid4()
    row = SimpleNamespace(id=run, metadata_={
        "intention": {"id": str(uuid4()), "root_id": str(root), "authority": "internal_only"},
        team_task.SOLO_BOX_KEY: True,
        **worker_options.build_stamp(None, ("box_run", "box_keep")),
    })
    ctx = ExecutionContext.for_subtask(row, "subtask-9")
    assert ctx.solo_box is not None
    sent = await _run(stored, ctx)
    assert ASK in sent and "kestrel-character" in sent
    for private in ("kestrelrule", "kestrelprofile", "kestrelfact", "kestrelskill", "kestrel-environment"):
        assert private not in sent
    assert stored.runner._entity_profile_kwargs(ctx, "subtask-9") == {}


async def test_the_recorded_list_decides_not_the_switch(stored):
    """A task already running keeps its prompt as it was begun."""
    stored.settings._worker_options_mode = "off"
    sent = await _run(stored, _ctx(WEB))
    assert "kestrelfact" not in sent and "kestrel-character" in sent


async def test_a_locked_task_is_not_changed(stored):
    """Its only tool is the report: nothing is sent out, so its prompt is the usual one."""
    assert "kestrelfact" in await _run(stored, _ctx(worker_options.LOCKED))


async def test_the_text_a_parent_hands_over_stays(stored):
    """A predecessor's report is given to the task, not recalled for it."""
    _build(stored)
    nodes = [
        {"name": "n0", "type": "subtask", "instructions": "first"},
        {"name": "n1", "type": "subtask", "instructions": ASK, "only_tools": WEB},
    ]
    edges = [{"from_node": "n0", "to_node": "n1", "edge_type": "context_flow"}]
    await _call(stored, "dag_create", name="snow", nodes=nodes, edges=edges)
    await stored.heart.subtasks.complete((await _rows(stored))[0].id, "kestrelreport", final_outcome="completed")
    await stored.orch.tick()
    await stored.orch.tick()
    async with stored.db.session() as session:
        node = (
            await session.execute(
                select(DAGNode).join(ExecutionDAG).where(ExecutionDAG.agent_id == stored.agent, DAGNode.name == "n1")
            )
        ).scalar_one()
    await stored.pool._execute_subtask(await stored.heart.subtasks.get(node.subtask_id))
    sent = str(stored.model.calls[0])
    assert "kestrelreport" in sent and "kestrelfact" not in sent


async def test_a_chat_turn_is_built_as_before(stored):
    _build(stored, silent=9)
    seen = []
    real = stored.cognitive.pre_turn

    async def note(*args, **kwargs):
        seen.append(kwargs)
        return await real(*args, **kwargs)

    stored.cognitive.pre_turn = note
    await stored.runner.run_turn("chat-1", ASK)
    assert "without_memory" not in seen[0] and "kestrelfact" in str(stored.model.calls[0])


async def test_a_review_role_run_has_no_memory_and_no_rules(stored):
    run, root = uuid4(), uuid4()
    row = SimpleNamespace(id=run, metadata_={
        "intention": {"id": str(uuid4()), "root_id": str(root), "authority": "internal_only"},
        **team_task.build_stamp(team_task.TeamTask(uuid4(), root, 3, 1000)),
        team_task.REVIEW_KEY: str(uuid4()),
        **worker_options.build_stamp(None, ("read_goal_file",)),
    })
    ctx = ExecutionContext.for_subtask(row, "subtask-9")
    assert ctx.review and ctx.team_task is not None
    sent = await _run(stored, ctx)
    assert ASK in sent and "kestrel-character" in sent
    for private in ("kestrelrule", "kestrelprofile", "kestrelfact", "kestrelskill", "kestrel-environment"):
        assert private not in sent
