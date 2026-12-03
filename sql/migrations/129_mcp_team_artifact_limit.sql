-- An owner can allow team artifact requests on each service up to this wire size in bytes.
-- New and existing services start with transfers disabled.
ALTER TABLE nous_system.mcp_servers
    ADD COLUMN IF NOT EXISTS team_artifact_max_bytes INTEGER NOT NULL DEFAULT 0
    CONSTRAINT mcp_servers_team_artifact_limit CHECK (team_artifact_max_bytes BETWEEN 0 AND 16777216);
