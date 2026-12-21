#!/usr/bin/env bash
# End-to-end test of the Kiply GNOME Shell extension inside a THROW-AWAY headless GNOME Shell.
#
#   ./run-headless.sh                 run every scenario (about 4-5 minutes)
#   ./run-headless.sh --quick         skip the 41 s heartbeat-cadence scenario
#   ./run-headless.sh --only lock_unlock,focus_changes
#   ./run-headless.sh --list
#   ./run-headless.sh --keep          keep /tmp/kiply-gext-*/ (shell log, client log) afterwards
#   ./run-headless.sh --hold          leave the shell running (extension enabled) for manual poking
#
# Safety: harness.py builds a private session bus + a private stand-in system bus (two
# dbus-daemon processes it starts itself), gives the shell its own HOME / XDG_* / XDG_RUNTIME_DIR /
# Wayland socket under /tmp/kiply-gext-XXXXXX and never copies the caller's environment, so
# your real GNOME session, dconf, Chrome profile and ~/.config/kiply are not touched. Only the
# PIDs it started are ever signalled.
#
# Equivalent manual recipe (what the harness automates):
#   dbus-run-session -- env GSETTINGS_BACKEND=memory HOME=$T/home XDG_RUNTIME_DIR=$T/rt \
#       XDG_DATA_HOME=$T/home/.local/share KIPLY_CONFIG_DIR=$T/cfg \
#       gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x720
#   (the extension goes into $XDG_DATA_HOME/gnome-shell/extensions/<uuid>; enable it with
#    org.gnome.Shell.Extensions.EnableExtension on that private bus)
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

for tool in gnome-shell dbus-daemon python3 gnome-extensions; do
    command -v "$tool" >/dev/null || { echo "missing required tool: $tool" >&2; exit 2; }
done
python3 -c 'import gi; gi.require_version("Gtk", "4.0"); from gi.repository import Gio, GLib, Gtk' 2>/dev/null \
    || { echo "PyGObject with GTK 4 is required for the test client" >&2; exit 2; }

# Run from an empty throw-away directory, with python -I (isolated mode), so nothing in the
# caller's cwd can shadow stdlib modules.
work="$(mktemp -d /tmp/kiply-gext-run-XXXXXX)"
trap 'rm -rf "$work"' EXIT
cd "$work"
exec_status=0
python3 -I -u "$here/harness.py" "$@" || exec_status=$?
exit "$exec_status"
