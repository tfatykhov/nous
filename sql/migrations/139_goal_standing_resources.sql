ALTER TABLE brain.goals
    ADD COLUMN IF NOT EXISTS standing_resources boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS standing_sandbox_denied boolean NOT NULL DEFAULT false;
