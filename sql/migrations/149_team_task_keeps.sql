-- 149: where each file a team task kept came from (F126 PR 1, brain.team_task_keeps)
--
-- One row for each try of a task: run_id is the task's run and attempt the task's lost_runs when the run started, so
-- a run a restart cut off and its rerun are two rows, and so are a failed task's run and the run the coordinator gave
-- it again. files lists what the try kept, in order, each as an object: source, the path in the goal's sandbox folder
-- it was kept from (relative to /work/<goal>/files, null when it could not be read), kept_as, the kept file's path in
-- the workspace, size in bytes and sha256 of the bytes kept. An exact repeat of an object is not added again. A file
-- the end of the run found kept already (the same name and bytes) is listed with the earlier kept_as. sealed_at is
-- set when the try's final collection of its outputs ended with every file it kept recorded and every file it named
-- kept: after it, nothing is added. partial marks a try of which a keep was not recorded, or a named file not kept:
-- such a try is never sealed. A team's member is shown a row only when it is sealed, its run is the task's run now,
-- its attempt the task's lost_runs now and that run completed: a rerun never inherits a file only an earlier try
-- kept. Other rows stay as history. No row is ever deleted.
--
-- Writer and reader: the app only (nous/api/box_tools.py writes, nous/goals/team_work.py reads). A member's text never
-- reaches the task id, the run or the attempt: the INSERT reads them from brain.team_tasks, and writes only while
-- they are still those the run started with. No grant, and scripts/ops/db_roles.sql is not touched, so the agent's
-- db_query reader cannot read it. Created by the application role through the migrator. Every statement is IF NOT
-- EXISTS, so the file applies twice.
--
-- Rollback: roll back the application (an older one never reads the table), then DROP TABLE brain.team_task_keeps and
-- delete version 149 from schema_migrations.

CREATE TABLE IF NOT EXISTS brain.team_task_keeps (
    agent_id   TEXT        NOT NULL,
    task_id    UUID        NOT NULL REFERENCES brain.team_tasks(id),
    run_id     UUID        NOT NULL,
    attempt    INTEGER     NOT NULL CHECK (attempt >= 0),
    files      JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(files) = 'array'),
    partial    BOOLEAN     NOT NULL DEFAULT false,
    sealed_at  TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (task_id, run_id, attempt),
    CHECK (NOT (partial AND sealed_at IS NOT NULL))
);
