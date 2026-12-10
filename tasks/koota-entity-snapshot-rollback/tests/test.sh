#!/usr/bin/env bash
set -euo pipefail

# Preserve the original 1,800s shared verifier budget, with ten seconds
# reserved for terminating workers and collecting the native reports.
export KOOTA_SUITE_DEADLINE=$((EPOCHSECONDS + 1790))

export APP_DIR="${APP_DIR:-/app}"
export TESTS_DIR="${TESTS_DIR:-/tests}"
export ARTIFACTS_DIR="${ARTIFACTS_DIR:-/logs/artifacts}"
export VERIFIER_DIR="${VERIFIER_DIR:-/logs/verifier}"
mkdir -p "$VERIFIER_DIR"

# Each invocation owns a fresh log directory. Stale reports must never be scored.
if [[ -n "$(find "$VERIFIER_DIR" -mindepth 1 -maxdepth 1 ! -name test-stdout.txt ! -name test-stderr.txt -print -quit)" ]]; then
    echo "[verifier] Log directory is not empty: $VERIFIER_DIR" >&2
    exit 6
fi

cd "$APP_DIR"
python3 -I "$TESTS_DIR/prepare.py"
[[ ! -f "$VERIFIER_DIR/reward.json" ]] || exit 0
if [[ -f "$TESTS_DIR/runtime.env" ]]; then
    source "$TESTS_DIR/runtime.env"
fi

# Some frameworks size their worker pools from CPU affinity, ignoring cgroup quotas.
if command -v taskset >/dev/null; then
    cpu_list=$(python3 -c 'import os; cpus = sorted(os.sched_getaffinity(0)); print(",".join(map(str, cpus[:4])) if len(cpus) > 4 else "")')
    if [[ -n "$cpu_list" ]]; then
        exec taskset -c "$cpu_list" bash "$TESTS_DIR/eval.sh"
    fi
fi
exec bash "$TESTS_DIR/eval.sh"
