-- Observation only. Tool logs have their own switch and retention.
CREATE TABLE IF NOT EXISTS nous_system.action_checks (
    id BIGSERIAL PRIMARY KEY,
    agent_id TEXT NOT NULL,
    checked_at TIMESTAMPTZ NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('email','deletion')),
    verdict TEXT NOT NULL CHECK (verdict IN ('allow','stop','cannot_tell','check_failed')),
    reason TEXT NOT NULL CHECK (reason IN (
        'owner','recipient_list','approved','recipient','changed','duplicate','commitment_closed',
        'schedule_closed','goal_closed','source_unknown','approval_unknown','files_unknown','tool_grant',
        'temp_folder','system_temp','job_folder','outside','protected_folder','wide_pattern','link_outside',
        'dynamic_target','remote_target','script','timeout','error'
    )),
    work_kind TEXT NOT NULL CHECK (work_kind IN (
        'conversation','subtask','workflow_step','intention','heartbeat','background_check','scheduled',
        'team_member','approved_action'
    )),
    outcome TEXT NOT NULL CHECK (outcome IN ('ran','error','unknown')),
    duration_ms INTEGER NOT NULL CHECK (duration_ms >= 0),
    tool_call_id UUID
);
CREATE INDEX IF NOT EXISTS action_checks_time ON nous_system.action_checks (agent_id,checked_at);
