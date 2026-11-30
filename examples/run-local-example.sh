#!/bin/bash
# One end-to-end run against a coordinator started with deploy/compose.yaml:
#   native task -> assignment -> worker claim -> agent run -> report/patch/artefacts -> push to a disposable
#   repository -> independent verification -> receipt JSON.
# AGENT=synthetic (default) uses a deterministic test double; AGENT=real uses your logged-in `claude` CLI.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$PWD
SECRETS=${HUB_SECRETS_HOST_DIR:-$ROOT/data/secrets}
DIR=${EXAMPLE_DIR:-$ROOT/data/example}
URL=${HUB_URL:-http://127.0.0.1:8080}
AGENT=${AGENT:-synthetic}
rm -rf "$DIR"; mkdir -p "$DIR"
git init --quiet --bare -b main "$DIR/origin.git"
git clone --quiet "$DIR/origin.git" "$DIR/clone" 2>/dev/null
( cd "$DIR/clone" && git config user.name "Example" && git config user.email "example@example.invalid" \
  && echo "# Example repository" > README.md && git add README.md && git commit --quiet -m "Initial commit" && git push --quiet origin main )
if [ "$AGENT" = synthetic ]; then export PATH="$ROOT/examples/synthetic-agent:$PATH"; fi
export HUB_HQ_TOKEN=$(cat "$SECRETS/hq-token")
worker() {
  python3 -m aihub.worker_client --url "$URL" --allow-loopback-http --token-file "$SECRETS/worker-token-worker-1" \
    --state "$DIR/state" --workdir "$DIR/work" --provider claude --repo "$DIR/clone" --push --no-web
}
( for _ in $(seq 1 240); do worker >> "$DIR/worker.log" 2>&1 || true; sleep 2; [ -f "$DIR/done" ] && break; done ) &
LOOP=$!
trap 'touch "$DIR/done"; kill $LOOP 2>/dev/null || true' EXIT
python3 scripts/acceptance.py --url "$URL" --allow-loopback-http --out "$DIR/receipt.json" \
  --git-remote "$DIR/origin.git" --save-artifacts "$DIR/artifacts" --wait 300
echo "Receipt: $DIR/receipt.json   Artefacts: $DIR/artifacts   Worker log: $DIR/worker.log"
