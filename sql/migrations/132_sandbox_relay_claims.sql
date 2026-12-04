-- Each member run shares one relay request budget across commands and restarts.
CREATE TABLE IF NOT EXISTS nous_system.sandbox_relay_claims (
    agent_id TEXT NOT NULL,
    run_id UUID NOT NULL REFERENCES heart.subtasks(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    calls INTEGER NOT NULL CHECK (calls BETWEEN 1 AND 32),
    PRIMARY KEY (agent_id, run_id, name)
);
