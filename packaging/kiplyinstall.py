#!/usr/bin/env python3
"""Helpers for install.sh and uninstall.sh (standard library only, Python >= 3.10).

Why Python instead of more shell: JSON, gsettings lists and atomic directory swaps are fragile in bash,
and ``kiply.config`` already knows where everything lives, so the installer cannot disagree with the
daemon about paths or about what ``config.json`` may contain.

Contract with the shell scripts: a command prints plain words or lines on stdout for the shell to read,
a one-line message on stderr and a non-zero exit status on failure. Nothing here prints tokens or keys.
Run it as ``python3 -I -B kiplyinstall.py <command> ...`` (isolated, no byte code written into the tree).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UUID = "kiply@kiply.com"
SCHEMA = "org.gnome.shell"
MANIFEST = "install.manifest"

# Paths and values end up in a systemd unit, a desktop entry and a shell launcher. A conservative
# allowlist is simpler to reason about than quoting rules for three different syntaxes.
_SAFE_PATH = re.compile(r"^/[A-Za-z0-9_./@+:=,-]+$")
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_./@+:=,-]+$")
_SAFE_ENV = re.compile(r"^KIPLY_[A-Z_]+=[A-Za-z0-9_./@+:=,-]+$")


class HelperError(Exception):
    """A failure to report as one line on stderr."""


def _config():
    """``kiply.config`` from the tree this helper lives in (the checkout, or the installed copy)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from kiply import config  # noqa: PLC0415 - deliberately lazy

    return config


def _safe_path(value: str, what: str) -> str:
    if not _SAFE_PATH.match(value):
        raise HelperError(
            f"{what} {value!r} contains characters this installer does not accept in paths "
            "(allowed: letters, digits and _ . / @ + : = , -). Choose a different location."
        )
    return value


def _canon(value: str, what: str) -> str:
    """Canonical (symlink-free) absolute path; systemd binds mounts by resolved path."""
    return _safe_path(os.path.realpath(value), what)


# --------------------------------------------------------------------------- discovery


def cmd_paths(_args: argparse.Namespace) -> int:
    """Three lines: config dir, data dir, port. Uses the daemon's own resolution (env overrides included)."""
    config = _config()
    try:
        port = config.load()["server"]["port"]
    except (config.ConfigError, ValueError) as exc:
        raise HelperError(f"cannot read the configuration: {exc}") from exc
    print(os.path.abspath(config.config_dir()))
    print(os.path.abspath(config.data_dir()))
    print(port)
    return 0


def cmd_check_paths(args: argparse.Namespace) -> int:
    """Validate ``LABEL=PATH`` pairs up front, so an unusable location stops the installer before it has
    changed anything (paths end up in a unit file, a desktop entry and a shell launcher)."""
    for item in args.items:
        label, _, path = item.partition("=")
        _safe_path(path, label)
        _canon(path, label)
    return 0


def cmd_version(_args: argparse.Namespace) -> int:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from kiply import __version__  # noqa: PLC0415

    print(__version__)
    return 0


def cmd_ensure_dirs(_args: argparse.Namespace) -> int:
    _config().ensure_dirs()
    return 0


def _port_problem(port: int) -> str | None:
    """None when 127.0.0.1:PORT can be bound (no listener), else why not."""
    import socket  # noqa: PLC0415 - imported on use: every helper call is a new interpreter

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # SO_REUSEADDR: a port that only has TIME_WAIT leftovers is free, a listening socket is not.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
    except OSError as exc:
        return f"cannot bind 127.0.0.1:{port}: {exc.strerror}"
    finally:
        sock.close()
    return None


def cmd_port_free(args: argparse.Namespace) -> int:
    """Exit 0 when 127.0.0.1:PORT can be bound (no listener), 1 when it cannot."""
    problem = _port_problem(args.port)
    if problem:
        print(problem, file=sys.stderr)
        return 1
    return 0


def cmd_wait_health(args: argparse.Namespace) -> int:
    """Poll GET /api/health until it answers 200 (exit 0) or the timeout passes (exit 1)."""
    import http.client  # noqa: PLC0415

    deadline = time.monotonic() + args.timeout
    while True:
        conn = http.client.HTTPConnection("127.0.0.1", args.port, timeout=1.5)
        try:
            conn.request("GET", "/api/health")
            response = conn.getresponse()
            response.read(65536)
            if response.status == 200:
                return 0
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        if time.monotonic() >= deadline:
            return 1
        time.sleep(0.25)


def cmd_pending(_args: argparse.Namespace) -> int:
    """Read ``kiply doctor --json`` on stdin; print the ids among window_source, browser_source and
    openproject that are not ``ok``. Unreadable input means "unknown", so every step is listed."""
    wanted = ("window_source", "browser_source", "openproject")
    try:
        data = json.loads(sys.stdin.read())
        states = {item["id"]: item["state"] for item in data["setup"] if isinstance(item, dict)}
    except (ValueError, KeyError, TypeError):
        states = {}
    for key in wanted:
        if states.get(key) != "ok":
            print(key)
    return 0


# --------------------------------------------------------------------------- rendering


def _replace(template: str, values: dict[str, str]) -> str:
    out = template
    for key, value in values.items():
        out = out.replace(f"@{key}@", value)
    left = re.findall(r"@[A-Z_]+@", out)
    if left:
        raise HelperError(f"unreplaced placeholders in template: {sorted(set(left))}")
    return out


def _write_atomic(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def cmd_render(args: argparse.Namespace) -> int:
    """Generic template rendering (launcher, desktop entry, environment.d)."""
    values: dict[str, str] = {}
    for item in args.pairs:
        key, sep, value = item.partition("=")
        if not sep or not re.fullmatch(r"[A-Z_]+", key):
            raise HelperError(f"bad KEY=VALUE pair {key!r}")
        if not _SAFE_VALUE.match(value):
            raise HelperError(f"value for {key} contains characters this installer does not accept")
        values[key] = value
    text = _replace(Path(args.template).read_text(encoding="utf-8"), values)
    _write_atomic(Path(args.out), text, int(args.mode, 8))
    return 0


def cmd_render_unit(args: argparse.Namespace) -> int:
    """Render systemd/kiply.service.in. ReadWritePaths must be canonical, so every directory goes
    through realpath; ``--env`` lines carry the KIPLY_* variables that were set at install time."""
    env_lines = []
    for item in args.env:
        if not _SAFE_ENV.match(item):
            raise HelperError(f"unacceptable environment entry {item.split('=')[0]!r}")
        env_lines.append(f"Environment={item}")
    values = {
        "LAUNCHER": _safe_path(args.launcher, "launcher path"),
        "MKDIR": _safe_path(args.mkdir, "mkdir path"),
        "CONFIG_DIR": _canon(args.config_dir, "config dir"),
        "DATA_DIR": _canon(args.data_dir, "data dir"),
        "VSCODE_DIR": _canon(args.vscode_dir, "VS Code settings dir"),
    }
    lines = []
    for line in Path(args.template).read_text(encoding="utf-8").splitlines():
        if line.strip() == "@ENVIRONMENT_LINES@":
            lines.extend(env_lines)  # nothing at all when no override was set
            continue
        lines.append(line)
    text = _replace("\n".join(lines) + "\n", values)
    _write_atomic(Path(args.out), text, 0o644)
    return 0


# --------------------------------------------------------------------------- trees


def _tree_digest(root: Path) -> dict[str, tuple[str, int]]:
    """Relative path -> (sha256, exec bit) of every file, ignoring what the install itself generates."""
    ignore_names = {MANIFEST, "pairing.json"}
    import hashlib  # noqa: PLC0415

    out: dict[str, tuple[str, int]] = {}
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in files:
            if name in ignore_names or name.endswith(".pyc"):
                continue
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            out[rel] = (hashlib.sha256(path.read_bytes()).hexdigest(), os.stat(path).st_mode & 0o111)
    return out


def _trees_equal(a: Path, b: Path) -> bool:
    return _tree_digest(a) == _tree_digest(b)


def _link_pairing(chrome_dir: Path) -> None:
    """Make ``<chrome extension dir>/pairing.json`` a symbolic link to the daemon's ``extension.json``.

    The Chrome extension reads ``pairing.json`` from its own directory. The daemon runs in a sandbox that does NOT
    let it write there (that directory holds code Chrome runs), so the file is a link to the one the daemon does
    write inside the config directory: always current, and a token rotation needs no extra step. The link may
    dangle until the daemon first starts. It is replaced atomically, so a stale regular file left by an older
    install (a copy of a token that would stop working after a rotation) is swapped for the link and never read
    half-way."""
    target = os.path.abspath(str(_config().extension_file()))
    link = chrome_dir / "pairing.json"
    if link.is_symlink() and os.readlink(link) == target:
        return
    tmp = chrome_dir / f".pairing.json.link-{os.getpid()}"
    try:
        os.symlink(target, tmp)
        os.replace(tmp, link)
    except OSError:
        if tmp.is_symlink():
            tmp.unlink()
        raise


def _reject_symlinks(root: Path) -> None:
    for dirpath, dirs, files in os.walk(root):
        for name in dirs + files:
            if (Path(dirpath) / name).is_symlink():
                raise HelperError(f"refusing to install a symbolic link ({name}); the source tree must be plain files")


def _swap(stage: Path, dest: Path) -> None:
    """Replace ``dest`` by ``stage`` with a rename, keeping the old tree until the new one is in place."""
    backup = dest.with_name(f".{dest.name}.old-{os.getpid()}")
    had_old = dest.exists()
    if had_old:
        os.rename(dest, backup)
    try:
        os.rename(stage, dest)
    except OSError:
        if had_old:
            os.rename(backup, dest)
        raise
    if had_old:
        shutil.rmtree(backup, ignore_errors=True)


_PKG_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".git", ".pytest_cache")
_CHROME_TOP_LEVEL_SKIP = {"test", "tools", "node_modules", "package.json", ".gitignore", "pairing.json"}


def _chrome_ignore(src_root: Path):
    def ignore(directory: str, names: list[str]) -> set[str]:
        skip = set(_PKG_IGNORE(directory, names))
        skip.update(n for n in names if n.endswith((".pem", ".crx")))
        if Path(directory) == src_root:
            skip.update(n for n in names if n in _CHROME_TOP_LEVEL_SKIP)
        return skip

    return ignore


def _build_app(src: Path, stage: Path) -> None:
    stage.mkdir()
    for name in ("kiply", "packaging", "systemd"):
        shutil.copytree(src / name, stage / name, ignore=_PKG_IGNORE)
    for name in ("install.sh", "uninstall.sh", "README.md"):
        if (src / name).is_file():
            shutil.copy2(src / name, stage / name)
    gnome_src = src / "gnome-extension"
    (stage / "gnome-extension").mkdir()
    shutil.copytree(gnome_src / UUID, stage / "gnome-extension" / UUID, ignore=_PKG_IGNORE)
    for name in ("pack.sh", "README.md"):
        if (gnome_src / name).is_file():
            shutil.copy2(gnome_src / name, stage / "gnome-extension" / name)
    chrome_src = src / "chrome-extension"
    shutil.copytree(chrome_src, stage / "chrome-extension", ignore=_chrome_ignore(chrome_src))


def cmd_install_app(args: argparse.Namespace) -> int:
    """Install the application tree at DEST atomically. Prints ``changed`` or ``unchanged``; when this run
    REPLACES an installed ``chrome-extension`` tree by a different one it adds a second line,
    ``chrome-extension: changed``: Chrome never reloads an unpacked extension whose files changed on disk, so
    install.sh has to tell the user to reload it. (A first install has no such line: nothing was loaded yet.
    ``pairing.json`` and ``install.manifest`` are not part of the comparison.)

    ``chrome-extension/pairing.json`` is (re)created as a link to the daemon's ``extension.json`` on every run,
    whether or not the tree changed (see :func:`_link_pairing`); ``install.manifest`` is kept from the previous
    install."""
    src = Path(args.src).resolve()
    dest = Path(args.dest)
    _safe_path(str(dest), "application directory")
    for needed in ("kiply/__init__.py", "packaging/kiplyinstall.py", "systemd/kiply.service.in",
                   f"gnome-extension/{UUID}/extension.js", "chrome-extension/manifest.json"):
        if not (src / needed).is_file():
            raise HelperError(f"the source tree is incomplete: {needed} is missing")
    if dest.is_symlink():
        raise HelperError(f"{dest} is a symbolic link; remove it or choose another --prefix")
    if dest.exists() and not ((dest / MANIFEST).is_file() or (dest / "kiply" / "__init__.py").is_file()):
        raise HelperError(f"{dest} exists and is not a Kiply installation; refusing to replace it")
    if dest.resolve() == src:
        raise HelperError("run install.sh from a source checkout, not from the installed copy")
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage_root = Path(tempfile.mkdtemp(prefix=f".{dest.name}.stage-", dir=dest.parent))
    try:
        stage = stage_root / "app"
        _build_app(src, stage)
        _reject_symlinks(stage)
        if dest.is_dir() and _trees_equal(stage, dest):
            if (dest / "chrome-extension").is_dir():
                _link_pairing(dest / "chrome-extension")  # a deleted or stale link is repaired even when nothing else changed
            print("unchanged")
            return 0
        installed_chrome = dest / "chrome-extension"
        chrome_replaced = ((installed_chrome / "manifest.json").is_file()
                           and _tree_digest(stage / "chrome-extension") != _tree_digest(installed_chrome))
        old_manifest = dest / MANIFEST
        if old_manifest.is_file():
            shutil.copy2(old_manifest, stage / MANIFEST)
        _link_pairing(stage / "chrome-extension")  # in place before the swap: the extension never sees a moment without it
        _swap(stage, dest)
        print("changed")
        if chrome_replaced:
            print("chrome-extension: changed")
        return 0
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


# --------------------------------------------------------------------------- GNOME extension


def parse_shell_major(text: str) -> int | None:
    """``GNOME Shell 51.1`` -> 51; ``GNOME Shell 50.beta`` -> 50; anything else -> None."""
    match = re.search(r"GNOME Shell\s+(\d+)", text or "")
    return int(match.group(1)) if match else None


def merge_shell_versions(declared: list, detected: int | None) -> tuple[list[str], str | None]:
    """The declared majors plus the running one (older majors are kept, never dropped).

    Returns (new list, warning). A running major OLDER than every declared one is not added: the
    extension was written for the newer ESM API, so declaring support for it would be a lie."""
    versions = [str(v) for v in declared]
    warning = None
    if detected is not None and str(detected) not in versions:
        numeric = [int(v) for v in versions if v.isdigit()]
        if numeric and detected < min(numeric):
            warning = (f"GNOME Shell {detected} is older than the supported {min(numeric)}-{max(numeric)}; "
                       "the extension will show as OUT OF DATE")
        else:
            versions.append(str(detected))
    numeric_sorted = sorted((v for v in versions if v.isdigit()), key=int)
    others = [v for v in versions if not v.isdigit()]
    return others + numeric_sorted, warning


def cmd_install_gnome(args: argparse.Namespace) -> int:
    """Copy the extension directory to DEST (named after the uuid) with ``shell-version`` merged.
    Prints ``changed`` or ``unchanged``. ``sender.js`` must be there: a bundle without it fails to load."""
    src = Path(args.src)
    dest = Path(args.dest)
    for needed in ("metadata.json", "extension.js", "sender.js"):
        if not (src / needed).is_file():
            raise HelperError(f"incomplete GNOME extension: {needed} is missing in {src}")
    if dest.name != UUID:
        raise HelperError(f"the destination directory must be named {UUID}")
    if dest.is_symlink():
        raise HelperError(f"{dest} is a symbolic link; refusing to replace it")
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage_root = Path(tempfile.mkdtemp(prefix=".kiply-stage-", dir=dest.parent.parent))
    try:
        stage = stage_root / UUID
        shutil.copytree(src, stage, ignore=_PKG_IGNORE)
        _reject_symlinks(stage)
        meta_path = stage / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("uuid") != UUID:
            raise HelperError("metadata.json does not carry the expected uuid")
        versions, warning = merge_shell_versions(meta.get("shell-version", []),
                                                 parse_shell_major(args.shell_version_output or ""))
        if warning:
            print(f"warning: {warning}", file=sys.stderr)
        if versions != [str(v) for v in meta.get("shell-version", [])]:  # otherwise keep the file byte for byte
            meta["shell-version"] = versions
            meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if dest.is_dir() and _trees_equal(stage, dest):
            print("unchanged")
            return 0
        _swap(stage, dest)
        print("changed")
        return 0
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def _gsettings(*gargs: str) -> str:
    import subprocess  # noqa: PLC0415

    try:
        done = subprocess.run(["gsettings", *gargs], capture_output=True, text=True, timeout=15, check=False,
                              env={**os.environ, "LC_ALL": "C"})
    except FileNotFoundError as exc:
        raise HelperError("gsettings is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise HelperError("gsettings did not answer within 15 s") from exc
    if done.returncode != 0:
        raise HelperError(f"gsettings {' '.join(gargs[:3])} failed: {done.stderr.strip()[:200]}")
    return done.stdout


def parse_gvariant_strv(text: str) -> list[str]:
    """``['a', 'b']`` or ``@as []`` (what ``gsettings get`` prints) -> list of str."""
    import ast  # noqa: PLC0415

    cleaned = text.strip()
    if cleaned.startswith("@as"):
        cleaned = cleaned[3:].strip()
    try:
        value = ast.literal_eval(cleaned)
    except (ValueError, SyntaxError) as exc:
        raise HelperError(f"cannot parse the gsettings value {text.strip()[:80]!r}") from exc
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise HelperError("unexpected gsettings value (not a list of strings)")
    return list(value)


def format_gvariant_strv(items: list[str]) -> str:
    quoted = ("'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'" for s in items)
    return "[" + ", ".join(quoted) + "]"


def _set_list(key: str, items: list[str]) -> None:
    _gsettings("set", SCHEMA, key, format_gvariant_strv(items))


def cmd_gnome_enable(args: argparse.Namespace) -> int:
    """Put the uuid in ``enabled-extensions`` (keeping every other entry and their order) and out of
    ``disabled-extensions``. Prints ``added`` or ``present``. A running shell only learns about a new
    extension at its next start, so this is also what "enable at next login" means."""
    enabled = parse_gvariant_strv(_gsettings("get", SCHEMA, "enabled-extensions"))
    status = "present"
    if args.uuid not in enabled:
        _set_list("enabled-extensions", enabled + [args.uuid])
        status = "added"
    disabled = parse_gvariant_strv(_gsettings("get", SCHEMA, "disabled-extensions"))
    if args.uuid in disabled:
        _set_list("disabled-extensions", [u for u in disabled if u != args.uuid])
    if _gsettings("get", SCHEMA, "disable-user-extensions").strip() == "true":
        print("warning: org.gnome.shell disable-user-extensions is true, GNOME will not load ANY user "
              "extension until you change it (left untouched)", file=sys.stderr)
    print(status)
    return 0


def _gnome_unlist(uuid: str) -> str:
    """Remove the uuid from both lists. ``removed`` or ``absent``."""
    status = "absent"
    for key in ("enabled-extensions", "disabled-extensions"):
        items = parse_gvariant_strv(_gsettings("get", SCHEMA, key))
        if uuid in items:
            _set_list(key, [u for u in items if u != uuid])
            status = "removed"
    return status


def cmd_gnome_disable(args: argparse.Namespace) -> int:
    """Remove the uuid from both lists. Prints ``removed`` or ``absent``."""
    print(_gnome_unlist(args.uuid))
    return 0


# --------------------------------------------------------------------------- config.json


def cmd_merge_config(args: argparse.Namespace) -> int:
    """Record ``integrations.chrome_extension_dir`` (where ``kiply doctor`` looks for the pairing.json link) and, when
    ``--port`` is given (the user chose one through KIPLY_PORT), ``server.port``, merging into the user's overrides and
    leaving every other key alone. The port goes to config.json, not only into the unit, because every process reads
    it there: the daemon, but also ``kiply open``/``doctor``/``mcp``/``show-token`` run from a shell that does not have
    the installer's environment. Prints ``changed`` or ``unchanged`` (the Chrome directory) and, with ``--port``, a
    second line ``port: changed`` or ``port: unchanged``."""
    config = _config()
    chrome_dir = _canon(args.chrome_dir, "chrome extension dir")
    port = getattr(args, "port", None)
    if port is not None and not 0 < port < 65536:
        raise HelperError(f"port {port} is not between 1 and 65535")
    config.ensure_dirs()
    try:
        raw = config.load_raw()
    except config.ConfigError as exc:
        raise HelperError(f"{exc}. Fix or move config.json and run the installer again; it was left untouched.") from exc
    patch: dict = {}
    integrations = raw.get("integrations")
    if not (isinstance(integrations, dict) and integrations.get("chrome_extension_dir") == chrome_dir):
        patch["integrations"] = {"chrome_extension_dir": chrome_dir}
    server = raw.get("server")
    if port is not None and not (isinstance(server, dict) and server.get("port") == port):
        patch["server"] = {"port": port}
    if patch:
        try:
            config.update(patch)
        except config.ConfigError as exc:
            raise HelperError(f"{exc}. config.json was left untouched.") from exc
    print("changed" if "integrations" in patch else "unchanged")
    if port is not None:
        print("port: changed" if "server" in patch else "port: unchanged")
    return 0


def cmd_unmerge_config(args: argparse.Namespace) -> int:
    """Undo merge-config, only when the recorded directory is the one being uninstalled, and (with ``--port``, the
    port the installer recorded in its manifest) ``server.port`` only while it still holds that value: a port the
    user changed since is theirs. An override file that ends up empty is removed (absent means defaults). Prints
    ``removed`` or ``skipped`` (the Chrome directory) and, with ``--port``, a second line ``port: removed`` or
    ``port: skipped``."""
    config = _config()
    chrome_dir = os.path.realpath(args.chrome_dir)
    port = getattr(args, "port", None)
    try:
        raw = config.load_raw()
    except config.ConfigError:
        print("skipped")  # unreadable file: never rewrite what we cannot parse
        if port is not None:
            print("port: skipped")
        return 0
    dir_done = port_done = False
    integrations = raw.get("integrations")
    if isinstance(integrations, dict) and integrations.get("chrome_extension_dir") == chrome_dir:
        del integrations["chrome_extension_dir"]
        if not integrations:
            del raw["integrations"]
        dir_done = True
    server = raw.get("server")
    if port is not None and isinstance(server, dict) and server.get("port") == port and type(server.get("port")) is int:
        del server["port"]
        if not server:
            del raw["server"]
        port_done = True
    if dir_done or port_done:
        if raw:
            config.save_raw(raw)
        else:
            config.config_file().unlink()
    print("removed" if dir_done else "skipped")
    if port is not None:
        print("port: removed" if port_done else "port: skipped")
    return 0


# --------------------------------------------------------------------------- purge

_KNOWN_CONFIG = ("config.json", "secrets.json", "ingest-token", "ui-token", "mcp-token", "extension.json", "open-nonce",
                 "kiply-pairing.html")  # the last: the page `kiply open` hands to the browser (cli.PAIRING_PAGE)
_KNOWN_DATA = ("kiply.db", "kiply.db-wal", "kiply.db-shm", "kiply.db-journal")


_SHOT_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")  # kiply/screenshots.py: <data dir>/screenshots/<day>/<id>[.thumb].jpg
_SHOT_FILE = re.compile(r"^[0-9a-f]{24}(\.thumb)?\.jpg(\.part)?$")


def _purge_screenshots(root: Path) -> None:
    """In a custom data directory, delete only the screenshot files Kiply wrote and the directories they
    leave empty; a symlink or a file of another shape keeps its directory."""
    if root.is_symlink() or not root.is_dir():
        return
    for day in root.iterdir():
        if day.is_symlink() or not day.is_dir() or not _SHOT_DAY.match(day.name):
            continue
        for f in day.iterdir():
            if _SHOT_FILE.match(f.name) and (f.is_symlink() or f.is_file()):
                f.unlink()
        try:
            day.rmdir()
        except OSError:
            pass
    try:
        root.rmdir()
    except OSError:
        pass


def _default_state_dir(kind: str) -> Path:
    """Where the config or data directory lives when no KIPLY_*_DIR chooses it: ``$XDG_CONFIG_HOME/kiply`` (else
    ``~/.config/kiply``) or ``$XDG_DATA_HOME/kiply`` (else ``~/.local/share/kiply``); a relative XDG value is ignored, as
    uninstall.sh does."""
    var, fallback = ("XDG_CONFIG_HOME", Path.home() / ".config") if kind == "config" else \
        ("XDG_DATA_HOME", Path.home() / ".local" / "share")
    base = os.environ.get(var, "")
    return (Path(base) if base.startswith("/") else fallback) / "kiply"


def cmd_purge(args: argparse.Namespace) -> int:
    """Delete a config or data directory. ``rm -rf`` only for the default XDG location of that kind (see
    ``_default_state_dir``), which Kiply owns; any other location (chosen through KIPLY_*_DIR) could be a directory
    the user cares about, even one that happens to be called ``kiply``, so there only the files Kiply itself creates
    are removed and the directory goes only when that leaves it empty."""
    target = Path(args.path)
    if not target.is_absolute() or target.is_symlink():
        raise HelperError(f"refusing to purge {target}: not an absolute, non-symlink path")
    home = Path.home()
    resolved = target.resolve()
    if resolved == Path("/") or resolved == home.resolve() or resolved in home.resolve().parents:
        raise HelperError(f"refusing to purge {target}: it is {home} or one of its parents")
    if not target.exists():
        print("absent")
        return 0
    if not target.is_dir() or target.stat().st_uid != os.getuid():
        raise HelperError(f"refusing to purge {target}: not a directory owned by you")
    if resolved == _default_state_dir(args.kind).resolve():
        shutil.rmtree(target)
        print("removed")
        return 0
    known = _KNOWN_CONFIG if args.kind == "config" else _KNOWN_DATA
    for name in known:
        try:
            (target / name).unlink()
        except FileNotFoundError:
            pass
    if args.kind == "data":
        _purge_screenshots(target / "screenshots")
    for stray in target.glob(".*.tmp"):
        stray.unlink()
    try:
        target.rmdir()
        print("removed")
    except OSError:
        print("kept-unknown-files")
    return 0


# --------------------------------------------------------------------------- command line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kiplyinstall.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, **kw):
        p = sub.add_parser(name, **kw)
        p.set_defaults(func=func)
        return p

    add("paths", cmd_paths)
    p = add("check-paths", cmd_check_paths)
    p.add_argument("items", nargs="+", help="LABEL=PATH")
    add("version", cmd_version)
    add("ensure-dirs", cmd_ensure_dirs)
    add("pending", cmd_pending)
    p = add("port-free", cmd_port_free)
    p.add_argument("port", type=int)
    p = add("wait-health", cmd_wait_health)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--timeout", type=float, default=15.0)
    p = add("render", cmd_render)
    p.add_argument("--template", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--mode", default="644")
    p.add_argument("pairs", nargs="*", help="KEY=VALUE")
    p = add("render-unit", cmd_render_unit)
    for flag in ("template", "out", "launcher", "mkdir", "config-dir", "data-dir", "vscode-dir"):
        p.add_argument(f"--{flag}", required=True)
    p.add_argument("--env", action="append", default=[])
    p = add("install-app", cmd_install_app)
    p.add_argument("--src", required=True)
    p.add_argument("--dest", required=True)
    p = add("install-gnome", cmd_install_gnome)
    p.add_argument("--src", required=True)
    p.add_argument("--dest", required=True)
    p.add_argument("--shell-version-output", default="")
    for name, func in (("gnome-enable", cmd_gnome_enable), ("gnome-disable", cmd_gnome_disable)):
        p = add(name, func)
        p.add_argument("uuid")
    for name, func in (("merge-config", cmd_merge_config), ("unmerge-config", cmd_unmerge_config)):
        p = add(name, func)
        p.add_argument("--chrome-dir", required=True)
        p.add_argument("--port", type=int)
    p = add("purge", cmd_purge)
    p.add_argument("--kind", choices=("config", "data"), required=True)
    p.add_argument("path")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except HelperError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
