ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox_net text NOT NULL DEFAULT 'open'
    CHECK (sandbox_net IN ('open', 'allowlist', 'off'));
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox_net_allow jsonb NOT NULL DEFAULT '[]'
    CHECK (jsonb_typeof(sandbox_net_allow) = 'array');
