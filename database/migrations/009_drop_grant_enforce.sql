-- Grants are always enforced (owner decision 2026-12-19): the audit-mode flag has no remaining purpose.
ALTER TABLE hub.worker_grant_sets DROP COLUMN enforce;
