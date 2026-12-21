#!/usr/bin/env bash
# Check that Kiply still works under the hardening of its systemd unit.
#
#   packaging/verify-sandbox.sh [--run] [--unit FILE]
#
# Without --run it only PRINTS the systemd-run command it would execute, and runs nothing.
# With --run it starts ONE short-lived transient unit in your user systemd manager (named
# kiply-sandbox-probe-<pid>, removed when it ends). The unit gets exactly the sandbox directives of the
# installed kiply.service (read from the unit file, so this cannot drift from what the daemon runs
# with) and runs packaging/sandbox_probe.py: the two private directories are writable, the rest of the home
# directory is read-only but readable, UMask and NoNewPrivileges are in effect, loopback TCP works, other
# address families are refused, and pactl / git / notify-send / the session bus still work. The optional
# ReadWritePaths entries (today only the VS Code settings directory; the Chrome extension directory is never
# granted) are reported as relaxations.
# It does not touch kiply.service, your data or your settings.
#
#   --run        really run the probe (default: print the command only)
#   --unit FILE  the unit to read the directives from
#                (default: ${XDG_CONFIG_HOME:-~/.config}/systemd/user/kiply.service)
#
# Exit status: 0 the probe passed (or nothing was run), 1 the probe failed, 2 preflight or usage error.
set -euo pipefail

RUN=0
UNIT_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/kiply.service"
while (($#)); do
  case "$1" in
    --run) RUN=1 ;;
    --unit)
      (($# >= 2)) || { echo "verify-sandbox: --unit needs a file" >&2; exit 2; }
      UNIT_FILE=$2
      shift
      ;;
    -h | --help)
      sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "verify-sandbox: unknown option: $1 (try --help)" >&2
      exit 2
      ;;
  esac
  shift
done

HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
PROBE="$HERE/sandbox_probe.py"
[[ -f $PROBE ]] || { echo "verify-sandbox: $PROBE is missing" >&2; exit 2; }
[[ -f $UNIT_FILE ]] || { echo "verify-sandbox: no unit file at $UNIT_FILE (run ./install.sh first, or pass --unit)" >&2; exit 2; }
PYTHON=$(command -v python3) || { echo "verify-sandbox: python3 not found" >&2; exit 2; }

# The directives that make the sandbox. Keep this list in step with systemd/kiply.service.in: a test
# fails when the template gains a directive that is not listed here.
readonly DIRECTIVES=(UMask NoNewPrivileges PrivateTmp ProtectSystem ReadWritePaths RestrictAddressFamilies
  LockPersonality RestrictNamespaces)

directive_value() { # directive_value KEY: the value in the [Service] section, %h expanded
  awk -v key="$1" '
    /^\[/ { in_service = ($0 == "[Service]"); next }
    in_service && index($0, key "=") == 1 { print substr($0, length(key) + 2); found = 1; exit }
    END { exit found ? 0 : 1 }' "$UNIT_FILE" | sed "s|%h|$HOME|g"
}

props=()
for key in "${DIRECTIVES[@]}"; do
  value=$(directive_value "$key") || { echo "verify-sandbox: $UNIT_FILE has no $key= in [Service]" >&2; exit 2; }
  props+=(-p "$key=$value")
done

# ReadWritePaths starts with the config dir and the data dir (see the template); the probe needs them.
read -r -a rw_paths <<<"$(directive_value ReadWritePaths)"
((${#rw_paths[@]} >= 2)) || { echo "verify-sandbox: ReadWritePaths in $UNIT_FILE lists fewer than two paths" >&2; exit 2; }
CONFIG_DIR=${rw_paths[0]}
DATA_DIR=${rw_paths[1]}
if [[ $CONFIG_DIR == -* || $DATA_DIR == -* ]]; then
  echo "verify-sandbox: the first two ReadWritePaths entries must be the mandatory directories" >&2
  exit 2
fi

# The optional entries after them (today only the VS Code settings directory) are documented relaxations of the
# sandbox: the probe checks that each grant works and says so. systemd ignores a "-" entry whose directory is
# missing; so does this.
relaxed_args=()
for entry in "${rw_paths[@]:2}"; do
  entry=${entry#-}
  [[ -d $entry ]] || continue
  relaxed_args+=(--relaxed "$entry")
done

cmd=(systemd-run --user --quiet --wait --collect --pipe --unit "kiply-sandbox-probe-$$"
  "${props[@]}"
  -- "$PYTHON" -I "$PROBE" --config-dir "$CONFIG_DIR" --data-dir "$DATA_DIR"
  ${relaxed_args[@]+"${relaxed_args[@]}"})

if ((!RUN)); then
  echo "verify-sandbox: nothing was run. The command is:"
  printf '  '
  printf '%q ' "${cmd[@]}"
  printf '\n'
  echo "Add --run to execute it (it starts one transient unit in your user systemd manager)."
  exit 0
fi

command -v systemd-run >/dev/null 2>&1 || { echo "verify-sandbox: systemd-run not found" >&2; exit 2; }
[[ -n ${XDG_RUNTIME_DIR:-} ]] || { echo "verify-sandbox: XDG_RUNTIME_DIR is not set: run this from your desktop session" >&2; exit 2; }
for dir in "$CONFIG_DIR" "$DATA_DIR"; do
  [[ -d $dir ]] || { echo "verify-sandbox: $dir does not exist (the daemon creates it; run ./install.sh first)" >&2; exit 2; }
done

echo "verify-sandbox: running one transient unit with the directives of $UNIT_FILE"
if "${cmd[@]}"; then
  echo "verify-sandbox: the daemon's tools work under the sandbox"
else
  rc=$?
  echo "verify-sandbox: the probe failed (exit $rc); see the lines above. Relax ONE directive in the unit only with a documented reason." >&2
  exit 1
fi
