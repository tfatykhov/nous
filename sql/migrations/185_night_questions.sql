-- The reservation survives a failed model call and deletion of the selected fact.
CREATE TABLE IF NOT EXISTS heart.night_questions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id text NOT NULL,
    local_day date NOT NULL,
    candidates jsonb NOT NULL,
    mode text NOT NULL CHECK (mode IN ('shadow','on')),
    outcome text NOT NULL DEFAULT 'failed' CHECK (outcome IN ('failed','none','asked')),
    link_id uuid,
    dependent_id uuid REFERENCES heart.facts(id) ON DELETE SET NULL,
    dependent_hash bytea,
    news_id uuid,
    news_hash bytea,
    changed_id uuid,
    changed_hash bytea,
    question text CHECK (length(question) <= 300),
    state text CHECK (state IN ('open','answered','skipped','closed')),
    result text CHECK (result IN ('same','changed','unclear')),
    replacement_id uuid,
    surface_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    shown_at timestamptz,
    closed_at timestamptz,
    UNIQUE (agent_id,local_day)
);
CREATE UNIQUE INDEX IF NOT EXISTS night_questions_open ON heart.night_questions(agent_id) WHERE state='open';
CREATE INDEX IF NOT EXISTS night_questions_note ON heart.night_questions(dependent_id);

CREATE OR REPLACE FUNCTION heart.scrub_night_question() RETURNS trigger LANGUAGE plpgsql AS '
BEGIN
    NEW.link_id := NULL;
    NEW.dependent_hash := NULL;
    NEW.news_id := NULL;
    NEW.news_hash := NULL;
    NEW.changed_id := NULL;
    NEW.changed_hash := NULL;
    NEW.question := NULL;
    NEW.state := NULL;
    NEW.result := NULL;
    NEW.replacement_id := NULL;
    NEW.closed_at := now();
    RETURN NEW;
END;
';
DROP TRIGGER IF EXISTS scrub_night_question ON heart.night_questions;
CREATE TRIGGER scrub_night_question BEFORE UPDATE OF dependent_id ON heart.night_questions
    FOR EACH ROW WHEN (OLD.dependent_id IS NOT NULL AND NEW.dependent_id IS NULL)
    EXECUTE FUNCTION heart.scrub_night_question();
