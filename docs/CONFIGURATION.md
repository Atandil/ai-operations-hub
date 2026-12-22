# Configuration

## Coordinator (`deploy/init.php`)

| Variable | Default | Meaning |
| --- | --- | --- |
| `HUB_DB_HOST`, `HUB_DB_PORT`, `HUB_DB_NAME` | `db`, `5432`, `hub` | PostgreSQL location. |
| `HUB_DB_ADMIN_USER`, `HUB_DB_ADMIN_PASSWORD` | `hub_admin`, – | Administrator used **only** by init for the role, migrations and grants. |
| `HUB_SECRETS_DIR` | `/secrets` | Where `config.json` and token files are written (mode 0700 / 0600). |
| `HUB_WORKERS` | `worker-1` | Comma-separated worker ids; one token each. |
| `HUB_WORKER_GRANTS` | `config/worker-grants.json` | Optional owner-declared grants file; copy `config/worker-grants.example.json` (placeholders only). Compose reads `/secrets/worker-grants.json`. |

Init is idempotent: re-running keeps the runtime password and every token, applies only new migrations (checksum
mismatch aborts), and re-applies grants. Tokens are written to files and never printed. `config.json` stores
only SHA-256 hashes of tokens plus the runtime DSN. Rotate a token by deleting its file in the secrets directory and
re-running init (`docker compose -f deploy/compose.yaml run --rm init`); the new hash replaces the old one at once. Optional keys: `worker_lease_seconds` (120), `provider_evidence_max_age_seconds` (900).

`deploy/compose.yaml` is a **loopback evaluation** deployment: the coordinator is published on `127.0.0.1` only and
`HUB_ASSUME_HTTPS=1` makes the router treat requests as HTTPS because the API refuses anything else. For a real
deployment terminate TLS in a reverse proxy, set `HUB_TRUSTED_PROXY=1` (and remove `HUB_ASSUME_HTTPS`) so only
`X-Forwarded-Proto: https` set by your proxy is honoured, or run php-fpm behind nginx. See [Security](SECURITY.md).

## Adapter (`config/adapter.example.json`)

| Key | Required | Meaning |
| --- | --- | --- |
| `project_gid`, `workspace_gid` | yes / no | The single Asana project polled. Sections must be named Ready, Running, Review (add Done, Failed, Planning, Scheduler as needed; override names with `sections`). |
| `owner_gid` | yes | Asana user whose *move into Ready* authorises work. Moves by anyone else do not. |
| `since` | yes | ISO time **with offset**. Ready moves before it are ignored — set it to installation time so history cannot launch work. |
| `hq_url`, `hq_token_file`, `asana_token_file` | yes | Coordinator URL (HTTPS) and 0600 token files. |
| `github_repo` | no | `owner/repo` used in reports and delivery verification. |
| `people_file` | no | Defaults to `config/people.json`, else `config/people.example.json`. |
| `defaults` | no | `providers`, `access`, `requirements`, `timeout_seconds`. |
| `scheduler_state` | no | SQLite path; enables the Scheduler. |
| `site_requirements` | no | `{"host": "ssh:<host>:<account>"}`. A task naming the host is routed from the start to a worker that offers that access; ignored when no worker can satisfy the full set. |
| `recovery_advisor` | no | Off by default; see [Recovery Advisor](#recovery-advisor-optional). |

Run one cycle: `python3 -m aihub.asana_adapter --config /etc/ai-ops-hub/adapter.json [--dry-run]`.
`--dry-run` reads Asana and the coordinator and prints planned actions without writing. `--stop <task-gid|all|status>` is the owner emergency stop (a Planning section is needed to park the task; `status` only reports): it cancels active assignments and prints one summary. Without a `Failed` section, technical stops use Review. systemd templates are in
`deploy/systemd/`.

Task directives (one per line in the task notes): `HQ-Agent: auto|claude|codex|opencode` (opencode must be listed in `defaults.providers`), `HQ-Complexity: simple`, `HQ-Model: <OpenRouter id>`, `HQ-Agent-Strict`,
`HQ-Access: workspace-write|read-only`, `HQ-Worker: <id>`, `HQ-Requires: <label>`, `HQ-Integrate: main`,
`HQ-Not-Before: <time>`, `HQ-Approval: <id> | <scope>`, `HQ-Web: off`. Unknown directives park the task.

## Recovery Advisor (optional)

Absent or `{"enabled": false}`: no model is ever called and no configuration below is needed. `enabled: true` additionally requires a route,
otherwise it behaves as disabled:

| Key | Meaning |
| --- | --- |
| `url`, `token_file` | A webhook you operate. It receives `{system, user}` and returns a model reply; the Hub ships no relay. |
| `copilot_cmd` | Alternative: a local helper command (list) that reads the same JSON on stdin. Preferred over `url` when both exist; `url` is then the fallback. |
| `journal`, `stop_file` | JSONL case journal (default `/var/lib/ai-ops-hub/recovery-advisor.jsonl`) and an optional file whose presence pauses the advisor. |
| `timeout`, `max_tokens`, `copilot_timeout` | Bounds for one model call. |

The model sees a scrubbed case summary, never credentials; its reply is validated against a schema and must quote verbatim evidence before any
recovery assignment is queued. Worker placement is validated against the registered workers and the task's requirements; at most two calls are made per case (the second only to correct a placement the validator rejected).

## Worker

```sh
python3 -m aihub.worker_client --url https://hub.example.org --token-file /etc/ai-ops-hub/worker-token \
  --state /var/lib/ai-ops-hub-worker/state --workdir /var/lib/ai-ops-hub-worker/work \
  --provider claude --repo /path/to/clone --push [--git-ssh-key KEY] [--check]
```

`--check` prints local readiness (CLI versions, login state, repo) with no network use. One invocation is one poll
cycle; run it from a timer (`deploy/systemd/`). Opt-in switches: `--agent-shell` (let Claude run shell commands),
`--deploy-hook NAME=PATH`, `--pre-integration-check` (before merging to main, run the changed `tests/test_*.py` modules on the merge tree; Ruff, if installed, is advisory and never blocks. Changed Python files must always compile),
`--github-token-file`,
`--allow-loopback-http` (loopback only). Install the agent CLI and log in **as the worker user** first; Hub never
copies or reads CLI credentials.

## Worker host prerequisites

Linux (the validated worker platform), Python 3.12, Git, one of `claude` (Claude Code) or `codex` logged in with a subscription account, or the OpenCode CLI with an OpenRouter key ([Providers](PROVIDERS.md)).
The worker refuses to start an attempt when the login is an API-key account, and strips API-key variables from
the agent's environment, so a stray key cannot silently bill an API account.
