-- Named file operations reviewed by the owner of a connected service.
ALTER TABLE nous_system.mcp_servers
    ADD COLUMN IF NOT EXISTS file_operations JSONB NOT NULL DEFAULT '[]'::jsonb
    CONSTRAINT mcp_servers_file_operations_check
    CHECK (jsonb_typeof(file_operations) = 'array' AND jsonb_array_length(file_operations) <= 16);
