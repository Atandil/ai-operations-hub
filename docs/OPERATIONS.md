# Operations, backup, upgrade and maintenance

## Start, stop, status

`docker compose -f deploy/compose.yaml up -d | stop | ps`; `curl http://127.0.0.1:8080/health`. Stopping the
coordinator is safe: workers keep their spool and deliver on return; adapter cycles fail without side effects.
Re-running `up` re-runs init, which preserves data and secrets.

## Backup and restore

Back up **both** and keep them together: (1) the database (`docker compose exec db pg_dump -U hub_admin hub >
hub.sql`), (2) the secrets directory (`data/secrets`), plus the worker `state/` directories and, if the Scheduler
is used, its SQLite file. Restore into fresh storage: start `db`, `psql < hub.sql`, restore secrets, run init
(applies nothing already in the ledger), start the coordinator. Only one coordinator and one worker set may be
active; there is no failover. Restore into fresh storage has **not been rehearsed in this candidate**.

## Upgrade and rollback

Pin a release by commit digest (see the release notes of this candidate). To upgrade: stop the adapter timer and
workers, back up, `git pull` the pinned tag, `docker compose … up -d --build` (init applies only new migrations),
start workers. Migrations are additive and checksum-protected; to roll back the code, restore the pre-upgrade
database dump with the previous release, because applied migrations are not reversed.

## Private maintenance and upstream approach

* The candidate lives in its own private repository with a **fresh root commit** and no inherited history.
* The source (private) installation keeps its own history. Generic fixes flow candidate → source by reviewed
  cherry-pick or by vendoring a tagged snapshot under an explicit path; source → candidate only by re-implementing
  a reviewed generic patch with synthetic tests and a neutral commit message. Never merge branches across the two
  and never attach private patches, logs or task links to candidate issues.
* Every change re-runs `scripts/test.sh`, `scripts/scan_sensitive.py` plus a secret scanner (Gitleaks), and (for release) the
  clean-clone install and `examples/run-local-example.sh`.
* Budget: roughly 2–4 hours a month for dependency and provider-CLI changes, plus a day per supported-platform or
  provider change. If that is exceeded for two months, freeze features and narrow the supported matrix.
