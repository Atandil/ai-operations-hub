# Changelog

Dates are the publication date (UTC). The public edition is a portable subset of the creator's private installation; each entry lists only what was ported, tested here and is safe to publish. Client integrations, private hosts, credentials, internal records and operational notification code are never included.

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
