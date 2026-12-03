-- Actions belong to a single time, so the beginning and the end of a routine can
-- send different commands. Every time of an existing routine keeps a copy of the
-- steps it shares today, so a saved routine goes on doing exactly what it did.
CREATE TABLE routine_steps_new (
    id TEXT PRIMARY KEY,
    trigger_id TEXT NOT NULL REFERENCES routine_triggers (id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    type TEXT NOT NULL CHECK (
        type IN (
            'send_code',
            'send_code_name',
            'climate_temp',
            'wait',
            'follow_me_enable',
            'follow_me_disable'
        )
    ),
    params TEXT NOT NULL,
    UNIQUE (trigger_id, position)
);

INSERT INTO routine_steps_new (id, trigger_id, position, type, params)
SELECT step.id || ':' || trigger.id, trigger.id, step.position, step.type, step.params
FROM routine_steps AS step
JOIN routine_triggers AS trigger ON trigger.routine_id = step.routine_id;

DROP TABLE routine_steps;

ALTER TABLE routine_steps_new RENAME TO routine_steps;
