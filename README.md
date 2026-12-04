# AI Operations Hub

AI Operations Hub is a self-hosted system for turning authorised tasks into supervised AI-agent work. Its creator uses the original installation every day for engineering and commercial client work. This repository provides the portable core of that operational system: it coordinates work, runs coding agents, records evidence and verifies Git delivery so an operator can focus on decisions and results.

An operator moves a task into **Ready** in Asana. The adapter records the request and the coordinator assigns it to an outbound worker. The worker runs Claude Code or Codex in a Git worktree, captures the report and patch, and delivers changes according to the task's scope. The adapter uses delivery evidence to decide the task's outcome.

In the creator’s broader operational architecture, n8n connects services and handles deterministic workflows, schedules and notifications alongside agent execution. OpenRouter adds model choice and cost-aware routes for bounded AI work. The portable core in this repository is complemented by these operational integrations; see [Architecture](docs/ARCHITECTURE.md#broader-operational-architecture).

## What it does

- **Authorises and tracks work:** a Ready move by the configured operator starts a task; subsequent owner amendments are considered before execution and closure.
- **Coordinates workers:** leases, fencing and idempotent assignments protect against duplicate execution; uncertain outcomes require reconciliation.
- **Runs coding agents:** workers use authenticated Claude Code or Codex CLIs, with optional capability-based routing.
- **Delivers and records results:** workers commit and push changes, read back delivery, and retain reports, patches, metrics and digests. Optional integration and deployment hooks are configured by the operator.
- **Keeps Review for decisions:** only a genuine owner decision (`HQ-Review`, an Advisor-confirmed decision, or a pushed branch awaiting a check) reaches Review; technical stops end in Failed with the precise blocker.
- **Stops on request:** an emergency stop (`--stop`, or a drag to Planning) cancels active work, keeps reports and partial effects, and prevents continuation or delivery.
- **Supports recovery:** a task that stops with progress is continued once per distinct error, unknown effects are reconciled rather than replayed, and an optional Recovery Advisor can propose a bounded recovery attempt or metadata repair; its advice is validated before use.
- **Runs with one provider:** the minimal setup needs one logged-in agent CLI, Git and Docker Compose. The Advisor, OpenRouter, Groq, Copilot and n8n are optional; see [Providers](docs/PROVIDERS.md#minimal-setup).

## Architecture

![AI Operations Hub architecture showing Asana, the coordinator, Linux workers, Git delivery and optional integrations](docs/assets/architecture-overview.png)

The coordinator and database hold coordination state and evidence; Asana remains the task register. The Recovery Advisor is disabled by default and uses an operator-supplied relay or helper when configured. Workers select an authorised agent CLI through capability-based routing. The original installation recorded 197 worker-delivered commits over five weeks; see the [usage evidence](docs/EXAMPLE.md#anonymised-usage-evidence). See [Architecture](docs/ARCHITECTURE.md) and [Security](docs/SECURITY.md).

## Quickstart

For local evaluation, use Docker Compose v2, Python 3.12 and Git on a Linux worker host. The coordinator is exposed only on loopback. Your own desktop need not run Linux; see [Scope and deployment](docs/SCOPE.md) for component requirements.

```sh
git clone https://github.com/Atandil/ai-operations-hub.git && cd ai-operations-hub
export HUB_UID=$(id -u) HUB_GID=$(id -g)
sh deploy/prepare.sh
docker compose -f deploy/compose.yaml up -d --build
curl -s http://127.0.0.1:8080/health  # {"status":"ok"}

./examples/run-local-example.sh              # synthetic agent, no provider account
AGENT=real ./examples/run-local-example.sh   # optional: logged-in Claude Code subscription
```

The example creates a task through the native API, runs a worker, pushes to a disposable repository and checks 21 outcomes. It writes `data/example/receipt.json`; see the [worked example](docs/EXAMPLE.md). Remove the local stack with `docker compose -f deploy/compose.yaml down -v && rm -rf data`. To connect Asana and configure a worker for your repositories, follow [Configuration](docs/CONFIGURATION.md).

## Validation and integrations

| Area | Operational experience and public distribution coverage |
| --- | --- |
| Core | The original installation is in everyday use. A clean-clone Compose run of the public distribution passed health and all 21 synthetic end-to-end checks on Linux. |
| Claude Code | Used in the original installation; the public distribution also has a recorded real-agent [example](docs/EXAMPLE.md). |
| Asana and Codex | Used in the original installation. The public distribution's Asana adapter and Codex command construction and parsing have offline tests; the local example uses the native task API. |
| Recovery Advisor | In use in the original installation. The public distribution has fixture-based offline tests, including the disabled and unconfigured cases; it needs an operator-provided relay or helper and is disabled by default. |

The optional Scheduler, deploy hooks and provider integrations need configuration appropriate to your environment. See [Providers](docs/PROVIDERS.md) and [Scope and deployment](docs/SCOPE.md). Run the test suite with `scripts/test.sh`; protocol tests require PHP with `pdo_pgsql` and PostgreSQL binaries.

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [Configuration](docs/CONFIGURATION.md) · [Security](docs/SECURITY.md) · [Providers](docs/PROVIDERS.md) · [Worked example](docs/EXAMPLE.md) · [Operations](docs/OPERATIONS.md) · [Worker signals](docs/WORKER_SIGNALS.md) · [Scope and deployment](docs/SCOPE.md) · [Changelog](CHANGELOG.md)

## Licence

Licensed under the [Apache License 2.0](LICENSE).
