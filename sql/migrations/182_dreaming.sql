-- Situations are search hints only. Never add these tables to the memory or db_query reader.
CREATE TABLE IF NOT EXISTS heart.fact_dreams (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id text NOT NULL,
    fact_id uuid NOT NULL REFERENCES heart.facts(id) ON DELETE CASCADE,
    position smallint NOT NULL CHECK (position BETWEEN 0 AND 2),
    situation text NOT NULL,
    also uuid[] NOT NULL DEFAULT '{}',
    embedding vector(1536),
    generation bigint NOT NULL,
    model text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (agent_id, fact_id, position),
    CHECK (cardinality(also) <= 3)
);
CREATE INDEX IF NOT EXISTS fact_dreams_cosine ON heart.fact_dreams
    USING hnsw (embedding vector_cosine_ops);

-- Commit the reservation before contacting a provider. Interrupted calls still count.
CREATE TABLE IF NOT EXISTS heart.dream_batches (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    fact_ids uuid[] NOT NULL,
    outcome text NOT NULL DEFAULT 'started'
);
CREATE INDEX IF NOT EXISTS dream_batches_recent ON heart.dream_batches (agent_id, started_at DESC);
