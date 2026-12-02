CREATE TABLE scheduler_slots (
    routine_id TEXT NOT NULL REFERENCES routines (id) ON DELETE CASCADE,
    trigger_id TEXT NOT NULL REFERENCES routine_triggers (id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failed', 'skipped')),
    PRIMARY KEY (routine_id, trigger_id, local_date)
);
