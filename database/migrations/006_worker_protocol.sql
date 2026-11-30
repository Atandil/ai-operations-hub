-- worker protocol: PROPOSED, NOT APPLIED.
-- Lives outside database/migrations/ so neither `python -m aihub migrate` nor api/bin/migrate.php
-- applies it. Promote it to database/migrations/006_worker_protocol.sql only as part of
-- an approved Coordinator deployment. Requires 001-005. Additive only: no existing table,
-- row, constraint or migration checksum changes.

-- Workers are identified by their credential (config worker_tokens), never by a
-- self-declared name. Capabilities are free-form labels matched against assignment
-- requirements, e.g. "repo:ai-ops-hub", "os:linux", "local-model".
CREATE TABLE hub.workers (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    worker_key text NOT NULL UNIQUE CHECK (worker_key ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    capabilities jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(capabilities) = 'array'),
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_seen_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Latest provider availability per worker. Stale rows are treated as unknown
-- by the coordinator; reset_at is stored only when the worker actually knows it.
CREATE TABLE hub.worker_provider_status (
    worker_id bigint NOT NULL REFERENCES hub.workers ON DELETE RESTRICT,
    provider_id bigint NOT NULL REFERENCES hub.agent_providers ON DELETE RESTRICT,
    state text NOT NULL CHECK (state IN ('available','low_quota','rate_limited','auth_required','unknown')),
    evidence text NOT NULL CHECK (evidence IN ('observed','estimated','unknown')),
    source text NOT NULL CHECK (length(source) BETWEEN 1 AND 200),
    observed_at timestamptz NOT NULL,
    reset_at timestamptz,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (worker_id, provider_id)
);

-- One assignment = one Ready authorization: request_key is the identity of the
-- intentional Ready transition and the brief is its immutable scope snapshot. It
-- launches at most one attempt. Waiting before launch (not_before, provider quota,
-- missing login) keeps it unspent; an attempt record is kept for a run that
-- was claimed but never launched. Another attempt after a launch needs a new
-- assignment linked via previous_assignment_id. Execution never closes the task.
CREATE TABLE hub.assignments (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_key text NOT NULL UNIQUE CHECK (btrim(request_key) <> '' AND length(request_key) <= 200),
    previous_assignment_id bigint REFERENCES hub.assignments ON DELETE RESTRICT,
    not_before timestamptz,
    task_id bigint NOT NULL REFERENCES hub.tasks ON DELETE RESTRICT,
    brief text NOT NULL CHECK (length(brief) BETWEEN 1 AND 32000),
    brief_sha256 text NOT NULL CHECK (brief_sha256 ~ '^[a-f0-9]{64}$'),
    -- Allowed providers in preference order; no implicit or paid fallback.
    providers jsonb NOT NULL CHECK (jsonb_typeof(providers) = 'array'
        AND jsonb_array_length(providers) BETWEEN 1 AND 5),
    requirements jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(requirements) = 'array'),
    access text NOT NULL DEFAULT 'read-only' CHECK (access IN ('read-only','workspace-write')),
    timeout_seconds integer NOT NULL DEFAULT 900 CHECK (timeout_seconds BETWEEN 60 AND 86400),
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued','deferred','leased','unknown','completed','failed','cancelled')),
    state_reason text CHECK (state_reason IS NULL OR length(state_reason) <= 1000),
    recheck_after timestamptz,
    cancel_requested boolean NOT NULL DEFAULT false,
    worker_id bigint REFERENCES hub.workers ON DELETE RESTRICT,
    attempt_id bigint,
    claim_request_id text CHECK (claim_request_id IS NULL OR length(claim_request_id) <= 100),
    fencing_token text CHECK (fencing_token IS NULL OR fencing_token ~ '^[a-f0-9]{48}$'),
    lease_expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (task_id, attempt_id) REFERENCES hub.task_attempts (task_id, id) ON DELETE RESTRICT,
    CHECK (state <> 'leased' OR (lease_expires_at IS NOT NULL AND fencing_token IS NOT NULL
        AND attempt_id IS NOT NULL AND worker_id IS NOT NULL))
);
CREATE INDEX assignments_claimable_idx ON hub.assignments (id) WHERE state IN ('queued','deferred');
CREATE INDEX assignments_task_idx ON hub.assignments (task_id, id);

-- Complete execution history: every attempt ever claimed for an assignment.
CREATE TABLE hub.assignment_attempts (
    attempt_id bigint PRIMARY KEY,
    assignment_id bigint NOT NULL REFERENCES hub.assignments ON DELETE RESTRICT,
    task_id bigint NOT NULL,
    worker_id bigint NOT NULL REFERENCES hub.workers ON DELETE RESTRICT,
    claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (task_id, attempt_id) REFERENCES hub.task_attempts (task_id, id) ON DELETE RESTRICT
);
CREATE INDEX assignment_attempts_assignment_idx ON hub.assignment_attempts (assignment_id, attempt_id);

-- Complete, immutable result bytes (full report, logs). Reports reference these by
-- digest so a truncated summary never replaces the full result.
CREATE TABLE hub.artifacts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id bigint NOT NULL,
    attempt_id bigint NOT NULL,
    name text NOT NULL CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$'),
    media_type text NOT NULL CHECK (media_type ~ '^[a-z]+/[A-Za-z0-9.+-]{1,80}$'),
    sha256 text NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    bytes integer NOT NULL CHECK (bytes BETWEEN 0 AND 4194304),
    content bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (attempt_id, name),
    CHECK (octet_length(content) = bytes),
    FOREIGN KEY (task_id, attempt_id) REFERENCES hub.task_attempts (task_id, id) ON DELETE RESTRICT
);
CREATE TRIGGER immutable_artifact BEFORE UPDATE OR DELETE ON hub.artifacts
    FOR EACH ROW EXECUTE FUNCTION hub.reject_evidence_change();

-- Idempotent completion: one submission key per final report; identical replay
-- returns the stored response, a different body conflicts.
CREATE TABLE hub.worker_submissions (
    submission_key text PRIMARY KEY CHECK (btrim(submission_key) <> '' AND length(submission_key) <= 200),
    attempt_id bigint NOT NULL UNIQUE,
    body_sha256 text NOT NULL CHECK (body_sha256 ~ '^[a-f0-9]{64}$'),
    report_id text NOT NULL REFERENCES hub.reports ON DELETE RESTRICT,
    assignment_state text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER immutable_submission BEFORE UPDATE OR DELETE ON hub.worker_submissions
    FOR EACH ROW EXECUTE FUNCTION hub.reject_evidence_change();
