#!/bin/sh
# Test tiers. No argument: every module (the protocol tests need php with pdo_pgsql and PostgreSQL server binaries,
# and skip themselves otherwise). With module names: only those, e.g. `scripts/test.sh dispatch registry`.
cd "$(dirname "$0")/.." || exit 2
MODULES="registry worker_health version dispatch scheduler asana_adapter asana_amendments required_artifacts recovery_advisor worker_fence opencode git_delivery delivery_guard worker_protocol"
[ $# -gt 0 ] && MODULES="$*"
status=0
for name in $MODULES; do
    out=$(python3 -m unittest "tests.test_${name#test_}" 2>&1); code=$?
    if [ $code -eq 0 ]; then echo "ok    $name  ($(echo "$out" | grep -E '^(Ran|OK.*skipped)' | tr '\n' ' '))"
    else echo "FAIL  $name"; echo "$out" | tail -20; status=1; fi
done
exit $status
