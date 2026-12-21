"""Kiply command line (argparse, standard library only).

``kiply serve`` is what the systemd unit runs; every other command is a small tool for the person
who installed it. Design rules that apply to all of them:

* Secrets never appear on a command line, in a URL or in output the user did not ask for. The ingest
  token is printed only by ``show-token`` (after a confirmation), the UI token, the MCP token and the OpenProject API
  key are never printed. ``set-key`` reads the key from a hidden prompt, a file or stdin.
* Everything talks to the daemon over ``127.0.0.1`` with the same headers the SPA uses (SPEC section 6):
  ``Authorization: Bearer <ui token>`` read from the config directory, no Origin header.
* Exit codes: 0 success, 1 the operation failed (daemon down, rejected, ...), 2 usage or configuration
  problem. ``doctor`` uses 0 / 1 (something to do) / 2 (something is broken).
"""

from __future__ import annotations

import argparse
import getpass
import http.client
import importlib
import ipaddress
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from kiply import __version__, config

GNOME_UUID = "kiply@kiply.com"
UNIT = "kiply.service"
LOOPBACK = "127.0.0.1"
_MAX_BODY = 1 << 20
_SETUP_STATES = ("ok", "todo", "error", "optional")
# Setup rows of /api/status that doctor checks itself (a second line with the same id would only repeat it).
_DOCTOR_OWN_CHECKS = frozenset({"vscode"})
# The UI words some setup rows itself and the daemon sends them without a detail; doctor prints a text instead.
_SETUP_DEFAULT_DETAIL = {
    ("daemon", "ok"): "running",
    ("calendar", "optional"): "no calendar feed: meetings come only from the apps",
}
_SETUP_DEFAULT_ACTION = {"calendar": "Settings -> Meetings -> Calendar feeds"}


class CliError(Exception):
    """A failure reported as one line on stderr; ``code`` is the exit status."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


class DaemonUnreachable(Exception):
    """The TCP connection to the daemon failed or timed out."""


# --------------------------------------------------------------------------- small helpers


def _clean(text: Any, limit: int = 300) -> str:
    """One printable line, truncated: text from the daemon or OpenProject is never trusted."""
    line = "".join(ch if ch.isprintable() else " " for ch in str(text))
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _load_cfg() -> dict:
    try:
        return config.load()
    except (config.ConfigError, ValueError) as exc:
        raise CliError(f"configuration problem: {_clean(exc)}", 2) from exc


def _port(cfg: dict) -> int:
    return int(cfg["server"]["port"])


def _is_interactive() -> bool:
    return sys.stdin.isatty()


def _ask(prompt: str) -> str:
    return input(prompt)


def _run(cmd: list[str], timeout: float = 5.0) -> tuple[int | None, str]:
    """Run a helper program; (None, "") when it is missing or hangs. LC_ALL=C because the machine may be
    localised and the output is parsed."""
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
                              env={**os.environ, "LC_ALL": "C"})
    except (FileNotFoundError, PermissionError, subprocess.TimeoutExpired):
        return None, ""
    return done.returncode, done.stdout


def _read_token(path: Path) -> str | None:
    """A token file's content, or None. Unlike ``config.ingest_token()`` this never creates one."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token if len(token) >= 32 else None


class Daemon:
    """Minimal HTTP client for the local daemon (loopback only, one request per connection)."""

    def __init__(self, port: int, timeout: float = 5.0) -> None:
        self.port = port
        self.timeout = timeout

    def call(self, method: str, path: str, body: Any = None, *, ui_token: str | None = None,
             ingest_token: str | None = None) -> tuple[int, Any]:
        headers = {"Accept": "application/json"}
        if ui_token:
            headers["Authorization"] = f"Bearer {ui_token}"
        if ingest_token:
            headers["X-Kiply-Token"] = ingest_token
        data = None
        if method != "GET":
            data = json.dumps({} if body is None else body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection(LOOPBACK, self.port, timeout=self.timeout)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read(_MAX_BODY + 1)
            status = response.status
        except (OSError, http.client.HTTPException) as exc:
            raise DaemonUnreachable(type(exc).__name__) from exc
        finally:
            conn.close()
        parsed: Any = None
        if raw and len(raw) <= _MAX_BODY:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
        return status, parsed


def _error_text(data: Any) -> str:
    """``{"error": {"code", "message"}}`` -> a short line."""
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        err = data["error"]
        return _clean(f"{err.get('code', 'error')}: {err.get('message', '')}")
    return "no details"


def _ui_request(method: str, path: str, body: Any = None, timeout: float = 10.0) -> Any:
    """An authenticated call to the daemon with the UI token from the config directory."""
    cfg = _load_cfg()
    token = _read_token(config.ui_token_file())
    if token is None:
        raise CliError("there is no UI token yet: start the daemon once (systemctl --user start kiply.service)")
    try:
        status, data = Daemon(_port(cfg), timeout).call(method, path, body, ui_token=token)
    except DaemonUnreachable as exc:
        raise CliError(f"Kiply is not running on 127.0.0.1:{_port(cfg)} (start it: "
                       f"systemctl --user start {UNIT})") from exc
    if status == 401:
        raise CliError("the daemon rejected the UI token on disk (rotated or stale): restart the service "
                       f"(systemctl --user restart {UNIT})")
    if status >= 400:
        raise CliError(f"the daemon answered HTTP {status}: {_error_text(data)}")
    return data


# --------------------------------------------------------------------------- serve / open / version


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the daemon in the foreground. The server module is imported lazily so the other commands (and a
    checkout that has no server yet) keep working."""
    try:
        server = importlib.import_module("kiply.server")
    except ModuleNotFoundError as exc:
        if exc.name != "kiply.server":
            raise
        raise CliError("this copy of Kiply has no daemon (kiply/server.py is missing)", 2) from exc
    server.run(host=LOOPBACK, port=args.port)
    return 0


PAIRING_PAGE = "kiply-pairing.html"


def _private_dir() -> Path:
    """A directory only this user can read: ``$XDG_RUNTIME_DIR`` (tmpfs, wiped at logout) when it is an absolute,
    non-symlink directory owned by us with no group/other access, else the 0700 config directory."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime.startswith("/"):
        try:
            st = os.lstat(runtime)
        except OSError:
            pass
        else:
            if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not stat.S_IMODE(st.st_mode) & 0o077:
                return Path(runtime)
    return config.config_dir()


def _write_pairing_page(url: str) -> Path | None:
    """Write the one-shot page that sends the browser to ``url`` (mode 0600, in a private directory) and return
    its path, or None when that is not possible. There is one fixed file name, so a new ``open`` replaces the
    old page; a page left behind carries a nonce that is spent or expired (60 s), which makes it inert."""
    path = _private_dir() / PAIRING_PAGE
    # ``url`` is built from a port number and token_urlsafe characters only: safe inside a JS string and an attribute.
    page = ('<!doctype html>\n<meta charset="utf-8">\n<meta name="referrer" content="no-referrer">\n'
            f'<title>Kiply</title>\n<script>location.replace("{url}");</script>\n'
            f'<noscript><a href="{url}">Continue to Kiply</a></noscript>\n')
    try:
        path.unlink(missing_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(page)
    except OSError:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    return path


def _open_in_browser(url: str) -> str:
    """Open ``url`` through xdg-open WITHOUT putting it on a command line: the URL carries the pairing nonce
    and /proc/<pid>/cmdline of xdg-open (and of a browser it starts) is readable by every local user, who
    could exchange the nonce for the UI token first (SPEC section 6). So xdg-open gets a private local page
    whose script navigates to the URL; its path is no secret. Returns "ok", "no-opener", "no-page" or "failed"."""
    opener = shutil.which("xdg-open")
    if not opener:
        return "no-opener"
    page = _write_pairing_page(url)
    if page is None:
        return "no-page"
    outcome = "failed"
    try:
        proc = subprocess.Popen([opener, page.absolute().as_uri()], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass
    else:
        try:
            outcome = "ok" if proc.wait(timeout=5) == 0 else "failed"
        except subprocess.TimeoutExpired:
            outcome = "ok"  # a browser is starting in the foreground of xdg-open: never kill it
    if outcome != "ok":
        page.unlink(missing_ok=True)  # the URL is printed instead: do not leave a second copy of the nonce
    return outcome


def cmd_open(_args: argparse.Namespace) -> int:
    """Pair the browser with the daemon: write a single-use nonce (60 s) and open the UI with it in the
    fragment, which is never sent over the network or logged by the server. The browser is handed a private
    local page that redirects there (see ``_open_in_browser``: the nonce must not be in anybody's argv)."""
    cfg = _load_cfg()
    port = _port(cfg)
    try:
        status, _ = Daemon(port, 2.0).call("GET", "/api/health")
    except DaemonUnreachable as exc:
        raise CliError(f"Kiply is not running on 127.0.0.1:{port} (start it: systemctl --user start {UNIT})") from exc
    if status != 200:
        raise CliError(f"something answered on 127.0.0.1:{port} but it does not look like Kiply (HTTP {status})")
    config.ensure_dirs()
    url = f"http://{LOOPBACK}:{port}/#nonce={config.create_open_nonce()}"
    outcome = _open_in_browser(url)
    if outcome == "ok":
        print("Opening Kiply in your browser.")
        return 0
    reason = {"no-opener": "xdg-open was not found", "no-page": "could not prepare the pairing page"}.get(
        outcome, "xdg-open failed")
    print(f"{reason}. Open this link in a browser within 60 seconds (it works once):")
    print(url)
    return 0


def cmd_version(_args: argparse.Namespace) -> int:
    print(f"kiply {__version__}")
    return 0


# --------------------------------------------------------------------------- doctor


def _mode_problem(path: Path, want_dir: bool) -> str | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    if st.st_uid != os.getuid():
        return f"{'directory' if want_dir else 'file'} {path.name} is owned by another user"
    if stat.S_IMODE(st.st_mode) & 0o077:
        kind = "directory" if want_dir else "file"
        return f"{kind} {path.name} is accessible by group/others (mode {oct(stat.S_IMODE(st.st_mode))[2:]})"
    return None


def _gnome_check(add: Callable[..., None]) -> None:
    rc, out = _run(["gnome-extensions", "info", GNOME_UUID])
    if rc is None:
        add("gnome_extension", "optional", "gnome-extensions is not available (not a GNOME session?)")
        return
    if rc != 0:
        ext_dir = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "gnome-shell" / "extensions" / GNOME_UUID
        if ext_dir.is_dir():
            _, listed = _run(["gsettings", "get", "org.gnome.shell", "enabled-extensions"])
            if GNOME_UUID in listed:
                add("gnome_extension", "todo", "installed and enabled, but the running shell has not loaded it yet",
                    "Log out and back in once (GNOME only loads extensions at login)")
            else:
                add("gnome_extension", "todo", "installed but not in org.gnome.shell enabled-extensions",
                    f"gnome-extensions enable {GNOME_UUID}, then log out and back in once")
        else:
            add("gnome_extension", "todo", "not installed", "Run ./install.sh from the Kiply checkout")
        return
    state = re.search(r"^\s*State:\s*(.+?)\s*$", out, re.MULTILINE)
    word = state.group(1).upper() if state else "UNKNOWN"
    if word == "ACTIVE":
        add("gnome_extension", "ok", "active in the running shell")
    elif word in ("ERROR", "OUT OF DATE"):
        add("gnome_extension", "error", f"state {word}", f"gnome-extensions info {GNOME_UUID}")
    else:
        add("gnome_extension", "todo", f"state {word}", f"gnome-extensions enable {GNOME_UUID}")


def _vscode_local_check(add: Callable[..., None]) -> None:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    settings = base / "Code" / "User" / "settings.json"
    action = "Settings -> Integrations -> Set up VS Code"
    if not settings.parent.is_dir():
        add("vscode", "optional", "VS Code settings not found")
        return
    try:
        text = settings.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    if '"window.title"' in text:
        add("vscode", "ok", "window.title is set (checked in the file, approximate)")
    else:
        add("vscode", "optional", "window.title is not set: VS Code projects are harder to recognise", action)


def _claude_code_check(add: Callable[..., None]) -> None:
    """Whether the Claude Code hooks of `kiply hook` are in ~/.claude/settings.json (read here: the daemon may not write it)."""
    try:
        from kiply import claude_code  # inside the try: the doctor must run with only the core modules

        plan = claude_code.plan("install")
    except Exception:  # noqa: BLE001 - an optional integration never breaks the doctor
        add("claude_code", "optional", "Claude Code settings could not be checked")
        return
    if plan["installed"]:
        add("claude_code", "ok", f"hooks installed in {plan['settings_path']}")
    elif plan["partial"]:
        add("claude_code", "todo", "some Kiply hooks in the Claude Code settings are missing or out of date", "kiply hook install")
    elif plan["can_apply"]:
        add("claude_code", "optional", "Claude Code sessions are not recorded (hooks not installed)", "kiply hook install")
    else:
        add("claude_code", "optional", plan["reason"] or "Claude Code settings not found")


# The optional desktop tools Kiply runs and what is lost without each (README, Requirements). Looked up on the
# PATH of the shell that runs `kiply doctor`; the service gets the systemd user manager's PATH, normally the same.
_OPTIONAL_TOOLS = (
    ("pactl", "meeting detection"),
    ("git", "git evidence"),
    ("gh", "GitHub pull request hints"),
    ("notify-send", "outage notifications"),
    ("xdg-open", "opening the browser"),
)


def _tools_check(add: Callable[..., None]) -> None:
    missing = [(tool, feature) for tool, feature in _OPTIONAL_TOOLS if shutil.which(tool) is None]
    if not missing:
        add("tools", "ok", "pactl, git, gh, notify-send and xdg-open are installed")
        return
    add("tools", "optional", "not found: " + ", ".join(f"{tool} (no {feature})" for tool, feature in missing),
        "Install them with your package manager if you want those features; everything else works without them")


def run_doctor(*, skip_op_test: bool = False) -> dict:
    """Collect every check. Returns ``{"verdict", "exit_code", "setup": [{id, state, detail, action}]}``
    where ``setup`` has the structure of ``GET /api/status`` (SPEC 7.1). No secret is ever included."""
    checks: list[dict] = []

    def add(check_id: str, state: str, detail: str = "", action: str | None = None) -> None:
        checks.append({"id": check_id, "state": state, "detail": _clean(detail), "action": action and _clean(action)})

    cfg: dict | None
    try:
        cfg = config.load()
        add("config", "ok", "valid")
    except (config.ConfigError, ValueError) as exc:
        cfg = None
        add("config", "error", f"invalid: {exc}", "Fix or move config.json (nothing was changed)")
    port = int(cfg["server"]["port"]) if cfg else config.DEFAULT_PORT

    rc, word = _run(["systemctl", "--user", "is-active", UNIT])
    word = word.strip()
    if rc is None or word not in ("active", "inactive", "failed", "activating", "deactivating"):
        add("service", "optional", "the systemd user manager is not reachable from here",
            f"Fine if you run `kiply serve` yourself; otherwise check: systemctl --user status {UNIT}")
    elif word == "active":
        rc2, _ = _run(["systemctl", "--user", "is-enabled", UNIT])
        if rc2 == 0:
            add("service", "ok", "active and enabled at login")
        else:
            add("service", "todo", "active but not enabled at login", f"systemctl --user enable {UNIT}")
    else:
        add("service", "error", f"service is {word}",
            f"systemctl --user start {UNIT}   (logs: journalctl --user -u kiply -n 50)")

    ingest = _read_token(config.token_file())
    ui = _read_token(config.ui_token_file())
    status_data: dict | None = None
    try:
        with socket.create_connection((LOOPBACK, port), timeout=1.0):
            reachable = True
    except OSError:
        reachable = False
    if not reachable:
        add("port", "error", f"nothing listens on 127.0.0.1:{port}", f"Start the daemon: systemctl --user start {UNIT}")
        add("daemon", "error", "the daemon is not running")
    else:
        add("port", "ok", f"127.0.0.1:{port} accepts connections")
        client = Daemon(port, 5.0)
        try:
            if ingest is None:
                add("health", "todo", "no ingest token on disk yet", f"Restart the service once: systemctl --user restart {UNIT}")
            else:
                status, body = client.call("GET", "/api/health", ingest_token=ingest)
                if status == 200 and isinstance(body, dict) and body.get("authenticated") is True:
                    add("health", "ok", f"the daemon accepts the ingest token (version {_clean(body.get('version', '?'), 20)})")
                elif status == 401:
                    add("health", "error", "the ingest token on disk is not the one the daemon uses",
                        f"systemctl --user restart {UNIT}")
                else:
                    add("health", "error", f"unexpected answer from /api/health (HTTP {status})")
            if ui is None:
                add("ui_session", "todo", "no UI token on disk yet", f"Restart the service once: systemctl --user restart {UNIT}")
            else:
                status, body = client.call("GET", "/api/status", ui_token=ui)
                if status == 200 and isinstance(body, dict):
                    status_data = body
                    add("ui_session", "ok", "the daemon accepts the UI token on disk")
                elif status == 401:
                    add("ui_session", "todo", "the daemon rejects the UI token on disk", f"systemctl --user restart {UNIT}")
                else:
                    add("ui_session", "error", f"/api/status answered HTTP {status}")
            if status_data is not None:
                for item in status_data.get("setup") or []:
                    if not (isinstance(item, dict) and item.get("state") in _SETUP_STATES and isinstance(item.get("id"), str)):
                        continue
                    if item["id"] in _DOCTOR_OWN_CHECKS:
                        continue  # checked below, with a more precise answer
                    detail = str(item.get("detail") or "") or _SETUP_DEFAULT_DETAIL.get((item["id"], item["state"]), "")
                    add(item["id"], item["state"], detail, item.get("action") or _SETUP_DEFAULT_ACTION.get(item["id"]))
                op = status_data.get("openproject") or {}
                if op.get("configured") is True:
                    if skip_op_test:
                        add("op_connection", "optional", "skipped (--skip-op-test)")
                    else:
                        status, body = client.call("POST", "/api/op/test", {}, ui_token=ui)
                        if status == 200 and isinstance(body, dict) and body.get("ok") is True:
                            who = body.get("user") if isinstance(body.get("user"), dict) else {}
                            add("op_connection", "ok", f"OpenProject accepted the key (user #{_clean(who.get('id', '?'), 12)})")
                        elif status == 200 and isinstance(body, dict):
                            add("op_connection", "error", f"{body.get('code', 'failed')}: {body.get('message', '')}",
                                "Check the key (kiply set-key), the connection and openproject.base_url")
                        else:
                            add("op_connection", "error", f"the connection test answered HTTP {status}: {_error_text(body)}")
                status, body = client.call("GET", "/api/integrations/vscode", ui_token=ui)
                if status == 200 and isinstance(body, dict):
                    if body.get("has_window_title") is True:
                        add("vscode", "ok", "window.title is set")
                    else:
                        add("vscode", "optional", "window.title is not set: VS Code projects are harder to recognise",
                            "Settings -> Integrations -> Set up VS Code")
                else:
                    _vscode_local_check(add)
        except DaemonUnreachable:
            add("daemon", "error", "the daemon stopped answering during the checks")
    if not any(c["id"] == "vscode" for c in checks):
        _vscode_local_check(add)
    _claude_code_check(add)

    _gnome_check(add)
    _tools_check(add)

    expected_url = f"http://{LOOPBACK}:{port}"
    ext = config.extension_file()
    try:
        info = json.loads(ext.read_text(encoding="utf-8"))
        fresh = isinstance(info, dict) and info.get("url") == expected_url and (ingest is None or info.get("token") == ingest)
        if fresh:
            add("extension_json", "ok", "present and current")
        else:
            add("extension_json", "todo", "present but stale (port or token changed)", f"systemctl --user restart {UNIT}")
    except (OSError, ValueError):
        add("extension_json", "todo", "missing or unreadable (the daemon writes it at start)", f"systemctl --user restart {UNIT}")

    chrome_dir = config.get(cfg, "integrations.chrome_extension_dir") if cfg else None
    if not chrome_dir:
        add("pairing_json", "optional", "integrations.chrome_extension_dir is not set (install.sh sets it)")
    else:
        pairing = Path(chrome_dir).expanduser() / "pairing.json"
        if not pairing.parent.is_dir():
            add("pairing_json", "error", "the recorded Chrome extension directory does not exist", "Run ./install.sh again")
        elif pairing.exists() and not pairing.is_symlink():
            # An older install copied the token into a plain file: it stops working at the next rotation.
            add("pairing_json", "todo", "a plain file instead of the link to extension.json (it goes stale when the tokens rotate)",
                "Run ./install.sh again: it replaces the file by the link")
        else:
            try:
                info = json.loads(pairing.read_text(encoding="utf-8"))
                if isinstance(info, dict) and info.get("url") == expected_url and (ingest is None or info.get("token") == ingest):
                    add("pairing_json", "ok", "linked to extension.json and current")
                else:
                    add("pairing_json", "todo", "present but stale", f"systemctl --user restart {UNIT}")
            except (OSError, ValueError):
                if pairing.is_symlink():
                    add("pairing_json", "todo", "the link exists but extension.json is missing or unreadable (the daemon writes it at start)",
                        f"systemctl --user restart {UNIT}")
                else:
                    add("pairing_json", "todo", "missing: the Chrome extension has nothing to pair with (install.sh links it to extension.json)",
                        "Run ./install.sh again, or paste the URL and token from `kiply show-token` into the extension's options page")

    problems = []
    for path, is_dir in ((config.config_dir(), True), (config.data_dir(), True), (config.config_file(), False),
                         (config.secrets_file(), False), (config.token_file(), False), (config.ui_token_file(), False),
                         (config.mcp_token_file(), False), (config.extension_file(), False), (config.nonce_file(), False),
                         (config.db_path(), False)):
        problem = _mode_problem(path, is_dir)
        if problem:
            problems.append(problem)
    if chrome_dir:
        problem = _mode_problem(Path(chrome_dir).expanduser() / "pairing.json", False)
        if problem:
            problems.append(problem)
    if problems:
        add("permissions", "todo", "; ".join(problems), "chmod 600 / 700 them, or restart the service (it repairs modes at start)")
    else:
        add("permissions", "ok", "private files are 0600 and private directories 0700")

    states = [c["state"] for c in checks]
    if "error" in states:
        verdict, code = "problems", 2
    elif "todo" in states:
        verdict, code = "action_needed", 1
    else:
        verdict, code = "ok", 0
    return {"verdict": verdict, "exit_code": code, "setup": checks}


def cmd_doctor(args: argparse.Namespace) -> int:
    result = run_doctor(skip_op_test=args.skip_op_test)
    if args.json:
        print(json.dumps(result, indent=2))
        return result["exit_code"]
    print("Kiply doctor")
    for check in result["setup"]:
        detail = f"  {check['detail']}" if check["detail"] else ""
        print(f"  {check['state']:<8} {check['id']:<16}{detail}")
        if check["action"] and check["state"] != "ok":
            print(f"  {'':<8} {'':<16}  -> {check['action']}")
    counts = {s: sum(1 for c in result["setup"] if c["state"] == s) for s in ("error", "todo")}
    summary = {"ok": "Verdict: OK",
               "action_needed": f"Verdict: ACTION NEEDED ({counts['todo']} to do)",
               "problems": f"Verdict: PROBLEMS FOUND ({counts['error']} error(s), {counts['todo']} to do)"}
    print(summary[result["verdict"]])
    return result["exit_code"]


# --------------------------------------------------------------------------- tokens


def cmd_show_token(args: argparse.Namespace) -> int:
    """Print the ingest URL and token (what the Chrome options page asks for). The UI token is never shown."""
    cfg = _load_cfg()
    if not args.yes:
        if not _is_interactive():
            raise CliError("refusing to print a token without a terminal; pass --yes if you really want that", 2)
        if _ask("Print the ingest token on screen? [y/N] ").strip().lower() not in ("y", "yes"):
            raise CliError("not confirmed, nothing printed", 1)
    config.ensure_dirs()
    print(f"url:   http://{LOOPBACK}:{_port(cfg)}")
    print(f"token: {config.ingest_token()}")
    return 0


def _signal_daemon_reload() -> str:
    """SIGHUP through systemd (main process only, never by process name). Returns active|inactive|unknown."""
    rc, word = _run(["systemctl", "--user", "is-active", UNIT])
    if rc is None or word.strip() not in ("active", "inactive", "failed"):
        return "unknown"
    if word.strip() != "active":
        return "inactive"
    rc, _ = _run(["systemctl", "--user", "kill", "--signal=SIGHUP", "--kill-whom=main", UNIT])
    return "active" if rc == 0 else "unknown"


def cmd_rotate_tokens(_args: argparse.Namespace) -> int:
    cfg = _load_cfg()
    config.ensure_dirs()
    config.rotate_tokens()
    # rotate_tokens() only replaces the token files; extension.json must carry the new ingest token even when
    # the daemon is down, so the collectors never keep an unusable one. The Chrome extension's pairing.json is a
    # link to it (made by install.sh), so it follows without a second write.
    config.write_extension_file(_port(cfg), cfg)
    state = _signal_daemon_reload()
    print("The ingest, UI and MCP tokens were replaced (the old ones no longer work).")
    if state == "active":
        print("The running daemon was told to reload them (SIGHUP); no restart is needed.")
    elif state == "inactive":
        print("The service is not running; the new tokens are used when it starts.")
    else:
        print(f"Could not signal the daemon: restart it (systemctl --user restart {UNIT}) if it is running.")
    print("The GNOME extension and the Chrome extension re-read their pairing files on their own.")
    print("An already open Kiply tab needs a new session: run `kiply open`.")
    print("`kiply mcp` reads its token again on every call, so Claude needs no reconfiguration.")
    print("If you pasted the token into the Chrome options page by hand, paste the new one (`kiply show-token`).")
    return 0


# --------------------------------------------------------------------------- Claude (MCP)


def cmd_mcp(args: argparse.Namespace) -> int:
    """Run the MCP server on stdio for a Claude client, or (``--config``) print how to connect one."""
    from kiply import mcp_server

    if args.print_config:
        print(mcp_server.client_snippets(mcp_server.launcher_path()), end="")
        return 0
    cfg = _load_cfg()
    return mcp_server.run(_port(cfg))


# --------------------------------------------------------------------------- Claude Code hook


def cmd_hook(args: argparse.Namespace) -> int:
    """No action: the hook itself (Claude Code runs it; silent, always 0). ``install`` / ``uninstall``: change the hooks
    entries in ~/.claude/settings.json after showing the change (the daemon's sandbox may not write that file)."""
    from kiply import claude_code

    if args.action is None:
        return claude_code.run_hook()
    plan = claude_code.plan(args.action)
    if not plan["can_apply"]:
        if plan["readable"] and not plan["changes"]:
            print(f"Nothing to do: {plan['reason']} ({plan['settings_path']}).")
            return 0
        raise CliError(plan["reason"] or "nothing can be changed", 1)
    verb = "add these hooks to" if args.action == "install" else "remove the Kiply hooks from"
    print(f"Kiply will {verb} {plan['settings_path']}:\n")
    print(plan["diff_preview"])
    print()
    if args.action == "install":
        print("They run `kiply hook`, which sends Kiply the time, the event, the folder and a salted hash of the session id;")
        print("never the prompt, the transcript or what the tools read or write. Your own hooks stay as they are.")
    if plan["reformats"]:
        print("The file is rewritten with 2-space indentation; its other settings do not change.")
    print("A backup of the file is written next to it.")
    if not args.yes:
        if not _is_interactive():
            raise CliError("refusing to change the Claude Code settings without a terminal; pass --yes to confirm", 2)
        if _ask("Apply this change? [y/N] ").strip().lower() not in ("y", "yes"):
            raise CliError("not confirmed, nothing changed", 1)
    result = claude_code.apply(args.action, expect=plan["_before"])  # exactly the change shown, or nothing
    if not result["applied"]:
        raise CliError(result["reason"] or "nothing was changed", 1)
    done = "installed" if args.action == "install" else "removed"
    backup = f" Backup: {result['backup']}" if result.get("backup") else ""
    print(f"Claude Code hooks {done}.{backup}")
    if args.action == "install":
        print("New Claude Code sessions report to Kiply; a session that is already running picks the hooks up when it restarts.")
    return 0


# --------------------------------------------------------------------------- OpenProject key


def _read_key(args: argparse.Namespace) -> str:
    if args.from_file:
        if args.from_file == "-":
            text = sys.stdin.read(4097)
        else:
            path = Path(args.from_file).expanduser()
            try:
                if stat.S_IMODE(path.stat().st_mode) & 0o077:
                    print(f"warning: {path} is readable by other users; consider chmod 600", file=sys.stderr)
                with path.open("r", encoding="utf-8") as fh:
                    text = fh.read(4097)
            except OSError as exc:
                raise CliError(f"cannot read {path}: {exc.strerror}", 2) from exc
            except UnicodeDecodeError as exc:
                raise CliError(f"{path} is not a text file", 2) from exc
        if len(text) > 4096:
            raise CliError("that file is too large to be an API key", 2)
    else:
        if not _is_interactive():
            raise CliError("no terminal for a hidden prompt: use --from-file PATH (or --from-file - for stdin)", 2)
        text = getpass.getpass("OpenProject API key (input hidden): ")
    key = text.strip()
    if not key:
        raise CliError("empty key, nothing changed", 2)
    return key


# Answers of POST /api/op/test that mean the key was NOT tested (never sent to OpenProject, or OpenProject never
# answered): such a key is saved, with a note saying so. Any other failure is a key OpenProject did not accept.
_KEY_UNTESTED = {
    "not_configured": "no OpenProject URL is set yet (Settings, OpenProject, OpenProject URL)",
    "untrusted_host": "the OpenProject URL cannot be used yet (trust its host with kiply config trust-host <host>; it must be https)",
    "network": "OpenProject could not be reached",
}


def cmd_set_key(args: argparse.Namespace) -> int:
    """Store the OpenProject API key after testing it through the daemon (SPEC section 11). A key OpenProject rejects is
    saved only after a confirmation on a terminal. A key that could not be tested (no URL set yet, which is how a new
    installation starts, an untrusted host, OpenProject or the daemon unreachable) is saved, and the answer says plainly
    that it was not tested."""
    key = _read_key(args)
    try:
        config._check_key(key)  # same rule the daemon enforces; checked before anything is sent or stored
    except config.ConfigError as exc:
        raise CliError(str(exc), 2) from exc
    cfg = _load_cfg()
    verdict: str | None = None  # "ok", an error code, or None = the daemon could not be asked
    ui = _read_token(config.ui_token_file())
    if ui:
        try:
            status, data = Daemon(_port(cfg), 20.0).call("POST", "/api/op/test", {"api_key": key}, ui_token=ui)
            if status == 200 and isinstance(data, dict):
                verdict = "ok" if data.get("ok") is True else _clean(data.get("code", "failed"), 40)
        except DaemonUnreachable:
            verdict = None
    untested = "the daemon is not reachable" if verdict is None else _KEY_UNTESTED.get(verdict)
    rejected = verdict != "ok" and untested is None
    if rejected:
        print(f"OpenProject did not accept that key ({verdict}).", file=sys.stderr)
        if not (_is_interactive() and _ask("Save it anyway? [y/N] ").strip().lower() in ("y", "yes")):
            raise CliError("the key was not saved", 1)
    config.ensure_dirs()
    try:
        config.set_api_key(key)
    except config.ConfigError as exc:
        raise CliError(str(exc), 2) from exc
    if verdict == "ok":
        print("OpenProject API key saved to secrets.json (mode 0600) and verified against OpenProject.")
    elif rejected:
        print("OpenProject API key saved to secrets.json (mode 0600), although OpenProject did not accept it.")
    else:
        print(f"OpenProject API key saved to secrets.json (mode 0600), but it was NOT tested: {untested}.")
        print("Test it once that is fixed: Settings, OpenProject, Test (or run: kiply doctor).")
    return 0


# --------------------------------------------------------------------------- pause / resume


def _pause_arg(value: str) -> dict:
    if value == "until-tomorrow":
        return {"until": "tomorrow"}
    match = re.fullmatch(r"(\d{1,4})([mh])", value)
    if not match:
        raise argparse.ArgumentTypeError("use a duration like 30m or 2h, or until-tomorrow")
    minutes = int(match.group(1)) * (60 if match.group(2) == "h" else 1)
    if not 1 <= minutes <= 1440:
        raise argparse.ArgumentTypeError("the duration must be between 1 minute and 24 hours (1440m)")
    return {"minutes": minutes}


def _format_until(ts: float) -> str:
    when = time.localtime(ts)
    fmt = "%H:%M" if time.strftime("%Y-%m-%d", when) == time.strftime("%Y-%m-%d") else "%a %d %b %H:%M"
    return time.strftime(fmt, when)


def cmd_pause(args: argparse.Namespace) -> int:
    data = _ui_request("POST", "/api/pause", args.duration)
    until = data.get("paused_until") if isinstance(data, dict) else None
    if isinstance(until, (int, float)) and not isinstance(until, bool):
        print(f"Tracking paused until {_format_until(float(until))}. `kiply resume` ends the pause earlier.")
    else:
        print("Tracking paused.")
    return 0


def cmd_resume(_args: argparse.Namespace) -> int:
    data = _ui_request("POST", "/api/pause", {"resume": True})
    until = data.get("paused_until") if isinstance(data, dict) else None
    if (isinstance(data, dict) and data.get("pause_reason") == "schedule"
            and isinstance(until, (int, float)) and not isinstance(until, bool)):
        print(f"No pause is running, but this is outside your tracking schedule: recording starts at "
              f"{_format_until(float(until))}. Change the schedule in Settings, Tracking.")
        return 0
    print("Tracking resumed.")
    return 0


# --------------------------------------------------------------------------- config trust-host


def _normalise_host(value: str) -> str:
    host = value.strip().lower().rstrip(".")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if not host.isascii() or not re.fullmatch(rf"{label}(?:\.{label})+", host):
        raise CliError("expected a DNS host name such as openproject.example.com (no scheme, port, path or userinfo)", 2)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    raise CliError("IP addresses cannot be trusted: use the DNS name of the OpenProject server", 2)


def cmd_trust_host(args: argparse.Namespace) -> int:
    """Allow the OpenProject API key to be sent to one more host. Interactive on purpose and with no
    ``--yes``: trusting a host lets whoever controls it read the key."""
    host = _normalise_host(args.host)
    cfg = _load_cfg()
    trusted = [str(h) for h in config.get(cfg, "openproject.trusted_hosts")]
    if host in (h.lower() for h in trusted):
        print(f"{host} is already trusted.")
        return 0
    if not _is_interactive():
        raise CliError("this needs a terminal: trusting a host cannot be scripted", 2)
    print(f"The OpenProject API key is only ever sent to trusted hosts ({', '.join(trusted)}).")
    print(f"Trusting {host} means whoever controls that server can read your key.")
    if _ask("Type the host name again to confirm: ").strip().lower() != host:
        raise CliError("not confirmed, nothing changed", 1)
    config.ensure_dirs()
    try:
        config.update({"openproject": {"trusted_hosts": trusted + [host]}})
    except config.ConfigError as exc:
        raise CliError(str(exc), 2) from exc
    print(f"{host} is now trusted. Set openproject.base_url in Settings, then paste the key for that server.")
    return 0


# --------------------------------------------------------------------------- parser


def _port_arg(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("not a number") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be 1-65535")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kiply", description="Kiply: a local activity tracker that turns window "
                                     "activity into OpenProject time entries (you review everything before it is sent).")
    parser.add_argument("-V", "--version", action="version", version=f"kiply {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    def add(name: str, func: Callable[[argparse.Namespace], int], help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func)
        return p

    p = add("serve", cmd_serve, "run the daemon in the foreground (what the systemd service runs)")
    p.add_argument("--port", type=_port_arg, default=None, help="listen port (default: server.port, 8731)")
    add("open", cmd_open, "open the web UI in your browser (pairs it with a single-use code)")
    p = add("doctor", cmd_doctor, "check the installation and say what is left to do")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--skip-op-test", action="store_true", help="do not test the OpenProject connection")
    p = add("show-token", cmd_show_token, "print the ingest URL and token (for the Chrome extension options page)")
    p.add_argument("--yes", "-y", action="store_true", help="do not ask first")
    add("rotate-tokens", cmd_rotate_tokens, "replace the ingest, UI and MCP tokens and tell the running daemon")
    p = add("mcp", cmd_mcp, "let Claude read your activity and propose assignments (MCP server on stdio; started by Claude, not by you)")
    p.add_argument("--config", dest="print_config", action="store_true", help="print how to connect Claude Code or Claude Desktop, and exit")
    p = add("set-key", cmd_set_key, "store the OpenProject API key (hidden prompt, never an argument)")
    p.add_argument("--from-file", metavar="PATH", help="read the key from PATH (- for stdin) instead of prompting")
    p = add("pause", cmd_pause, "pause tracking: 30m, 2h or until-tomorrow")
    p.add_argument("duration", type=_pause_arg, metavar="DURATION", help="30m, 2h (1 minute to 24 hours) or until-tomorrow")
    add("resume", cmd_resume, "end a pause")
    p = add("hook", cmd_hook, "Claude Code hook (run by Claude Code); `hook install` / `hook uninstall` set it up")
    p.add_argument("action", nargs="?", choices=("install", "uninstall"), default=None,
                   help="add or remove the hooks in ~/.claude/settings.json (shows the change and asks first)")
    p.add_argument("--yes", "-y", action="store_true", help="do not ask first")
    p = sub.add_parser("config", help="change settings that are deliberately not in the web UI")
    csub = p.add_subparsers(dest="config_command", metavar="SUBCOMMAND", required=True)
    t = csub.add_parser("trust-host", help="let the API key be sent to one more OpenProject host (asks for confirmation)")
    t.add_argument("host")
    t.set_defaults(func=cmd_trust_host)
    add("version", cmd_version, "print the version")
    return parser


def main(argv: list[str] | None = None) -> int:
    if (sys.argv[1:] if argv is None else argv) == ["hook"]:
        # Claude Code runs this on every hook event: straight to the hook (no parser), silent, and always 0
        try:
            from kiply import claude_code

            return claude_code.run_hook()
        except BaseException:  # noqa: BLE001
            return 0
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except CliError as exc:
        print(f"kiply: {exc}", file=sys.stderr)
        return exc.code
    except config.ConfigError as exc:
        print(f"kiply: {_clean(exc)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
