# Providers and prerequisites

## Minimal setup

One provider is enough. Start a worker with a single `--provider claude` (or `codex`), leave `recovery_advisor` unset, and do not install n8n,
OpenRouter, Groq or Copilot. `HQ-Agent: auto` is satisfied by whichever provider the worker offers. Everything below is optional and each row states what happens when it is absent.

Workers run an authenticated agent CLI in a Git worktree. Claude Code and Codex are used in the creator's original installation. Public-distribution coverage is summarised in the [README](../README.md#validation-and-integrations).

| Integration | Configuration and behaviour |
| --- | --- |
| **Claude Code** | Runs `claude -p … --output-format json`; requires a claude.ai subscription login (`claude auth status` reports `claude.ai` or `oauth_token`). A real-agent public example is [recorded here](EXAMPLE.md). |
| **Codex** | Runs `codex exec -s workspace-write …`; requires a ChatGPT login. |
| **OpenCode** (optional) | Runs `opencode run --format json` against OpenRouter with a credit-capped key (`--openrouter-key-file`); install the CLI yourself. Used only when `opencode` is in the adapter's `defaults.providers`: an explicit `HQ-Agent: opencode`, or an unpinned `HQ-Complexity: simple` task with the other providers as fallback. Model: `HQ-Model` line, else `HQ_OPENCODE_MODEL`, else a free default. |
| **OpenRouter** | Optional. A worker started with `--openrouter-key-file` gets the `api:openrouter` capability and the key in its agents' environment; without it, nothing changes. The private installation's bounded extraction job (allow-list, budget reserve, validated output) is not included. |
| **Recovery Advisor** | Optional, off by default (see [Configuration](CONFIGURATION.md#recovery-advisor-optional)). Before a task is parked, one bounded call through your own webhook relay (`url`, `token_file`) or local helper (`copilot_cmd`) may diagnose it, propose a metadata repair, or advise a bounded recovery attempt. Replies are untrusted, schema-validated and need verbatim evidence. When disabled, unconfigured or failing, the task is parked or continued exactly as without it; deterministic metadata repair and continuation still work. No relay or helper is distributed; the creator's installation uses a Copilot helper with an n8n-to-OpenRouter fallback. |
| **n8n and Telegram** | Not part of this distribution and not required. They belong to the creator's broader installation. |

Agent API-key billing is deliberately blocked: variables such as `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` are removed from the agent environment and preflight rejects API-key logins. Provider software and credentials are not distributed with the Hub; check your subscription's terms for automated use.

## Prerequisites per role

- **Coordinator:** Docker Compose v2, or PHP 8.4 with `pdo_pgsql`, PostgreSQL 16 and a TLS reverse proxy.
- **Adapter host:** Python 3.12, network access to Asana and the coordinator, an Asana personal access token and project, workspace and user GIDs.
- **Worker host:** Linux, Python 3.12, Git, a logged-in agent CLI, a target repository clone and a deploy key for remote pushes. The operator's desktop is independent of the worker platform.
