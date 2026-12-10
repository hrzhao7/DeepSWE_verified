#!/bin/bash
set -euo pipefail
trap 'if [[ ! -f "$VERIFIER_DIR/reward.json" ]]; then echo -1 > "$VERIFIER_DIR/reward.txt"; fi' EXIT

cd "$APP_DIR"
source "$TESTS_DIR/phase.sh"
command -v pytest >/dev/null
mkdir -p /tmp/test_logs
export RUN_LOG="$VERIFIER_DIR/run.log"
: > "$RUN_LOG"

for phase in base new; do
    PYTEST_ADDOPTS="-p no:cacheprovider --junitxml=$VERIFIER_DIR/$phase.xml" \
        record_phase "$phase" "$VERIFIER_DIR/$phase.xml" bash "$APP_DIR/test.sh" "$phase"
done

python3 -I "$TESTS_DIR/log_parser.py"
echo "[verifier] reward.json=$(cat "$VERIFIER_DIR/reward.json")"
mkdir -p "$VERIFIER_DIR/reports"
for report in base.xml new.xml; do
    if [[ -f "$VERIFIER_DIR/$report" ]]; then
        mv -- "$VERIFIER_DIR/$report" "$VERIFIER_DIR/reports/"
    fi
done
