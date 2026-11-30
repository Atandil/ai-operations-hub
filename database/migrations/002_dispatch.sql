-- AI Dispatcher v0.1: provider identity and manual execution attempts.
-- Additive only; existing Hub tables and rows are untouched.
CREATE TABLE hub.agent_providers (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    key text NOT NULL UNIQUE CHECK (btrim(key) <> ''),
    name text NOT NULL CHECK (btrim(name) <> ''),
    -- v0.1 never bills an API; widening this needs a reviewed migration.
    billing_mode text NOT NULL DEFAULT 'subscription' CHECK (billing_mode = 'subscription'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO hub.agent_providers (key, name) VALUES ('codex', 'Codex CLI'), ('claude', 'Claude Code CLI');

CREATE TABLE hub.task_attempts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES hub.tasks ON DELETE RESTRICT,
    provider_id bigint NOT NULL REFERENCES hub.agent_providers ON DELETE RESTRICT,
    workspace text NOT NULL CHECK (btrim(workspace) <> ''),
    access text NOT NULL CHECK (access IN ('read-only','workspace-write')),
    -- completed = the CLI exited 0 without reporting an error; it is not verification of the work.
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running','completed','failed','unknown')),
    prompt_digest text NOT NULL CHECK (btrim(prompt_digest) <> ''),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    exit_code integer,
    result_summary text,
    error_summary text,
    log_path text,
    CHECK ((status = 'running') = (finished_at IS NULL)),
    CHECK (status <> 'completed' OR exit_code = 0)
);
CREATE INDEX task_attempts_task_idx ON hub.task_attempts (task_id, id);
-- Database-level backstop for one active agent per working tree.
CREATE UNIQUE INDEX task_attempts_running_idx ON hub.task_attempts (workspace) WHERE status = 'running';
