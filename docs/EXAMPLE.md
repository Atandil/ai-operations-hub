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

The private installation this edition was extracted from has run since 25 October 2026 with a single operator. All figures below are aggregates taken from its Git history, execution records and delivery receipts at 9 December 2026 (about six weeks). They contain no task content, identifiers or client material. They describe that private installation, not a benchmark of this edition, and your results will differ.

**Delivered work.** The installation's `main` holds 345 worker-delivered attempt commits (25 October to 8 December). The earlier figure of 197 counted the same thing, one squashed commit per worker attempt, up to 30 November at 14:14 UTC. The 148 added since then include the busiest week so far. A commit is not a task: the work covered roughly 320 distinct tasks across internal platform work, website and storefront engineering, marketing and content, security reviews and integrations, and many tasks needed more than one attempt.

**Execution.** Of about 750 assignments (one per owner authorisation, excluding test and synthetic work), 98% started an attempt. Typical timings were a median of about one minute waiting for a worker and about two minutes of worker time per attempt (90th percentile: 15 and 7 minutes). Attempts ran on two workers using two model providers; scheduled jobs such as notifications run without a model.

**Outcomes.** Verified outcomes can only be defined from late November, when workers began reporting a final outcome signal. For the 157 tasks first assigned from then on, 85% reached a verified success so far: 34% (53/157) had a single assignment that ended in verified success, and for 38% (60/157) a later assignment reached verified success after the first assignment did not. The median time from authorisation to first verified success was about 18 minutes (90th percentile under five hours). Roughly 60% of verified successes changed files in Git; the remainder were analyses, audits or operational actions with a written report. Deployments were requested for a minority of tasks and counted only with a recorded deployment proof.

**What is not measured.** There is no record of owner time, so no hours saved are claimed. Cost was recorded for about three quarters of attempts and is a usage estimate under subscription billing, not cash spend. Counts of fully autonomous tasks are only bounded: recorded history shows no owner action for a minority and a confirmed or signalled intervention for a small share, with the rest unknown. These figures come from a private measurement module that is not part of this edition; the edition contains the coordinator, workers, scheduler and receipts that produce the underlying records, but not the private monitoring, mail, chat and multi-project components the installation also used.
