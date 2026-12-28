-- A replaced sign-in must never inherit automatic access to a different mailbox.
ALTER TABLE nous_system.mcp_server_secrets ADD COLUMN IF NOT EXISTS gmail_check jsonb;
