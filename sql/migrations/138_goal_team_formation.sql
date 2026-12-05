-- NULL covers existing goals and goals for which the owner selected a fixed mode.
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS team_formation text
    CONSTRAINT chk_goals_team_formation CHECK (
        (team_formation IN ('eligible', 'requested') AND NOT team)
        OR (team_formation = 'formed' AND team)
    );
