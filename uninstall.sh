#!/usr/bin/env bash
# Kiply uninstaller: reverses install.sh.
#
#   ./uninstall.sh [--purge-data] [--yes] [--dry-run] [--prefix DIR]
#
# Removes the systemd user service, the launcher, the application directory, the desktop entry, the
# GNOME extension directory and its entry in org.gnome.shell enabled-extensions (every other entry is
# kept), the session environment file and the recorded Chrome pairing directory. Your configuration,
# tokens, OpenProject key and tracked data are KEPT unless you pass --purge-data and confirm.
#
# Paths come from the install manifest ($PREFIX/share/kiply-app/install.manifest); every path is
# checked against the expected shape before anything is deleted. This script also lives in the installed
# application directory, so it still works when the source checkout is gone; run from there it uses the
# prefix it was installed under. Run from elsewhere without the --prefix the installation used, it stops
# and names the right one instead of removing only part of it.
set -euo pipefail

readonly UUID="kiply@kiply.com"
readonly UNIT="kiply.service"
readonly LAUNCHER_MARK="Kiply launcher"
readonly ENVD_MARK="Written by Kiply's install.sh"

say() { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: ./uninstall.sh [options]

  --purge-data    ALSO delete config, tokens, the OpenProject key and the tracked-time database
                  (asks for confirmation unless --yes)
  --yes, -y       do not ask for confirmation
  --dry-run       show what would be removed, change nothing
  --prefix DIR    the prefix used at install time (default: the one this installed copy
                  lives under, else ~/.local)
  --help, -h      this text
EOF
}

usage_error() {
  printf 'error: %s\n\n' "$1" >&2
  usage >&2
  exit 2
}

main() {
  local SELF_DIR HELPER
  SELF_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
  HELPER="$SELF_DIR/packaging/kiplyinstall.py"

  local DRY_RUN=0 PURGE=0 ASSUME_YES=0 PREFIX=""
  while (($#)); do
    case "$1" in
      --purge-data) PURGE=1 ;;
      --yes | -y) ASSUME_YES=1 ;;
      --dry-run) DRY_RUN=1 ;;
      --prefix)
        (($# >= 2)) || usage_error "--prefix needs a directory"
        PREFIX=$2
        shift
        ;;
      --prefix=*) PREFIX=${1#--prefix=} ;;
      -h | --help)
        usage
        return 0
        ;;
      *) usage_error "unknown option: $1" ;;
    esac
    shift
  done

  [[ -n ${HOME:-} && -d $HOME ]] || die "HOME is not set to an existing directory"
  [[ $(id -u) -ne 0 ]] || die "run this as your own user, not as root"

  abs_or_default() { if [[ $1 == /* ]]; then printf '%s' "$1"; else printf '%s' "$2"; fi; }
  if [[ -z $PREFIX ]]; then
    # The copy install.sh put in PREFIX/share/kiply-app (next to its manifest) knows its own prefix, also when that
    # was not ~/.local (install.sh --prefix DIR).
    if [[ $SELF_DIR == /?*/share/kiply-app && -f $SELF_DIR/install.manifest ]]; then
      PREFIX=${SELF_DIR%/share/kiply-app}
    else
      PREFIX=$HOME/.local
    fi
  fi
  if [[ $PREFIX != /* ]]; then PREFIX=$PWD/$PREFIX; fi
  PREFIX=${PREFIX%/}
  [[ -n $PREFIX ]] || die "--prefix must not be the root directory"

  local DATA_HOME CONFIG_HOME
  DATA_HOME=$(abs_or_default "${XDG_DATA_HOME:-}" "$HOME/.local/share")
  CONFIG_HOME=$(abs_or_default "${XDG_CONFIG_HOME:-}" "$HOME/.config")

  # Defaults, overridden by the manifest when there is one.
  local APP_DIR=$PREFIX/share/kiply-app
  local MANIFEST_FILE=$APP_DIR/install.manifest
  local LAUNCHER=$PREFIX/bin/kiply
  local UNIT_FILE=$CONFIG_HOME/systemd/user/$UNIT
  local DESKTOP_FILE=$DATA_HOME/applications/kiply.desktop
  local GNOME_DIR=$DATA_HOME/gnome-shell/extensions/$UUID
  local ENVD_FILE=$CONFIG_HOME/environment.d/kiply.conf
  local CONFIG_DIR="" DATA_DIR="" CHROME_DIR=$APP_DIR/chrome-extension SERVER_PORT=""

  if [[ -f $MANIFEST_FILE ]]; then
    local key value
    while IFS='=' read -r key value; do
      [[ $key =~ ^[a-z_]+$ && -n $value ]] || continue
      # the port install.sh wrote to config.json as server.port (removed below while it still holds that value)
      if [[ $key == server_port ]]; then
        if [[ $value =~ ^[0-9]{1,5}$ ]]; then SERVER_PORT=$value; fi
        continue
      fi
      [[ $value =~ ^/[A-Za-z0-9_./@+:=,-]+$ ]] || continue
      case $key in
        app_dir) [[ $value == */share/kiply-app ]] && APP_DIR=$value ;;
        launcher) [[ $value == */bin/kiply ]] && LAUNCHER=$value ;;
        unit_file) [[ $value == */systemd/user/$UNIT ]] && UNIT_FILE=$value ;;
        desktop_file) [[ $value == */applications/kiply.desktop ]] && DESKTOP_FILE=$value ;;
        gnome_dir) [[ $value == */gnome-shell/extensions/$UUID ]] && GNOME_DIR=$value ;;
        envd_file) [[ $value == */environment.d/kiply.conf ]] && ENVD_FILE=$value ;;
        config_dir) CONFIG_DIR=$value ;;
        data_dir) DATA_DIR=$value ;;
        chrome_dir) [[ $value == */chrome-extension ]] && CHROME_DIR=$value ;;
        *) ;;
      esac
    done <"$MANIFEST_FILE"
  else
    # Installed with --prefix and run from somewhere else (a checkout) without it: the unit names that installation's
    # launcher. Removing only the parts under the home directory and saying "uninstalled" would leave the launcher
    # and the application behind, so stop before anything changes.
    local other=""
    if [[ -f $UNIT_FILE ]]; then
      other=$(sed -n 's|^ExecStart=\(/[A-Za-z0-9_./@+:=,-]*\)/bin/kiply serve$|\1|p' "$UNIT_FILE" | head -n 1)
    fi
    if [[ -n $other && $other != "$PREFIX" && -f $other/share/kiply-app/install.manifest ]]; then
      die "Kiply is installed under the prefix $other, not $PREFIX: run $other/share/kiply-app/uninstall.sh, or this script with --prefix $other. Nothing was changed."
    fi
    say "No install manifest in $APP_DIR: using the default locations."
  fi

  local PY="" candidate path
  local -a candidates=(python3 python3.15 python3.14 python3.13 python3.12 python3.11 python3.10)
  if [[ -n ${KIPLY_PYTHON:-} ]]; then candidates=("$KIPLY_PYTHON"); fi
  for candidate in "${candidates[@]}"; do
    path=$(command -v -- "$candidate" 2>/dev/null) || continue
    if "$path" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      PY=$path
      break
    fi
  done
  py_helper() { "$PY" -I -B "$HELPER" "$@"; }
  [[ -n $PY ]] || warn "Python 3.10+ not found: the gsettings entry, config.json and --purge-data steps will be skipped"

  # Where config and data live: what the installation recorded, else what the config module says today.
  if [[ -z $CONFIG_DIR || -z $DATA_DIR ]]; then
    if [[ -n $PY ]]; then
      local paths_out
      paths_out=$(py_helper paths 2>/dev/null || true)
      if [[ -n $paths_out ]]; then
        { read -r CONFIG_DIR; read -r DATA_DIR; } <<<"$paths_out"
      fi
    fi
  fi

  if ((PURGE)) && ((ASSUME_YES == 0)) && ((DRY_RUN == 0)); then
    [[ -t 0 ]] || die "--purge-data needs a confirmation: run it in a terminal, or pass --yes"
    say "--purge-data permanently deletes, with no way back:"
    info "${CONFIG_DIR:-<unknown config dir>}   (settings, tokens, OpenProject API key)"
    info "${DATA_DIR:-<unknown data dir>}   (the tracked-time database)"
    local reply
    read -r -p "Type 'delete' to confirm: " reply
    [[ $reply == delete ]] || die "not confirmed, nothing was removed"
  fi

  # ------------------------------------------------------------------- helpers

  remove_file() { # remove_file PATH [MARKER]: removes a regular file, only when it carries our marker
    local file=$1 marker=${2:-}
    if [[ ! -e $file && ! -L $file ]]; then return 0; fi
    if [[ -n $marker ]] && ! grep -q -- "$marker" "$file" 2>/dev/null; then
      warn "not removing $file: it was not created by Kiply"
      return 0
    fi
    if ((DRY_RUN)); then info "would remove $file"; return 0; fi
    rm -f -- "$file"
    info "removed $file"
  }

  remove_tree() { # remove_tree DIR SUFFIX: rm -rf only for an absolute path with the expected tail
    local dir=$1 suffix=$2
    if [[ ! -e $dir && ! -L $dir ]]; then return 0; fi
    if [[ $dir != /* || $dir != *"$suffix" || -L $dir || ! -d $dir ]]; then
      warn "not removing $dir: unexpected location"
      return 0
    fi
    if ((DRY_RUN)); then info "would remove $dir"; return 0; fi
    rm -rf -- "$dir"
    info "removed $dir"
  }

  # ------------------------------------------------------------------- steps

  step "systemd user service"
  if command -v systemctl >/dev/null 2>&1; then
    if ((DRY_RUN)); then
      info "would run: systemctl --user disable --now $UNIT"
    else
      systemctl --user disable --now "$UNIT" >/dev/null 2>&1 || info "$UNIT was not enabled or running"
    fi
  else
    info "systemctl not found, nothing to stop"
  fi
  remove_file "$UNIT_FILE"
  if ((DRY_RUN == 0)) && command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload >/dev/null 2>&1 || warn "systemctl --user daemon-reload failed"
    systemctl --user reset-failed "$UNIT" >/dev/null 2>&1 || true
  fi

  local GNOME_WAS_INSTALLED=0
  if [[ -d $GNOME_DIR ]]; then GNOME_WAS_INSTALLED=1; fi
  step "GNOME Shell extension"
  if [[ -d $GNOME_DIR ]] || { [[ -n $PY ]] && command -v gsettings >/dev/null 2>&1; }; then
    if ((DRY_RUN)); then
      info "would disable $UUID, remove it from org.gnome.shell enabled-extensions (other entries stay) and delete $GNOME_DIR"
    else
      if command -v gnome-extensions >/dev/null 2>&1 && gnome-extensions info "$UUID" >/dev/null 2>&1; then
        gnome-extensions disable "$UUID" >/dev/null 2>&1 || warn "gnome-extensions disable $UUID failed"
      fi
      if [[ -n $PY ]] && command -v gsettings >/dev/null 2>&1; then
        local gstate
        if gstate=$(py_helper gnome-disable "$UUID"); then
          info "org.gnome.shell enabled-extensions: $gstate"
        else
          warn "could not edit org.gnome.shell enabled-extensions; remove $UUID from it by hand"
        fi
      fi
    fi
    remove_tree "$GNOME_DIR" "/gnome-shell/extensions/$UUID"
  else
    info "not installed"
  fi

  step "Desktop entry and session environment"
  remove_file "$DESKTOP_FILE" "Kiply"
  remove_file "$ENVD_FILE" "$ENVD_MARK"

  step "Chrome pairing directory and port in config.json"
  if [[ -n $PY ]]; then
    local -a port_args=()
    if [[ -n $SERVER_PORT ]]; then port_args=(--port "$SERVER_PORT"); fi
    if ((DRY_RUN)); then
      info "would unset integrations.chrome_extension_dir when it points at $CHROME_DIR"
      if [[ -n $SERVER_PORT ]]; then info "would unset server.port when it is still $SERVER_PORT (the installer wrote it)"; fi
    else
      local cstate
      cstate=$(KIPLY_CONFIG_DIR="${CONFIG_DIR:-${KIPLY_CONFIG_DIR:-}}" py_helper unmerge-config --chrome-dir "$CHROME_DIR" ${port_args[@]+"${port_args[@]}"} 2>/dev/null || echo failed)
      info "integrations.chrome_extension_dir: ${cstate%%$'\n'*}"
      if [[ -n $SERVER_PORT ]]; then
        if grep -qx 'port: removed' <<<"$cstate"; then
          info "server.port=$SERVER_PORT: removed"
        else
          info "server.port: kept (changed since the installation, or unreadable)"
        fi
      fi
    fi
  fi

  step "Launcher and application files"
  remove_file "$LAUNCHER" "$LAUNCHER_MARK"

  if ((PURGE)); then
    step "Configuration, tokens and data (--purge-data)"
    if [[ -z $PY || -z $CONFIG_DIR || -z $DATA_DIR ]]; then
      warn "cannot tell where your config and data live; delete them by hand"
    elif ((DRY_RUN)); then
      info "would delete $CONFIG_DIR and $DATA_DIR"
    else
      local pstate
      pstate=$(py_helper purge --kind config "$CONFIG_DIR") || warn "config dir was not purged"
      info "config dir: ${pstate:-failed}"
      pstate=$(py_helper purge --kind data "$DATA_DIR") || warn "data dir was not purged"
      info "data dir: ${pstate:-failed}"
    fi
  else
    info "kept: ${CONFIG_DIR:-your config dir} and ${DATA_DIR:-your data dir} (use --purge-data to delete them)"
  fi

  # Last: this script and the helper may live inside the directory being deleted. The whole script was
  # parsed before main ran, and every command above has finished.
  remove_tree "$APP_DIR" "/share/kiply-app"

  say ""
  if ((DRY_RUN)); then
    say "Dry run finished: no changes were made."
  else
    say "Kiply is uninstalled."
    if ((GNOME_WAS_INSTALLED)); then
      say "Log out and back in to unload the GNOME extension completely (a loaded extension is disabled at once but stays cached until then)."
    fi
  fi
}

main "$@"
exit $?
