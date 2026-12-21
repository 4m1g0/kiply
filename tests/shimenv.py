"""Fixtures shared by test_install.py and test_cli.py (not a test module itself).

* ``ShimEnv``: a throw-away HOME plus a PATH that contains ONLY logging shims for the desktop tools
  (systemctl, gnome-extensions, gsettings, gnome-shell, xdg-open, notify-send, loginctl, pactl) and
  symlinks to a short allowlist of harmless real utilities. A real systemctl/gsettings can therefore
  never run: if a script reaches for one that is not shimmed it fails with "command not found".
* ``FakeDaemon``: a loopback HTTP server that answers like the Kiply daemon for the few endpoints
  the CLI uses and records every request (so tests can assert headers and bodies).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]

# Real utilities the installer is allowed to use. Nothing that talks to the desktop or to systemd.
REAL_TOOLS = ("bash", "sh", "env", "python3", "mkdir", "cp", "rm", "mv", "ln", "chmod", "cat", "dirname",
              "basename", "readlink", "realpath", "mktemp", "sed", "grep", "head", "tail", "tr", "wc", "sort",
              "date", "sleep", "touch", "id", "uname", "find", "cmp", "tee", "stat", "ls", "rmdir", "cut",
              "uniq", "awk", "true", "false", "printf", "test", "dd")

SHIM_TOOLS = ("systemctl", "gnome-extensions", "gsettings", "gnome-shell", "xdg-open", "notify-send",
              "loginctl", "pactl", "git")

SHIM_SCRIPT = r"""#!/bin/sh
# Test shim. Logs the call (tab separated) and answers from files in $SHIM_STATE. Does nothing else.
name=$(basename "$0")
{ printf '%s' "$name"; for a in "$@"; do printf '\t%s' "$a"; done; printf '\n'; } >> "${SHIM_LOG:?}"
state=${SHIM_STATE:?}
if [ -f "$state/fail-$name" ]; then echo "shim $name: forced failure" >&2; exit 1; fi
case $name in
  gnome-shell)
    case ${1:-} in
      --version) cat "$state/gnome-shell-version" 2>/dev/null || echo "GNOME Shell 51.1" ;;
    esac ;;
  gsettings)
    case ${1:-} in
      get)
        f="$state/gs-$2-$3"
        if [ -f "$f" ]; then cat "$f"
        else case $3 in disable-user-extensions) echo false ;; *) echo '@as []' ;; esac; fi ;;
      set) printf '%s\n' "$4" > "$state/gs-$2-$3" ;;
    esac ;;
  gnome-extensions)
    case ${1:-} in
      info)
        # "ext-known" belongs to the Kiply extension; any other uuid is known through "ext-known-<uuid>"
        case $2 in kiply@kiply.com) known="$state/ext-known" ;; *) known="$state/ext-known-$2" ;; esac
        if [ -f "$known" ]; then
          printf '%s\n  Name: Kiply\n  Enabled: Yes\n  State: %s\n' "$2" "$(cat "$known")"
        else echo "Extension $2 does not exist" >&2; exit 2; fi ;;
    esac ;;
  systemctl)
    if [ "${1:-}" != "--user" ]; then echo "shim systemctl: called without --user" >&2; exit 99; fi
    # State is per unit: kiply.service uses the plain file names, any other unit adds "-<unit>" (for example
    # service-active-<unit>), so a second unit can be told apart from kiply.service.
    unit=kiply.service
    for a in "$@"; do case $a in *.service) unit=$a ;; esac; done
    if [ "$unit" = kiply.service ]; then sfx=""; else sfx="-$unit"; fi
    # A test can attach a script to a verb of one unit ("on-<verb>" for kiply.service, "on-<verb>-<unit>" otherwise):
    # it runs with the call's arguments at the moment the installer makes the call, before the shim acts on it.
    # That is how a test sees what the filesystem looked like at that moment, or makes `stop` behave like a real
    # daemon shutting down (SQLite removes the -wal and -shm files when its last connection closes cleanly).
    hook="$state/on-${2:-}$sfx"
    if [ -f "$hook" ]; then sh "$hook" "$@"; fi
    case ${2:-} in
      show-environment) echo "LANG=C"; exit 0 ;;  # "the manager answers at all" (fail-systemctl makes it fail)
      is-active)
        if [ -f "$state/service-active$sfx" ]; then echo active; exit 0; fi
        # Real systemd prints "inactive" in both cases but exits 3 for an installed, stopped unit and 4 for a
        # unit it has never heard of (systemd 262, verified on the real machine): a first install is the latter.
        if [ -f "$HOME/.config/systemd/user/$unit" ]; then echo inactive; exit 3; fi
        echo inactive; exit 4 ;;
      is-enabled)
        if [ -f "$state/service-enabled$sfx" ]; then echo enabled; exit 0; fi
        echo disabled; exit 1 ;;
      enable) touch "$state/service-enabled$sfx"
        # what the real command does for a unit with WantedBy=graphical-session.target: the link `disable` removes
        if [ -f "$HOME/.config/systemd/user/$unit" ]; then
          mkdir -p "$HOME/.config/systemd/user/graphical-session.target.wants"
          ln -sf "$HOME/.config/systemd/user/$unit" "$HOME/.config/systemd/user/graphical-session.target.wants/$unit"
        fi
        case " $* " in *" --now "*) touch "$state/service-active$sfx" ;; esac ;;
      disable) rm -f "$state/service-enabled$sfx" "$HOME/.config/systemd/user/graphical-session.target.wants/$unit"
        case " $* " in *" --now "*) rm -f "$state/service-active$sfx" ;; esac ;;
      start|restart) touch "$state/service-active$sfx" ;;
      stop) rm -f "$state/service-active$sfx" ;;
    esac ;;
  loginctl) echo wayland ;;
  xdg-open) exit "$(cat "$state/xdg-open-rc" 2>/dev/null || echo 0)" ;;
esac
exit 0
"""


def _system_tool(name: str) -> str | None:
    return shutil.which(name, path="/usr/bin:/bin:/usr/local/bin")


class ShimEnv:
    """A temp tree: ``home/``, ``bin/`` (the whole PATH), ``state/`` (shim state), ``shim.log``."""

    def __init__(self, shims: tuple[str, ...] = SHIM_TOOLS) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="kiply-shim_")
        self.root = Path(os.path.realpath(self._tmp.name))
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.state = self.root / "state"
        self.log = self.root / "shim.log"
        self.tmpdir = self.root / "tmp"
        for d in (self.home, self.bin, self.state, self.tmpdir):
            d.mkdir()
        script = self.root / "shim.sh"
        script.write_text(SHIM_SCRIPT)
        script.chmod(0o755)
        self.log.touch()
        for name in REAL_TOOLS:
            real = _system_tool(name)
            if real and not (self.bin / name).exists():
                (self.bin / name).symlink_to(real)
        for name in shims:
            (self.bin / name).symlink_to(script)

    def close(self) -> None:
        self._tmp.cleanup()

    # -- environment -------------------------------------------------------------------------

    def env(self, **extra: str) -> dict[str, str]:
        """A clean environment: nothing of the caller's session leaks in."""
        env = {"PATH": str(self.bin), "HOME": str(self.home), "LANG": "C.UTF-8", "TMPDIR": str(self.tmpdir),
               "SHIM_LOG": str(self.log), "SHIM_STATE": str(self.state)}
        env.update(extra)
        return env

    # -- shim control and inspection ---------------------------------------------------------

    def set_state(self, name: str, content: str = "") -> None:
        (self.state / name).write_text(content)

    def clear_state(self, name: str) -> None:
        (self.state / name).unlink(missing_ok=True)

    def set_hook(self, verb: str, script: str, unit: str = "kiply.service") -> None:
        """Run ``script`` (sh) whenever ``systemctl --user <verb>`` is called for ``unit`` (see SHIM_SCRIPT)."""
        suffix = "" if unit == "kiply.service" else f"-{unit}"
        self.set_state(f"on-{verb}{suffix}", script)

    def stop_closes_database(self, db_file: Path, unit: str) -> None:
        """Make ``systemctl --user stop <unit>`` behave like the real daemon's clean shutdown: its last SQLite
        connection closes, the WAL is checkpointed into the main file and the -wal and -shm files are deleted."""
        code = ("import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute('SELECT count(*) FROM sqlite_master'); "
                "c.close()")
        self.set_hook("stop", f"python3 -I -c \"{code}\" '{db_file}'\n", unit)

    def set_gsettings(self, key: str, value: str) -> None:
        self.set_state(f"gs-org.gnome.shell-{key}", value + "\n")

    def get_gsettings(self, key: str) -> str:
        path = self.state / f"gs-org.gnome.shell-{key}"
        return path.read_text().strip() if path.exists() else ""

    def calls(self) -> list[list[str]]:
        lines = self.log.read_text().splitlines()
        return [line.split("\t") for line in lines if line]

    def calls_of(self, tool: str) -> list[list[str]]:
        return [c[1:] for c in self.calls() if c[0] == tool]

    def reset_log(self) -> None:
        self.log.write_text("")

    def opened_urls(self) -> list[str]:
        """The http(s) URL each ``xdg-open`` call leads the browser to, oldest first. ``kiply open`` hands
        xdg-open a one-shot local page (never the URL: its fragment carries the pairing nonce and argv is
        world-readable), so a page is resolved to the address its script redirects to. Reads the pages as
        they are NOW: the latest call is always right, an older one only until the next ``open``."""
        return [pairing_url(call[0]) for call in self.calls_of("xdg-open") if call]


_PAGE_REDIRECT = re.compile(r'location\.replace\("(http://127\.0\.0\.1:\d+/[^"]*)"\)')


def local_page_path(target: str) -> Path | None:
    """The file behind an opener argument (a ``file://`` URL or an absolute path), or None for a web URL."""
    if target.startswith("file://"):
        return Path(unquote(urlparse(target).path))
    return Path(target) if target.startswith("/") else None


def pairing_url(target: str) -> str:
    """What the browser ends up at when ``xdg-open`` is given ``target``: the target itself for a web URL, the
    address the redirect script of a local pairing page navigates to otherwise."""
    page = local_page_path(target)
    if page is None:
        return target
    match = _PAGE_REDIRECT.search(page.read_text(encoding="utf-8"))
    if match is None:
        raise AssertionError(f"{page.name} does not redirect to the local daemon")
    return match.group(1)


def tree_snapshot(root: Path, skip_dirs: tuple[str, ...] = ("__pycache__",)) -> dict[str, tuple]:
    """Files and symlinks under ``root`` -> (kind, mode, sha256 | link target). Directories themselves are
    not recorded (an empty directory left behind is not a difference worth failing a test over)."""
    import hashlib

    out: dict[str, tuple] = {}
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        for name in sorted(files):
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            if path.is_symlink():
                out[rel] = ("link", 0, os.readlink(path))
            else:
                out[rel] = ("file", os.stat(path).st_mode & 0o7777, hashlib.sha256(path.read_bytes()).hexdigest())
    return out


# --------------------------------------------------------------------------------------------
# A fake daemon


@dataclass
class Request:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    def json(self):
        return json.loads(self.body) if self.body else None

    def header(self, name: str) -> str | None:
        for key, value in self.headers.items():
            if key.lower() == name.lower():
                return value
        return None


@dataclass
class FakeDaemon:
    """Answers GET /api/health, GET /api/status, POST /api/pause, POST /api/op/test and GET
    /api/integrations/vscode the way SPEC sections 6 and 7 describe. Tune the ``*_body`` attributes."""

    ingest_token: str = "i" * 64
    ui_token: str = "u" * 64
    status_body: dict = field(default_factory=lambda: {"version": "0.1.0", "setup": [], "openproject": {"configured": False}})
    op_test_body: tuple = (200, {"ok": True, "user": {"id": 7, "name": "Someone", "login": "someone"}})
    pause_body: tuple = (200, {"paused_until": 1893456000.0})
    vscode_body: tuple = (200, {"configured": True, "has_window_title": True})
    health_status: int = 200
    requests: list[Request] = field(default_factory=list)

    def __post_init__(self) -> None:
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args) -> None:  # silence
                pass

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                req = Request(self.command, self.path, dict(self.headers), body)
                daemon.requests.append(req)
                status, obj = daemon.answer(req)
                payload = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def answer(self, req: Request) -> tuple[int, object]:
        route = req.path.split("?")[0]
        bearer_ok = req.header("Authorization") == f"Bearer {self.ui_token}"
        if (req.method, route) == ("GET", "/api/health"):
            token = req.header("X-Kiply-Token")
            if token is not None and token != self.ingest_token:
                return 401, {"error": {"code": "unauthorized", "message": "bad token"}}
            body: dict = {"ok": True, "version": "0.1.0"}
            if token is not None:
                body["authenticated"] = True
            return self.health_status, body
        if not bearer_ok:
            return 401, {"error": {"code": "unauthorized", "message": "bad token"}}
        table = {("GET", "/api/status"): (200, self.status_body),
                 ("POST", "/api/pause"): self.pause_body,
                 ("POST", "/api/op/test"): self.op_test_body,
                 ("GET", "/api/integrations/vscode"): self.vscode_body}
        return table.get((req.method, route), (404, {"error": {"code": "not_found", "message": "no such route"}}))

    def __enter__(self) -> "FakeDaemon":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)
