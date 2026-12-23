-- F127: immutable copies of outgoing files. The chat keeps its part after eviction.
-- No reader grant. To roll back, remove this table, its migration record and the chat-files volume.
CREATE TABLE IF NOT EXISTS heart.chat_files (
    id          UUID PRIMARY KEY,
    agent_id    TEXT NOT NULL,
    message_id  BIGINT NOT NULL REFERENCES heart.chat_messages(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    media_type  TEXT NOT NULL,
    size        BIGINT NOT NULL,
    sha256      TEXT NOT NULL,
    width       INTEGER,
    height      INTEGER,
    caption     TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_chat_files_agent ON heart.chat_files (agent_id, created_at);
CREATE INDEX IF NOT EXISTS idx_chat_files_message ON heart.chat_files (message_id);
