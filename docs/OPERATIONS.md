# Operations, backup, upgrade and maintenance

## Start, stop, status

`docker compose -f deploy/compose.yaml up -d | stop | ps`; `curl http://127.0.0.1:8080/health`. Stopping the
coordinator is safe: workers keep their spool and deliver on return; adapter cycles fail without side effects.
Re-running `up` re-runs init, which preserves data and secrets.

## Emergency stop

`python3 -m aihub.asana_adapter --config /etc/ai-ops-hub/adapter.json --stop <task-gid|all|status>`, or drag the task to Planning in Asana. Queued work is cancelled at once; a running agent is stopped at its next heartbeat (about 30 s, lease self-fence within 120 s) and its Git delivery is skipped. Reports and changes already made are kept. An assignment with unknown effects is never touched: reconcile it. To run the task again, move it to Ready.

## Backup and restore

Back up **both** and keep them together: (1) the database (`docker compose exec db pg_dump -U hub_admin hub >
hub.sql`), (2) the secrets directory (`data/secrets`), plus the worker `state/` directories and, if the Scheduler
is used, its SQLite file. Restore into fresh storage: start `db`, `psql < hub.sql`, restore secrets, run init
(applies nothing already in the ledger), start the coordinator. Only one coordinator and one worker set may be
active; there is no failover. Test the restore procedure in your own environment; it has not been rehearsed in the public distribution.

## Deployment convergence evidence

A deployment through a converging hook (`hub-worker`, `hub-adapter`) that the delivering worker could not run itself is
recorded as `converging`, and the task stays Running without a new assignment until the target is proved to run the
integrated main. No AI call or polling task is involved:

- `hub-adapter`: the Coordinator reads its own `DEPLOYED_SHA` marker (`deployed_sha_file`); a missing or unreadable marker never counts as converged.
- `hub-worker`: every registered worker that offers the `deploy:hub-worker` hook must report `health:v1:code:<sha12>` equal to the integrated main, or equal to the `health:v1:main:` it last saw once main has moved on. A worker that is missing or silent keeps the task Running.

Workers add the small `health:v1:` labels (`ts`, `running`, `code` or `codefiles`, `main`) at registration; they contain
measurements only, never paths, logs or secrets. If a target never converges, inspect that worker and its deploy hook;
the Hub does not restart anything.

## Upgrade and rollback

Pin a release by commit digest (check the repository history). To upgrade: stop the adapter timer and
workers, back up, check out the pinned commit, `docker compose … up -d --build` (init applies only new migrations),
start workers. Migrations are additive and checksum-protected; to roll back the code, restore the pre-upgrade
database dump with the previous release, because applied migrations are not reversed.
