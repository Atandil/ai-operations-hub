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

In roughly six weeks (25 October to 9 December 2026), a single operator used the private installation this edition was extracted from across around 320 distinct tasks, spanning software delivery, integrations, audits and content work. In a tracked cohort of 157 tasks first assigned from 25 November 2026, 147 (94% rounded) had reached a completed workflow stage by the 9 December 2026 report. Execution records also show 60 of those tasks reaching verified success after a subsequent assignment. For tasks with a verified success, the median time from authorisation to that result was about 18 minutes.

**Delivered work.** The installation's `main` holds 345 worker-delivered commits (25 October to 8 December 2026). A commit is not a task: some tasks needed more than one attempt, and the roughly 320 tasks include work that did not change files in Git, such as analyses and audits with a written report.

**Completed workflow outcomes.** The 147 are tasks the tracker shows as completed, including tasks moved to settlement. They are not all worker-verified delivery, and they are not all 320 tasks. The 60 are tasks that succeeded on a later assignment; they are not a count of automatic recoveries.

**Scope and method.** Aggregated evidence from the private installation: task-tracker states and execution receipts. The figures contain no task content, identifiers or client material. They describe that installation, not a benchmark of this edition, and your results will differ. No time saved or level of autonomy is claimed, as owner time was not recorded.
