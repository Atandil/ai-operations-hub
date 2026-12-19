-- Least-privilege grants for the coordinator's runtime role. Run by deploy/init.php as the database
-- administrator after migrations; idempotent (revokes, then grants). The runtime role is not a superuser,
-- owns nothing and cannot DELETE or change the schema.
BEGIN;
REVOKE ALL ON ALL TABLES IN SCHEMA hub FROM hub_runtime;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA hub FROM hub_runtime;
REVOKE ALL ON SCHEMA public FROM hub_runtime;
GRANT USAGE ON SCHEMA hub TO hub_runtime;

-- task register and reports
GRANT SELECT ON hub.tasks, hub.task_attempts, hub.agent_providers, hub.reports,
    hub.projects, hub.project_groups, hub.task_references TO hub_runtime;
GRANT INSERT ON hub.tasks, hub.task_attempts, hub.reports TO hub_runtime;
GRANT UPDATE (status, next_action, waiting_reason, closed_at) ON hub.tasks TO hub_runtime;
GRANT USAGE ON SEQUENCE hub.tasks_id_seq, hub.task_attempts_id_seq TO hub_runtime;

-- worker protocol (migration 006)
GRANT SELECT, INSERT, UPDATE ON hub.workers, hub.worker_provider_status, hub.assignments TO hub_runtime;
GRANT SELECT, INSERT ON hub.assignment_attempts, hub.artifacts, hub.worker_submissions, hub.progress_events TO hub_runtime;
GRANT UPDATE (status, finished_at, exit_code, result_summary, error_summary, submission_key)
    ON hub.task_attempts TO hub_runtime;
GRANT USAGE ON SEQUENCE hub.workers_id_seq, hub.assignments_id_seq, hub.artifacts_id_seq,
    hub.progress_events_id_seq TO hub_runtime;
-- worker capability model (migration 007): the runtime only reads grants; the administrator syncs them from Git
GRANT SELECT ON hub.worker_grant_sets, hub.worker_grants TO hub_runtime;

ALTER ROLE hub_runtime SET statement_timeout = '15s';
COMMIT;
