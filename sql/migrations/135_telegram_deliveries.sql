-- One logical delivery per goal. An unknown attempt owns the goal until reconciled.
CREATE TABLE IF NOT EXISTS brain.telegram_deliveries (
    goal_id uuid PRIMARY KEY REFERENCES brain.goals(id),
    agent_id text NOT NULL,
    step_id text NOT NULL,
    path text NOT NULL,
    producer_root_id uuid NOT NULL,
    chat_id text NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    attempt_id uuid NOT NULL,
    state text NOT NULL CONSTRAINT telegram_delivery_state CHECK (state IN ('unknown', 'refused', 'sent')),
    message_id bigint,
    sent_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT telegram_delivery_ack CHECK (
        (state = 'sent' AND message_id IS NOT NULL AND message_id > 0 AND sent_at IS NOT NULL)
        OR (state <> 'sent' AND message_id IS NULL AND sent_at IS NULL)
    )
);
