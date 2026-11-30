# Scope, compatibility and deployment

The distribution supports a single operator, Asana project and coordinator. It includes the coordinator, worker, Asana adapter and optional Scheduler and Recovery Advisor. Multi-tenancy, high availability, automatic failover, dashboards and mail or chat connectors are outside this distribution.

## Component requirements

- **Worker:** Linux is the validated worker platform, with Python 3.12, Git and an authenticated Claude Code or Codex CLI. The local example uses a synthetic agent by default.
- **Coordinator:** the reference deployment uses Docker Compose v2 for PHP 8.4 and PostgreSQL 16. A non-container deployment needs PHP with `pdo_pgsql`, PostgreSQL and appropriate HTTPS termination.
- **Adapter:** Python 3.12 and network access to Asana and the coordinator. The operator can use an Asana-supported desktop or browser independently of the worker host.

The validated Linux environment used Debian/Ubuntu-class Linux, Python 3.12.3, PHP 8.4, PostgreSQL 16 and Compose v2. Other environments may work; assess them for your deployment. Provider CLIs and subscription terms can change; check your entitlement to automated use. See [Providers](PROVIDERS.md) for integration details and the [README validation table](../README.md#validation-and-integrations) for coverage.

## Deployment considerations

The Compose configuration binds the coordinator to loopback for evaluation. For network access, configure TLS and a hardened PHP runtime as described in [Configuration](CONFIGURATION.md) and [Security](SECURITY.md). The system is designed for trusted operators and agents, not as a hostile-agent sandbox; the API has no rate limiting. Agent shell access and main integration are opt-in. The Recovery Advisor sends case text to the relay you configure.

Back up the database, secrets and worker state together. The documented restore procedure has not been rehearsed in the public distribution; test it for your environment. Unknown execution outcomes require operator reconciliation. See [Operations](OPERATIONS.md).
