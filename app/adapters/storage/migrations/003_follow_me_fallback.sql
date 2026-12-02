ALTER TABLE follow_me_profiles ADD COLUMN fallback_code_id TEXT REFERENCES codes (id);
