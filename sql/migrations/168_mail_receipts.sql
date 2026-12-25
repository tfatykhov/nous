-- Delivery and memory checkpoints only. Mail stays in the mailbox.
CREATE TABLE IF NOT EXISTS nous_system.mail_receipts (
    agent_id TEXT NOT NULL,
    account TEXT NOT NULL,
    folder TEXT NOT NULL,
    uidvalidity BIGINT NOT NULL,
    uid BIGINT NOT NULL,
    message_id TEXT NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0 CHECK (tries BETWEEN 0 AND 3),
    fact_id UUID,
    handed_over BOOLEAN NOT NULL DEFAULT FALSE,
    failed BOOLEAN NOT NULL DEFAULT FALSE,
    marked BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (agent_id, account, folder, uidvalidity, uid)
);
