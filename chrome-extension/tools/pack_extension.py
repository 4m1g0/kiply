#!/usr/bin/env python3
"""Build a distributable zip of the extension from an explicit allowlist (stdlib only).

Why an allowlist and not "everything except": the installed extension directory also holds pairing.json, a
symbolic link install.sh makes to the daemon's extension.json (reading it yields the ingest token), and a
developer may keep a signing key there, so anything that is not known to be runtime code must stay out of an
artefact by default. The same list is used by the end-to-end tests to stage the extension, so the tests run
exactly what would be shipped.

Usage:  python3 tools/pack_extension.py [--src DIR] [--out FILE.zip]
"""
import argparse
import os
import sys
import zipfile

# Everything Chrome needs at run time; nothing else is ever packaged (not test/, tools/, README.md ...).
RUNTIME_ENTRIES = ("manifest.json", "background.js", "options.html", "options.css", "options.js", "lib", "content", "icons")
# Refused even inside an allowlisted directory.
FORBIDDEN_NAMES = {"__pycache__"}
# pairing.json holds the ingest token (install.sh makes it a link to the daemon's extension.json); old installs and
# tests wrote it through a temp file (".pairing.json.<hex>.tmp"), so those names stay forbidden too.
FORBIDDEN_PREFIXES = ("pairing.json", ".pairing.json")
FORBIDDEN_SUFFIXES = (".pem", ".key", ".crx", ".zip", ".map", ".pyc")


def _forbidden(name):
    return name in FORBIDDEN_NAMES or name.startswith(FORBIDDEN_PREFIXES) or name.endswith(FORBIDDEN_SUFFIXES)


def runtime_files(src):
    """Sorted relative paths (with '/') of every file that belongs in the artefact."""
    out = []
    for entry in RUNTIME_ENTRIES:
        path = os.path.join(src, entry)
        if os.path.isfile(path):
            out.append(entry)
        elif os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(d for d in dirs if not _forbidden(d))
                for name in sorted(files):
                    if _forbidden(name):
                        continue
                    out.append(os.path.relpath(os.path.join(root, name), src).replace(os.sep, "/"))
        else:
            raise FileNotFoundError("missing runtime entry: %s" % entry)
    return sorted(out)


def build_zip(src, out_path):
    """Write a reproducible zip (sorted entries, fixed timestamps) and return the list of members."""
    names = runtime_files(src)
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        for name in names:
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            with open(os.path.join(src, name), "rb") as f:
                z.writestr(info, f.read())
    return names


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", default=os.path.dirname(here))
    ap.add_argument("--out", default="kiply-chrome-extension.zip")
    args = ap.parse_args()
    names = build_zip(args.src, args.out)
    print("wrote %s (%d files)" % (args.out, len(names)))


if __name__ == "__main__":
    sys.exit(main())
