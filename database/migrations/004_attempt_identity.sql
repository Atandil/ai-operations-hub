-- Keep execution identities stable without changing the dispatcher's lifecycle.
CREATE FUNCTION hub.check_attempt_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id OR NEW.task_id IS DISTINCT FROM OLD.task_id
        OR NEW.provider_id IS DISTINCT FROM OLD.provider_id
        OR NEW.prompt_digest IS DISTINCT FROM OLD.prompt_digest
        OR NEW.started_at IS DISTINCT FROM OLD.started_at THEN
        RAISE EXCEPTION 'Attempt identity and provenance are immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER attempt_identity BEFORE UPDATE ON hub.task_attempts
    FOR EACH ROW EXECUTE FUNCTION hub.check_attempt_identity();
