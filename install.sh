#!/usr/bin/env bash
# Kiply installer: per-user, no root, idempotent (re-running upgrades in place and keeps your
# config, data and tokens).
#
#   ./install.sh [--dry-run] [--no-gnome-extension] [--no-open] [--prefix DIR] [--yes]
#
# What it does, in this order (see README.md "Install"):
#   1. checks Python >= 3.10 and that the web UI port is free (or taken by our own running service)
#   2. copies the application to PREFIX/share/kiply-app and writes the launcher PREFIX/bin/kiply
#   3. records integrations.chrome_extension_dir in config.json (doctor checks its pairing.json there; the file
#      itself is a link to the daemon's extension.json, created with the application files) and, when KIPLY_PORT
#      is set, server.port (so the daemon and every kiply command run from any shell use the same port)
#   4. installs the GNOME Shell extension and lists it in org.gnome.shell enabled-extensions
#   5. writes a desktop entry, the systemd USER unit, enables and starts it
#   6. runs "kiply open" and prints ONLY the manual steps that are still left (among them: a log out
#      when the GNOME extension changed, and a reload of the Chrome extension when an upgrade changed its
#      files, because neither GNOME nor Chrome reloads an extension that changed on disk)
#
# It never prints the tokens (use "kiply show-token"). Environment: KIPLY_PYTHON (interpreter),
# KIPLY_CONFIG_DIR / KIPLY_DATA_DIR (honoured and remembered for re-runs), KIPLY_PORT (honoured and written to config.json as
# server.port, which remembers it), KIPLY_INSTALL_WAIT_S (seconds to wait for the daemon, default 20).
set -euo pipefail

readonly UUID="kiply@kiply.com"
readonly UNIT="kiply.service"
readonly LAUNCHER_MARK="Kiply launcher"
readonly ENVD_MARK="Written by Kiply's install.sh"

SELF_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
readonly SELF_DIR
readonly HELPER="$SELF_DIR/packaging/kiplyinstall.py"

say() { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

  --dry-run              show what would be done, change nothing
  --no-gnome-extension   do not install the GNOME Shell window collector
  --no-open              do not open the browser at the end
  --prefix DIR           install under DIR instead of ~/.local
                         (application in DIR/share/kiply-app, launcher DIR/bin/kiply)
  --yes, -y              do not ask for confirmation
  --help, -h             this text
EOF
}

usage_error() {
  printf 'error: %s\n\n' "$1" >&2
  usage >&2
  exit 2
}

DRY_RUN=0
WITH_GNOME=1
DO_OPEN=1
ASSUME_YES=0
PREFIX=""
while (($#)); do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --no-gnome-extension) WITH_GNOME=0 ;;
    --no-open) DO_OPEN=0 ;;
    --yes | -y) ASSUME_YES=1 ;;
    --prefix)
      (($# >= 2)) || usage_error "--prefix needs a directory"
      PREFIX=$2
      shift
      ;;
    --prefix=*) PREFIX=${1#--prefix=} ;;
    -h | --help)
      usage
      exit 0
      ;;
    *) usage_error "unknown option: $1" ;;
  esac
  shift
done

# --------------------------------------------------------------------------- environment

[[ $(id -u) -ne 0 ]] || die "run this as your own user, not as root: Kiply is a per-user service"
[[ -n ${HOME:-} && -d $HOME ]] || die "HOME is not set to an existing directory"

abs_or_default() { # abs_or_default VALUE DEFAULT: XDG variables are only honoured when absolute
  if [[ $1 == /* ]]; then printf '%s' "$1"; else printf '%s' "$2"; fi
}

if [[ -z $PREFIX ]]; then PREFIX=$HOME/.local; fi
if [[ $PREFIX != /* ]]; then PREFIX=$PWD/$PREFIX; fi
PREFIX=${PREFIX%/}
[[ -n $PREFIX ]] || die "--prefix must not be the root directory"

DATA_HOME=$(abs_or_default "${XDG_DATA_HOME:-}" "$HOME/.local/share")
CONFIG_HOME=$(abs_or_default "${XDG_CONFIG_HOME:-}" "$HOME/.config")
APP_DIR=$PREFIX/share/kiply-app
BIN_DIR=$PREFIX/bin
LAUNCHER=$BIN_DIR/kiply
UNIT_DIR=$CONFIG_HOME/systemd/user
UNIT_FILE=$UNIT_DIR/$UNIT
GNOME_EXT_DIR=$DATA_HOME/gnome-shell/extensions/$UUID
DESKTOP_FILE=$DATA_HOME/applications/kiply.desktop
ENVD_FILE=$CONFIG_HOME/environment.d/kiply.conf
CHROME_DIR=$APP_DIR/chrome-extension
VSCODE_DIR=$CONFIG_HOME/Code/User
MANIFEST_FILE=$APP_DIR/install.manifest

find_python() {
  local candidate path
  local -a candidates
  if [[ -n ${KIPLY_PYTHON:-} ]]; then
    candidates=("$KIPLY_PYTHON")
  else
    candidates=(python3 python3.15 python3.14 python3.13 python3.12 python3.11 python3.10)
  fi
  for candidate in "${candidates[@]}"; do
    path=$(command -v -- "$candidate" 2>/dev/null) || continue
    if "$path" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      PY=$path
      return 0
    fi
  done
  return 1
}

PY=""
find_python || die "Python 3.10 or newer is required and was not found (looked for ${KIPLY_PYTHON:-python3, python3.10 ... python3.15}). Install it, or point KIPLY_PYTHON at it."
py_helper() { "$PY" -I -B "$HELPER" "$@"; }

manifest_value() { # manifest_value KEY: value from the last run, empty when absent
  [[ -f $MANIFEST_FILE ]] || return 0
  sed -n "s/^$1=//p" "$MANIFEST_FILE" | head -n 1
}

inherit_env() { # inherit_env VARIABLE MANIFEST_KEY: a custom location chosen once stays chosen on re-runs
  local var=$1 prev
  if [[ -n ${!var:-} ]]; then return 0; fi
  prev=$(manifest_value "$2" || true)
  if [[ -n $prev ]]; then
    export "$var=$prev"
    say "keeping $var=$prev from the last run"
  fi
}
inherit_env KIPLY_CONFIG_DIR config_dir_env
inherit_env KIPLY_DATA_DIR data_dir_env

paths_out=$(py_helper paths)
{
  read -r CONFIG_DIR
  read -r DATA_DIR
  read -r PORT
} <<<"$paths_out"
readonly CONFIG_DIR DATA_DIR

py_helper check-paths "python=$PY" "application=$APP_DIR" "launcher=$LAUNCHER" "unit=$UNIT_FILE" \
  "gnome extension=$GNOME_EXT_DIR" "desktop entry=$DESKTOP_FILE" "environment file=$ENVD_FILE" \
  "config dir=$CONFIG_DIR" "data dir=$DATA_DIR" "VS Code settings dir=$VSCODE_DIR"

# --------------------------------------------------------------------------- pre-flight (read-only)

if [[ -e $APP_DIR && ! -d $APP_DIR ]]; then die "$APP_DIR exists and is not a directory"; fi
if [[ -e $LAUNCHER ]] && ! grep -q "$LAUNCHER_MARK" "$LAUNCHER" 2>/dev/null; then
  die "$LAUNCHER already exists and was not created by Kiply; move it away or choose another --prefix"
fi
if [[ $(cd -- "$APP_DIR" 2>/dev/null && pwd -P || true) == "$SELF_DIR" ]]; then
  die "run install.sh from a source checkout, not from the installed copy in $APP_DIR"
fi

service_state() { # prints active | inactive | unavailable
  # The exit code of `is-active` cannot tell "unit not installed yet" (4 on current systemd, 3 on older ones,
  # both printing "inactive") from "no manager" (1, or 127 without systemctl), and a first install is exactly
  # the "not installed yet" case. So first ask the manager something it always answers, then read the word.
  systemctl --user show-environment >/dev/null 2>&1 || { echo unavailable; return 0; }
  local word
  word=$(systemctl --user is-active "$UNIT" 2>/dev/null || true)
  if [[ $word == active ]]; then echo active; else echo inactive; fi
}
SERVICE_STATE=$(service_state)
if [[ $SERVICE_STATE == unavailable ]]; then
  if ((DRY_RUN)); then
    warn "cannot talk to the systemd user manager (systemctl --user); a real install would stop here. Run it from your graphical session."
  else
    die "cannot talk to the systemd user manager (systemctl --user). Run the installer from a terminal inside your graphical session."
  fi
fi

MANAGER=yes
if [[ $SERVICE_STATE == unavailable ]]; then MANAGER=no; fi
readonly PORT

if [[ $SERVICE_STATE == active ]]; then
  PORT_NOTE="in use by the running Kiply service (it will be restarted)"
elif py_helper port-free "$PORT" 2>/dev/null; then
  PORT_NOTE="free"
else
  die "port $PORT on 127.0.0.1 is already in use by another program. Stop it, or choose another port (KIPLY_PORT=NNNN ./install.sh, or server.port in config.json)."
fi

for tool in pactl notify-send git xdg-open; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    case $tool in
      pactl) warn "pactl not found: microphone-based meeting detection will be disabled" ;;
      notify-send) warn "notify-send not found: no desktop notification when tracking stops working" ;;
      git) warn "git not found: commit evidence and branch hints will be disabled" ;;
      xdg-open) warn "xdg-open not found: 'kiply open' will print the URL instead of opening a browser" ;;
    esac
  fi
done

# --------------------------------------------------------------------------- plan

say "Kiply installer"
info "application    $APP_DIR"
info "launcher       $LAUNCHER"
info "systemd unit   $UNIT_FILE (enabled and started)"
if ((WITH_GNOME)); then info "GNOME ext      $GNOME_EXT_DIR"; else info "GNOME ext      skipped (--no-gnome-extension)"; fi
info "desktop entry  $DESKTOP_FILE"
info "config dir     $CONFIG_DIR (existing config, tokens and data are kept)"
info "data dir       $DATA_DIR"
info "web UI         http://127.0.0.1:$PORT (port $PORT_NOTE)"
if ((DRY_RUN)); then
  say "Dry run: nothing below is executed."
elif ((ASSUME_YES == 0)); then
  if [[ -t 0 ]]; then
    read -r -p "Proceed? [Y/n] " reply
    case ${reply:-y} in
      [Yy]*) ;;
      *) die "aborted, nothing was changed" ;;
    esac
  else
    die "not running in a terminal: pass --yes to install without asking"
  fi
fi

# --------------------------------------------------------------------------- steps

STOPPED_BY_US=0
GNOME_INSTALLED=0
GNOME_LOGOUT_NEEDED=0
CHROME_RELOAD_NEEDED=0
PORT_RECORDED=0 # server.port in config.json was written by this installer (now or by an earlier run)
DAEMON_UP=0
VERSION=""

on_exit() {
  local rc=$1
  if ((STOPPED_BY_US && rc != 0)); then
    warn "the installation failed after stopping the service; trying to start it again"
    systemctl --user start "$UNIT" >/dev/null 2>&1 || true
  fi
}
trap 'on_exit $?' EXIT

step_dirs() {
  step "Private directories"
  info "config  $CONFIG_DIR (mode 0700 when created here)"
  info "data    $DATA_DIR (mode 0700 when created here)"
  if ((DRY_RUN)); then return 0; fi
  py_helper ensure-dirs
  mkdir -p -- "$BIN_DIR" "$(dirname -- "$APP_DIR")" "$UNIT_DIR" "$(dirname -- "$DESKTOP_FILE")"
}

step_stop_service() {
  if [[ $SERVICE_STATE != active ]]; then return 0; fi
  step "Stopping the running service for the upgrade"
  if ((DRY_RUN)); then
    info "would stop $UNIT"
    return 0
  fi
  systemctl --user stop "$UNIT"
  STOPPED_BY_US=1
}

step_app() {
  step "Application files"
  if ((DRY_RUN)); then
    if [[ -d $APP_DIR ]]; then info "would update $APP_DIR in place"; else info "would create $APP_DIR"; fi
    info "would link $CHROME_DIR/pairing.json -> $CONFIG_DIR/extension.json (the extension pairs itself through it)"
    return 0
  fi
  local out state
  out=$(py_helper install-app --src "$SELF_DIR" --dest "$APP_DIR")
  state=${out%%$'\n'*}
  info "$APP_DIR: $state"
  info "$CHROME_DIR/pairing.json -> $CONFIG_DIR/extension.json"
  # Chrome keeps running the old code of an unpacked extension whose files were replaced: only a reload
  # in chrome://extensions (or a restart of Chrome) picks the new files up. Independent of the daemon.
  if grep -qx 'chrome-extension: changed' <<<"$out"; then CHROME_RELOAD_NEEDED=1; fi
}

step_launcher() {
  step "Launcher"
  if ((DRY_RUN)); then
    info "would write $LAUNCHER (Python $PY in isolated mode)"
    return 0
  fi
  py_helper render --template "$SELF_DIR/packaging/launcher.in" --out "$LAUNCHER" --mode 755 \
    "PYTHON=$PY" "APP_DIR=$APP_DIR"
  info "$LAUNCHER -> $PY"
  # The unit runs with ProtectSystem=strict, so the byte-code cache must exist before it starts.
  "$PY" -I -m compileall -q "$APP_DIR/kiply" >/dev/null 2>&1 ||
    warn "could not byte-compile the application (start-up will be slower, nothing else changes)"
  local out
  out=$("$LAUNCHER" version) || die "the installed launcher does not run: $LAUNCHER version failed"
  VERSION=${out#kiply }
  info "installed version $VERSION"
}

step_config() {
  # A port chosen through KIPLY_PORT goes to config.json: the unit alone would leave every `kiply` command run from
  # another shell (open, doctor, pause, mcp, show-token) on the default port.
  local -a port_args=()
  if [[ -n ${KIPLY_PORT:-} ]]; then port_args=(--port "$PORT"); fi
  step "Chrome pairing directory and port in config.json"
  if ((DRY_RUN)); then
    info "would set integrations.chrome_extension_dir=$CHROME_DIR (other keys untouched)"
    if ((${#port_args[@]})); then info "would set server.port=$PORT (KIPLY_PORT)"; fi
    return 0
  fi
  local out
  out=$(py_helper merge-config --chrome-dir "$CHROME_DIR" ${port_args[@]+"${port_args[@]}"}) || die "could not update config.json"
  info "integrations.chrome_extension_dir: ${out%%$'\n'*}"
  if grep -qx 'port: changed' <<<"$out"; then
    info "server.port=$PORT: changed"
    PORT_RECORDED=1
  elif grep -qx 'port: unchanged' <<<"$out"; then
    info "server.port=$PORT: unchanged"
  fi
  # The manifest says which port this installer wrote, so uninstall.sh removes it again (only while it is unchanged).
  if [[ $(manifest_value server_port || true) == "$PORT" ]]; then PORT_RECORDED=1; fi
}

step_gnome() {
  if ((WITH_GNOME == 0)); then return 0; fi
  step "GNOME Shell extension"
  if ! command -v gnome-shell >/dev/null 2>&1; then
    info "gnome-shell not found: the window collector needs GNOME, skipped"
    return 0
  fi
  local version_out
  version_out=$(gnome-shell --version 2>/dev/null || true)
  if ((DRY_RUN)); then
    info "would install $UUID into $GNOME_EXT_DIR with shell-version from '$version_out'"
    info "would add it to org.gnome.shell enabled-extensions (existing entries are kept)"
    return 0
  fi
  local changed known=0 active=0 info_out=""
  changed=$(py_helper install-gnome --src "$SELF_DIR/gnome-extension/$UUID" --dest "$GNOME_EXT_DIR" \
    --shell-version-output "$version_out") || die "could not install the GNOME extension"
  info "$GNOME_EXT_DIR: $changed (${version_out:-GNOME Shell version unknown})"
  GNOME_INSTALLED=1
  if command -v gnome-extensions >/dev/null 2>&1; then
    if info_out=$(LC_ALL=C gnome-extensions info "$UUID" 2>/dev/null); then known=1; fi
  fi
  if ((known)); then
    gnome-extensions enable "$UUID" >/dev/null 2>&1 || warn "gnome-extensions enable $UUID failed"
    if grep -Eq '^[[:space:]]*State:[[:space:]]*ACTIVE' <<<"$info_out"; then active=1; fi
  fi
  local listed
  if listed=$(py_helper gnome-enable "$UUID"); then
    info "org.gnome.shell enabled-extensions: $listed"
  else
    warn "could not update org.gnome.shell enabled-extensions; run: gnome-extensions enable $UUID"
  fi
  # A running shell never loads a newly copied extension and never reloads a changed one.
  if [[ $changed == changed || $active -eq 0 ]]; then GNOME_LOGOUT_NEEDED=1; fi
}

step_desktop() {
  step "Desktop entry"
  if ((DRY_RUN)); then
    info "would write $DESKTOP_FILE (runs: kiply open)"
    return 0
  fi
  py_helper render --template "$SELF_DIR/packaging/kiply.desktop.in" --out "$DESKTOP_FILE" --mode 644 \
    "LAUNCHER=$LAUNCHER" "ICON=$CHROME_DIR/icons/icon128.png"
  info "$DESKTOP_FILE"
}

step_envd() {
  if [[ -n ${KIPLY_CONFIG_DIR:-} ]]; then
    step "Session environment (KIPLY_CONFIG_DIR is not the default)"
    if ((DRY_RUN)); then
      info "would write $ENVD_FILE so the gnome-shell process finds the config dir after the next login"
      return 0
    fi
    mkdir -p -- "$(dirname -- "$ENVD_FILE")"
    py_helper render --template "$SELF_DIR/packaging/environment.d.in" --out "$ENVD_FILE" --mode 644 \
      "CONFIG_DIR=$CONFIG_DIR"
    info "$ENVD_FILE (read at login: log out and in once)"
    GNOME_LOGOUT_NEEDED=1
  elif [[ -f $ENVD_FILE ]] && grep -q "$ENVD_MARK" "$ENVD_FILE"; then
    step "Session environment"
    if ((DRY_RUN)); then
      info "would remove the stale $ENVD_FILE (the config dir is the default again)"
      return 0
    fi
    rm -f -- "$ENVD_FILE"
    info "removed the stale $ENVD_FILE"
    GNOME_LOGOUT_NEEDED=1
  fi
}

write_manifest() {
  # One KEY=VALUE per line, parsed (never sourced) by uninstall.sh. Written before the unit is enabled so
  # a half-finished installation can still be removed.
  local tmp="$MANIFEST_FILE.tmp.$$"
  {
    echo "# Kiply install manifest, read by uninstall.sh (one key=value per line)"
    echo "version=$VERSION"
    echo "prefix=$PREFIX"
    echo "app_dir=$APP_DIR"
    echo "launcher=$LAUNCHER"
    echo "unit_file=$UNIT_FILE"
    echo "desktop_file=$DESKTOP_FILE"
    if ((GNOME_INSTALLED)); then echo "gnome_dir=$GNOME_EXT_DIR"; fi
    if [[ -n ${KIPLY_CONFIG_DIR:-} ]]; then echo "envd_file=$ENVD_FILE"; fi
    echo "config_dir=$CONFIG_DIR"
    echo "data_dir=$DATA_DIR"
    echo "chrome_dir=$CHROME_DIR"
    if [[ -n ${KIPLY_CONFIG_DIR:-} ]]; then echo "config_dir_env=$KIPLY_CONFIG_DIR"; fi
    if [[ -n ${KIPLY_DATA_DIR:-} ]]; then echo "data_dir_env=$KIPLY_DATA_DIR"; fi
    if ((PORT_RECORDED)); then echo "server_port=$PORT"; fi
  } >"$tmp"
  mv -f -- "$tmp" "$MANIFEST_FILE"
}

step_manifest() {
  if ((DRY_RUN)); then return 0; fi
  write_manifest
}

step_unit() {
  step "systemd user service"
  if ((DRY_RUN)); then
    info "would write $UNIT_FILE (hardened, see systemd/kiply.service.in)"
    info "would run: systemctl --user daemon-reload; systemctl --user enable --now $UNIT"
    return 0
  fi
  local mkdir_bin
  mkdir_bin=$(command -v mkdir)
  local -a env_args=()
  if [[ -n ${KIPLY_CONFIG_DIR:-} ]]; then env_args+=(--env "KIPLY_CONFIG_DIR=$CONFIG_DIR"); fi
  if [[ -n ${KIPLY_DATA_DIR:-} ]]; then env_args+=(--env "KIPLY_DATA_DIR=$DATA_DIR"); fi
  # no KIPLY_PORT here: the port is server.port in config.json (step_config), read by the daemon and the CLI alike
  py_helper render-unit --template "$SELF_DIR/systemd/kiply.service.in" --out "$UNIT_FILE" \
    --launcher "$LAUNCHER" --mkdir "$mkdir_bin" --config-dir "$CONFIG_DIR" --data-dir "$DATA_DIR" \
    --vscode-dir "$VSCODE_DIR" ${env_args[@]+"${env_args[@]}"}
  info "$UNIT_FILE"
  systemctl --user daemon-reload
  systemctl --user reset-failed "$UNIT" >/dev/null 2>&1 || true
  systemctl --user enable --now "$UNIT"
  STOPPED_BY_US=0
  info "$UNIT enabled and started"
}

step_open() {
  step "Starting Kiply"
  if ((DRY_RUN)); then
    info "would wait for http://127.0.0.1:$PORT/api/health, then run: kiply open"
    return 0
  fi
  local wait_s=${KIPLY_INSTALL_WAIT_S:-20}
  [[ $wait_s =~ ^[0-9]+$ ]] || wait_s=20
  if py_helper wait-health --port "$PORT" --timeout "$wait_s"; then
    DAEMON_UP=1
    if ((DO_OPEN)); then
      "$LAUNCHER" open || warn "could not open the browser; run: kiply open"
    fi
  else
    warn "the service did not answer on 127.0.0.1:$PORT within ${wait_s}s. Look at: systemctl --user status $UNIT   and   journalctl --user -u $UNIT -n 50"
  fi
}

session_type() {
  local kind=${XDG_SESSION_TYPE:-}
  if [[ -z $kind && -n ${XDG_SESSION_ID:-} ]] && command -v loginctl >/dev/null 2>&1; then
    kind=$(loginctl show-session "$XDG_SESSION_ID" -p Type --value 2>/dev/null || true)
  fi
  printf '%s' "$kind"
}

print_summary() {
  local doctor_json="" pending
  if ((DAEMON_UP)); then
    doctor_json=$("$LAUNCHER" doctor --json --skip-op-test 2>/dev/null || true)
  fi
  pending=$(printf '%s' "$doctor_json" | py_helper pending)
  say ""
  say "Kiply $VERSION is installed."
  local n=0
  local steps=""
  # What this run learned about the extension is better than guessing: only an answering daemon can
  # overrule it (a window source that is still not connected).
  if ((GNOME_INSTALLED)) && { ((GNOME_LOGOUT_NEEDED)) || { ((DAEMON_UP)) && grep -qx window_source <<<"$pending"; }; }; then
    n=$((n + 1))
    case $(session_type) in
      x11) steps+=$'\n'"  $n. Log out and back in once (or press Alt+F2, type r, Enter): GNOME only loads new extensions at shell start." ;;
      *) steps+=$'\n'"  $n. Log out and back in once: GNOME on Wayland only loads new extensions at login, and the window collector stays inactive until then." ;;
    esac
  fi
  if grep -qx browser_source <<<"$pending"; then
    n=$((n + 1))
    steps+=$'\n'"  $n. Chrome: open chrome://extensions, switch on Developer mode, click \"Load unpacked\" and select:"
    steps+=$'\n'"       $CHROME_DIR"
    if ((CHROME_RELOAD_NEEDED)); then
      steps+=$'\n'"       (If it is already loaded, click the reload icon of \"Kiply Browser Collector\" there instead: this update changed it.)"
    fi
  elif ((CHROME_RELOAD_NEEDED)); then
    n=$((n + 1))
    steps+=$'\n'"  $n. Chrome: this update changed the browser collector. Open chrome://extensions and click the reload icon of \"Kiply Browser Collector\" (or restart Chrome): Chrome keeps running the old version until you do."
  fi
  if grep -qx openproject <<<"$pending"; then
    n=$((n + 1))
    steps+=$'\n'"  $n. Paste your OpenProject API key in Settings (or run: kiply set-key)."
  fi
  if ((n > 0)); then
    say "Manual steps left:$steps"
  else
    say "Nothing left to do."
  fi
  say ""
  say "Handy: kiply open | kiply doctor | kiply pause 30m | kiply show-token"
  case ":${PATH:-}:" in
    *":$BIN_DIR:"*) ;;
    *) say "Note: $BIN_DIR is not in your PATH; add it to run 'kiply' from a terminal." ;;
  esac
}

step_dirs
step_stop_service
step_app
step_launcher
step_config
step_gnome
step_desktop
step_envd
step_manifest
step_unit
step_open
if ((DRY_RUN)); then
  say ""
  say "Dry run finished: no changes were made."
else
  print_summary
fi
