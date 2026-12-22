# Security model

Scope: one operator, one Asana project, trusted agents working on repositories the operator owns. It is **not**
a multi-tenant or hostile-agent sandbox.

## Trust boundaries

| Boundary | Control |
| --- | --- |
| Who may start work | Only a Ready move by `owner_gid`, after `since`. Seeing a task in Ready authorises nothing. |
| What an attempt may do | The owner-authorised task scope, including current description and subsequent owner comments; each attempt brief records what it received. `HQ-Access` and the worker's own permission mode also apply. Labels such as `HQ-Requires` route work, they are not permissions. |
| Credentials | Separate secrets: Asana token (adapter host only), HQ token (adapter/operator), one token per worker, database admin (init only), database runtime role. The agent never receives the Asana token, the HQ token or database credentials. It does receive its worker's coordinator URL and token, plus the GitHub and OpenRouter tokens if you give the worker those files. |
| Database | Runtime role `hub_runtime`: no superuser, no DDL, no DELETE, cannot create objects in `public`; explicit column-level UPDATE grants; `statement_timeout`. Migrations are checksum-protected. |
| Transport | The API rejects non-HTTPS requests; clients refuse `http://` except `--allow-loopback-http` for 127.0.0.1. Tokens are matched by SHA-256 with constant-time comparison. |
| OpenCode | Receives only the OpenRouter key and a small environment (no worker or GitHub token); files matching the private-path list (env and key files, worker grants, `contexts/`, `reports/`) are removed from its worktree during the run. This is not a sandbox: with `--agent-shell` it can read outside the worktree. |
| Worker | No inbound port. Fencing token on heartbeat, upload and delivery; self-fencing kills the agent when the lease is lost. Agent environment is filtered. Bash for the agent is off unless `--agent-shell`, which removes the agent's own limits (Claude `bypassPermissions`, Codex `danger-full-access`); the host account or container is then the only boundary. |
| Delivery | Performed by the worker process, not the agent; the branch is read back; pushes only from the configured clone with a repository-scoped deploy key. Deploy hooks exist only if the operator installs them by name. |
| Stop | The owner can revoke a Ready authorisation at any time (`--stop` or a move to Planning); the coordinator then refuses new assignments for the task until the stopping attempt ends, and the worker skips delivery. |
| Disclosure | The worker reports host facts only (OS, CLIs, runtimes, evidence of tokens it holds); it never declares its own permissions, and SSH config aliases are not advertised. |

The adapter reads the current description but cannot attribute individual description edits to a user. Restrict task editing to the trusted owner; only comments by the configured owner are accepted as amendments. The adapter excludes marked automation and worker reports.

## Operator checklist

1. Put TLS in front of the coordinator before exposing it beyond loopback; remove `HUB_ASSUME_HTTPS`.
2. Keep `data/secrets` (or `/etc/ai-ops-hub`) at 0700/0600; back it up separately from the database.
3. Run the worker as an unprivileged user on a host you accept the agent working on; use a deploy key limited to the
   target repository. Same-host operation is **not** isolation from a malicious operator.
4. Use a dedicated Asana project and a personal access token with the minimum workspace.
5. Rotate: `php api/bin/token.php rotate`; delete and re-run init for a worker token (`worker-token-<id>` file);
   revoke a leaked Asana token in Asana.
6. Never commit `config/people.json`, `config/adapter.json`, or anything under `data/` (git-ignored).

## Known gaps

No rate limiting on the API; PHP's built-in server in the reference container is single-purpose and not hardened;
`--agent-shell` and `HQ-Integrate` widen what an agent can influence; the Recovery Advisor sends case text to a
relay you configure. See [Scope and deployment](SCOPE.md).
