CREATE SCHEMA hub;

CREATE TABLE hub.project_groups (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    key text NOT NULL UNIQUE CHECK (btrim(key) <> ''),
    name text NOT NULL CHECK (btrim(name) <> ''),
    category text NOT NULL CHECK (category IN ('business','client','personal','community')),
    archived_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE hub.projects (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    group_id bigint NOT NULL REFERENCES hub.project_groups ON DELETE RESTRICT,
    key text NOT NULL CHECK (btrim(key) <> ''),
    name text NOT NULL CHECK (btrim(name) <> ''),
    description text,
    archived_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (group_id, key)
);
CREATE TABLE hub.tasks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    capture_key text NOT NULL UNIQUE CHECK (btrim(capture_key) <> ''),
    project_id bigint NOT NULL REFERENCES hub.projects ON DELETE RESTRICT,
    title text NOT NULL CHECK (btrim(title) <> ''),
    description text,
    authority text NOT NULL DEFAULT 'hub' CHECK (authority IN ('hub','external')),
    status text NOT NULL DEFAULT 'inbox' CHECK (status IN ('inbox','ready','in_progress','waiting','done','cancelled')),
    priority text NOT NULL DEFAULT 'p2' CHECK (priority IN ('p0','p1','p2','p3')),
    horizon text NOT NULL DEFAULT 'later' CHECK (horizon IN ('now','next','later','idea')),
    next_action text,
    waiting_reason text,
    due_on date,
    closed_at timestamptz,
    merged_into_task_id bigint REFERENCES hub.tasks ON DELETE RESTRICT,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (status NOT IN ('ready','in_progress') OR coalesce(btrim(next_action),'') <> ''),
    CHECK (status <> 'waiting' OR coalesce(btrim(waiting_reason),'') <> ''),
    CHECK ((status IN ('done','cancelled')) = (closed_at IS NOT NULL)),
    CHECK (merged_into_task_id <> id)
);
CREATE INDEX tasks_project_idx ON hub.tasks (project_id);
CREATE INDEX tasks_merged_idx ON hub.tasks (merged_into_task_id);
CREATE INDEX tasks_active_idx ON hub.tasks (priority, due_on, id)
    WHERE status NOT IN ('done','cancelled') AND merged_into_task_id IS NULL;
CREATE TABLE hub.source_instances (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    provider text NOT NULL CHECK (btrim(provider) <> ''),
    scope_key text NOT NULL CHECK (btrim(scope_key) <> ''),
    name text NOT NULL CHECK (btrim(name) <> ''),
    last_success_at timestamptz,
    last_error_at timestamptz,
    last_error_summary text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (provider, scope_key)
);
CREATE TABLE hub.task_references (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES hub.tasks ON DELETE RESTRICT,
    source_instance_id bigint NOT NULL REFERENCES hub.source_instances ON DELETE RESTRICT,
    kind text NOT NULL CHECK (kind IN ('task_identity','context')),
    external_id text NOT NULL CHECK (btrim(external_id) <> ''),
    is_authoritative boolean NOT NULL DEFAULT false,
    url text,
    locator text,
    source_status text,
    source_revision text,
    source_updated_at timestamptz,
    last_seen_at timestamptz,
    unavailable_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (NOT is_authoritative OR kind = 'task_identity'),
    UNIQUE (task_id, source_instance_id, kind, external_id)
);
CREATE UNIQUE INDEX references_identity_idx ON hub.task_references (source_instance_id, external_id)
    WHERE kind = 'task_identity';
CREATE UNIQUE INDEX references_authority_idx ON hub.task_references (task_id) WHERE is_authoritative;
CREATE INDEX references_source_idx ON hub.task_references (source_instance_id);
CREATE TABLE hub.daily_selections (
    task_id bigint NOT NULL REFERENCES hub.tasks ON DELETE RESTRICT,
    work_date date NOT NULL,
    rank integer NOT NULL CHECK (rank > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (task_id, work_date),
    UNIQUE (work_date, rank) DEFERRABLE INITIALLY DEFERRED
);

CREATE FUNCTION hub.stamp_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.id <> OLD.id THEN
        RAISE EXCEPTION 'IDs are immutable';
    END IF;
    IF TG_TABLE_NAME = 'tasks' THEN
        IF NEW.capture_key <> OLD.capture_key THEN
            RAISE EXCEPTION 'Capture keys are immutable';
        END IF;
    END IF;
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END;
$$;
CREATE TRIGGER stamp_update BEFORE UPDATE ON hub.project_groups FOR EACH ROW EXECUTE FUNCTION hub.stamp_update();
CREATE TRIGGER stamp_update BEFORE UPDATE ON hub.projects FOR EACH ROW EXECUTE FUNCTION hub.stamp_update();
CREATE TRIGGER stamp_update BEFORE UPDATE ON hub.tasks FOR EACH ROW EXECUTE FUNCTION hub.stamp_update();
CREATE TRIGGER stamp_update BEFORE UPDATE ON hub.source_instances FOR EACH ROW EXECUTE FUNCTION hub.stamp_update();
CREATE TRIGGER stamp_update BEFORE UPDATE ON hub.task_references FOR EACH ROW EXECUTE FUNCTION hub.stamp_update();

-- Deferred checks permit creating a task and its authority in one transaction.
CREATE FUNCTION hub.check_authority() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    task_ids bigint[];
    target bigint;
    owner text;
    reference_count integer;
BEGIN
    IF TG_TABLE_NAME = 'tasks' THEN
        task_ids := ARRAY[NEW.id];
    ELSIF TG_OP = 'INSERT' THEN
        task_ids := ARRAY[NEW.task_id];
    ELSIF TG_OP = 'DELETE' THEN
        task_ids := ARRAY[OLD.task_id];
    ELSE
        task_ids := ARRAY[OLD.task_id, NEW.task_id];
    END IF;
    FOREACH target IN ARRAY task_ids LOOP
        SELECT authority INTO owner FROM hub.tasks WHERE id = target FOR UPDATE;
        IF FOUND THEN
            SELECT count(*) INTO reference_count FROM hub.task_references
                WHERE task_id = target AND is_authoritative;
            IF (owner = 'external' AND reference_count <> 1) OR
               (owner = 'hub' AND reference_count <> 0) THEN
                RAISE EXCEPTION 'Invalid authoritative reference count for task %', target;
            END IF;
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER task_authority AFTER INSERT OR UPDATE ON hub.tasks
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION hub.check_authority();
CREATE CONSTRAINT TRIGGER reference_authority AFTER INSERT OR UPDATE OR DELETE ON hub.task_references
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION hub.check_authority();
