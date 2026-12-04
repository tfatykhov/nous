-- Owner-managed host-side service definitions, separately sealed keys and one paid claim per member run.
CREATE TABLE IF NOT EXISTS nous_system.sandbox_services (
    id UUID PRIMARY KEY,
    agent_id TEXT NOT NULL,
    name TEXT NOT NULL CHECK (name ~ '^[a-z][a-z0-9_]{0,19}$'),
    definition JSONB NOT NULL CHECK (jsonb_typeof(definition) = 'object'),
    version UUID NOT NULL,
    UNIQUE (agent_id, name)
);
CREATE TABLE IF NOT EXISTS nous_system.sandbox_service_keys (
    service_id UUID PRIMARY KEY REFERENCES nous_system.sandbox_services(id) ON DELETE CASCADE,
    key_id TEXT NOT NULL,
    nonce BYTEA NOT NULL,
    ciphertext BYTEA NOT NULL
);
CREATE TABLE IF NOT EXISTS nous_system.sandbox_service_claims (
    agent_id TEXT NOT NULL,
    run_id UUID NOT NULL REFERENCES heart.subtasks(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    PRIMARY KEY (agent_id, run_id, name)
);
