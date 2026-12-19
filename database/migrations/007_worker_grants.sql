-- Worker capability model. Additive only; existing columns and rows are unchanged.
-- Grants: what a worker is ALLOWED to do. Owner-declared in Git (config/worker-grants.json) and synced
-- idempotently by api/bin/sync-worker-grants.php; the register/claim path only reads these tables.
-- A worker without a set row holds no grants: it reports facts only.
-- enforce=false is audit mode: reported but ungranted labels stay effective and are listed as `ungranted`.
CREATE TABLE hub.worker_grant_sets (
    worker_key text PRIMARY KEY CHECK (worker_key ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    enforce boolean NOT NULL DEFAULT true,
    synced_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE hub.worker_grants (
    worker_key text NOT NULL REFERENCES hub.worker_grant_sets ON DELETE CASCADE,
    label text NOT NULL CHECK (label ~ '^[a-z0-9][a-z0-9:._-]{0,79}$'),
    PRIMARY KEY (worker_key, label)
);
-- Facts and health are reported by the worker; capabilities stays the effective set computed at registration.
ALTER TABLE hub.workers
    ADD COLUMN reported jsonb CHECK (reported IS NULL OR jsonb_typeof(reported) = 'array'),
    ADD COLUMN denied jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(denied) = 'array'),
    ADD COLUMN ungranted jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(ungranted) = 'array'),
    ADD COLUMN schema_version smallint NOT NULL DEFAULT 1,
    ADD COLUMN health jsonb CHECK (health IS NULL OR jsonb_typeof(health) = 'object');
