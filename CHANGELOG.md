# Changelog

Dates are the publication date (UTC). The public edition is a portable subset of the creator's private installation; each entry lists only what was ported, tested here and is safe to publish. Client integrations, private hosts, credentials, internal records and operational notification code are never included.

## 2026-12-22

### Changes and benefits

- **Recovery Advisor fix.** Assignment ids were compared as text against numbers, so recovery outcomes were never recorded and a failed recovery was not consulted again.
- **Security notes corrected.** [Security](docs/SECURITY.md) now states which tokens an agent receives and what `--agent-shell` removes.
- Amendment comment no longer claims unchanged routing.
- **OpenCode as an optional third agent** ([Providers](docs/PROVIDERS.md)): routing, worker and dispatch now use it. Requires migration `010`.

### Limitations

- OpenCode is opt-in and covered by offline tests only; it has not been run from the public distribution.

## 2026-12-19

Ports the worker capability model from the original installation and removes the old self-declared capability list, including its 50-label limit.

### Changes and benefits

- **Server-side grants.** What a worker may do (`api:*`, `ssh:*`, `sudo:*`, `repo:*`, `git:*`, `web:*`, `deploy:*`, any other label) is declared by the owner in `config/worker-grants.json` (see the placeholder `config/worker-grants.example.json`), synced idempotently into `hub.worker_grants` by `api/bin/sync-worker-grants.php` (run by `deploy/init.php`). A worker can no longer grant itself a permission; a grant edit takes effect without re-registration. Worker-observed evidence (token, push key, deploy hook, web access) must also be reported for those grants to count.
- **Facts, denied probes and health are separate fields** of the registration (`facts`, `denied`, `health`). Health is a small object stored on its own, never competes with capability labels, and an invalid one is dropped and reported (`health_rejected`) instead of failing the registration.
- **Clear register errors.** A rejected registration names the reason (`not_a_list`, `too_many`, `bad_label` with the index and the offending label). The label-count ceiling is replaced by the 64 KiB body limit plus the label pattern.
- **Convergence is independent of registration.** A failed registration is logged and the worker still converges between jobs; it then does not claim.
- **Removed:** the capability alias map and the `--capability` / `--advertise-ssh-config` options, the stored `capabilities` list and schema marker.

### Compatibility

- New migrations `007`, `008`, `009` (same numbers as the original installation). A fresh install starts with the new model; there is no conversion step and no legacy handling. Workers must be updated together with the coordinator (`capabilities` registration payloads are rejected).

### Limitations

- Verified offline with the public test suite (including a clean-database `deploy/init.php` run) and a fresh-clone privacy gate. The original installation's service probes for denied routes are not ported; `denied` is accepted by the API and sent empty.

## 2026-12-15

Ports two fixes made in the original installation since the previous refresh and refreshes the usage evidence.

### Changes and benefits

- **Retry after a deployment that stopped early.** A deploy-only continuation may reuse the predecessor's verified integration, so nothing is merged twice, when a hook explicitly proved it stopped before changing the target, and only while the checkout is still the remote `main` tip. A fresh Asana Ready authorisation on the same task counts as a linked predecessor. An untrustworthy chain (unlinked task, missing or mismatching receipts, moved `main`) now fails with a stated reason instead of a generic one.
- **Report-less script jobs.** A registry job that writes no report is closed as a success only from its own `result.json` (known job, exit code 0, valid `complete`); any other result gives no claim, so a genuine failure stays a failure.
- **Usage evidence.** `docs/EXAMPLE.md` carries the 15 December 2026 figures with the 9 December snapshot kept, their limitations, and one generic recovery case.

### Compatibility

- No API or database change.

### Limitations

- Verified offline with the public test suite and a fresh-clone privacy gate; deployment reuse uses fixtures, not live services. The usage figures describe the private installation and are not a benchmark.
- **Not ported:** the Asana gateway and Scheduler administration, the local-takeover handback, the free-text OpenRouter job, the deterministic mail pre-filter and job-intelligence tooling (specific to a private mailbox and its rules), release scripts for specific sites, and all client, project-specific and deployment-hook integrations. Recovery Advisor and capability-routing behaviour is unchanged since the 14 December edition.

## 2026-12-14

Ports the bounded-convergence and deterministic post-session handling fixes made in the original installation since the previous refresh.

### Changes and benefits

- **Fresh, fail-closed convergence evidence.** A `hub-worker` target only counts as converged when each offering worker registered within 15 minutes and reports the integrated main (or a main it has since seen). A malformed receipt, or one without the integration and remote read-back flags, holds the task instead of closing it.
- **Compact revision label.** Workers register one `health:v1:revision:<time>.<sha>` label, placed first so it survives a nearly full capability list; it alone proves freshness and the running revision.
- **Bounded wait.** A target that has not converged six hours (`convergence_timeout_seconds`) after the integration receipt arrived now fails with a short reason instead of holding the task indefinitely.
- **Post-session delivery.** An incomplete run whose only pending items are deployment steps the trusted receipts cover is closed as a success once the target has converged, and a continuation brief states the verified revision; mixed, owner-only or unknown-effect pending items stay incomplete.
- **Convergence between jobs.** Workers converge converging targets between jobs, not only when idle, and exit after replacing their own checkout so the next run loads the new code.

### Compatibility

- No API or database change. Older workers that lack the `revision` label are still read through `code:` and `ts:`.

### Limitations

- Verified offline with the public test suite and a fresh-clone privacy gate; convergence uses fixtures, not live services.
- **Not ported:** the Asana gateway and Scheduler administration and the dependent-task release that relies on them, the owner local-takeover handback, the per-file change-history used by the private installation's convergence check, container worker release scripts, the Human Task Manager and Telegram layer, health reports and alerts, and all client, project-specific and deployment-hook integrations.

## 2026-12-13

Ports the deterministic deployment-convergence evidence and the bounded Recovery Advisor routing diagnostics that have stabilised in the original installation since the previous refresh.

### Changes and benefits

- **Per-target convergence evidence.** A verified success whose `hub-worker` deployment is still converging now waits (task stays Running, no new assignment) until every registered worker offering the `deploy:hub-worker` hook reports the integrated main in its `health:v1:code:` label, or a later main it has already seen. Missing or silent workers cannot prove convergence. Workers register the new bounded `health:v1:` labels (`ts`, `running`, `code`/`codefiles`, cached `main`); no AI call or polling is involved. The existing `hub-adapter` `DEPLOYED_SHA` check is unchanged.
- **Bounded recovery routing.** A worker that was already used is eligible again only for a genuinely different method (a capability the earlier route lacked and the worker advertises); an identical retry is refused. A rejected placement now states why (already used with an identical method, not an authorised worker, capability not advertised, owner pin, previously used and authorised workers), so the Advisor's single correction round is informed instead of blind.
- **Continuation after a silent predecessor.** A predecessor that recorded no error identity no longer withholds a distinct-error continuation; it is stored as an explicit marker and allowed once per marker.

### Compatibility

- No API or database change. Workers advertise a few extra labels; an older worker simply cannot prove convergence, so a `hub-worker` deployment waits until it is upgraded.

### Limitations

- Verified offline with the public test suite and a fresh-clone run of the privacy gate; provider, Asana and live-host convergence use fixtures, not live services.
- **Not ported:** the Asana gateway and Scheduler administration (coordinator-executed requests read from a runtime artifact; tied to a private Scheduler layout and not independently verified as portable), the owner-prerequisite route verification that depends on it, the Human Task Manager and Telegram layer, the daily Hub health report, disk/lag thresholds and drift alerts, job-intelligence and recruitment tooling, and all client, project-specific and deployment-hook integrations.
- No other recent private change was judged generally useful.

## 2026-12-12

Ports the recovery, quota and handover improvements that have stabilised in the original installation since 2026-12-05.

### Changes and benefits

- **Quota and limit handling.** Provider-limit detection now matches real provider error signatures in the tail of the output only, so a bare "429" or the word "quota" in ordinary code, documentation or a report no longer blocks a provider. When a provider states a reset ("try again in 3 hours"), that time is recorded and used instead of the default cooldown (capped at seven days).
- **Handover and resume.** A continuation brief now carries a `Handover` line naming the predecessor's verified branch. The worker restores that branch itself (it must be an attempt branch and its fetched tip must equal the stated commit) and merges it onto the current main; a conflict is aborted and the attempt starts from main. If a run is killed abruptly, the worker preserves the workspace edits on the attempt branch (never main) and uploads a `delivery.json` so the reconciliation successor starts from them.
- **Context-limit exhaustion.** A run that dies because the model's context or output limit was reached is treated as an incomplete run with known effects, so a fresh session continues from the preserved branch rather than the task failing.
- **Atomic reconciliation.** A non-mutating reconciliation attempt may close an `unknown` predecessor in the same transaction (`reconcile_previous` on `POST /v1/assignments`), fencing out the old token so there is never a second live writer. A reconciliation cut short by a provider limit is retried after the cooldown, at most three times per lineage.
- **Latest owner scope at completion.** Deployment obligations are re-read from the current task description. A completed run is not closed when the current scope requires a deployment the trusted receipts do not show, and a no-change run that failed only because of a deployment the owner has since removed is accepted. Amendment blocks in a brief no longer resurrect delivery directives that the replacement description removed.
- **Deploy routing.** `HQ-Deploy: NAME` routes the task to a worker that registered the `deploy:NAME` hook from the start, when one exists.
- **Safer convergence check.** A missing or unreadable `DEPLOYED_SHA` marker can no longer count as converged. Agent child processes no longer inherit the Hub's `GIT_SSH_COMMAND` for project repositories.

### Compatibility

- Additive API field (`reconcile_previous`, optional); no database migration. Upgrade coordinator and adapter together; workers can follow.
- Behaviour change: a lost-worker attempt now gets one reconciliation attempt before ending Failed, and quota detection is stricter (fewer false positives).

### Limitations

- Verified offline with the public test suite (12 modules, including the coordinator protocol tests and an end-to-end quota, resume and Done scenario against a disposable ledger) and a fresh-clone run of the privacy gate; provider and Asana paths use fixtures, not live services.
- **Not ported:** the Human Task Manager (a Telegram module with its own SQLite store, people/project config and reminders), Telegram commands and notifications, Telegram-based task creation and its stop command, the `OWNER` title convention, Asana read-cache expiry for long-lived bots, a forced-command SSH probe table, SSH alias exclusion, the model choice for the Advisor's free fallback, and all client, project-specific and deployment-hook integrations. They depend on private services, data or configuration.
- No other recent private change was judged generally useful.

## 2026-12-05

Simplifies the delivery gate and makes Recovery Advisor worker placement validated and enforced.

### Changes and benefits

- **Lint never blocks delivery.** Ruff findings are advisory only (printed when ruff is installed); a worker without Ruff or `pip` delivers exactly as before. The merge-tree check now always compiles the changed Python files (nothing is executed) and refuses a syntax error, with main unchanged. The functional check, the changed `tests/test_*.py` modules, stays opt-in (`--pre-integration-check`) and blocks only on a failing test.
- **Validated worker selection.** The Advisor now picks a `route_id` from the registered workers whose capabilities satisfy the task's original (or newly amended) requirements; invented or unsatisfiable capabilities are rejected. The selected worker is added as a `worker:` requirement, so only that worker can claim the recovery attempt (covered by a coordinator-to-claim protocol test). An inferred placement is never mistaken for an owner requirement on later recoveries.
- **One bounded correction.** If the validator rejects a proposed placement and an unused alternative exists, the Advisor gets exactly one further call with the validator's reason before dispatch (at most two calls per case; the intent is journalled first, so a crash never asks twice).
- **Simpler continuation routing.** `needs` labels are normalised (case and whitespace) and must be known to a registered worker; malformed or unregistered needs stop with one precise reason instead of a prescribed owner action. Unknown effects keep their original route. Stale per-case "Your action" wording was removed, and an owner prerequisite reported by an agent is described as unverified.
- **Amendments and recoveries.** A recovery attempt's brief is rebuilt from the original scope plus the latest owner amendment, so recovery evidence cannot displace owner scope, and a changed owner directive re-routes the recovery. An owner move during an Advisor call is honoured.

### Compatibility

- No database migration, protocol change or packaging change. Upgrade the adapter; the coordinator is unaffected.
- Behaviour change: Ruff findings no longer block integration, and a syntax error now does. Existing configurations keep working.

### Limitations

- Verified offline with the public test suite (284 tests) and a clean Docker Compose run; the Advisor and Asana paths use fixtures, not live services.
- The optional exclusion of command-only SSH aliases from advertised capabilities is not ported; SSH config aliases remain opt-in via `--advertise-ssh-config`.
- Client integrations, notifications, monitors, n8n workflows and the OpenRouter extraction job remain in the private installation and are not distributed. No other recent private change was judged generally useful.

## 2026-12-04

Ports the recovery, stop and delivery-proof behaviour that has stabilised in the original installation since the 2026-12-01 release.

### Changes and benefits

- **Review is reserved for owner decisions.** A task now ends in **Review** only when the agent asks for a decision (`HQ-Review`), the Recovery Advisor confirms an owner decision, or a pushed branch awaits the owner when no integration was requested. Every technical stop (missing access, quota, failed validation, an unverified `owner_action`, unresolved unknown effects) ends in **Failed** with the precise blocker. The operator reads one queue of genuine decisions instead of triaging technical failures there.
- **Emergency stop.** `python3 -m aihub.asana_adapter --config … --stop <task|all|status>` (and dragging a task to Planning) cancels active assignments. Queued work ends at once; a leased attempt is stopped at its next heartbeat and its Git delivery is skipped. Reports and changes already made are kept, unknown effects are never touched, and no continuation, recovery or new dispatch follows. The coordinator refuses a new assignment for a task while an older attempt is still stopping (`409 stop_pending`). A new move into Ready authorises work again.
- **Capability routing.** A pinned worker or `ssh:` requirement that no registered worker can ever offer parks the task with one actionable comment instead of running elsewhere. A continuation can reroute once on a conclusive gap from a canonical `needs` label, or from a canonical label named in the outcome's own evidence that a registered worker offers (routing only, never a grant). The same error on a newly validated route counts as a different method. Optional `site_requirements` maps a host name to an access label for first routing.
- **Reconciliation.** Unknown effects get one non-mutating reconciliation even after an unrelated earlier recovery, but never a second one for the same unknown effects. A provider quota error within a minute of start on an untouched workspace is reported as `not_started`, so the authorisation is not spent.
- **No-change delivery proofs.** A continuation with no diff can reuse the first trusted `delivery.json` and `integration.json` pair in its linked chain (a failed no-diff hop is walked past, at most five). Targets already deployed at that main SHA are reused; remaining targets are deployed once for the verified head, which must contain that SHA and still be the remote tip. Nothing is merged or deployed twice.
- **Delivery authorisation.** A bare `HQ-Delivery: integrate` is accepted as `{"integrate":"main"}`; the lease is re-checked before each deploy step. An optional `--pre-integration-check` runs Ruff (if installed) and the changed test modules on the merge tree before main is touched.
- **Live amendments and Advisor.** The Advisor context and worker rules now state the Failed/Review split and that `owner_action` is an unverified claim; a model's owner flags never override a concrete authorised route.

### Compatibility

- No database migration. Coordinator and adapter should be upgraded together (new `stop_pending` response; `cancel` of an already cancelled assignment is now idempotent).
- Behaviour change: tasks that previously went to Review for a technical reason now go to Failed. Add a `Failed` section to the Asana project (Review is used instead if it is missing, as before).
- The minimal single-provider setup is unchanged. The Advisor stays off unless configured; `--pre-integration-check` and `site_requirements` are opt-in.

### Limitations

- Verified offline with the public test suite and a clean Docker Compose run; the Advisor and Asana paths use fixtures, not live services.
- Telegram and mail notifications, daily digests, uptime and mail monitors, n8n workflows and the bounded OpenRouter extraction job remain part of the private installation and are not distributed. The adapter exposes `notify_outcome` as an extension point.
- Operational limits are unchanged: one operator, one Asana project, one coordinator, no failover; see [Scope](docs/SCOPE.md).

## 2026-12-01

Recovery Advisor, distinct-error continuation, non-mutating reconciliation, deterministic metadata repair and amendment re-routing; minimal-setup documentation.

## 2026-11-30

Initial public release (v0.1 release candidate).
