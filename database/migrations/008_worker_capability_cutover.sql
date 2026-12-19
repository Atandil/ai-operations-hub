-- Worker capability model cutover: the effective set is computed from grants + reported facts on demand,
-- so the stored effective list, schema marker and ungranted copy go away.
ALTER TABLE hub.workers DROP COLUMN capabilities, DROP COLUMN ungranted, DROP COLUMN schema_version;
ALTER TABLE hub.workers ALTER COLUMN reported SET DEFAULT '[]', ALTER COLUMN reported SET NOT NULL;
