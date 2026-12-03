-- A relative temperature step: "up one degree" must move from where the air conditioner
-- is now, not jump to the temperature that happened to be on the learned button.
CREATE TABLE routine_steps_new (
    id TEXT PRIMARY KEY,
    trigger_id TEXT NOT NULL REFERENCES routine_triggers (id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    type TEXT NOT NULL CHECK (
        type IN (
            'send_code',
            'send_code_name',
            'climate_temp',
            'climate_step',
            'wait',
            'follow_me_enable',
            'follow_me_disable'
        )
    ),
    params TEXT NOT NULL,
    UNIQUE (trigger_id, position)
);

INSERT INTO routine_steps_new (id, trigger_id, position, type, params)
SELECT id, trigger_id, position, type, params FROM routine_steps;

DROP TABLE routine_steps;

ALTER TABLE routine_steps_new RENAME TO routine_steps;
