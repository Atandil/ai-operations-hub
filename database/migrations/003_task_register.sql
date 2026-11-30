-- Additive local task register extension; existing task and attempt IDs remain intact.
ALTER TABLE hub.tasks
    ADD COLUMN owner text CHECK (owner IS NULL OR btrim(owner) <> ''),
    ADD COLUMN agent text CHECK (agent IS NULL OR btrim(agent) <> ''),
    ADD COLUMN parent_task_id bigint REFERENCES hub.tasks ON DELETE RESTRICT,
    ADD CHECK (parent_task_id <> id);
CREATE INDEX tasks_parent_idx ON hub.tasks(parent_task_id);
CREATE TABLE hub.task_relations (
    task_id bigint NOT NULL REFERENCES hub.tasks ON DELETE RESTRICT,
    related_task_id bigint NOT NULL REFERENCES hub.tasks ON DELETE RESTRICT,
    PRIMARY KEY(task_id, related_task_id),
    CHECK (task_id < related_task_id)
);
CREATE INDEX task_relations_related_idx ON hub.task_relations(related_task_id);
