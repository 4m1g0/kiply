#!/usr/bin/env bash
# Run every Kiply test suite that needs neither a browser nor a GNOME session.
#
#   tests/run_all.sh [--e2e]
#
#   python    python3 -I -W error::ResourceWarning -m unittest discover -s tests     (all tests/test_*.py)
#   web       node --test tests/js/*.test.mjs                                        (UI helpers and views)
#   chrome    node --test chrome-extension/test/*.test.mjs                           (pure-logic unit tests)
#   gnome     gnome-extension/test/run-unit.sh                                       (sender.js under gjs)
#
# The heavy end-to-end harnesses are skipped unless --e2e is given: they start a throw-away headless
# GNOME Shell (about 5 minutes) and a throw-away headless Chrome (about 7 minutes) in temporary
# directories with their own D-Bus and profile. They never touch your session, but they use a lot of CPU.
#
# Exit status: 0 when every stage that ran passed, 1 otherwise. A stage whose tool is missing is skipped
# and listed; it does not fail the run.
set -euo pipefail

E2E=0
for arg in "$@"; do
  case "$arg" in
    --e2e) E2E=1 ;;
    -h | --help)
      sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      printf 'unknown option: %s (try --help)\n' "$arg" >&2
      exit 2
      ;;
  esac
done

ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
cd -- "$ROOT"

failures=()
skipped=()
passed=()

run_stage() { # run_stage NAME COMMAND [ARG...]
  local name=$1
  shift
  printf '\n==== %s\n' "$name"
  if "$@"; then
    printf -- '---- %s: ok\n' "$name"
    passed+=("$name")
  else
    printf -- '---- %s: FAILED\n' "$name"
    failures+=("$name")
  fi
}

skip_stage() { # skip_stage NAME REASON
  printf '\n==== %s\n---- skipped: %s\n' "$1" "$2"
  skipped+=("$1")
}

if command -v python3 >/dev/null 2>&1; then
  run_stage python python3 -I -W error::ResourceWarning -m unittest discover -s tests
else
  skip_stage python "python3 not found"
fi

shopt -s nullglob
web_tests=(tests/js/*.test.mjs)
chrome_tests=(chrome-extension/test/*.test.mjs)
shopt -u nullglob

if ! command -v node >/dev/null 2>&1; then
  skip_stage web "node not found"
  skip_stage chrome "node not found"
else
  if ((${#web_tests[@]})); then run_stage web node --test "${web_tests[@]}"; else skip_stage web "no tests/js/*.test.mjs yet"; fi
  if ((${#chrome_tests[@]})); then run_stage chrome node --test "${chrome_tests[@]}"; else skip_stage chrome "no chrome-extension/test/*.test.mjs"; fi
fi

if command -v gjs >/dev/null 2>&1 && [[ -x gnome-extension/test/run-unit.sh ]]; then
  run_stage gnome gnome-extension/test/run-unit.sh
else
  skip_stage gnome "gjs or gnome-extension/test/run-unit.sh not found"
fi

if ((E2E)); then
  if [[ -x gnome-extension/test/run-headless.sh ]]; then
    run_stage gnome-e2e gnome-extension/test/run-headless.sh --quick
  else
    skip_stage gnome-e2e "gnome-extension/test/run-headless.sh not found"
  fi
  if [[ -f chrome-extension/test/run_e2e.py ]] && command -v python3 >/dev/null 2>&1; then
    run_stage chrome-e2e python3 chrome-extension/test/run_e2e.py
  else
    skip_stage chrome-e2e "chrome-extension/test/run_e2e.py or python3 not found"
  fi
else
  skip_stage gnome-e2e "heavy; pass --e2e"
  skip_stage chrome-e2e "heavy; pass --e2e"
fi

printf '\n==== summary\n'
printf 'passed : %s\n' "${passed[*]:-none}"
printf 'skipped: %s\n' "${skipped[*]:-none}"
if ((${#failures[@]})); then
  printf 'FAILED : %s\n' "${failures[*]}"
  exit 1
fi
printf 'all stages that ran passed\n'
