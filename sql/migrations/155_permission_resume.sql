-- All links are server-validated. Old approvals and queued workers remain unlinked.
ALTER TABLE brain.intention_proposals
    ADD COLUMN IF NOT EXISTS repeat_of uuid,
    ADD COLUMN IF NOT EXISTS blocked_subtask_id uuid;

CREATE UNIQUE INDEX IF NOT EXISTS one_published_request_per_blocker
    ON brain.intention_proposals (agent_id, blocked_subtask_id)
    WHERE blocked_subtask_id IS NOT NULL AND arrival_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS one_resume_per_proposal
    ON heart.subtasks (agent_id, (metadata->>'resume_proposal_id'))
    WHERE metadata->>'resume_proposal_id' IS NOT NULL;

ALTER TABLE nous_system.dag_nodes ADD COLUMN IF NOT EXISTS resume_proposal_id uuid;
