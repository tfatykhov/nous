-- Owner-managed credentials for individual commands. Only the application role can read this table.
CREATE TABLE IF NOT EXISTS nous_system.command_keys (
    agent_id text NOT NULL,
    name text NOT NULL CHECK (name ~ '^[A-Z][A-Z0-9_]{1,63}$'),
    purpose text NOT NULL,
    unattended boolean NOT NULL DEFAULT FALSE,
    key_id text NOT NULL,
    nonce bytea NOT NULL,
    ciphertext bytea NOT NULL,
    added_at timestamptz NOT NULL DEFAULT now(),
    last_used timestamptz,
    PRIMARY KEY (agent_id, name)
);
