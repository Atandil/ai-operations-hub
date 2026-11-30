-- Additive foundation. Existing Hub IDs, tables and migration checksums survive.
ALTER TABLE hub.task_attempts ADD CONSTRAINT task_attempts_task_id_id_unique UNIQUE (task_id, id);

CREATE TABLE hub.progress_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_key text NOT NULL UNIQUE CHECK (btrim(event_key) <> ''),
    task_id bigint NOT NULL REFERENCES hub.tasks ON DELETE RESTRICT,
    attempt_id bigint,
    kind text NOT NULL CHECK (btrim(kind) <> ''),
    message text NOT NULL CHECK (length(message) BETWEEN 1 AND 4000),
    occurred_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (task_id, attempt_id) REFERENCES hub.task_attempts (task_id, id) ON DELETE RESTRICT
);
CREATE INDEX progress_events_task_idx ON hub.progress_events (task_id, id);
CREATE INDEX progress_events_attempt_idx ON hub.progress_events (task_id, attempt_id);

-- Preserve the local hub-report-contract-v1 envelope and canonical payload digest.
-- Full private report is distinct from the sanitized GitHub discovery projection.
CREATE TABLE hub.reports (
    report_id text PRIMARY KEY,
    task_id bigint NOT NULL,
    attempt_id bigint NOT NULL,
    payload_sha256 text NOT NULL CHECK (payload_sha256 ~ '^[a-f0-9]{64}$'),
    report jsonb NOT NULL CHECK (jsonb_typeof(report) = 'object'),
    stored_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (task_id, attempt_id),
    FOREIGN KEY (task_id, attempt_id) REFERENCES hub.task_attempts (task_id, id) ON DELETE RESTRICT,
    CHECK (report_id = 'HUB-T' || task_id::text || '-A' || attempt_id::text),
    CHECK (report ?& ARRAY['schema_version','task_id','attempt_id','status','worker','provenance',
        'started_at','finished_at','reported_at','summary','artifacts','errors','verification',
        'acceptance','data_classification']),
    CHECK (report->>'schema_version' = '1'),
    CHECK (report->>'task_id' = task_id::text AND report->>'attempt_id' = attempt_id::text),
    CHECK (report->>'status' IN ('completed','failed','unknown'))
);

CREATE FUNCTION hub.reject_evidence_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Evidence is append-only';
END;
$$;
CREATE TRIGGER immutable_report BEFORE UPDATE OR DELETE ON hub.reports
    FOR EACH ROW EXECUTE FUNCTION hub.reject_evidence_change();
CREATE TRIGGER immutable_progress BEFORE UPDATE OR DELETE ON hub.progress_events
    FOR EACH ROW EXECUTE FUNCTION hub.reject_evidence_change();
CREATE FUNCTION hub.check_report_provenance() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE execution record;
BEGIN
    SELECT a.*, p.key AS provider INTO execution FROM hub.task_attempts a
        JOIN hub.agent_providers p ON p.id=a.provider_id
        WHERE a.task_id=NEW.task_id AND a.id=NEW.attempt_id;
    IF NOT FOUND OR execution.status IS DISTINCT FROM NEW.report->>'status'
        OR execution.provider IS DISTINCT FROM NEW.report->'worker'->>'provider'
        OR execution.prompt_digest IS DISTINCT FROM NEW.report->'provenance'->>'prompt_sha256'
        OR execution.started_at IS DISTINCT FROM (NEW.report->>'started_at')::timestamptz
        OR execution.finished_at IS DISTINCT FROM (NEW.report->>'finished_at')::timestamptz THEN
        RAISE EXCEPTION 'Report contradicts execution provenance';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER report_provenance BEFORE INSERT ON hub.reports
    FOR EACH ROW EXECUTE FUNCTION hub.check_report_provenance();
