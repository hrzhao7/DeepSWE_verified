# Source from eval.sh for framework commands that write a JUnit report.
record_phase() {
    local phase=$1 report=$2 rc
    shift 2
    if "$@"; then
        rc=0
    else
        rc=$?
    fi
    printf '%s\t%s\t%s\n' "$phase" "$rc" "$report" >> "${VERIFIER_DIR}/execution.tsv" || return 6
    return "$rc"
}
