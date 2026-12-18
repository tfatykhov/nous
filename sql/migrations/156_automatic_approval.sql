-- Distinguish an automatic approval from an owner tap or a timeout.
ALTER TABLE nous_system.dag_nodes
    DROP CONSTRAINT IF EXISTS chk_dag_node_answer_source,
    ADD CONSTRAINT chk_dag_node_answer_source
        CHECK (answer_source IN ('companion', 'deadline', 'automatic'));
