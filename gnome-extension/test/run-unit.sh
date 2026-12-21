#!/usr/bin/env bash
# Unit tests of the extension modules with plain gjs (no GNOME Shell needed): sender.js against a
# Soup.Server playing the daemon, status.js and launch.js. Everything happens in a throw-away
# directory under /tmp.
#
#   test/run-unit.sh [substring]     run only the tests whose name contains the substring
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tmp="$(mktemp -d /tmp/kiply-gext-unit-XXXXXX)"
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"   # never run an interpreter from a directory containing project files by accident
status=0
for suite in unit-sender.js unit-status.js; do
    echo "== $suite"
    env -i PATH="$PATH" HOME="$tmp" LANG=C.UTF-8 XDG_CONFIG_HOME="$tmp/xdg" KIPLY_CONFIG_DIR="$tmp/cfg" \
        KIPLY_UNIT_TMP="$tmp" gjs -m "$here/$suite" "$@" || status=1
done
exit "$status"
