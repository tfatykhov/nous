-- Older listings have no service annotation until their next refresh.
ALTER TABLE nous_system.mcp_server_tools
    ADD COLUMN IF NOT EXISTS read_only_hint boolean NOT NULL DEFAULT false;
