# Honest limitations

* **Single operator, single project, single coordinator.** No multi-tenancy, HA or automatic failover.
* **Asana path not run live here.** The adapter is covered by offline tests against an in-memory Asana; the
  worked example uses the native task API. A first run against a real, disposable Asana project is the main
  outstanding verification.
* **Providers.** Claude Code verified once, live, on one Linux machine. Codex, direct OpenRouter and the Recovery
  Advisor are not verified live ([Providers](PROVIDERS.md)). Provider CLIs change; subscription terms may restrict
  automated use.
* **Platform matrix.** Tested on Debian/Ubuntu-class Linux with Python 3.12.3, PHP 8.4, PostgreSQL 16, Docker
  Compose v2. No macOS or Windows workers; no other versions were tested.
* **Transport.** The reference container is for loopback evaluation. Production TLS, certificates and a hardened PHP
  runtime are the operator's job.
* **Security.** Not a sandbox against a hostile agent or operator; no API rate limiting; agent shell and
  main-integration are opt-in widenings.
* **Recovery.** Backup and restore are documented but were not rehearsed here; unknown outcomes always need a human.
* **Vocabulary.** Directive names carry an `HQ-` prefix and some prose uses "owner"; these are protocol terms from
  the source installation and are kept for compatibility.
* **Notifications, mail, chat connectors and dashboards** are deliberately not included.
* **Support.** Best-effort only; no SLA.
