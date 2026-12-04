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

## Upgrade and rollback

Pin a release by commit digest (check the repository history). To upgrade: stop the adapter timer and
workers, back up, check out the pinned commit, `docker compose … up -d --build` (init applies only new migrations),
start workers. Migrations are additive and checksum-protected; to roll back the code, restore the pre-upgrade
database dump with the previous release, because applied migrations are not reversed.
