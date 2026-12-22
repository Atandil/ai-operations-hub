-- Last rejected registration per worker (error, detail, at, since); cleared by the next accepted registration. Read by HQ-WATCH.
ALTER TABLE hub.workers
    ADD COLUMN register_error jsonb CHECK (register_error IS NULL OR jsonb_typeof(register_error) = 'object');
