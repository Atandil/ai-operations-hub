# Architecture

## Components

| Component | Code | Role |
| --- | --- | --- |
| Adapter | `aihub/asana_adapter.py`, `aihub/asana/` | Polls one Asana project. Turns an observed *move into Ready* into one immutable assignment, moves tasks to Running / Review / Done / Failed from verified evidence, posts one marked comment per event. Stdlib only; holds the Asana token. |
| Coordinator | `api/` (PHP 8.4), `database/` (PostgreSQL 16) | Stores tasks, assignments, attempts, leases, progress events, reports and artefacts. Role-separated bearer tokens (HQ token for the adapter and operator, one token per worker). Runs as a non-owner database role. |
| Worker | `aihub/worker_client.py`, `worker_delivery.py`, `dispatch.py` | Outbound-only. Registers capabilities, claims one assignment, runs one agent CLI in a fresh Git worktree, spools the result durably, then delivers it. |
| Scheduler | `aihub/scheduler*.py` | Optional cadence engine: owner-approved definitions in an Asana *Scheduler* section create bounded work through the same Ready path. SQLite ledger for occurrences. |
| Recovery Advisor | `aihub/asana/advisor.py` | Optional, off by default. One bounded model call may propose a recovery attempt before a task is parked; advice is untrusted and validated. |

## Broader operational architecture

The creator’s installation combines the portable Hub with n8n workflows for service integrations and repeatable automation. Scheduled processes coordinate routine work; n8n connects calendar and mail-triage services and delivers Telegram notifications. Deterministic filtering and scheduling sit alongside AI-assisted classification and coding, leaving models for work that benefits from judgement. The Hub’s optional Scheduler is a separate cadence engine, not an n8n dependency.

Recovery Advisor uses a distinct model relay: the operational installation prefers a Copilot helper and falls back through an n8n webhook to an OpenRouter free model. Advice is validated before any bounded recovery is queued. Separately, a worker can be configured for direct OpenRouter access; the private installation also has a bounded extraction job with an allow-list, budget reserve and output validation. These workflows and that job are operational integrations outside this distribution; the public core supplies the optional advisor interface and worker capability. See [Providers](PROVIDERS.md) for configuration boundaries.

## Lifecycle of one task

1. The configured Asana user moves a task into **Ready**. The adapter sees a `section_changed` story created after
   `since`, and records `request_key = asana:<task>:ready:<story>`.
2. It snapshots name and notes into the assignment `brief` and POSTs it. The POST is idempotent on `request_key`:
   polling twice or restarting yields the same assignment. Directives such as `HQ-Agent`, `HQ-Worker`,
   `HQ-Requires`, `HQ-Access`, `HQ-Approval` and `HQ-Not-Before` are validated; invalid input parks the task with
   one explanatory comment instead of guessing.
3. A worker registers its observed capabilities and provider login state, then **claims**. A claim creates the
   attempt, a lease and a fencing token. A lost claim response replays the same lease.
4. The worker checks out a worktree of the example/target repository, runs the agent, spools `report.md`,
   `changes.patch`, `output.log`, `result.json` (with metrics) locally, then uploads them with digests.
5. For development tasks the worker commits, pushes the task branch and reads it back (`delivery.json`). With
   `HQ-Integrate` it squash-merges to `main` and reads `main` back (`integration.json`). The fencing token is
   re-validated before every push.
6. The adapter reads trusted receipts and an `HQ-Outcome` claim. Verified success moves the task to the accepted
   outcome; anything unverified, held, or ambiguous goes to **Review**; genuine failures go to **Failed**.
   An exit code of 0 alone never closes a task.

## Failure behaviour

| Event | Behaviour |
| --- | --- |
| Duplicate polls / adapter restart | Same `request_key`, same assignment, no second launch. |
| Scope edited after Ready | The attempt brief stays unchanged. Current description and new owner comments are checked before start and before closure; unstarted work can be replaced, and completed work can receive a linked delta continuation. Worker reports and automatic comments are excluded. New gate or routing directives follow their existing enforcement path. |
| Worker offline | Assignment stays queued; one launch when a matching worker returns. |
| Worker crash or lost lease | Lease expires → attempt `unknown`. Never replayed automatically; needs `reconcile` by the operator. |
| Stale worker after lease loss | Fencing token rejected on heartbeat, upload and delivery; the agent process group is killed. |
| Coordinator unreachable | Results stay in the worker's spool (`state/pending`) and are delivered when it returns. |
| Quota / rate limit | Recorded as provider state; assignment waits or routes to another provider if the brief allows. |
| Incomplete run with progress | One automatic continuation per Ready move; a second incomplete goes to Review. |

## Data model

Schema `hub` (migrations `001`–`006`, SHA-256 ledger in `public.hub_schema_migrations`; applied files must never
be edited): `tasks`, `task_attempts`, `reports`, `assignments`, `assignment_attempts`, `artifacts`, `workers`,
`worker_provider_status`, `worker_submissions`, `progress_events`. Asana remains the only task register; the
database holds coordination and evidence, not a competing queue.

## API surface

`GET /health` · `/v1/tasks`, `/v1/tasks/{id}`, `/v1/tasks/{id}/reports`, `/v1/reports/{id}` ·
`POST /v1/assignments`, `GET /v1/assignments/{id}`, `POST /v1/assignments/{id}/cancel|reconcile`,
`GET /v1/artifacts/{id}`, `GET /v1/workers` (HQ token) · `POST /v1/worker/register|providers|claim`,
`/v1/worker/attempts/{id}/heartbeat|artifacts|complete` (worker token). Neither token works on the other's routes.
