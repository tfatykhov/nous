"""Tests for database infrastructure: connection, schemas, extensions, tables, seed data, triggers."""

from sqlalchemy import text


async def test_connection(db):
    """Can connect to Postgres and execute a query."""
    async with db.engine.connect() as conn:
        result = await conn.execute(text("SELECT 1"))
        assert result.scalar() == 1


async def test_schemas_exist(db):
    """brain, heart, nous_system and scoring schemas are present."""
    async with db.engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT schema_name FROM information_schema.schemata "
                "WHERE schema_name IN ('brain', 'heart', 'nous_system', 'scoring')"
            )
        )
        schemas = {row[0] for row in result}
    assert schemas == {"brain", "heart", "nous_system", "scoring"}


async def test_extensions(db):
    """vector and pg_trgm extensions are installed."""
    async with db.engine.connect() as conn:
        result = await conn.execute(text("SELECT extname FROM pg_extension WHERE extname IN ('vector', 'pg_trgm')"))
        extensions = {row[0] for row in result}
    assert extensions == {"vector", "pg_trgm"}


async def test_all_tables_exist(db):
    """All tables exist in correct schemas."""
    expected = {
        # nous_system
        ("nous_system", "agents"),
        ("nous_system", "frames"),
        ("nous_system", "events"),
        ("nous_system", "agent_identity"),
        ("nous_system", "schema_migrations"),
        ("nous_system", "member_sharing"),
        ("nous_system", "peers"),
        ("nous_system", "peer_events"),
        ("nous_system", "config"),
        ("nous_system", "behavior_snapshots"),
        ("nous_system", "context_log"),
        ("nous_system", "dynamic_checks"),
        ("nous_system", "execution_dags"),
        ("nous_system", "dag_nodes"),
        ("nous_system", "dag_edges"),
        ("nous_system", "eval_runs"),
        # F064.6: work-queue ingress
        ("nous_system", "work_queue_items"),
        # F035.6: consolidation audit diff
        ("nous_system", "consolidation_cycles"),
        ("nous_system", "consolidation_actions"),
        # F091: retrieval telemetry (migration 070)
        ("nous_system", "retrieval_log"),
        # F092: A2UI companion (migration 071)
        ("nous_system", "a2ui_pages"),
        ("nous_system", "a2ui_surfaces"),
        ("nous_system", "a2ui_outbox"),
        ("nous_system", "a2ui_actions"),
        ("nous_system", "a2ui_push_installations"),
        # Companion devices paired by a code, each with its own token stored as a digest (migration 115)
        ("nous_system", "a2ui_devices"),
        # F115 the owner's autonomy settings, their record of changes and the tool guard (migration 116)
        ("nous_system", "autonomy_settings"),
        ("nous_system", "autonomy_settings_log"),
        ("nous_system", "tool_guard"),
        # Harness Phase 1b: durable execution ledger (migration 074)
        ("nous_system", "execution_ledger"),
        # Fault detector: per-phase process heartbeat (migration 078)
        ("nous_system", "process_run_log"),
        # Harness Phase 2.8: compensation snapshots (migration 080)
        ("nous_system", "compensation_snapshots"),
        # Scorer v5: the owner's sampled audits of completion checks (migration 090)
        ("nous_system", "check_audits"),
        # The bounded profile card, one row per agent (migration 096)
        ("nous_system", "profile_card"),
        # The daily memory write-health rollup, one row per agent per day (migration 099)
        ("nous_system", "memory_write_health_daily"),
        # F108 agent work view: one row per tool call, one row per turn (migration 100)
        ("nous_system", "tool_call_log"),
        ("nous_system", "action_checks"),
        ("nous_system", "agent_turn_log"),
        # F108 agent work view: one row per model call, one row per HTTP attempt of a call (migration 101)
        ("nous_system", "model_call_log"),
        ("nous_system", "model_call_attempt"),
        # F111 obligation ledger: one row per turn the promise gate ran on (migration 107)
        ("nous_system", "promise_gate_log"),
        # F108 agent work view: model-call text blocks by hash, and each call's blocks in order (migration 102)
        ("nous_system", "model_text_block"),
        ("nous_system", "model_call_block_ref"),
        # F108 Phase 3: tool notes and the patterns closed to re-review (migration 103)
        ("nous_system", "tool_note"),
        # F112 MCP client: external MCP servers and their tools (migration 109)
        ("nous_system", "mcp_servers"),
        ("nous_system", "sandbox_services"),
        ("nous_system", "sandbox_service_keys"),
        ("nous_system", "sandbox_service_claims"),
        ("nous_system", "sandbox_relay_claims"),
        ("nous_system", "mcp_server_tools"),
        # F112 MCP client PR 2c: a server's stored credential, sealed (migration 110)
        ("nous_system", "mcp_server_secrets"),
        ("nous_system", "command_keys"),
        # F118 the outside judge's verdicts (migration 121)
        ("nous_system", "judge_verdicts"),
        # F118 the owner's settings of the second judge, its key sealed (migration 122)
        ("nous_system", "judge_second_settings"),
        ("nous_system", "read_aloud"),
        ("nous_system", "mail_receipts"),
        # F119 per-entity profiles, one row per agent and entity key (migration 123)
        ("nous_system", "entity_profile"),
        # F120 tool loading, watch only: what a watched model call would have left out (migration 124)
        ("nous_system", "tool_loading_watch"),
        ("nous_system", "embedding_state"),
        ("nous_system", "browser_setup"),
        ("nous_system", "model_providers"),
        ("nous_system", "model_route_events"),
        # Task scores, in a schema of their own (migration 087)
        ("scoring", "task_scores"),
        # The scoring command's heartbeat, one row per agent (migration 088)
        ("scoring", "scorer_heartbeat"),
        # brain (17)
        ("brain", "decisions"),
        ("brain", "decision_tags"),
        ("brain", "decision_reasons"),
        ("brain", "decision_bridge"),
        ("brain", "thoughts"),
        ("brain", "graph_edges"),
        ("brain", "graph_hub_snapshots"),  # F065
        ("brain", "guardrails"),
        ("brain", "calibration_snapshots"),
        # F099 Phase 1: one row per spawn (migration 083)
        ("brain", "intentions"),
        # F099 Phase 2b: arrivals and proposals (migration 084)
        ("brain", "intention_arrivals"),
        ("brain", "intention_proposals"),
        # F111 obligation ledger (migration 107)
        ("brain", "commitments"),
        # F114 goals, their sessions and the journal (migration 113)
        ("brain", "goals"),
        ("brain", "goal_sessions"),
        ("brain", "goal_journal"),
        ("brain", "goal_needs"),
        # F115 the tools the owner allowed one goal to use without asking (migration 117)
        ("brain", "goal_tool_grants"),
        # a goal's team: its tasks, its log and the checks of its tasks (migration 127)
        ("brain", "team_tasks"),
        ("brain", "telegram_deliveries"),
        ("brain", "provider_jobs"),
        ("brain", "team_messages"),
        ("brain", "team_checks"),
        # F126 where each file a team task kept came from, by try (migration 149)
        ("brain", "team_task_keeps"),
        # the review gate's records, built and inactive (migration 150)
        ("brain", "goal_review_cycles"),
        ("brain", "goal_reviews"),
        ("brain", "goal_review_items"),
        ("brain", "goal_review_observations"),
        ("brain", "goal_review_dispatches"),
        # the review's role runs (migration 152)
        ("brain", "goal_review_turns"),
        # heart
        ("heart", "episodes"),
        # heart.episode_decisions dropped by migration 068 (no runtime writer;
        # episode <-> decision now derived from the shared session_id)
        ("heart", "episode_chunks"),  # F067
        ("heart", "facts"),
        ("heart", "fact_dreams"),
        ("heart", "dream_batches"),
        ("heart", "fact_shelf_life"),
        ("heart", "shelf_life_batches"),
        ("heart", "later_news"),
        ("heart", "later_news_attempts"),
        ("heart", "night_questions"),
        ("heart", "fact_entity_keys"),  # F085
        ("heart", "procedures"),
        # heart.episode_procedures dropped by migration 067 (never wired)
        ("heart", "censors"),
        ("heart", "working_memory"),
        ("heart", "query_expansions"),
        ("heart", "tool_cache"),
        ("heart", "subtasks"),
        ("heart", "schedules"),
        ("heart", "conversation_state"),
        ("heart", "rubric_versions"),
        ("heart", "outcome_signals"),
        ("heart", "procedure_task_affinity"),
        # F102: procedure version history (migration 092)
        ("heart", "procedure_versions"),
        # F098: result inbox + channel identity (migration 081)
        ("heart", "result_inbox"),
        ("heart", "channel_sessions"),
        ("heart", "result_inbox_state"),
        # F098 Phase C: result memory log (migration 082)
        ("heart", "result_memory_log"),
        # F116 why a stale pending item stopped surfacing (migration 119)
        ("heart", "pending_resolutions"),
        # F127 the owner's chat shared by Telegram and the companion app (migration 160)
        ("heart", "chat_messages"),
        ("heart", "chat_files"),
        ("heart", "owner_updates"),
    }
    async with db.engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_schema IN ('brain', 'heart', 'nous_system', 'scoring') "
                "AND table_type = 'BASE TABLE'"
            )
        )
        actual = {(row[0], row[1]) for row in result}
    assert actual == expected, f"Missing: {expected - actual}, Extra: {actual - expected}"


async def test_seed_agent(db):
    """Default agent exists with correct config."""
    async with db.engine.connect() as conn:
        result = await conn.execute(
            text("SELECT id, name, description, config FROM nous_system.agents WHERE id = 'nous-default'")
        )
        row = result.one()
    assert row[0] == "nous-default"
    assert row[1] == "Nous"
    assert row[2] == "A thinking agent that learns from experience"
    config = row[3]
    assert config["embedding_model"] == "text-embedding-3-small"
    assert config["embedding_dimensions"] == 1536
    assert config["working_memory_capacity"] == 20
    assert config["auto_extract_facts"] is True
    assert config["identity"]["traits"] == ["analytical", "cautious", "curious"]


async def test_seed_frames(db):
    """6 cognitive frames exist with correct names."""
    async with db.engine.connect() as conn:
        result = await conn.execute(
            text("SELECT id, name FROM nous_system.frames WHERE agent_id = 'nous-default' ORDER BY id")
        )
        frames = {row[0]: row[1] for row in result}
    expected_frames = {
        "task": "Task Execution",
        "question": "Question Answering",
        "decision": "Decision Making",
        "creative": "Creative",
        "conversation": "Conversation",
        "debug": "Debug",
    }
    assert frames == expected_frames


async def test_seed_guardrails(db):
    """4 guardrails exist with correct conditions."""
    async with db.engine.connect() as conn:
        result = await conn.execute(
            text("SELECT name, condition, severity FROM brain.guardrails WHERE agent_id = 'nous-default' ORDER BY name")
        )
        guardrails = {row[0]: {"condition": row[1], "severity": row[2]} for row in result}
    assert len(guardrails) == 4
    expected_cel = "decision.stakes == 'high' && decision.confidence < 0.5"
    assert guardrails["no-high-stakes-low-confidence"]["condition"] == {"cel": expected_cel}
    assert guardrails["no-high-stakes-low-confidence"]["severity"] == "block"
    assert guardrails["no-critical-without-review"]["condition"] == {"cel": "decision.stakes == 'critical'"}
    assert guardrails["require-reasons"]["condition"] == {"cel": "decision.reason_count < 1"}
    assert guardrails["low-quality-recording"]["condition"] == {"cel": "decision.quality_score < 0.55"}


async def test_updated_at_trigger(session):
    """Updating a row auto-updates updated_at via trigger."""
    conn = await session.connection()

    # Insert a test agent
    await conn.execute(
        text(
            "INSERT INTO nous_system.agents (id, name, config) "
            "VALUES ('test-trigger-agent', 'Trigger Test', '{}'::jsonb)"
        )
    )
    await session.commit()

    # Get the initial updated_at
    result = await conn.execute(text("SELECT updated_at FROM nous_system.agents WHERE id = 'test-trigger-agent'"))
    initial_updated_at = result.scalar()

    # Wait briefly to ensure timestamp difference
    await conn.execute(text("SELECT pg_sleep(0.05)"))

    # Update the row
    await conn.execute(
        text("UPDATE nous_system.agents SET name = 'Trigger Test Updated' WHERE id = 'test-trigger-agent'")
    )
    await session.commit()

    # Verify updated_at changed
    result = await conn.execute(text("SELECT updated_at FROM nous_system.agents WHERE id = 'test-trigger-agent'"))
    new_updated_at = result.scalar()

    assert new_updated_at > initial_updated_at, (
        f"updated_at should have advanced: {initial_updated_at} -> {new_updated_at}"
    )
