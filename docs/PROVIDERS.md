# Providers and prerequisites

Workers run an authenticated agent CLI in a Git worktree. Claude Code and Codex are used in the creator's original installation. Public-distribution coverage is summarised in the [README](../README.md#validation-and-integrations).

| Integration | Configuration and behaviour |
| --- | --- |
| **Claude Code** | Runs `claude -p … --output-format json`; requires a claude.ai subscription login (`claude auth status` reports `claude.ai` or `oauth_token`). A real-agent public example is [recorded here](EXAMPLE.md). |
| **Codex** | Runs `codex exec -s workspace-write …`; requires a ChatGPT login. |
| **OpenRouter** | Supports model choice and cost-aware routing in the broader installation. An optional `--openrouter-key-file` gives a worker the `api:openrouter` capability and makes the key available to its agents. The private installation also uses a bounded direct extraction job with an allow-listed model, budget reserve and validated output; that job is not included in this distribution. |
| **Recovery Advisor** | Disabled by default. Before a task is parked, a bounded model call through an operator-provided webhook relay can propose a recovery attempt; the advice is validated and does not execute work itself. Configure `recovery_advisor.url` and `token_file`; a `copilot_cmd` helper is optional. In the creator’s installation, a Copilot helper is preferred and an n8n relay provides an OpenRouter free-model fallback. This relay is distinct from direct worker access. Neither relay nor helper is included. |

Agent API-key billing is deliberately blocked: variables such as `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` are removed from the agent environment and preflight rejects API-key logins. Provider software and credentials are not distributed with the Hub; check your subscription's terms for automated use.

## Prerequisites per role

- **Coordinator:** Docker Compose v2, or PHP 8.4 with `pdo_pgsql`, PostgreSQL 16 and a TLS reverse proxy.
- **Adapter host:** Python 3.12, network access to Asana and the coordinator, an Asana personal access token and project, workspace and user GIDs.
- **Worker host:** Linux, Python 3.12, Git, a logged-in agent CLI, a target repository clone and a deploy key for remote pushes. The operator's desktop is independent of the worker platform.
