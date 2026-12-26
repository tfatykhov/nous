-- Installation state only. An upgrade never creates an enrollment.
CREATE TABLE IF NOT EXISTS nous_system.browser_setup (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    installation uuid NOT NULL DEFAULT gen_random_uuid(),
    phase text NOT NULL CHECK (phase IN ('new', 'claimed', 'ready', 'external')),
    seed jsonb
);
