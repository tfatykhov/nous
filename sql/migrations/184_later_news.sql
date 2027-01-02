-- A change is recorded once. A dependency also names the note that relied on it.
CREATE TABLE IF NOT EXISTS heart.later_news (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id text NOT NULL,
    news_id uuid NOT NULL REFERENCES heart.facts(id) ON DELETE CASCADE,
    news_hash bytea NOT NULL,
    changed_id uuid NOT NULL REFERENCES heart.facts(id) ON DELETE CASCADE,
    changed_hash bytea NOT NULL,
    dependent_id uuid REFERENCES heart.facts(id) ON DELETE CASCADE,
    dependent_hash bytea,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((dependent_id IS NULL) = (dependent_hash IS NULL)),
    UNIQUE NULLS NOT DISTINCT (agent_id, news_id, news_hash, changed_id, changed_hash, dependent_id, dependent_hash)
);
CREATE INDEX IF NOT EXISTS later_news_by_dependent ON heart.later_news (agent_id, dependent_id);

-- A null changed_id is the first question. Empty candidate lists cost no request.
-- Keep reservations even if the source note is deleted.
CREATE TABLE IF NOT EXISTS heart.later_news_attempts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id text NOT NULL,
    news_id uuid NOT NULL,
    news_hash bytea NOT NULL,
    changed_id uuid,
    changed_hash bytea,
    started_at timestamptz NOT NULL DEFAULT now(),
    outcome text NOT NULL CHECK (outcome IN ('started','ok','empty','failed'))
);
CREATE INDEX IF NOT EXISTS later_news_recent ON heart.later_news_attempts (agent_id, started_at DESC);
