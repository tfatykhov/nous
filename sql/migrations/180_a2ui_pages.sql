-- F130. The frame reads the exact version named by the card.
CREATE TABLE IF NOT EXISTS nous_system.a2ui_pages (
    surface_id text NOT NULL REFERENCES nous_system.a2ui_surfaces(surface_id) ON DELETE CASCADE,
    version integer NOT NULL CHECK (version > 0),
    agent_id text NOT NULL,
    html text NOT NULL,
    sha256 text NOT NULL,
    script_hashes text[] NOT NULL,
    size_bytes integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (surface_id, version)
);
