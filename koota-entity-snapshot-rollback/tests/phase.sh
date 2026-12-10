# Source from eval.sh for framework commands that write a JUnit report.
record_phase() {
    local phase=$1 report=$2 rc
    shift 2
    local remaining=$((KOOTA_SUITE_DEADLINE - EPOCHSECONDS))
    if (( remaining <= 0 )); then
        echo "[verifier] Shared deadline exhausted before $phase" >&2
        rc=124
    elif timeout --kill-after=2s "${remaining}s" "$@"; then
        rc=0
    else
        rc=$?
    fi
    printf '%s\t%s\t%s\n' "$phase" "$rc" "$report" >> "$VERIFIER_DIR/execution.tsv"
}
