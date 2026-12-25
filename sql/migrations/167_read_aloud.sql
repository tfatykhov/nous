-- One account-wide choice and daily meter. Only the application gets this table.
-- The provider credential is sealed with the same host key as other stored credentials.
CREATE TABLE IF NOT EXISTS nous_system.read_aloud (
    agent_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'device' CHECK (provider IN ('device','deepgram')),
    voice TEXT NOT NULL DEFAULT 'aura-2-thalia-en',
    daily_limit INTEGER NOT NULL DEFAULT 10000 CHECK (daily_limit BETWEEN 0 AND 1000000),
    used_day DATE,
    used_chars INTEGER NOT NULL DEFAULT 0 CHECK (used_chars >= 0),
    key_id TEXT,
    nonce BYTEA,
    ciphertext BYTEA,
    CHECK (num_nonnulls(key_id, nonce, ciphertext) IN (0, 3))
);
