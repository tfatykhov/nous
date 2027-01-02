CREATE TABLE IF NOT EXISTS heart.fact_shelf_life (
    fact_id uuid PRIMARY KEY REFERENCES heart.facts(id) ON DELETE CASCADE,
    agent_id text NOT NULL,
    life text NOT NULL CHECK (life IN ('days','weeks','months','years','always')),
    model text NOT NULL,
    content_hash bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- A reservation survives an interrupted call. Retry limits apply to each version of a note.
CREATE TABLE IF NOT EXISTS heart.shelf_life_batches (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    fact_ids uuid[] NOT NULL,
    content_hashes bytea[] NOT NULL,
    CHECK (cardinality(fact_ids) = cardinality(content_hashes))
);
CREATE INDEX IF NOT EXISTS shelf_life_recent ON heart.shelf_life_batches (agent_id, started_at DESC);
