ALTER TABLE follow_me_profiles ADD COLUMN remote_id TEXT REFERENCES remotes (id) ON DELETE SET NULL;

UPDATE follow_me_profiles
SET remote_id = (
    SELECT remotes.id
    FROM remotes
    WHERE remotes.device_id = follow_me_profiles.device_id
      AND follow_me_profiles.name = 'Segui ' || remotes.name
)
WHERE remote_id IS NULL
  AND (
      SELECT COUNT(*)
      FROM remotes
      WHERE remotes.device_id = follow_me_profiles.device_id
        AND follow_me_profiles.name = 'Segui ' || remotes.name
  ) = 1;

UPDATE follow_me_profiles
SET remote_id = (
    SELECT remotes.id FROM remotes WHERE remotes.device_id = follow_me_profiles.device_id
)
WHERE remote_id IS NULL
  AND (SELECT COUNT(*) FROM remotes WHERE remotes.device_id = follow_me_profiles.device_id) = 1
  AND (
      SELECT sensor_id FROM remotes WHERE remotes.device_id = follow_me_profiles.device_id
  ) IS NOT NULL;
