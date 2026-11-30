# Providers and prerequisites

"Verified" below means exercised in this candidate on the date shown, not merely present in the code.

| Provider / route | What it is | Status in this candidate |
| --- | --- | --- |
| **Claude Code** (`claude`) | Worker runs `claude -p … --output-format json` in a worktree; requires a claude.ai subscription login (`claude auth status` → `claude.ai` or `oauth_token`). | **Verified** 30 Nov 2026 with Claude Code 2.1.310: real end-to-end run, [receipt](evidence/example-run/receipt.json). |
| **Codex** (`codex`) | Worker runs `codex exec -s workspace-write …`; requires a ChatGPT login. | Command construction and result parsing unit-tested; **not run live in this candidate**. Treat as unverified. |
| **OpenRouter, direct from the worker** | `--openrouter-key-file` offers label `api:openrouter` and exports `OPENROUTER_API_KEY` to the agent so an agent *can* call it. | **Unverified.** The code path is unit-tested only; in the source installation the key files are empty (an owner task is open). The Hub does not route model traffic itself. Do not rely on it. |
| **Recovery Advisor** (Copilot / OpenRouter free / Groq) | Coordinator-side, off by default. Before a task is parked, one bounded call to a *webhook relay you provide* (`recovery_advisor.url`, `token_file`; optional `copilot_cmd` helper) may propose one recovery attempt. | Logic covered by 36 offline tests with a faked relay. **No relay or Copilot helper is shipped**, so it cannot work out of the box and is not verified live. It is distinct from the worker's OpenRouter option above: the advisor calls a hosted model through your relay and never executes anything itself. |
| API-key billing for agents | Deliberately blocked: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` etc. are removed from the agent environment and preflight rejects non-subscription logins. | By design. |

## Prerequisites per role

* **Coordinator:** Docker Compose v2 (or PHP 8.4 with `pdo_pgsql` plus PostgreSQL 16 and a TLS reverse proxy).
* **Adapter host:** Python 3.12, network access to Asana and the coordinator; an Asana personal access token and
  the numeric GIDs of the project, workspace and your user.
* **Worker host:** Python 3.12, Git, a logged-in agent CLI, a clone of the target repository and (for pushing to a
  remote) a deploy key. Subscription terms may restrict automated or headless use: check your own entitlement.
* **Provider terms:** this project redistributes no provider software or credentials.
