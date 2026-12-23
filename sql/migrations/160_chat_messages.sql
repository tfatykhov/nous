-- 160: the owner's chat with Nous, shared by Telegram and the companion app (F127, heart.chat_messages)
--
-- One row per message, in the order it was accepted (id). role: user (what the owner wrote), assistant (Nous's reply,
-- reply_to names the user row), new (the owner started a new chat here) and result (a background result). session_id is
-- the session the turn ran in; the newest recent row says which session the next message joins. status: a reply is
-- running until it is done, stopped (by the owner), failed or interrupted; every other row is done. A running row that
-- the process does not know is shown as interrupted, and nothing runs it again. client_key makes a repeated send, or a
-- repeated copy of a result, one row. parts is what the message says, in reading order: {"type": "text", "text"} or
-- {"type": "surface", "surface_id", "title", "kind"} for a card or app the reply made, whose content stays in
-- nous_system.a2ui_surfaces. The role result is allowed and not written yet. status deleted hides a row: so far only a
-- repeated "new chat", kept for its client_key.
--
-- New rows only while companion_chat_enabled is on, and only for the owner's own private chat (nous/api/owner_chat.py).
-- A reply that is running when it is switched off is still finished and kept.
-- Rows older than 365 days are deleted by a daily sweep, also while it is off. No grant: the agent's db_query
-- reader cannot read it. Every statement is IF NOT EXISTS, so the file applies twice.
--
-- Rollback: roll back the application (an older one never reads the table), then DROP TABLE heart.chat_messages and
-- delete version 160 from schema_migrations.

CREATE TABLE IF NOT EXISTS heart.chat_messages (
    id         BIGSERIAL   PRIMARY KEY,
    agent_id   TEXT        NOT NULL,
    role       TEXT        NOT NULL CHECK (role IN ('user', 'assistant', 'new', 'result')),
    origin     TEXT        NOT NULL,
    status     TEXT        NOT NULL DEFAULT 'done'
               CHECK (status IN ('running', 'done', 'stopped', 'failed', 'interrupted', 'deleted')),
    session_id TEXT,
    reply_to   BIGINT,
    client_key TEXT,
    parts      JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(parts) = 'array'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (agent_id, client_key)
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_agent ON heart.chat_messages (agent_id, id);
