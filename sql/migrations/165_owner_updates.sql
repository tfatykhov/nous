-- Private reports and notifications for the owner. No grant to the agent's reader.
-- Rollback after reverting the app: drop heart.owner_updates and remove migration 165.
CREATE TABLE IF NOT EXISTS heart.owner_updates (
    id          BIGSERIAL PRIMARY KEY,
    agent_id    TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('report', 'result', 'warning')),
    source      TEXT NOT NULL,
    source_key  TEXT NOT NULL,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    read_at     TIMESTAMPTZ,
    UNIQUE (agent_id, source_key)
);
CREATE INDEX IF NOT EXISTS idx_owner_updates_agent ON heart.owner_updates (agent_id, id);
CREATE INDEX IF NOT EXISTS idx_owner_updates_unread ON heart.owner_updates (agent_id) WHERE read_at IS NULL;
