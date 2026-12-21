#!/usr/bin/env bash
# Run the end-to-end harness N times in a row and summarise (for judging flakiness).
#
#   ./run-repeat.sh [N] [run-headless.sh options]      (default N = 3)
#
# One line per run: exit status, checks, failures, duration, load average at the start. The full
# output of every run goes to $KIPLY_REPEAT_LOGS (default: a new directory under /tmp that is kept).
# Exit status is non-zero if any run failed.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
runs="${1:-3}"
[[ "$runs" =~ ^[0-9]+$ ]] && shift || runs=3
logs="${KIPLY_REPEAT_LOGS:-$(mktemp -d /tmp/kiply-gext-repeat-XXXXXX)}"
mkdir -p "$logs"
failed=0
for ((i = 1; i <= runs; i++)); do
    start=$SECONDS
    "$here/run-headless.sh" "$@" >"$logs/run$i.log" 2>&1
    status=$?
    summary="$(grep -E '^[0-9]+ checks, ' "$logs/run$i.log" | tail -1)"
    load="$(grep -m1 '^load average at start' "$logs/run$i.log")"
    echo "run $i: exit $status, ${summary:-no summary}, $((SECONDS - start)) s; ${load:-}"
    [[ $status -eq 0 ]] || failed=$((failed + 1))
done
echo "logs: $logs"
echo "$((runs - failed)) of $runs runs green"
[[ $failed -eq 0 ]]
