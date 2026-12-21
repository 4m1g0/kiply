#!/usr/bin/env bash
# Build an installable extension bundle (kiply@kiply.com.shell-extension.zip).
#
# `gnome-extensions pack` only bundles extension.js / metadata.json / prefs.js / stylesheet.css by
# default and does so SILENTLY: every other module (sender.js, status.js, indicator.js, launch.js,
# ...) must be named with --extra-source or the zip loads nothing. Always pack through this script:
# it passes every *.js file of the extension directory, then verifies the zip really contains
# each file of the directory and refuses to succeed otherwise.
#
#   ./pack.sh [output-dir]      (default: ./dist)
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
uuid="kiply@kiply.com"
src="$here/$uuid"
out="${1:-$here/dist}"
mkdir -p "$out"

extra=()
for file in "$src"/*.js; do
    name="$(basename "$file")"
    case "$name" in
        extension.js|prefs.js) ;;               # packed by gnome-extensions itself
        *) extra+=("--extra-source=$name") ;;
    esac
done

# No D-Bus needed: pack is purely offline, so make sure it cannot reach any session.
env -u DBUS_SESSION_BUS_ADDRESS gnome-extensions pack --force \
    "${extra[@]}" \
    --out-dir "$out" \
    "$src"

zip="$out/$uuid.shell-extension.zip"
# Completeness check: everything in the extension directory must be in the bundle.
python3 -I - "$src" "$zip" <<'PY'
import os
import sys
import zipfile

src, bundle = sys.argv[1:3]
with zipfile.ZipFile(bundle) as zf:
    missing = sorted(set(os.listdir(src)) - set(zf.namelist()))
if missing:
    sys.exit(f"pack.sh: the bundle is missing {', '.join(missing)}")
PY
echo "bundle: $zip"
