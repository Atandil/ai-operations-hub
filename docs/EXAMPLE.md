# Worked example and recorded evidence

## What it does

`examples/run-local-example.sh` runs one representative task end to end against the Compose coordinator:

1. creates a disposable bare Git repository and clone (`data/example/`);
2. starts a real worker loop (`aihub.worker_client`) with one provider;
3. `scripts/acceptance.py` creates a native task and a write-capable assignment — *"create
   `acceptance/<nonce>.md` containing one line"* — and waits;
4. the worker claims, runs the agent in a fresh worktree, uploads `report.md`, `changes.patch`, `output.log`,
   `validation.json`, `result.json`, then commits, pushes the task branch and reads it back;
5. the script retrieves every artefact through the API, checks its SHA-256, and verifies 21 conditions: exactly
   one attempt, requested provider, nonce present in the full report, no agent permission denials, the patch
   contains the expected line, **only** the expected file changed, branch pushed, stored report envelope
   references the artefact digests, and the remote branch head equals the reported commit.

`AGENT=synthetic` (default) substitutes a deterministic test double for `claude`; it proves the protocol and costs
nothing but says nothing about a model. `AGENT=real` uses the logged-in `claude` CLI.

The example uses the coordinator's native task API, not Asana. The Asana adapter drives the same assignment API.

## Recorded run (real Claude Code 2.1.310, 30 November 2026, Linux, loopback)

Files in [`evidence/example-run/`](evidence/example-run/): `receipt.json` (all 21 checks `passed`), `report.md`,
`changes.patch`, `delivery.json`, `integration.json`, `result.json`, `validation.json`. `output.log` is omitted
because it contains a provider session identifier.

| Item | Value |
| --- | --- |
| Result | assignment `completed`, one attempt, provider `claude`, worker `worker-1` |
| Change | one new file, one added line (`changes.patch`); no other file touched |
| Delivery | branch pushed, `remote_verified: true`, remote head equals reported commit `2848067…` |
| Wall time | 6.7 s (agent 6.4 s, worker pre/post 0.3 s) |
| Tokens | 6 input, 329 output, 22,787 cache-creation, 71,089 cache-read; 3 turns |
| Notional cost | 0.10 USD as reported by the CLI (informational; the run used a subscription, not an API key) |

A first real run (`evidence/receipt-first-run-shell-denied.json`) **failed one check** by design: the task asked
the agent to run `test -s`, and the worker's default policy denies shell access, so the receipt recorded the
denied command. The example task was then changed to need no shell; the policy was not relaxed.

## Reproduce

```sh
sh deploy/prepare.sh && docker compose -f deploy/compose.yaml up -d --build
AGENT=real ./examples/run-local-example.sh      # or omit AGENT for the synthetic double
cat data/example/receipt.json
```

## Anonymised usage evidence

Updated 15 December 2026. The 9 December 2026 figures are kept below as the earlier dated snapshot.

In roughly seven weeks (25 October to 15 December 2026), a single operator used the private installation this edition was extracted from across about 390 distinct tasks, covering software delivery, integrations, audits and content work. In a tracked cohort of 230 tasks first assigned from 25 November 2026, 222 (97% rounded) had reached a completed workflow stage by 15 December; 205 (89%) had a strict, worker-verified success. Of the 230, 126 had at least one unsuccessful attempt and 118 of those were completed later.

**Review is not failure.** None of the 230 is waiting in Review at the time of reading; 49 passed through it on the way to another outcome. Five are deliberately deferred in planning, two were still running and one card could not be read. None is in a failed state, although one task that had failed earlier was closed by the owner after further work.

**What the figures do not show.** A completed task means the tracker shows it closed, not that it produced a commercial result. About 57% of completed tasks needed no owner re-start after the first assignment, and 114 owner re-starts followed a technical stop, so the system is not autonomous end to end. Cost is recorded for 78% of assignments only and token savings were not measured. No revenue, enquiry, time-saving or return-on-investment figure exists, and owner time was not recorded. Figures come from the private installation's task tracker and execution receipts, contain no task content or identifiers, and are not a benchmark of this edition.

### One recovery, step by step (15 December 2026)

A generic case from the same installation, with no task content. A coding task ran on one worker, which lost its lease before reporting: the coordinator recorded the outcome as `unknown` and queued a non-mutating reconciliation attempt instead of replaying anything. A second worker finished the work, passed its tests and read the integrated `main` back, then reported incomplete because it asked for an access label that is not registered. The Recovery Advisor (advisory, validated against evidence) pointed to a registered route the same worker already held. The continuation, queued with that route, compared the deployed files with the integrated `main` by hash, found them already deployed and did not redeploy, then completed the remaining step and closed the task. The whole sequence took about 15 minutes with no owner action. It is one case, not a rate.

### Earlier snapshot (9 December 2026)

In roughly six weeks (25 October to 9 December 2026) the same operator handled around 320 distinct tasks. In a tracked cohort of 157 tasks first assigned from 25 November 2026, 147 (94% rounded) had reached a completed workflow stage by the 9 December report, and 60 of them reached verified success after a subsequent assignment. For tasks with a verified success, the median time from authorisation to that result was about 18 minutes. The installation's `main` held 345 worker-delivered commits (25 October to 8 December). A commit is not a task, and the 60 are not a count of automatic recoveries.
