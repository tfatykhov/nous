"""F123 worker options on a workflow: from the ``dag_create`` call to the launched row, and at every later launch."""

from __future__ import annotations

import re
from functools import partial
from unittest.mock import AsyncMock

import pytest
import worker_options_baseline as baseline
from f099_support import env_factory  # noqa: F401
from sqlalchemy import func, select, text
from test_worker_options import TODAYS_TOOLS

from nous import worker_options
from nous.api.execution_context import ExecutionContext
from nous.api.tools import ToolDispatcher, register_dag_tools
from nous.dag.orchestrator import DAGOrchestrator
from nous.dag.schemas import DAGCreateRequest, DAGNodeSpec
from nous.dag.store import DAGStore
from nous.heart.schemas import ProcedureInput
from nous.storage.models import DAGNode, ExecutionDAG, Subtask

HARD = {"subtask_hardening_enabled": True}
WRITING = ["cache_retrieve", "read_file", "write_file"]


async def _on(env_factory, **over):  # noqa: F811
    env = await env_factory(**{**HARD, **over})
    baseline.options_on(env.settings)
    return env


def _approve(env, skill):
    env.settings._worker_personas = {**env.settings.worker_personas, str(skill.id): skill.version}


async def _role(env, name="Snow reader", notes="Compare them with care."):
    skill = await _skill(env, name, notes)
    _approve(env, skill)
    return skill


async def _skill(env, name="Snow reader", notes="Compare them with care."):
    return await env.heart.store_procedure(
        ProcedureInput(name=name, description="Reads snow reports.", implementation_notes=[notes], tags=["skill"])
    )


async def _edit(env, skill, **over):
    fields = {
        "name": skill.name,
        "description": skill.description,
        "implementation_notes": ["A later text."],
        "tags": ["skill"],
        "active": True,
    }
    return await env.heart.update_procedure_body(skill.id, ProcedureInput(**{**fields, **over}))


def _wire(env, *, resolver=True):
    """The store, an orchestrator and the dag tools, as main wires them."""
    cfg = env.settings
    env.store = DAGStore(env.db, env.agent, cfg)
    env.orch = DAGOrchestrator(
        store=env.store,
        subtask_mgr=env.heart.subtasks,
        dynamic_loader=AsyncMock(),
        settings=cfg,
        persona_resolver=partial(worker_options.resolve_persona, env.heart, env.settings) if resolver else None,
    )
    env.orch.clock_wired = True
    env.dispatcher = ToolDispatcher()
    register_dag_tools(env.dispatcher, env.store, env.orch, settings=cfg)
    return env


async def _create(env, *nodes, **kwargs):
    nodes = [{"name": f"n{i}", "type": "subtask", "instructions": "x", **node} for i, node in enumerate(nodes)]
    return await env.dispatcher.dispatch("dag_create", {"name": "snow", "nodes": nodes, **kwargs})


async def _dag(env):
    async with env.db.session() as session:
        dag_id = await session.scalar(select(ExecutionDAG.id).where(ExecutionDAG.agent_id == env.agent))
    return await env.store.get_dag(dag_id)


async def _launched(env, name="n0") -> tuple[DAGNode, Subtask]:
    [node] = [n for n in (await _dag(env)).nodes if n.name == name]
    return node, (await env.heart.subtasks.get(node.subtask_id)) if node.subtask_id else None


async def _counts(env) -> tuple[int, int]:
    async with env.db.session() as session:
        dags = await session.scalar(
            select(func.count()).select_from(ExecutionDAG).where(ExecutionDAG.agent_id == env.agent)
        )
        rows = await session.scalar(select(func.count()).select_from(Subtask).where(Subtask.agent_id == env.agent))
    return dags, rows


# ---- from the call to the row -----------------------------------------------------------------------------------


async def test_the_options_of_a_node_reach_its_row(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    skill = await _role(env)
    result, is_error = await _create(
        env, {"persona": "Snow reader", "only_tools": ["set:writing"], "model": "model-b"}, {"tools": ["send_file"]}
    )
    assert not is_error, result
    node, row = await _launched(env)
    assert node.worker_options == {"persona": "Snow reader", "only_tools": WRITING} and node.status == "running"
    assert node.tools is None
    assert row.metadata_["worker"] == {
        "persona": {"name": "Snow reader", "id": str(skill.id), "version": 1},
        "tools": WRITING,
    }
    assert row.model == "model-b"
    ctx = ExecutionContext.for_subtask(row, "s")
    assert ctx.kind == "dag_node" and ctx.worker_tools == set(WRITING)
    other, other_row = await _launched(env, "n1")
    assert other.tools == ["send_file"] and other.worker_options is None and "worker" not in other_row.metadata_


# What subtask nodes carry in ``tools`` today (test_worker_options.TODAYS_TOOLS) and shapes that mean nothing.
@pytest.mark.parametrize("tools", [*TODAYS_TOOLS, ["set:research"], ["persona:x"], [], None])
async def test_a_nodes_tools_say_the_same_with_the_switch_on_and_off(env_factory, tools):  # noqa: F811
    seen = []
    for on in (False, True):
        env = _wire(await (_on(env_factory) if on else env_factory(**HARD)))
        result, is_error = await _create(env, {"tools": tools}, {})
        assert not is_error, result
        node, row = await _launched(env)
        ctx = ExecutionContext.for_subtask(row, "s")
        offered = baseline.offered(baseline.runner(), ctx)
        assert ctx.worker_tools is None and node.worker_options is None and node.tools == tools
        dag, node_id = await _dag(env), node.id
        seen.append((node.tools, node.status, sorted(row.metadata_), offered, re.sub(r"[0-9a-f]{8}", "", result)))
        # what the node's row gives back through a retry and a fresh launch
        await _fail_row(env, row)
        await env.orch.retry_node(dag.id, "n0")
        await env.orch.tick()
        node, again = await _launched(env)
        assert again.id != row.id and "worker" not in again.metadata_ and (node.id, node.tools) == (node_id, tools)
    assert seen[0] == seen[1]


@pytest.mark.parametrize("tools", ["null", '["send_file"]', '"text"', '{"a": 1}'])
async def test_a_node_written_before_the_column_runs_and_gains_nothing(env_factory, tools):  # noqa: F811
    """A row with its column null and its ``tools`` as the rows that exist hold them, launched again."""
    env = _wire(await _on(env_factory))
    await _create(env, {"tools": ["send_file"]}, {})
    node, _row = await _launched(env)
    async with env.db.session() as session:
        await session.execute(
            text("UPDATE nous_system.dag_nodes SET tools = CAST(:t AS jsonb), worker_options = NULL WHERE id = :id"),
            {"t": tools, "id": node.id},
        )
        await session.commit()
    launched, row = await _relaunch(env)
    assert launched.status == "running" and "worker" not in row.metadata_


async def test_a_node_with_tools_and_no_options_gains_none_through_a_fix(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    result, is_error = await _create(
        env,
        {"tools": ["send_file"]},
        {"type": "fix", "parent_node": "n0", "fix_actions": ["retry_as_is"]},
        edges=[{"from_node": "n0", "to_node": "n1", "edge_type": "on_failure"}],
    )
    assert not is_error, result
    _node, first = await _launched(env)
    await _fail_row(env, first, "incomplete_no_terminal")
    await env.orch.tick()
    node, second = await _launched(env)
    assert second.id != first.id and "worker" not in second.metadata_ and node.tools == ["send_file"]


async def test_the_dashboard_and_the_stored_row_show_tools_as_given(env_factory):  # noqa: F811
    from nous.api.dashboard_queries import get_dag_dashboard_data

    seen = []
    for on in (False, True):
        env = _wire(await (_on(env_factory) if on else env_factory(**HARD)))
        await _create(env, *({"tools": tools} for tools in TODAYS_TOOLS[:3]), {"tools": None})
        async with env.db.session() as session:
            payload = await get_dag_dashboard_data(session, env.agent)
            stored = (
                await session.execute(
                    text(
                        "SELECT n.name, n.tools, n.worker_options FROM nous_system.dag_nodes n "
                        "JOIN nous_system.execution_dags d ON d.id = n.dag_id WHERE d.agent_id = :a ORDER BY n.name"
                    ),
                    {"a": env.agent},
                )
            ).all()
        [dag] = payload["active_dags"]
        seen.append(
            [
                {key: node[key] for key in node if key in ("name", "status", "node_type", "tools")}
                for node in dag["nodes"]
            ]
        )
        assert all("worker_options" not in node for node in dag["nodes"])
        assert [(row.tools, row.worker_options) for row in stored] == [
            *((t, None) for t in TODAYS_TOOLS[:3]),
            (None, None),
        ]
    assert seen[0] == seen[1] and len(seen[0]) == 4


async def test_the_column_is_null_for_a_node_with_no_options(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    await _role(env)
    await _create(env, {"tools": ["send_file"]}, {"persona": "Snow reader"})
    async with env.db.session() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT n.name, n.worker_options IS NULL AS none FROM nous_system.dag_nodes n "
                    "JOIN nous_system.execution_dags d ON d.id = n.dag_id WHERE d.agent_id = :agent"
                ),
                {"agent": env.agent},
            )
        ).all()
    assert {row.name: row.none for row in rows} == {"n0": True, "n1": False}  # SQL NULL, not a JSON null


@pytest.mark.parametrize("node", [{}, {"tools": []}, {"tools": None}, {"persona": ""}, {"persona": None}])
async def test_a_node_with_no_options_launches_unstamped(env_factory, node):  # noqa: F811
    for on in (True, False):
        env = _wire(await (_on(env_factory) if on else env_factory()), resolver=False)
        result, is_error = await _create(env, node)
        assert not is_error, result
        launched, row = await _launched(env)
        assert launched.status == "running" and "worker" not in row.metadata_


async def test_the_result_says_which_tools_a_persona_names_and_the_node_will_not_have(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    await _role(env, notes="Save it with write_file.")
    result, is_error = await _create(
        env, {"persona": "Snow reader", "only_tools": ["set:memory"]}, {"persona": "Snow reader"}
    )
    assert not is_error
    assert "Note: node 'n0': persona 'Snow reader' names tools this task will not have: write_file." in result
    assert "node 'n1'" not in result


# ---- refused at create ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("node", "text"),
    [
        ({"persona": "Nobody"}, "no active skill has this name"),
        ({"persona": "Snow critic"}, "the owner has not approved"),
        ({"only_tools": ["recall_deep", "web_search"]}, "one list cannot both"),
        ({"only_tools": ["set:research", "set:memory"]}, "one list cannot both"),
        ({"only_tools": ["run_python"]}, "cannot be listed"),
        ({"only_tools": ["Set:writing"]}, "cannot be listed"),
        ({"only_tools": ["set:none"]}, "there is no 'set:none'"),
        ({"only_tools": "read_file"}, "only_tools"),
        ({"only_tools": []}, "at least one tool"),
        ({"type": "callback", "persona": "Snow reader"}, "only on subtask nodes"),
        ({"type": "check", "only_tools": ["set:writing"]}, "only on subtask nodes"),
        ({"model": "model-z"}, "not on the owner's model list"),
        ({"type": "callback", "model": "model-z"}, "not on the owner's model list"),
    ],
)
async def test_a_node_that_cannot_be_honoured_makes_no_dag(env_factory, node, text):  # noqa: F811
    env = _wire(await _on(env_factory))
    await _role(env)
    await _skill(env, "Snow critic", "Judge them.")
    result, is_error = await _create(env, node)
    assert is_error and text in result, result
    assert await _counts(env) == (0, 0)


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("key", ["persona", "only_tools"])
async def test_options_on_the_dag_itself_are_an_error(env_factory, key, on):  # noqa: F811
    env = _wire(await (_on(env_factory) if on else env_factory(**HARD)))
    result, is_error = await _create(env, {}, **{key: ["set:writing"]})
    assert is_error and "belong on a node" in result and await _counts(env) == (0, 0)


async def test_every_problem_is_listed_at_once(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    result, is_error = await _create(env, {"persona": "Nobody"}, {"persona": "No one"})
    assert is_error and "2 problems" in result and "node 'n0'" in result and "node 'n1'" in result


async def test_an_options_problem_is_listed_with_the_schemas(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    result, is_error = await _create(env, {"type": "callback", "persona": "Snow reader"}, {"model": "model-z"})
    assert is_error and "2 problems" in result and "owner's model list" in result


async def test_a_persona_needs_a_resolver(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory), resolver=False)
    result, is_error = await _create(env, {"persona": "Snow reader"})
    assert is_error and "no persona can be looked up here" in result and await _counts(env) == (0, 0)


@pytest.mark.parametrize("off", ["switch", "hardening"])
@pytest.mark.parametrize("node", [{"persona": "Snow reader"}, {"only_tools": ["set:writing"]}])
async def test_off_a_nodes_options_are_refused(env_factory, off, node):  # noqa: F811
    env = _wire(await _on(env_factory))
    await _role(env)
    if off == "switch":
        env.settings._worker_options_mode = "off"
    else:
        env.settings.subtask_hardening_enabled = False
    result, is_error = await _create(env, node)
    assert is_error and "are off" in result and await _counts(env) == (0, 0)


async def test_off_a_model_and_an_option_on_the_dag_are_taken_as_before(env_factory):  # noqa: F811
    env = _wire(await env_factory())
    result, is_error = await _create(env, {"model": "model-z", "tools": ["send_file"]}, tools=["bash"])
    assert not is_error, result
    _node, row = await _launched(env)
    assert row.model == "model-z" and "worker" not in row.metadata_


async def test_the_store_refuses_the_same_nodes(env_factory):  # noqa: F811
    env = _wire(await env_factory(**HARD))
    request = DAGCreateRequest(
        name="snow", nodes=[DAGNodeSpec(name="n", type="subtask", instructions="x", only_tools=["set:writing"])]
    )
    with pytest.raises(ValueError, match="are off"):
        await env.store.create(request)
    baseline.options_on(env.settings)
    request = DAGCreateRequest(
        name="snow", nodes=[DAGNodeSpec(name="n", type="subtask", instructions="x", model="model-z")]
    )
    with pytest.raises(ValueError, match="owner's model list"):
        await env.store.create(request)


# ---- at each launch ---------------------------------------------------------------------------------------------


async def _fail_row(env, row, outcome="errored"):
    await env.heart.subtasks.fail(row.id, "boom", final_outcome=outcome)
    await env.orch.tick()


async def test_a_retry_gets_the_version_approved_at_its_own_launch(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    skill = await _role(env)
    await _create(env, {"persona": "Snow reader", "only_tools": ["set:writing"]}, {})
    _node, first = await _launched(env)
    edited = await _edit(env, skill)
    await _fail_row(env, first)
    assert (await _launched(env))[0].status == "failed"
    await env.orch.retry_node((await _dag(env)).id, "n0")
    await env.orch.tick()
    _node, unapproved = await _launched(env)
    assert unapproved.id != first.id and unapproved.metadata_["worker"]["persona"]["version"] == 1
    _approve(env, edited)
    await _fail_row(env, unapproved)
    await env.orch.retry_node((await _dag(env)).id, "n0")
    await env.orch.tick()
    node, second = await _launched(env)
    assert node.status == "running" and second.id != first.id
    assert second.metadata_["worker"]["persona"]["version"] == 2 and second.metadata_["worker"]["tools"] == WRITING
    assert (await env.heart.subtasks.get(first.id)).metadata_["worker"]["persona"]["version"] == 1


async def test_a_fix_retry_keeps_the_options(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    skill = await _role(env)
    result, is_error = await _create(
        env,
        {"persona": "Snow reader", "only_tools": ["set:writing"]},
        {"type": "fix", "parent_node": "n0", "fix_actions": ["retry_as_is"]},
        edges=[{"from_node": "n0", "to_node": "n1", "edge_type": "on_failure"}],
    )
    assert not is_error, result
    _node, first = await _launched(env)
    _approve(env, await _edit(env, skill))
    await _fail_row(env, first, "incomplete_no_terminal")  # the outcome retry_as_is is chosen for
    await env.orch.tick()
    _node, second = await _launched(env)
    assert second.id != first.id
    assert second.metadata_["worker"]["persona"]["version"] == 2 and second.metadata_["worker"]["tools"] == WRITING


async def test_a_later_nodes_persona_that_no_longer_resolves_fails_the_node(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    skill = await _role(env)
    await _create(env, {}, {"persona": "Snow reader"}, edges=[{"from_node": "n0", "to_node": "n1"}])
    await env.heart.retire_procedure(skill.id)
    _node, row = await _launched(env)
    await env.heart.subtasks.complete(row.id, "done", final_outcome="completed")
    await env.orch.tick()
    await env.orch.tick()
    node, none = await _launched(env, "n1")
    assert node.status == "failed" and none is None and "no active skill has this name" in node.error
    assert await _counts(env) == (1, 1)


async def _relaunch(env, name="n0"):
    """Launch the node again, as a tick after a restart does, under the settings as they are now."""
    async with env.db.session() as session:
        await session.execute(
            text(
                "UPDATE nous_system.dag_nodes SET status = 'pending', subtask_id = NULL "
                "WHERE dag_id = (SELECT id FROM nous_system.execution_dags WHERE agent_id = :agent) AND name = :name"
            ),
            {"agent": env.agent, "name": name},
        )
        await session.commit()
    _wire(env)
    await env.orch.tick()
    return await _launched(env, name)


async def test_a_node_with_options_fails_while_they_are_off(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    await _create(env, {"only_tools": ["set:writing"]}, {})
    before = await _counts(env)
    env.settings._worker_options_mode = "off"
    node, _row = await _relaunch(env)
    assert node.status == "failed" and "are off" in node.error and await _counts(env) == before


async def test_the_model_of_a_node_that_exists_is_not_checked_again(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    await _create(env, {"model": "model-b"}, {})
    env.settings._worker_models = ("model-a",)
    node, row = await _relaunch(env)
    assert node.status == "running" and row.model == "model-b"


@pytest.mark.parametrize("stored", ["{}", '["read_file"]', '{"only_tools": []}', '{"persona": "x", "more": 1}', '"x"'])
async def test_a_stored_option_that_cannot_be_read_fails_the_node(env_factory, stored):  # noqa: F811
    env = _wire(await _on(env_factory))
    await _create(env, {"only_tools": ["set:writing"]}, {})
    node, _row = await _launched(env)
    async with env.db.session() as session:
        await session.execute(
            text("UPDATE nous_system.dag_nodes SET worker_options = CAST(:tools AS jsonb) WHERE id = :id"),
            {"tools": stored, "id": node.id},
        )
        await session.commit()
    before = await _counts(env)
    node, _row = await _relaunch(env)
    assert node.status == "failed" and "worker options" in node.error and await _counts(env) == before


async def test_a_lookup_that_fails_is_tried_again(env_factory):  # noqa: F811
    env = _wire(await _on(env_factory))
    await _role(env)
    await _create(env, {"persona": "Snow reader"}, {})
    before = await _counts(env)
    env.orch.persona_resolver = AsyncMock(side_effect=ConnectionError("gone"))
    dag = await _dag(env)
    [node] = [n for n in dag.nodes if n.name == "n0"]
    async with env.db.session() as session:
        await session.execute(
            text("UPDATE nous_system.dag_nodes SET status = 'ready', subtask_id = NULL WHERE id = :id"), {"id": node.id}
        )
        await session.commit()
    [node] = [n for n in (await _dag(env)).nodes if n.name == "n0"]
    await env.orch._launch_node(node, dag)
    node, row = await _launched(env)
    assert node.status == "pending" and row is None and await _counts(env) == before
    env.orch.persona_resolver = partial(worker_options.resolve_persona, env.heart, env.settings)
    await env.orch.tick()
    node, row = await _launched(env)
    assert node.status == "running" and row.metadata_["worker"]["persona"]["name"] == "Snow reader"


def test_main_gives_the_orchestrator_the_resolver():
    import inspect

    from nous import main

    source = inspect.getsource(main)
    at = source.index("dag_orchestrator = DAGOrchestrator(")
    assert "persona_resolver=partial(worker_options.resolve_persona, heart, settings)" in source[at : at + 1500]
