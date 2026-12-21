"""Claude Code integration: the ``kiply hook`` command and the hooks entries it needs in ``~/.claude/settings.json``.

**The hook** (``run_hook``). Claude Code runs a hook command with one JSON object on stdin (verified against
https://code.claude.com/docs/en/hooks, December 2026): common fields ``session_id``, ``transcript_path``, ``cwd``,
``permission_mode``, ``hook_event_name``, plus per event ``prompt`` (UserPromptSubmit), ``source`` (SessionStart),
``reason`` (SessionEnd), ``tool_name`` / ``tool_input`` / ``tool_response`` (PostToolUse). Plain stdout of a
SessionStart or UserPromptSubmit hook that exits 0 is added to Claude's context and exit code 2 blocks a prompt, so
the hook **prints nothing and always exits 0**. It takes exactly three top-level fields, ``session_id``, ``cwd`` and
``hook_event_name``: a small scanner walks the top level of the object and steps over every other value without decoding
it, so the prompt, the transcript path and the tool inputs and outputs are never parsed, kept or sent, and it stops
reading as soon as it has the three. It then makes ONE request to the local daemon (``POST /api/ingest/agent`` with the
ingest token from ``extension.json``) under a hard time budget and drops the event on any problem (daemon down, wrong
token, slow answer): ``{v, ts, agent, event, cwd, session}``, where ``session`` is HMAC-SHA256 of the session id under a
random local key (``<config dir>/agent-salt``, mode 0600), never the id itself.

**The setup** (``plan`` / ``apply``). The daemon runs under ``ProtectSystem=strict`` with write access to its own
directories and the VS Code user directory only (``systemd/kiply.service.in``). ``~/.claude/settings.json`` decides what
Claude Code executes outside any sandbox, so the unit deliberately does NOT get write access to it: the daemon only
reads the file to show the change (``GET /api/integrations/claude-code``), and the write is done by the CLI,
``kiply hook install`` / ``kiply hook uninstall``, after the same preview and a confirmation. The merge never removes or
reorders the user's own hooks: an event that has no ``kiply hook`` entry gets one more matcher group at the end, an
existing ``kiply hook`` entry is updated in place, uninstall removes only ``kiply hook`` entries (and the groups, events
and ``hooks`` object that become empty because of that). The write is atomic (temporary file, fsync, rename, through a
symlink), keeps the file mode and leaves a timestamped backup next to the file.
"""

from __future__ import annotations

import difflib
import hashlib
import hmac
import json
import os
import re
import secrets
import select
import shlex
import shutil
import stat
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import config

AGENT = "claude-code"
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd")
WANTED = ("session_id", "cwd", "hook_event_name")
HOOK_TIMEOUT_S = 5          # Claude Code's own limit for one run of the hook (seconds); the hook ends long before
READ_BUDGET_S = 0.08        # time to read the three fields from stdin
SEND_BUDGET_S = 0.15        # the whole run, request included, ends this long after the start (the interpreter and imports add about 0.1 s)
DRAIN_BUDGET_S = 0.17       # what is left of stdin is read and discarded until then (never parsed)
MAX_SCAN = 1024 * 1024      # bytes of stdin looked at to find the three fields
MAX_FIELD = 8192            # bytes of one wanted value
SALT_FILE = "agent-salt"
MAX_SETTINGS = 1024 * 1024
_URL_RE = re.compile(r"http://(?:127\.0\.0\.1|localhost):([0-9]{1,5})")
_TOKEN_RE = re.compile(r"[0-9a-f]{64}")
_SALT_RE = re.compile(r"[0-9a-f]{64}")


# =========================================================================== the hook


class _Stop(Exception):
    """End of input, too much input, or input that is not the expected object: the event is dropped."""


_SPECIAL = re.compile(rb'["{}\[\]]')
_SCALAR_END = re.compile(rb"[,}\]\s]")
_WS = b" \t\r\n"


class _Scanner:
    """Reads the top level of a JSON object from a byte source and returns only the wanted string fields.

    Every other value is stepped over: strings by looking for their closing quote, objects and arrays by counting
    brackets outside strings. Nothing but the wanted values is ever decoded. Reading stops as soon as all of them were
    seen (``read`` is only called while more input is needed)."""

    def __init__(self, read: Callable[[], bytes], wanted: tuple[str, ...] = WANTED, limit: int = MAX_SCAN) -> None:
        self.read, self.wanted, self.limit = read, wanted, limit
        self.buf = bytearray()
        self.pos = 0

    def _fill(self) -> None:
        if len(self.buf) >= self.limit:
            raise _Stop("too much input")
        chunk = self.read()
        if not chunk:
            raise _Stop("end of input")
        self.buf += chunk[: self.limit - len(self.buf) + 1]

    def _peek(self) -> int:
        while self.pos >= len(self.buf):
            self._fill()
        return self.buf[self.pos]

    def _ws(self) -> int:
        while True:
            c = self._peek()
            if c not in _WS:
                return c
            self.pos += 1

    def _expect(self, ch: bytes) -> None:
        if self._ws() != ch[0]:
            raise _Stop("not the expected JSON")
        self.pos += 1

    def _string_end(self) -> int:
        """``pos`` is on an opening quote: the index of the closing quote (input is read as needed)."""
        start = self.pos + 1
        search = start
        while True:
            q = self.buf.find(b'"', search)
            if q < 0:
                search = len(self.buf)
                self._fill()
                continue
            back = 0
            while q - 1 - back >= start and self.buf[q - 1 - back] == 0x5C:  # backslashes before the quote
                back += 1
            if back % 2 == 0:
                return q
            search = q + 1

    def _skip_value(self) -> None:
        c = self._ws()
        if c == 0x22:  # "
            self.pos = self._string_end() + 1
            return
        if c in (0x7B, 0x5B):  # { [
            depth = 0
            while True:
                while True:
                    m = _SPECIAL.search(self.buf, self.pos)
                    if m:
                        break
                    self.pos = len(self.buf)
                    self._fill()
                self.pos = m.start()
                ch = self.buf[self.pos]
                if ch == 0x22:
                    self.pos = self._string_end() + 1
                    continue
                self.pos += 1
                depth += 1 if ch in (0x7B, 0x5B) else -1
                if depth == 0:
                    return
        while True:  # a number, true, false or null: up to the next delimiter
            m = _SCALAR_END.search(self.buf, self.pos)
            if m:
                self.pos = m.start()
                return
            self.pos = len(self.buf)
            self._fill()

    def scan(self) -> dict[str, str]:
        found: dict[str, str] = {}
        self._expect(b"{")
        if self._ws() == 0x7D:
            return found
        while True:
            if self._ws() != 0x22:
                raise _Stop("a key must be a string")
            end = self._string_end()
            raw_key = bytes(self.buf[self.pos:end + 1])
            self.pos = end + 1
            key = json.loads(raw_key) if len(raw_key) <= 64 else None  # keys we want are short; a long one is skipped
            self._expect(b":")
            if key in self.wanted and key not in found and self._ws() == 0x22:
                end = self._string_end()
                raw = bytes(self.buf[self.pos:end + 1])
                self.pos = end + 1
                if len(raw) <= MAX_FIELD:
                    value = json.loads(raw)
                    if isinstance(value, str):
                        found[key] = value
                if all(k in found for k in self.wanted):
                    return found
            else:
                self._skip_value()
            c = self._ws()
            self.pos += 1
            if c == 0x7D:
                return found
            if c != 0x2C:
                raise _Stop("not the expected JSON")


def read_fields(read: Callable[[], bytes]) -> dict[str, str]:
    """The wanted top-level string fields of the JSON object ``read`` yields (``{}`` when it is not one)."""
    try:
        return _Scanner(read).scan()
    except (_Stop, ValueError, UnicodeDecodeError):
        return {}


def _fd_reader(fd: int, deadline: float, clock: Callable[[], float]) -> Callable[[], bytes]:
    """Chunks of ``fd`` until ``deadline``: an empty result means end of input or time is up (never blocks past it)."""
    def read() -> bytes:
        left = deadline - clock()
        if left <= 0:
            return b""
        ready, _, _ = select.select([fd], [], [], left)
        if not ready:
            return b""
        return os.read(fd, 65536)
    return read


def _drain(fd: int, deadline: float, clock: Callable[[], float]) -> None:
    """Read and discard what the writer still sends (the rest of a large prompt or tool output is never looked at), so
    Claude Code does not write into a closed pipe; stops at EOF or at ``deadline``."""
    read = _fd_reader(fd, deadline, clock)
    total = 0
    while total < 64 * MAX_SCAN:
        chunk = read()
        if not chunk:
            return
        total += len(chunk)


def session_key(session_id: str, salt: bytes) -> str:
    return hmac.new(salt, session_id.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:32]


def _salt(cfg_dir: Path) -> bytes | None:
    """The local key of the session hash: created once (0600) in the config directory, which must already exist."""
    path = cfg_dir / SALT_FILE
    for _ in range(2):
        try:
            with open(path, "rb") as fh:
                text = fh.read(128).decode("ascii", "replace").strip()
            return text.encode() if _SALT_RE.fullmatch(text) else None
        except FileNotFoundError:
            if not cfg_dir.is_dir():
                return None
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue  # another hook run made it a moment ago
            with os.fdopen(fd, "w") as fh:
                fh.write(secrets.token_hex(32))
    return None


def _daemon(cfg_dir: Path) -> tuple[int, str] | None:
    """``(port, ingest token)`` from ``extension.json`` (the file the collectors pair from), loopback only."""
    try:
        with open(cfg_dir / "extension.json", "rb") as fh:
            info = json.loads(fh.read(4096))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    url, token = info.get("url"), info.get("token")
    m = _URL_RE.fullmatch(url) if isinstance(url, str) else None
    if not m or not isinstance(token, str) or not _TOKEN_RE.fullmatch(token) or not 1 <= int(m.group(1)) <= 65535:
        return None
    return int(m.group(1)), token


def build_event(fields: dict[str, str], salt: bytes, now: float) -> dict | None:
    """The body of ``POST /api/ingest/agent`` for the scanned fields, or None when the event is not one Kiply uses."""
    event, cwd, sid = fields.get("hook_event_name"), fields.get("cwd"), fields.get("session_id")
    if event not in HOOK_EVENTS or not isinstance(cwd, str) or not cwd.startswith("/") or not sid:
        return None
    if len(cwd) > 1024 or any(ord(ch) < 32 for ch in cwd):
        return None
    return {"v": 1, "ts": round(now, 3), "agent": AGENT, "event": event, "cwd": cwd, "session": session_key(sid, salt)}


def _post(port: int, token: str, body: dict, deadline: float, clock: Callable[[], float]) -> None:
    import http.client
    left = deadline - clock()
    if left <= 0:
        return
    data = json.dumps(body, separators=(",", ":")).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=left)
    try:
        conn.request("POST", "/api/ingest/agent", body=data,
                     headers={"Content-Type": "application/json", "X-Kiply-Token": token})
        left = deadline - clock()
        if left > 0 and conn.sock is not None:
            conn.sock.settimeout(left)
            conn.getresponse().read(4096)
    finally:
        conn.close()


def run_hook(*, stdin_fd: int | None = None, clock: Callable[[], float] = time.monotonic,
             wall: Callable[[], float] = time.time, cfg_dir: Path | None = None) -> int:
    """``kiply hook``: one event to the daemon, or nothing. ALWAYS returns 0 and writes nothing to stdout or stderr."""
    start = clock()
    fd = None
    try:
        fd = sys.stdin.fileno() if stdin_fd is None else stdin_fd
        fields = read_fields(_fd_reader(fd, start + READ_BUDGET_S, clock))
        base = config.config_dir() if cfg_dir is None else cfg_dir
        daemon = _daemon(base) if fields else None
        salt = _salt(base) if daemon else None
        body = build_event(fields, salt, wall()) if salt else None
        if body is not None and daemon is not None:
            _post(daemon[0], daemon[1], body, start + SEND_BUDGET_S, clock)
    except BaseException:  # noqa: BLE001 - nothing may ever reach Claude Code: the event is simply lost
        pass
    try:
        if fd is not None:
            _drain(fd, start + DRAIN_BUDGET_S, clock)
    except BaseException:  # noqa: BLE001
        pass
    return 0


# =========================================================================== ~/.claude/settings.json


def claude_dir() -> Path:
    """Claude Code's configuration directory: ``$CLAUDE_CONFIG_DIR`` when set, else ``~/.claude``."""
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env).expanduser() if env else Path.home() / ".claude"


def settings_path() -> Path:
    return claude_dir() / "settings.json"


def launcher_path() -> str:
    """The installed ``kiply`` launcher (as ``kiply mcp --config`` names it): on the PATH, else ``~/.local/bin/kiply``."""
    found = shutil.which("kiply")
    return str(Path(found)) if found else str(Path.home() / ".local" / "bin" / "kiply")


def hook_command(launcher: str | None = None) -> str:
    return f"{shlex.quote(launcher or launcher_path())} hook"


def desired_hook(event: str, command: str) -> dict:
    hook: dict[str, Any] = {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_S}
    if event == "PostToolUse":
        hook["async"] = True  # a heartbeat per tool call: never makes Claude wait
    return hook


def _new_group(event: str, command: str) -> dict:
    group: dict[str, Any] = {"hooks": [desired_hook(event, command)]}
    return {"matcher": "*", **group} if event == "PostToolUse" else group


def is_ours(hook: Any) -> bool:
    """A ``kiply hook`` entry, whatever path the launcher had when it was written."""
    if not isinstance(hook, dict) or hook.get("type") != "command" or not isinstance(hook.get("command"), str):
        return False
    try:
        argv = shlex.split(hook["command"])
    except ValueError:
        return False
    return len(argv) == 2 and os.path.basename(argv[0]) == "kiply" and argv[1] == "hook"


def _display(path: Path) -> str:
    home = str(Path.home())
    p = str(path)
    return "~" + p[len(home):] if p == home or p.startswith(home + os.sep) else p


def _shape_ok(data: dict) -> bool:
    hooks = data.get("hooks")
    if hooks is None:
        return True
    if not isinstance(hooks, dict):
        return False
    for groups in hooks.values():
        if not isinstance(groups, list):
            return False
        for g in groups:
            if not isinstance(g, dict) or not isinstance(g.get("hooks", []), list):
                return False
    return True


def _event_states(data: dict, command: str) -> dict[str, str]:
    """``ok`` (our entry, as it should be), ``stale`` (our entry, another launcher or options) or ``missing``."""
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    out = {}
    for event in HOOK_EVENTS:
        mine = [h for g in hooks.get(event) or [] if isinstance(g, dict) for h in g.get("hooks") or [] if is_ours(h)]
        out[event] = "missing" if not mine else ("ok" if mine[0] == desired_hook(event, command) and len(mine) == 1 else "stale")
    return out


def merged(data: dict, command: str) -> dict:
    """``data`` with one ``kiply hook`` entry per event of ``HOOK_EVENTS`` (a deep copy; the user's entries untouched)."""
    out = json.loads(json.dumps(data))
    hooks = out.setdefault("hooks", {})
    for event in HOOK_EVENTS:
        groups = hooks.setdefault(event, [])
        seen = False
        emptied = []
        for g in groups:
            entries = g.get("hooks")
            if not isinstance(entries, list):
                continue
            kept = []
            for h in entries:
                if is_ours(h):
                    if seen:
                        continue  # a duplicate of ours
                    seen = True
                    h = desired_hook(event, command)
                kept.append(h)
            if entries and not kept:
                emptied.append(g)  # it held only a duplicate of ours: it goes (a group that was empty already stays)
            g["hooks"] = kept
        hooks[event] = [g for g in groups if not any(g is e for e in emptied)]
        if not seen:
            hooks[event].append(_new_group(event, command))
    return out


def removed(data: dict) -> dict:
    """``data`` without any ``kiply hook`` entry; groups, events and ``hooks`` that this empties go too."""
    out = json.loads(json.dumps(data))
    hooks = out.get("hooks")
    if not isinstance(hooks, dict):
        return out
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        new_groups = []
        for g in groups:
            entries = g.get("hooks") if isinstance(g, dict) else None
            if isinstance(entries, list) and any(is_ours(h) for h in entries):
                g = dict(g, hooks=[h for h in entries if not is_ours(h)])
                if not g["hooks"]:
                    continue
            new_groups.append(g)
        if new_groups or not groups:
            hooks[event] = new_groups
        else:
            del hooks[event]
    if not hooks and isinstance(data.get("hooks"), dict) and data["hooks"]:
        del out["hooks"]
    return out


def _render(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _hooks_diff(before: dict, after: dict, name: str) -> str:
    """The change to the ``hooks`` object only, added and removed lines without context: the rest of settings.json can hold
    the user's tokens (``env``) and the preview is shown in the UI."""
    a = _render({"hooks": before.get("hooks", {})}).splitlines()
    b = _render({"hooks": after.get("hooks", {})}).splitlines()
    return "\n".join(difflib.unified_diff(a, b, name, f"{name} (proposed)", n=0, lineterm=""))


def plan(action: str = "install", *, path: Path | None = None, launcher: str | None = None) -> dict[str, Any]:
    """What ``kiply hook install`` / ``uninstall`` would change, without touching anything. Keys starting with ``_`` are
    private (the texts to write); ``public`` drops them."""
    if action not in ("install", "uninstall"):
        raise ValueError("action must be install or uninstall")
    path = path or settings_path()
    command = hook_command(launcher)
    out: dict[str, Any] = {
        "action": action, "settings_path": _display(path), "command": command, "readable": False, "installed": False,
        "partial": False,
        "events": {e: "missing" for e in HOOK_EVENTS}, "can_apply": False, "changes": False, "reason": None,
        "diff_preview": "", "reformats": False,
        "install_command": f"{shlex.quote(launcher or launcher_path())} hook install",
        "uninstall_command": f"{shlex.quote(launcher or launcher_path())} hook uninstall",
        "_before": None, "_after": None, "_real": None,
    }
    try:
        real = Path(os.path.realpath(path))
        if not real.parent.is_dir():
            out["reason"] = f"{_display(path.parent)} not found: is Claude Code installed?"
            return out
        before = ""
        if real.exists():
            if not real.is_file():
                out["reason"] = "settings.json is not a regular file"
                return out
            with open(real, "rb") as fh:
                raw = fh.read(MAX_SETTINGS + 1)
            if len(raw) > MAX_SETTINGS:
                out["reason"] = "settings.json is too large"
                return out
            before = raw.decode("utf-8")
        data = json.loads(before) if before.strip() else {}
    except (OSError, UnicodeDecodeError, ValueError):
        out["reason"] = "settings.json could not be read as JSON; it was left untouched"
        return out
    if not isinstance(data, dict) or not _shape_ok(data):
        out["reason"] = "settings.json does not have the shape Claude Code documents; it was left untouched"
        return out
    out["readable"] = True
    states = _event_states(data, command)
    out["events"] = states
    out["installed"] = all(s == "ok" for s in states.values())
    out["partial"] = not out["installed"] and any(s != "missing" for s in states.values())
    new = merged(data, command) if action == "install" else removed(data)
    after = _render(new)
    out["changes"] = new != data
    out["can_apply"] = out["changes"]
    if not out["changes"]:
        out["reason"] = ("the Claude Code hooks are already installed" if action == "install"
                         else "there are no Kiply hooks to remove")
    out["reformats"] = bool(before.strip()) and _render(data) != before
    out["diff_preview"] = _hooks_diff(data, new, path.name) if out["changes"] else ""
    out["_before"], out["_after"], out["_real"] = before, after, str(real)
    return out


def public(p: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in p.items() if not k.startswith("_")}


def apply(action: str = "install", *, path: Path | None = None, launcher: str | None = None,
          now: float | None = None, expect: str | None = None) -> dict[str, Any]:
    """Write the change of :func:`plan`: ``{"applied": True, "backup": path|None, "reason": None}`` or
    ``{"applied": False, "reason": ...}``. Atomic, keeps the mode, re-checks the file it planned on. ``expect`` is the
    ``_before`` of the plan the user was shown: when the file is no longer that text, nothing is written."""
    p = plan(action, path=path, launcher=launcher)
    if expect is not None and p["_before"] != expect:
        return {"applied": False, "reason": "settings.json changed after it was shown; nothing was written, run it again",
                "backup": None}
    if not p["can_apply"]:
        return {"applied": False, "reason": p["reason"], "backup": None}
    real = p["_real"]
    mode = 0o600
    backup = None
    try:
        if os.path.exists(real):
            with open(real, "rb") as fh:
                current = fh.read(MAX_SETTINGS + 1).decode("utf-8")
            if current != p["_before"]:
                return {"applied": False, "reason": "settings.json changed meanwhile; nothing was written, run it again",
                        "backup": None}
            mode = stat.S_IMODE(os.stat(real).st_mode)
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now if now is not None else time.time()))
            backup = f"{real}.kiply-{stamp}.bak"
            n = 1
            while os.path.exists(backup):
                n += 1
                backup = f"{real}.kiply-{stamp}-{n}.bak"
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "wb") as fh:
                fh.write(current.encode("utf-8"))
    except (OSError, UnicodeDecodeError):
        return {"applied": False, "reason": "settings.json could not be read again; nothing was written", "backup": None}
    tmp = f"{real}.kiply-{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(p["_after"].encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return {"applied": False, "reason": "settings.json could not be written", "backup": backup}
    return {"applied": True, "backup": backup, "reason": None}
