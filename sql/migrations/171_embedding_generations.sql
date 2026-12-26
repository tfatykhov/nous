-- One switch per agent across all six tables. Column additions are nullable and
-- metadata only. Build the new HNSW indexes sequentially, concurrently, during rebuild.
CREATE TABLE IF NOT EXISTS nous_system.embedding_state (
    agent_id text PRIMARY KEY,
    generation bigint NOT NULL DEFAULT 0,
    active jsonb,
    pending jsonb,
    previous jsonb,
    started_at timestamptz,
    switched_at timestamptz,
    thresholds jsonb,
    failure text
);

-- A write and a switch must agree even across processes. Protect old maintenance
-- clients that still try to put a first-generation vector in the original column.
CREATE OR REPLACE FUNCTION nous_system.check_embedding_write() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS '
DECLARE
    live bigint;
    changing boolean;
    first_changed boolean;
    second_changed boolean;
BEGIN
    IF TG_OP = ''UPDATE'' AND NEW.agent_id IS DISTINCT FROM OLD.agent_id THEN
        RAISE EXCEPTION ''Cannot transfer embedding ownership'';
    END IF;
    SELECT generation, (pending IS NOT NULL OR previous IS NOT NULL) INTO live, changing
      FROM nous_system.embedding_state WHERE agent_id = NEW.agent_id FOR SHARE;
    IF NOT FOUND THEN
        INSERT INTO nous_system.embedding_state(agent_id) VALUES(NEW.agent_id) ON CONFLICT DO NOTHING;
        SELECT generation, (pending IS NOT NULL OR previous IS NOT NULL) INTO live, changing
          FROM nous_system.embedding_state WHERE agent_id = NEW.agent_id FOR SHARE;
    END IF;
    IF TG_ARGV[0] = ''source'' THEN
        -- This stamp also certifies that the retained vector still matches
        -- the source after a switch. An edit invalidates both uses.
        NEW.embedding_built := NULL;
        -- A text-only edit must not leave a stale live vector that the next
        -- switch could certify as reusable on a later return.
        IF changing THEN
            IF live % 2 = 0 AND NEW.embedding IS NOT DISTINCT FROM OLD.embedding THEN
                NEW.embedding := NULL;
            ELSIF live % 2 = 1 AND NEW.embedding_b IS NOT DISTINCT FROM OLD.embedding_b THEN
                NEW.embedding_b := NULL;
            END IF;
        END IF;
        RETURN NEW;
    END IF;
    first_changed := NEW.embedding IS NOT NULL AND (TG_OP = ''INSERT'' OR NEW.embedding IS DISTINCT FROM OLD.embedding);
    second_changed := NEW.embedding_b IS NOT NULL AND (TG_OP = ''INSERT'' OR NEW.embedding_b IS DISTINCT FROM OLD.embedding_b);
    IF first_changed OR second_changed THEN
        IF first_changed AND second_changed THEN RAISE EXCEPTION ''Only one embedding generation per write''; END IF;
        IF live = 0 AND first_changed THEN RETURN NEW; END IF;
        IF current_setting(''nous.embedding_write'', true) IS DISTINCT FROM
           concat(NEW.agent_id, ''/'', live, ''/'', CASE WHEN second_changed THEN ''embedding_b'' ELSE ''embedding'' END)
        THEN RAISE EXCEPTION ''Embedding generation changed''; END IF;
    END IF;
    RETURN NEW;
END ';

DO '
DECLARE item record;
BEGIN
    FOR item IN SELECT * FROM (VALUES
        (''brain.decisions'', ''description, context, pattern''),
        (''heart.episodes'', ''title, summary, outcome, lessons_learned''),
        (''heart.episode_chunks'', ''content''),
        (''heart.facts'', ''content''),
        (''heart.procedures'', ''name, description, core_patterns, goals, core_tools, core_concepts, implementation_notes''),
        (''heart.censors'', ''trigger_pattern, reason, action_instruction'')
    ) AS sources(rel, fields)
    LOOP
        EXECUTE format(''ALTER TABLE %s ADD COLUMN IF NOT EXISTS embedding_b vector(1536),
                        ADD COLUMN IF NOT EXISTS embedding_built bigint'', item.rel);
        EXECUTE format(''CREATE OR REPLACE TRIGGER check_embedding_write
            BEFORE INSERT OR UPDATE OF agent_id, embedding, embedding_b ON %s
            FOR EACH ROW EXECUTE FUNCTION nous_system.check_embedding_write(''''vector'''')'', item.rel);
        EXECUTE format(''CREATE OR REPLACE TRIGGER invalidate_embedding_build
            BEFORE UPDATE OF %s ON %s
            FOR EACH ROW WHEN (ROW(OLD.%s) IS DISTINCT FROM ROW(NEW.%s))
            EXECUTE FUNCTION nous_system.check_embedding_write(''''source'''')'', item.fields, item.rel,
            replace(item.fields, '', '', '', OLD.''), replace(item.fields, '', '', '', NEW.''));
    END LOOP;
END ';
