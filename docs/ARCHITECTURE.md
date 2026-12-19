# Architecture

## Architecture overview

```mermaid
flowchart LR
    Owner([Operator]) -->|Ready| Asana[(Asana)]
    Asana -->|poll| Adapter[Asana adapter]
    Adapter -->|assignment| API[Coordinator API]
    API --- DB[(PostgreSQL)]
    Worker[Outbound worker] -->|claim and report| API
    Worker -->|worktree| Agent[Claude Code / Codex]
    Worker -->|deliver and verify| Git[(Git repository)]
    Adapter -->|verified outcome| Asana
    Adapter -.->|recovery relay| N8N[n8n workflows]
    N8N -.->|model fallback| OR[OpenRouter]
    Worker -.->|optional direct access| OR
    N8N -.->|integrations and notifications| Services[External services]
```

Dotted links show integrations in the broader installation, with the worker route configurable independently of the recovery relay.

## Components

| Component | Code | Role |
| --- | --- | --- |
| Adapter | `aihub/asana_adapter.py`, `aihub/asana/` | Polls one Asana project. Turns an observed *move into Ready* into one immutable assignment, moves tasks to Running / Review / Done / Failed from verified evidence, posts one marked comment per event. Stdlib only; holds the Asana token. |
| Coordinator | `api/` (PHP 8.4), `database/` (PostgreSQL 16) | Stores tasks, assignments, attempts, leases, progress events, reports and artefacts. Role-separated bearer tokens (HQ token for the adapter and operator, one token per worker). Runs as a non-owner database role. |
| Worker | `aihub/worker_client.py`, `worker_delivery.py`, `dispatch.py` | Outbound-only. Registers facts, health and provider state, claims one assignment, runs one agent CLI in a fresh Git worktree, spools the result durably, then delivers it. |
| Scheduler | `aihub/scheduler*.py` | Optional cadence engine: owner-approved definitions in an Asana *Scheduler* section create bounded work through the same Ready path. SQLite ledger for occurrences. |
| Recovery Advisor | `aihub/asana/advisor.py`, `repair.py` | Optional, off by default. One bounded model call per Ready lineage and distinct error may propose a recovery attempt or a metadata repair before a task is parked; advice is untrusted and validated. |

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
3. A worker registers its observed facts, health and provider login state, then **claims**; its effective capabilities are the owner's grants (`config/worker-grants.json`, synced from Git into `hub.worker_grants`) plus those facts, computed on demand, so a grant edit applies without re-registration. Registration payloads are limited by body size (64 KiB) and the label pattern, and a bad label is named in the error. A claim creates the
   attempt, a lease and a fencing token. A lost claim response replays the same lease.
4. The worker checks out a worktree of the example/target repository, runs the agent, spools `report.md`,
   `changes.patch`, `output.log`, `result.json` (with metrics) locally, then uploads them with digests.
5. For development tasks the worker commits, pushes the task branch and reads it back (`delivery.json`). With
   `HQ-Integrate` it squash-merges to `main` and reads `main` back (`integration.json`). The fencing token is
   re-validated before every push.
6. The adapter reads trusted receipts and an `HQ-Outcome` claim. Verified success moves the task to the accepted
   outcome. **Review** is only for a genuine owner decision (an agent's `HQ-Review`, an Advisor-confirmed decision, or a
   pushed branch awaiting a check when no integration was requested); every technical stop (missing access, quota,
   failed validation, an unverified `owner_action`, unresolved unknown effects) ends **Failed** with the precise blocker.
   An exit code of 0 alone never closes a task.

## Task flow

```mermaid
sequenceDiagram
    participant O as Operator
    participant A as Asana
    participant D as Adapter
    participant C as Coordinator
    participant W as Worker
    participant G as Git remote
    O->>A: move task to Ready
    D->>A: poll, read description and owner comments
    D->>C: POST assignment (idempotent)
    W->>C: claim (lease, fencing token)
    W->>W: run agent in a fresh worktree
    W->>C: upload report, patch, result
    W->>G: push branch, optional squash to main, read back
    D->>C: read receipts and HQ-Outcome
    D->>A: Done, or Review / Failed with one comment
```

## Amendments, continuation and recovery

| Mechanism | Behaviour | Status in this distribution |
| --- | --- | --- |
| Owner amendments | The current description and new owner comments are read before start and before closure. Unstarted work is replaced by a linked assignment; finished work receives a linked delta continuation. Changed gate or routing directives are re-evaluated and a pending gate keeps the amendment waiting. | Implemented, offline-tested |
| Continuation | One per distinct `error` key, from the original brief; unknown effects get a non-mutating reconciliation instead of a replay. | Implemented, offline-tested |
| Metadata repair | An unambiguous format error in an `HQ-Worker`, `HQ-Agent` or `HQ-Access` value (such as trailing prose) is repaired deterministically; only a registered value can result and scope is unchanged. With the advisor enabled, it may propose the value, validated in code. | Implemented; advisor part optional |
| Recovery Advisor | Consulted only before an otherwise imminent Review or Failed move. It treats `owner_action` and `HQ-Review` as claims to challenge and, on verbatim evidence of an owner-free route, queues at most one linked recovery attempt per distinct error, preferring a different method. Worker selection is validated by the adapter against the registered workers and the task's own requirements (the advice names a `route_id`, never an invented capability); a rejected placement gets one bounded correction with the validator's reason, and the chosen worker is enforced as a `worker:` requirement at claim time. It never waives acceptance or `HQ-Approval`. | Optional, **disabled by default**; tested with fixtures, no live relay |
| Capability routing | A pin or `ssh:` requirement that no registered worker can ever offer parks the task with one comment instead of running elsewhere; a continuation reroutes once on a conclusive gap (canonical `needs`, or a canonical label named in the outcome's evidence that a worker offers). The same error on a newly validated route is a different method. Routing only, never a grant. | Implemented, offline-tested; `site_requirements` optional |
| Emergency stop | `--stop <task\|all\|status>` or a drag to Planning cancels active assignments: queued work ends at once, a leased attempt stops at its next heartbeat and skips Git delivery. Reports and partial effects are kept; unknown effects are never touched; no continuation, recovery or dispatch follows until a new Ready move. | Implemented, tested against the PHP coordinator |
| No-change delivery proof | A continuation with no diff reuses the first trusted `delivery.json` / `integration.json` pair of its linked chain (at most five hops) and deploys only targets not yet deployed at that main SHA, once, for the verified head. | Implemented, offline-tested |
| Scheduler | Owner-approved definitions create bounded work through the same Ready path. | Optional; needs `scheduler_state` |

When the Recovery Advisor is disabled, absent or has no relay configured, the adapter takes the ordinary path and the Review comment is unchanged.

## Failure behaviour

| Event | Behaviour |
| --- | --- |
| Duplicate polls / adapter restart | Same `request_key`, same assignment, no second launch. |
| Scope edited after Ready | The attempt brief stays unchanged. Current description and new owner comments are checked before start and before closure; unstarted work can be replaced, and completed work can receive a linked delta continuation. Worker reports and automatic comments are excluded. New gate or routing directives follow their existing enforcement path. |
| Worker offline | Assignment stays queued; one launch when a matching worker returns. |
| Worker crash or lost lease | Lease expires → attempt `unknown`. Never replayed automatically; needs `reconcile` by the operator. |
| Stale worker after lease loss | Fencing token rejected on heartbeat, upload and delivery; the agent process group is killed. |
| Coordinator unreachable | Results stay in the worker's spool (`state/pending`) and are delivered when it returns. |
| Quota / rate limit | Recorded as provider state; assignment waits or routes to another provider if the brief allows. With one provider, it waits. |
| Incomplete run with progress | One automatic continuation per distinct reported `error`. A repeated identical error on the same route, or no progress, ends Failed with the blocker; `HQ-Review` (a genuine decision) goes to Review. `owner_action` is an unverified claim and is Failed if no authorised route resolves it. |
| Unknown effects | One linked, non-mutating reconciliation under the same authorisation, even after an unrelated earlier recovery; nothing is replayed and never a second one for the same unknown effects. Unresolved, the task ends Failed; a new Ready move re-arms it. |
| Owner stop | Active assignments are cancelled and the coordinator refuses a new one for the task while an older attempt is still stopping (`409 stop_pending`). A report arriving after the stop ends `cancelled` with the report kept. |
| Provider quota at start | A quota error within a minute of start on an untouched workspace is reported `not_started`: the authorisation is not spent. |

## Data model

Schema `hub` (migrations `001`–`006`, SHA-256 ledger in `public.hub_schema_migrations`; applied files must never
be edited): `tasks`, `task_attempts`, `reports`, `assignments`, `assignment_attempts`, `artifacts`, `workers`,
`worker_provider_status`, `worker_submissions`, `progress_events`. Asana remains the only task register; the
database holds coordination and evidence, not a competing queue.

## API surface

`GET /health` · `/v1/tasks`, `/v1/tasks/{id}`, `/v1/tasks/{id}/reports`, `/v1/reports/{id}` ·
`POST /v1/assignments` (`409 stop_pending` while an older attempt of the task is stopping), `GET /v1/assignments/{id}`, `POST /v1/assignments/{id}/cancel|reconcile` (cancel is idempotent),
`GET /v1/artifacts/{id}`, `GET /v1/workers` (HQ token) · `POST /v1/worker/register|providers|claim`,
`/v1/worker/attempts/{id}/heartbeat|artifacts|complete` (worker token). Neither token works on the other's routes.
