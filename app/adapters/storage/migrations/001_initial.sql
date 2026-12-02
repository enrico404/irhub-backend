CREATE TABLE devices (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    ip TEXT NOT NULL,
    mac TEXT NOT NULL,
    model TEXT NOT NULL CHECK (model IN ('rm3_mini', 'rm4_mini', 'unknown')),
    devtype INTEGER NOT NULL,
    auth_state TEXT NOT NULL CHECK (auth_state IN ('unknown', 'authenticated', 'locked', 'failed')),
    last_seen_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE remotes (
    id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices (id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    icon TEXT NOT NULL,
    sort_order INTEGER NOT NULL
);

CREATE TABLE codes (
    id TEXT PRIMARY KEY,
    remote_id TEXT NOT NULL REFERENCES remotes (id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    frame_hex TEXT NOT NULL,
    pulses_us TEXT NOT NULL,
    label TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE routines (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    timezone TEXT NOT NULL,
    missed_policy TEXT NOT NULL CHECK (missed_policy IN ('skip', 'recover')),
    recover_within_minutes INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE routine_triggers (
    id TEXT PRIMARY KEY,
    routine_id TEXT NOT NULL REFERENCES routines (id) ON DELETE CASCADE,
    type TEXT NOT NULL CHECK (type IN ('time')),
    weekdays TEXT NOT NULL,
    hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
    minute INTEGER NOT NULL CHECK (minute BETWEEN 0 AND 59)
);

CREATE TABLE routine_steps (
    id TEXT PRIMARY KEY,
    routine_id TEXT NOT NULL REFERENCES routines (id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    type TEXT NOT NULL CHECK (
        type IN ('send_code', 'wait', 'follow_me_enable', 'follow_me_disable')
    ),
    params TEXT NOT NULL,
    UNIQUE (routine_id, position)
);

CREATE TABLE routine_runs (
    id TEXT PRIMARY KEY,
    routine_id TEXT NOT NULL REFERENCES routines (id) ON DELETE CASCADE,
    started_at TEXT NOT NULL,
    outcome TEXT NOT NULL,
    error_detail TEXT
);

CREATE TABLE sensors (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    adapter_type TEXT NOT NULL,
    config TEXT NOT NULL
);

CREATE TABLE sensor_readings (
    id TEXT PRIMARY KEY,
    sensor_id TEXT NOT NULL REFERENCES sensors (id) ON DELETE CASCADE,
    temperature REAL NOT NULL,
    humidity REAL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX sensor_readings_sensor_time ON sensor_readings (sensor_id, recorded_at);

CREATE TABLE codecs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('lookup_table', 'protocol')),
    config TEXT NOT NULL
);

CREATE TABLE follow_me_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    device_id TEXT NOT NULL REFERENCES devices (id) ON DELETE CASCADE,
    sensor_id TEXT NOT NULL REFERENCES sensors (id),
    codec_id TEXT NOT NULL REFERENCES codecs (id),
    interval_seconds INTEGER NOT NULL,
    stale_after_seconds INTEGER NOT NULL,
    temp_min REAL NOT NULL,
    temp_max REAL NOT NULL,
    activation_code_id TEXT REFERENCES codes (id),
    mode TEXT NOT NULL CHECK (mode IN ('live', 'dry_run')),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
);

CREATE TABLE event_log (
    id TEXT PRIMARY KEY,
    logged_at TEXT NOT NULL,
    level TEXT NOT NULL,
    category TEXT NOT NULL,
    message TEXT NOT NULL,
    data TEXT NOT NULL
);

CREATE INDEX event_log_time ON event_log (logged_at);
