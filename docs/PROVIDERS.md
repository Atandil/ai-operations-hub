# Providers and prerequisites

Workers run an authenticated agent CLI in a Git worktree. Claude Code and Codex are used in the creator's original installation. Public-distribution coverage is summarised in the [README](../README.md#validation-and-integrations).

| Integration | Configuration and behaviour |
| --- | --- |
| **Claude Code** | Runs `claude -p … --output-format json`; requires a claude.ai subscription login (`claude auth status` reports `claude.ai` or `oauth_token`). A real-agent public example is [recorded here](EXAMPLE.md). |
| **Codex** | Runs `codex exec -s workspace-write …`; requires a ChatGPT login. |
| **Direct OpenRouter access** | The optional `--openrouter-key-file` advertises `api:openrouter` and exposes `OPENROUTER_API_KEY` to the agent. The Hub does not route the agent's model traffic itself. |
| **Recovery Advisor** | Disabled by default. Before a task is parked, a bounded model call through an operator-provided webhook relay can propose a recovery attempt; the advice is validated and does not execute work itself. Configure `recovery_advisor.url` and `token_file`; a `copilot_cmd` helper is optional. Neither relay nor helper is included. This route is separate from direct worker access to OpenRouter. |

Agent API-key billing is deliberately blocked: variables such as `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` are removed from the agent environment and preflight rejects API-key logins. Provider software and credentials are not distributed with the Hub; check your subscription's terms for automated use.

## Prerequisites per role

- **Coordinator:** Docker Compose v2, or PHP 8.4 with `pdo_pgsql`, PostgreSQL 16 and a TLS reverse proxy.
- **Adapter host:** Python 3.12, network access to Asana and the coordinator, an Asana personal access token and project, workspace and user GIDs.
- **Worker host:** Linux, Python 3.12, Git, a logged-in agent CLI, a target repository clone and a deploy key for remote pushes. The operator's desktop is independent of the worker platform.
