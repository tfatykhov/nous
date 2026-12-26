-- Last Compose init script, run only by PostgreSQL on an empty data directory.
-- Snapshot the seed before any application migration, never on upgrade.
INSERT INTO nous_system.browser_setup (phase, seed)
VALUES ('new', jsonb_build_array(
    (SELECT jsonb_agg(a ORDER BY id) FROM nous_system.agents a),
    (SELECT jsonb_agg(f ORDER BY id) FROM nous_system.frames f),
    (SELECT jsonb_agg(g ORDER BY id) FROM brain.guardrails g)
)) ON CONFLICT DO NOTHING;
