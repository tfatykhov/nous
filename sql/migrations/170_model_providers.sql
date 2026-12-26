-- Access only through the owner routes. Sealed keys never enter an audit payload.
CREATE TABLE IF NOT EXISTS nous_system.model_providers (
    agent_id text PRIMARY KEY,
    revision bigint NOT NULL,
    profile jsonb NOT NULL,
    credentials jsonb NOT NULL,
    probes jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS nous_system.model_route_events (
    agent_id text NOT NULL,
    at timestamptz NOT NULL DEFAULT now(),
    purpose text NOT NULL,
    model text NOT NULL,
    fallback text,
    reason text NOT NULL,
    group_id uuid
);
CREATE INDEX IF NOT EXISTS model_route_events_by_agent ON nous_system.model_route_events(agent_id, at DESC);
