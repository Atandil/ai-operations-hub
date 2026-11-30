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

The private installation this was extracted from recorded 197 worker-delivered attempt commits on its `main`
between 25 October and 30 November 2026 (about five weeks, single operator). This is an aggregate count taken from
Git history; no task content, identifiers or client material is included, and it is not a performance benchmark.
