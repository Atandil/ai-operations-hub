# AI Operations Hub

A small, self-hosted control plane that turns a task board into supervised AI-agent work. A person moves an
Asana task into **Ready**; the Hub records the scope, hands it to an outbound-only worker that runs a coding agent
(Claude Code or Codex) in a throw-away Git worktree, stores the **full report, patch and metrics**, delivers the
change to Git, and checks the delivery independently before the task is allowed to close.

> **Status: v0.1 engineering reference.** Extracted from a single-owner production installation. It is a
> working engineering reference, not a product: see [Limitations](docs/LIMITATIONS.md) before relying on it.

## Why it is interesting

* **Authorisation is an event, not a status.** A *move into Ready* by the configured Asana user authorises the task. The brief records what an attempt received; the current description and subsequent owner comments can amend scope before start or before closure. Only owner comments are accepted; worker reports and automatic comments do not authorise changes. Description edits cannot be attributed, so restrict task editing to the trusted owner.
* **At most one launch.** Assignments are idempotent on `asana:<task>:ready:<story>`; leases are fenced; an
  attempt whose outcome is unknown is never replayed — it waits for explicit reconciliation.
* **The agent is not trusted to deliver.** The worker, not the agent, commits, pushes and reads the result back.
  An agent claiming success is a *claim*; completion requires trusted delivery evidence.
* **Least privilege by default.** Outbound-only workers, separate tokens per role and worker, a non-owner database
  role without DELETE or DDL, no shell for the agent unless the operator opts in, no deployment hooks unless
  configured. See [Security model](docs/SECURITY.md).
* **Full evidence, with cost.** Every attempt stores `report.md`, `changes.patch`, `delivery.json`,
  `integration.json` and `result.json` (wall time, tokens, turns) retrievable through the authenticated API with
  SHA-256 digests.

## Architecture

```mermaid
flowchart LR
    Owner([Operator]) -- "moves task to Ready" --> Asana[(Asana project)]
    Asana -- "poll: section_changed story" --> Adapter["Adapter (Python, stdlib)<br/>snapshot scope, idempotent assignment"]
    Adapter -- "HQ token, HTTPS" --> API["Coordinator API (PHP)"]
    API --- DB[(PostgreSQL<br/>hub schema)]
    Worker["Worker (Python, outbound only)"] -- "worker token: register, claim, heartbeat, complete" --> API
    Worker -- "runs in worktree" --> Agent["Agent CLI<br/>claude / codex"]
    Worker -- "commit, push, read back" --> Git[(Private Git repository)]
    Worker -- "report, patch, metrics, digests" --> API
    Adapter -- "verified outcome: Done / Review / Failed" --> Asana
```

Detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quickstart (local evaluation, about five minutes)

Requirements: Docker with Compose v2, Python 3.12, Git. Nothing is published beyond `127.0.0.1`.

```sh
git clone https://github.com/Atandil/ai-operations-hub.git && cd ai-operations-hub
export HUB_UID=$(id -u) HUB_GID=$(id -g)
sh deploy/prepare.sh                                   # local secrets directory, no output of secrets
docker compose -f deploy/compose.yaml up -d --build    # PostgreSQL + coordinator; init applies migrations once
curl -s http://127.0.0.1:8080/health                   # {"status":"ok"}

./examples/run-local-example.sh                        # synthetic agent: no account, no cost
AGENT=real ./examples/run-local-example.sh             # your logged-in `claude` CLI (subscription)
```

The example creates a task, lets a real worker claim it, runs the agent, pushes the result to a disposable
repository and then verifies 21 independent checks. It writes `data/example/receipt.json`. Expected output and a
recorded run: [docs/EXAMPLE.md](docs/EXAMPLE.md). Tear down with
`docker compose -f deploy/compose.yaml down -v && rm -rf data`.

The quickstart exercises the coordinator, worker, agent, Git delivery and verification **without Asana**, using
the native task API. Connecting Asana is documented in [docs/CONFIGURATION.md](docs/CONFIGURATION.md); the Asana
adapter is covered by offline tests against an in-memory Asana but has **not** been run against a fresh
Asana workspace in this candidate (see Limitations).

## Tests

```sh
scripts/test.sh          # 12 modules; protocol tests need php+pdo_pgsql and PostgreSQL binaries
```

The suite includes the real PHP front controller running against a disposable PostgreSQL cluster. The agent CLI,
Asana and the network are faked in tests.

## What is and is not included

| Included (verified here) | Included, opt-in, not verified end to end | Not included |
| --- | --- | --- |
| Coordinator API, schema, grants, init | Recovery Advisor (needs a webhook relay you supply) | Mail, chat, workflow-automation and ticketing connectors |
| Worker, Claude Code and Codex command construction | Direct OpenRouter key for agents (`--openrouter-key-file`) | Multi-project registry, client-specific adapters |
| Git delivery, integration read-back | Scheduler (tested offline; no live Asana run here) | MCP server, dashboards |
| Asana adapter (offline tests) | Deploy hooks (`--deploy-hook`, none shipped) | Any personal or client material |

Provider details and the OpenRouter distinction: [docs/PROVIDERS.md](docs/PROVIDERS.md).

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [Configuration](docs/CONFIGURATION.md) · [Security model](docs/SECURITY.md) ·
[Providers](docs/PROVIDERS.md) · [Worked example and evidence](docs/EXAMPLE.md) ·
[Operations, backup and upgrade](docs/OPERATIONS.md) · [Worker signals](docs/WORKER_SIGNALS.md) ·
[Limitations](docs/LIMITATIONS.md)

## Licence

Licensed under the [Apache License 2.0](LICENSE).
