"""Static checks of the extension sources and of the bundle pack.sh builds.

Shared by the end-to-end harness (scenario static_validation) and by the unittest wrappers
(test_static.py, test_pack.py), so the rules live in one place. Everything here is offline: no shell,
no D-Bus, nothing outside a temp directory.

`run(check)` calls ``check(condition, message, detail=None)`` once per rule.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
EXT_ROOT = os.path.dirname(HERE)
UUID = "kiply@kiply.com"
SRC = os.path.join(EXT_ROOT, UUID)
PACK_SH = os.path.join(EXT_ROOT, "pack.sh")
SHELL_VERSIONS = ["49", "50", "51"]


def sources():
    """{file name: text} of every JavaScript module of the extension."""
    out = {}
    for name in sorted(os.listdir(SRC)):
        if name.endswith(".js"):
            with open(os.path.join(SRC, name), encoding="utf-8") as fh:
                out[name] = fh.read()
    return out


def code_only(text):
    """The source without comment lines (rules about code must not trip on documentation)."""
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith(("//", "*", "/*")))


def relative_imports(text):
    return re.findall(r"""from\s+['"]\./([^'"]+)['"]""", text)


def run_pack(out_dir, pack_sh=PACK_SH):
    """Run pack.sh exactly as the installer does (offline: no D-Bus in the environment)."""
    env = {"PATH": os.environ["PATH"], "HOME": out_dir, "LANG": "C.UTF-8"}
    return subprocess.run(["bash", pack_sh, out_dir], env=env, capture_output=True, text=True, timeout=120, check=False)


def check_sources(check):
    with open(os.path.join(SRC, "metadata.json"), encoding="utf-8") as fh:
        meta = json.load(fh)
    check(meta.get("uuid") == UUID == os.path.basename(SRC), "uuid matches the directory name")
    check(all(k in meta for k in ("uuid", "name", "description", "shell-version")), "required metadata keys present")
    check(meta.get("shell-version") == SHELL_VERSIONS, "targets GNOME Shell 49, 50, 51", meta.get("shell-version"))
    check("unlock-dialog" in meta.get("session-modes", []) and "user" in meta.get("session-modes", []),
          "declares user + unlock-dialog session modes (lock-state tracking)")

    src = sources()
    check({"extension.js", "sender.js", "status.js", "indicator.js", "launch.js"} <= set(src),
          "all modules exist", sorted(src))
    for name, text in src.items():
        code = code_only(text)
        check(not re.search(r"\bimports\.|\bLang\.|\bMainloop\b|\beval\(|Soup\.SessionAsync|Soup\.Session\.new\b", code),
              f"{name}: no deprecated imports / eval / libsoup 2 API")
        logs = [line for line in code.splitlines() if re.search(r"console\.(log|warn|error)", line)]
        check(not any("title" in line.lower() for line in logs), f"{name}: no console.* statement mentions window titles")
        check(not re.search(r"https?://(?!\$\{)", code.replace("http://(127", "")),
              f"{name}: no URL literal other than the loopback pinning pattern",
              re.findall(r"https?://\S+", code)[:3])
        for target in relative_imports(text):
            check(os.path.isfile(os.path.join(SRC, target)), f"{name}: relative import ./{target} exists")
        if name != "sender.js":
            check("gi://Soup" not in code, f"{name}: only sender.js talks HTTP")
        if name != "launch.js":
            check(not re.search(r"spawn|Subprocess", code), f"{name}: never spawns processes")

    launch = code_only(src["launch.js"])
    check(re.search(r"Gio\.Subprocess\.new\(\[\s*\w+,\s*'open'\s*\]", launch) is not None,
          "launch.js: `kiply open` is started from an explicit argv array")
    check(not re.search(r"spawn_command_line|spawn_async|/bin/sh|\bsh -c|\bbash\b", launch),
          "launch.js: no shell is ever involved")

    main = src["extension.js"]
    check("console.log(`Kiply: ${message}`)" in main and "console.error(`Kiply:" in main,
          "logging goes through console.* with the 'Kiply:' prefix")
    check(re.search(r"loopback|127\.0\.0\.1", src["sender.js"]) is not None, "sender.js documents the loopback pinning")
    check("NO_REDIRECT" in src["sender.js"], "sender.js never follows redirects")
    check("status_code" in src["sender.js"] and "get_status()" not in code_only(src["sender.js"]),
          "sender.js reads the status through status_code (get_status() throws for 429)")


def check_bundle(check):
    out = tempfile.mkdtemp(prefix="kiply-gext-pack-", dir="/tmp")
    try:
        proc = run_pack(out)
        check(proc.returncode == 0, "pack.sh succeeds", (proc.stderr or proc.stdout).strip()[-400:] or None)
        bundle = os.path.join(out, f"{UUID}.shell-extension.zip")
        if not os.path.isfile(bundle):
            check(False, "pack.sh produced the bundle zip")
            return
        with zipfile.ZipFile(bundle) as zf:
            names = set(zf.namelist())
            meta = json.loads(zf.read("metadata.json")) if "metadata.json" in names else {}
            packed = {n: zf.read(n).decode("utf-8") for n in names if n.endswith(".js")}
        check(names == set(os.listdir(SRC)), "the bundle holds exactly the files of the extension directory",
              sorted(names ^ set(os.listdir(SRC))))
        check({"metadata.json", "extension.js", "sender.js"} <= names, "bundle contains metadata.json, extension.js, sender.js",
              sorted(names))
        check(meta.get("shell-version") == SHELL_VERSIONS and {"49", "50", "51"} <= set(meta.get("shell-version", [])),
              "the bundled metadata.json lists shell-version 49, 50, 51", meta.get("shell-version"))
        for name, text in packed.items():
            for target in relative_imports(text):
                check(target in names, f"bundled {name} imports ./{target}, which is in the bundle")
    finally:
        shutil.rmtree(out, ignore_errors=True)


def run(check):
    check_sources(check)
    check_bundle(check)
