"""Tests for F038 DAG tool handlers (dag_create, dag_manage)."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from nous.cancel_provenance import context_actor
from nous.config import Settings
from nous.dag.orchestrator import DAGOrchestrator
from nous.dag.schemas import (
    DAGCreateRequest,
    DAGEdgeSpec,
    DAGNodeSpec,
    DAGNodeType,
)
from nous.dag.store import DAGStore
from nous.api.tools import ToolDispatcher, register_dag_tools


@pytest_asyncio.fixture
async def dag_store(db):
    """DAGStore instance with unique agent_id."""
    agent_id = f"test-dag-tools-{uuid.uuid4().hex[:8]}"
    return DAGStore(db, agent_id=agent_id, settings=Settings(_env_file=None))


@pytest_asyncio.fixture
async def dag_orchestrator(dag_store):
    """DAGOrchestrator with mocked subtask_mgr and dynamic_loader."""
    orchestrator = DAGOrchestrator(
        store=dag_store,
        subtask_mgr=AsyncMock(),
        dynamic_loader=AsyncMock(),
        settings=Settings(_env_file=None),
    )
    # F087: clock_wired is False until whoever installs the tick declares it,
    # and dag_create refuses while it is False. These tests exercise the tool
    # surface, not the wiring, so they stand in for a wired deployment.
    # tests/test_dag_wiring.py covers the unwired refusal directly.
    orchestrator.clock_wired = True
    return orchestrator


@pytest.fixture
def dispatcher():
    """Create a ToolDispatcher."""
    return ToolDispatcher()


@pytest.fixture
def tools(dispatcher, dag_store, dag_orchestrator):
    """Register DAG tools and return the dispatcher."""
    register_dag_tools(dispatcher, dag_store, dag_orchestrator)
    return dispatcher


def _simple_nodes():
    return [
        {"name": "task-1", "type": "subtask", "instructions": "Do thing one"},
    ]


def _two_node_args():
    return {
        "name": "test-dag",
        "nodes": [
            {"name": "fetch", "type": "subtask", "instructions": "Fetch data"},
            {"name": "process", "type": "subtask", "instructions": "Process data"},
        ],
        "edges": [
            {"from_node": "fetch", "to_node": "process"},
        ],
    }


# ------------------------------------------------------------------
# dag_create
# ------------------------------------------------------------------


class TestDagCreateTool:
    @pytest.mark.asyncio
    async def test_dag_create_basic(self, tools):
        """dag_create creates a DAG and returns wave summary."""
        handler = tools._handlers["dag_create"]
        result = await handler(
            name="my-dag",
            nodes=_simple_nodes(),
            edges=[],
        )
        assert result["content"][0]["type"] == "text"
        text = result["content"][0]["text"]
        assert "my-dag" in text
        assert "running" in text.lower()

    @pytest.mark.asyncio
    async def test_dag_create_with_edges(self, tools):
        """dag_create with dependency edges shows wave info."""
        handler = tools._handlers["dag_create"]
        result = await handler(**_two_node_args())
        text = result["content"][0]["text"]
        assert "Wave 0" in text
        assert "Wave 1" in text
        assert "2 nodes" in text

    @pytest.mark.asyncio
    async def test_dag_create_invalid_cycle(self, tools):
        """dag_create with cycle returns error message."""
        handler = tools._handlers["dag_create"]
        result = await handler(
            name="cycle-dag",
            nodes=[
                {"name": "a", "type": "subtask", "instructions": "A"},
                {"name": "b", "type": "subtask", "instructions": "B"},
            ],
            edges=[
                {"from_node": "a", "to_node": "b"},
                {"from_node": "b", "to_node": "a"},
            ],
        )
        text = result["content"][0]["text"]
        assert "Error" in text or "cycle" in text.lower()

    @pytest.mark.asyncio
    async def test_dag_create_mcp_format(self, tools):
        """dag_create returns proper MCP format."""
        handler = tools._handlers["dag_create"]
        result = await handler(
            name="format-test",
            nodes=_simple_nodes(),
            edges=[],
        )
        assert "content" in result
        assert isinstance(result["content"], list)
        assert result["content"][0]["type"] == "text"
        assert isinstance(result["content"][0]["text"], str)

    @pytest.mark.asyncio
    async def test_dag_create_authors_fix_node(self, tools, dag_store):
        """F066.1 (2026-05-23): dag_create must thread fix-node fields
        (parent_node, fix_actions, max_fix_attempts, expected_modes) into
        DAGNodeSpec. The historical handler dropped them silently — the
        DAG appeared to create cleanly but the fix node was unreachable
        because its required fields were lost at the tool surface.
        """
        handler = tools._handlers["dag_create"]
        result = await handler(
            name="fix-node-dag",
            nodes=[
                {"name": "fetch", "type": "subtask", "instructions": "Fetch data"},
                {
                    "name": "fix-fetch",
                    "type": "fix",
                    "instructions": "Recover from fetch failure",
                    "parent_node": "fetch",
                    "fix_actions": ["retry_as_is", "skip_and_continue"],
                    "max_fix_attempts": 2,
                    "expected_modes": ["timed_out"],
                },
            ],
            edges=[
                {"from_node": "fetch", "to_node": "fix-fetch", "edge_type": "on_failure"},
            ],
        )
        text = result["content"][0]["text"]
        # Handler reports success — not "Error".
        assert "Error" not in text, f"dag_create unexpectedly failed: {text}"
        assert "fix-node-dag" in text

        # The fix-node fields actually landed in the persisted DAG.
        dags = await dag_store.get_active_dags()
        fix_node_dag = next(d for d in dags if d.name == "fix-node-dag")
        fix_node = next(n for n in fix_node_dag.nodes if n.name == "fix-fetch")
        assert fix_node.node_type == "fix"
        assert fix_node.parent_node == "fetch"
        assert fix_node.fix_actions == ["retry_as_is", "skip_and_continue"]
        assert fix_node.max_fix_attempts == 2
        assert fix_node.expected_modes == ["timed_out"]

    @pytest.mark.asyncio
    async def test_dag_create_fix_node_missing_parent_node_errors(self, tools):
        """A fix node without parent_node should be rejected by the
        DAGCreateRequest validator and surfaced as an error — not silently
        accepted. Guards against the prior bug where parent_node was
        dropped: an LLM that omits it accidentally would have gotten a
        "running" DAG with a broken fix node."""
        handler = tools._handlers["dag_create"]
        result = await handler(
            name="broken-fix",
            nodes=[
                {"name": "task", "type": "subtask", "instructions": "Do it"},
                {
                    "name": "fix-task",
                    "type": "fix",
                    "instructions": "Recover",
                    # parent_node MISSING — must fail loudly
                    "fix_actions": ["mark_unrecoverable"],
                },
            ],
            edges=[
                {"from_node": "task", "to_node": "fix-task", "edge_type": "on_failure"},
            ],
        )
        text = result["content"][0]["text"]
        assert "Error" in text
        assert "parent_node" in text

    @pytest.mark.asyncio
    async def test_dag_create_tool_schema_advertises_fix_surface(self, tools):
        """The tool's JSON schema (consumed by Anthropic tool-use
        validation) must list 'fix' in node.type.enum and 'on_failure'
        in edge.edge_type.enum, plus the four fix-node fields under
        node.properties. Without these, the LLM can't even attempt to
        author a fix node — the API rejects the call before the handler
        sees it."""
        schema = tools._schemas["dag_create"]
        node_props = schema["properties"]["nodes"]["items"]["properties"]
        assert "fix" in node_props["type"]["enum"]
        for field in ("parent_node", "fix_actions", "max_fix_attempts", "expected_modes"):
            assert field in node_props, f"node schema missing {field}"
        edge_enum = schema["properties"]["edges"]["items"]["properties"]["edge_type"]["enum"]
        assert "on_failure" in edge_enum

    @pytest.mark.asyncio
    async def test_dag_create_handles_db_error(self, tools, dag_store, dag_orchestrator):
        """dag_create catches non-ValueError exceptions and returns clean error."""
        original_create = dag_store.create
        async def broken_create(req):
            raise RuntimeError("DB connection lost")
        dag_store.create = broken_create

        handler = tools._handlers["dag_create"]
        result = await handler(
            name="broken-dag",
            nodes=_simple_nodes(),
            edges=[],
        )
        text = result["content"][0]["text"]
        assert "Error" in text
        assert "DB connection lost" in text

        dag_store.create = original_create  # Restore

    @pytest.mark.asyncio
    async def test_dag_create_reports_schema_and_store_violations_together(self, tools, dag_store):
        """Prod's premarket DAG (4 research nodes, 3 with a fix node) plus a
        fifth research node and an explicit stall above its node's timeout:
        both problems come back in one numbered error, and nothing is created."""
        research = [f"research-{i}" for i in range(5)]
        nodes = [{"name": r, "type": "subtask", "instructions": "Research"} for r in research]
        nodes[0].update(timeout_seconds=60, stall_timeout_seconds=120)
        nodes += [
            {
                "name": f"fix-{r}",
                "type": "fix",
                "instructions": "Recover",
                "parent_node": r,
                "fix_actions": ["retry_as_is"],
            }
            for r in research[:3]
        ]
        edges = [{"from_node": r, "to_node": f"fix-{r}", "edge_type": "on_failure"} for r in research[:3]]

        result = await tools._handlers["dag_create"](name="premarket", nodes=nodes, edges=edges)

        text = result["content"][0]["text"]
        assert text.startswith("Error creating DAG: 2 problems:\n"), text
        assert "\n1. Wave 0 has 5 parallel nodes, max is 4" in text
        assert "\n2. Node 'research-0': stall_timeout_seconds=120" in text
        assert "never fire" in text
        assert "Value error" not in text
        assert await dag_store.count_active() == 0

    @pytest.mark.asyncio
    async def test_dag_create_cycle_does_not_hide_store_violations(self, tools):
        """A cycle stops validate_dag before any store check; the handler still
        runs the store checks over the built node specs."""
        result = await tools._handlers["dag_create"](
            name="cycle-and-stall",
            nodes=[
                {
                    "name": "a",
                    "type": "subtask",
                    "instructions": "A",
                    "timeout_seconds": 60,
                    "stall_timeout_seconds": 120,
                },
                {"name": "b", "type": "subtask", "instructions": "B"},
            ],
            edges=[{"from_node": "a", "to_node": "b"}, {"from_node": "b", "to_node": "a"}],
        )

        text = result["content"][0]["text"]
        assert text.startswith("Error creating DAG: 2 problems:\n"), text
        assert "\n1. DAG contains a cycle" in text
        assert "\n2. Node 'a': stall_timeout_seconds=120" in text

    @pytest.mark.asyncio
    async def test_dag_create_names_every_bad_node(self, tools, dag_store):
        """Each node spec that fails to build is reported, prefixed with its
        name (or its index when the name is missing), in one error."""
        result = await tools._handlers["dag_create"](
            name="bad-nodes",
            nodes=[
                {"name": "n1", "type": "subtask", "instructions": "A", "timeout_seconds": 0},
                {"name": "n2", "type": "subtask", "instructions": "B"},
                {"name": "n3", "type": "subtask", "instructions": "C", "timeout_seconds": 0},
                {"type": "subtask", "instructions": "D"},
            ],
            edges=[{"from_node": "n1", "to_node": "n2"}],
        )

        text = result["content"][0]["text"]
        assert text.startswith("Error creating DAG: 3 problems:\n"), text
        assert "\n1. node 'n1': timeout_seconds: Input should be greater than or equal to 1" in text
        assert "\n2. node 'n3': timeout_seconds: Input should be greater than or equal to 1" in text
        assert "\n3. nodes[3]: name: " in text
        assert await dag_store.count_active() == 0

    @pytest.mark.asyncio
    async def test_dag_create_validator_error_without_message(self, tools, dag_store, monkeypatch):
        """A validator ValueError with an empty message still yields a problem,
        and the handler never reaches store.create without a built request."""

        def raise_empty(self):
            raise ValueError("")

        monkeypatch.setattr(DAGCreateRequest, "compute_waves", raise_empty)
        result = await tools._handlers["dag_create"](name="empty-msg", nodes=_simple_nodes(), edges=[])

        assert result["content"][0]["text"] == "Error creating DAG: Value error,"
        assert await dag_store.count_active() == 0

    @pytest.mark.asyncio
    async def test_dag_create_notes_disabled_inherited_stall(self, db):
        """The premarket DAG with stall detection on and a 60s node timeout
        under a 300s inherited stall: created, with a Note naming the node
        whose inherited stall was disabled."""
        settings = Settings(_env_file=None, dag_stall_detection_enabled=True, dag_node_default_stall_timeout=300)
        store = DAGStore(db, agent_id=f"test-dag-tools-{uuid.uuid4().hex[:8]}", settings=settings)
        orchestrator = DAGOrchestrator(
            store=store, subtask_mgr=AsyncMock(), dynamic_loader=AsyncMock(), settings=settings
        )
        orchestrator.clock_wired = True
        dispatcher = ToolDispatcher()
        register_dag_tools(dispatcher, store, orchestrator)
        research = [f"research-{i}" for i in range(4)]
        nodes = [{"name": r, "type": "subtask", "instructions": "Research", "timeout_seconds": 60} for r in research]
        nodes += [
            {
                "name": f"fix-{r}",
                "type": "fix",
                "instructions": "Recover",
                "parent_node": r,
                "fix_actions": ["retry_as_is"],
            }
            for r in research[:3]
        ]
        edges = [{"from_node": r, "to_node": f"fix-{r}", "edge_type": "on_failure"} for r in research[:3]]

        result = await dispatcher._handlers["dag_create"](name="premarket", nodes=nodes, edges=edges)

        text = result["content"][0]["text"]
        assert "Created DAG 'premarket'" in text, text
        notes = [line for line in text.splitlines() if line.startswith("Note: ")]
        assert len(notes) == 4
        assert "node 'research-0': the inherited stall_timeout=300 exceeds its wall-clock timeout 60" in notes[0]
        dag = (await store.get_active_dags())[0]
        assert {n.name: n.stall_timeout_seconds for n in dag.nodes if not n.name.startswith("fix-")} == dict.fromkeys(
            research, 0
        )


# ------------------------------------------------------------------
# dag_manage
# ------------------------------------------------------------------


class TestDagManageTool:
    @pytest.mark.asyncio
    async def test_list_empty(self, tools):
        """dag_manage list with no DAGs returns empty message."""
        handler = tools._handlers["dag_manage"]
        result = await handler(action="list")
        text = result["content"][0]["text"]
        assert "No active DAGs" in text or "Active DAGs" in text

    @pytest.mark.asyncio
    async def test_list_with_dags(self, tools):
        """dag_manage list shows active DAGs."""
        # Create a DAG first
        create_handler = tools._handlers["dag_create"]
        await create_handler(name="list-test", nodes=_simple_nodes(), edges=[])

        handler = tools._handlers["dag_manage"]
        result = await handler(action="list")
        text = result["content"][0]["text"]
        assert "list-test" in text
        assert "Active DAGs" in text

    @pytest.mark.asyncio
    async def test_status_by_prefix(self, tools, dag_store):
        """dag_manage status works with 8-char prefix."""
        # Create a DAG
        create_handler = tools._handlers["dag_create"]
        await create_handler(name="status-test", nodes=_simple_nodes(), edges=[])

        # Get the DAG to find its ID
        dags = await dag_store.get_active_dags()
        assert len(dags) >= 1
        dag = dags[0]
        prefix = str(dag.id)[:8]

        handler = tools._handlers["dag_manage"]
        result = await handler(action="status", dag_id=prefix)
        text = result["content"][0]["text"]
        assert "status-test" in text
        assert "task-1" in text or "Nodes" in text

    @pytest.mark.asyncio
    async def test_cancel(self, tools, dag_store):
        """dag_manage cancel stops a DAG."""
        create_handler = tools._handlers["dag_create"]
        await create_handler(name="cancel-test", nodes=_simple_nodes(), edges=[])

        dags = await dag_store.get_active_dags()
        dag = dags[0]

        handler = tools._handlers["dag_manage"]
        result = await handler(action="cancel", dag_id=str(dag.id))
        text = result["content"][0]["text"]
        assert "Cancelled" in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("actor", "expected"),
        [
            (context_actor("continuation"), "was cancelled by your own continuation turn"),
            (context_actor("approved_action"), "was cancelled by the owner (approved proposal)"),
            (None, "was cancelled by your own turn"),
        ],
    )
    async def test_dag_manage_cancel_records_who_cancelled(self, tools, dag_store, actor, expected):
        await tools._handlers["dag_create"](name="who-test", nodes=_simple_nodes(), edges=[])
        dag = (await dag_store.get_active_dags())[0]
        handler = tools._handlers["dag_manage"]
        extra = {"_actor": actor} if actor is not None else {}
        await handler(action="cancel", dag_id=str(dag.id), **extra)
        text = (await handler(action="status", dag_id=str(dag.id)))["content"][0]["text"]
        lines = text.splitlines()
        assert lines[1] == "Status: cancelled"
        assert lines[2] == f"Cancelled: DAG {str(dag.id)[:8]} {expected}"

    @pytest.mark.asyncio
    async def test_status_of_a_cancelled_dag_with_no_record_has_no_cancelled_line(self, tools, dag_store):
        await tools._handlers["dag_create"](name="old-cancel", nodes=_simple_nodes(), edges=[])
        dag = (await dag_store.get_active_dags())[0]
        await dag_store.update_dag_status(dag.id, "cancelled", result_summary="cancelled by user")
        text = (await tools._handlers["dag_manage"](action="status", dag_id=str(dag.id)))["content"][0]["text"]
        assert "Status: cancelled" in text and "Cancelled:" not in text

    @pytest.mark.asyncio
    async def test_status_not_found(self, tools):
        """dag_manage status with unknown ID returns error."""
        handler = tools._handlers["dag_manage"]
        result = await handler(action="status", dag_id="00000000")
        text = result["content"][0]["text"]
        assert "not found" in text.lower() or "Error" in text

    @pytest.mark.asyncio
    async def test_missing_dag_id(self, tools):
        """dag_manage actions requiring dag_id return error when missing."""
        handler = tools._handlers["dag_manage"]
        result = await handler(action="status")
        text = result["content"][0]["text"]
        assert "dag_id required" in text or "Error" in text

    @pytest.mark.asyncio
    async def test_retry_node_requires_name(self, tools, dag_store):
        """dag_manage retry_node without node_name returns error."""
        create_handler = tools._handlers["dag_create"]
        await create_handler(name="retry-test", nodes=_simple_nodes(), edges=[])

        dags = await dag_store.get_active_dags()
        dag = dags[0]

        handler = tools._handlers["dag_manage"]
        result = await handler(action="retry_node", dag_id=str(dag.id))
        text = result["content"][0]["text"]
        assert "node_name required" in text or "Error" in text


# ------------------------------------------------------------------
# Registration
# ------------------------------------------------------------------


class TestDagToolRegistration:
    def test_tools_registered(self, tools):
        """Both dag_create and dag_manage are registered."""
        assert "dag_create" in tools._handlers
        assert "dag_manage" in tools._handlers

    def test_schemas_registered(self, tools):
        """Both tools have schemas registered."""
        assert "dag_create" in tools._schemas
        assert "dag_manage" in tools._schemas


# ------------------------------------------------------------------
# Callback documentation (F090 phase 1 task 3)
# ------------------------------------------------------------------


class TestCallbackDocumented:
    """The tool schema is the only place an authoring LLM reads before
    building a DAG, so its callback description must be true. It must
    describe predecessor context-flow and the feature flag, and it must
    NOT claim callbacks receive 'tools' — that field is honored only for
    'check' nodes and is silently dropped for every other node type
    (subtask, callback, gate, fix). See orchestrator.py's
    _launch_check_node (the sole node.tools forwarding site) and
    SubtaskManager.create, which has no tools parameter.

    Scope of this test class: these are anti-regression pins on two past
    wordings (verbatim reintroduction of the brief's false "tools /
    frame_type" phrase, and the "never forwarded" overstatement) plus one
    sentence-window heuristic — every sentence mentioning "tools" must
    also mention "check" in that sentence or the one immediately
    following. That heuristic is stronger than substring blacklisting
    (round 1: it catches paraphrases, not just exact reuse of
    yesterday's wording) but it is NOT an invariant and NOT exhaustive.
    It has two demonstrated misses, and closing either needs grammatical
    attribution — reading WHO (or WHICH node type) a given "tools" or
    "check" mention is actually about — which is semantic analysis, not
    string matching; a regex chasing either would fire on honest prose
    and get deleted by the next author. This set does NOT verify the
    description's prose is true in general; only a human or reviewer
    reading it against the code establishes that.

    KNOWN ACCEPTED LIMITATIONS (deliberately not fixed):

    1. Same-sentence smuggling (round 2 review finding): a false "tools"
       claim riding alongside a legitimate mention of "check" in ONE
       sentence defeats every test here. Confirmed defeating phrasing:
       "It accepts tools just like check nodes do, plus frame_type /
       model / timeout_seconds."

    2. Unrelated-neighbor adjacency (round 3 review finding, a direct
       side effect of the round-2 fix to hole #1's sibling problem): the
       2-sentence window that admits honest sentence-splitting (see
       test_every_tools_mention_is_check_scoped's own docstring) also
       admits a false "tools" claim whose neighboring sentence mentions
       "check" for an unrelated reason. Confirmed defeating reordering
       of the description's own existing sentences: "...It accepts
       tools, plus frame_type / model / timeout_seconds, just as a
       subtask does. 'gate' currently auto-passes — it is a marker, not
       an enforced quality check. Requires
       NOUS_DAG_CALLBACK_EXECUTION_ENABLED=true; ..." — the false-claim
       sentence has no "check" of its own; the next sentence's "check"
       is about gate auto-pass, not tools-scoping, and the window can't
       tell the two apart. Narrowing back to same-sentence would close
       this but reopen the round-1 brittleness (failing on honest
       sentence-splitting) — deliberately not done; two known holes are
       the accepted cost of a cheap, non-semantic guard.

    Do not mistake a green run of this suite for a semantic verification
    of the description's prose — both holes above are accepted limits,
    not outstanding work.
    """

    def test_callback_semantics_are_described(self, tools):
        schema = tools._schemas["dag_create"]
        node_props = schema["properties"]["nodes"]["items"]["properties"]
        assert "callback" in node_props["type"]["enum"]
        blob = str(schema)
        assert "predecessor" in blob.lower()
        # Callbacks are off by default, and the text says what this server does, in plain words: no env var.
        assert "On this server a callback completes at once without running" in blob
        assert "NOUS_" not in blob

    def test_callback_description_does_not_claim_tools(self, tools):
        """The description must not tell the LLM that callbacks accept
        'tools' like a subtask — SubtaskManager.create has no tools
        parameter, so a callback author relying on that claim would be
        misled. The original brief said 'the same tools / frame_type /
        model / timeout_seconds as a subtask'; that phrasing must be gone."""
        schema = tools._schemas["dag_create"]
        type_description = schema["properties"]["nodes"]["items"]["properties"]["type"]["description"]
        assert "tools / frame_type" not in type_description
        assert "the same tools" not in type_description.lower()
        # The shared-fields list itself must still be present, minus tools.
        assert "frame_type / model / timeout_seconds" in type_description

    def test_tools_field_scoped_to_check_nodes(self, tools):
        """The description must acknowledge 'tools' is check-scoped
        without overstating it as "never forwarded" (check nodes DO get
        it).

        Round 2: dropped the literal-"only" requirement from round 1.
        The reviewer's honest rewrite — "The 'tools' field is honored by
        exactly one node type. That type is 'check'; every other node
        type silently drops it." — says the same thing without the word
        "only", and a test that fires on honest prose is one the next
        author deletes rather than honors. What's left here is mostly
        redundant with test_every_tools_mention_is_check_scoped below;
        kept only for the "never forwarded" overstatement check, which
        that structural test does not cover (a sentence can legitimately
        pair "tools" with "check" while still overstating that tools is
        NEVER forwarded, full stop)."""
        schema = tools._schemas["dag_create"]
        type_description = schema["properties"]["nodes"]["items"]["properties"]["type"]["description"]
        lowered = type_description.lower()
        assert "'tools'" in lowered or '"tools"' in lowered
        assert "check" in lowered
        assert "never forwarded" not in lowered

    def test_every_tools_mention_is_check_scoped(self, tools):
        """Sentence-window heuristic, not a substring blacklist: split
        the description into sentences and assert every sentence that
        mentions 'tools' also mentions 'check' — either in that same
        sentence, or in the sentence immediately following it.

        Stronger than substring blacklisting (round 1): it catches
        paraphrases of the false "callbacks get tools" claim that reuse
        none of yesterday's exact wording, e.g. "It accepts tools, plus
        frame_type / model / timeout_seconds, just as a subtask does."
        fails here because 'check' appears in neither that sentence nor
        the next.

        Round 2 widened same-sentence to a 2-sentence window because the
        strict same-sentence version fired on the reviewer's HONEST
        two-sentence rewrite — "The 'tools' field is honored by exactly
        one node type. That type is 'check'; every other node type
        silently drops it." — which is true but splits the claim across
        a sentence boundary. The window admits that rewrite while still
        catching the original paraphrase above.

        NOT exhaustive: same-sentence smuggling still defeats this (see
        the class docstring's KNOWN ACCEPTED LIMITATION). This is a
        heuristic, not a semantic truth check on the prose."""
        schema = tools._schemas["dag_create"]
        type_description = schema["properties"]["nodes"]["items"]["properties"]["type"]["description"]
        sentences = [s for s in type_description.split(".") if s.strip()]
        assert sentences, "description unexpectedly empty"
        for i, sentence in enumerate(sentences):
            if "tools" not in sentence.lower():
                continue
            window = sentence.lower()
            if i + 1 < len(sentences):
                window += " " + sentences[i + 1].lower()
            assert "check" in window, (
                "sentence mentions 'tools' without 'check' appearing in "
                f"it or the following sentence: {sentence.strip()!r}"
            )


def test_an_allowlist_without_dag_create_does_not_stop_the_start(monkeypatch):
    """The second registration, for goals, reads the first one's schema."""
    monkeypatch.setattr("nous.brain.intentions.enabled", lambda _settings: True)
    dispatcher = ToolDispatcher(allowlist=frozenset({"dag_manage"}))

    register_dag_tools(dispatcher, None, None)

    assert [tool["name"] for tool in dispatcher.tool_definitions()] == ["dag_manage"]
