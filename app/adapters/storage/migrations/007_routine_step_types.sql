CREATE TABLE routine_steps_new (
    id TEXT PRIMARY KEY,
    routine_id TEXT NOT NULL REFERENCES routines (id) ON DELETE CASCADE,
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
    UNIQUE (routine_id, position)
);

INSERT INTO routine_steps_new (id, routine_id, position, type, params)
SELECT id, routine_id, position, type, params FROM routine_steps;

DROP TABLE routine_steps;

ALTER TABLE routine_steps_new RENAME TO routine_steps;
