-- Minimal native HQ capture; no legacy import or worker execution.
INSERT INTO hub.project_groups (key,name,category) VALUES ('hub','Personal AI Hub','personal');
INSERT INTO hub.projects (group_id,key,name) SELECT id,'inbox','Hub Inbox' FROM hub.project_groups WHERE key='hub';
INSERT INTO hub.agent_providers (key,name) VALUES ('chatgpt','ChatGPT HQ');
ALTER TABLE hub.task_attempts ADD COLUMN submission_key text UNIQUE;
