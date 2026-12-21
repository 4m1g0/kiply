"""Shared fixtures of the server test files (not a test module itself).

``Harness`` starts the REAL daemon pieces in-process: a ``Tracker`` (real sessionizer on a temp SQLite file, no
background threads, so no ``pactl`` or ``notify-send``) behind the real ``KiplyServer`` on an ephemeral loopback
port, optionally wired to the fake OpenProject (``tests/fake_op_server.py``). Everything lives in a temporary tree:
the config and data dirs, the VS Code and PWA directories (so the classifier never reads the real ones) and the git
root (so nothing under the real home is scanned). The real OpenProject, systemd, GNOME and Chrome are never touched.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import logging
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_op_server import ROOTS, FakeOP  # noqa: E402
from kiply import app, config, db, openproject, resolver, server  # noqa: E402

MON, TUE, WED, THU = "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"
WP_A, WP_B, WP_OTHER_SCOPE = 4217, 4218, 2001
ACT_ENG = 116
ENV_VARS = ("HOME", "KIPLY_CONFIG_DIR", "KIPLY_DATA_DIR", "KIPLY_PORT", "KIPLY_OP_API_KEY",
            "KIPLY_ALLOW_INSECURE_OP", "KIPLY_VSCODE_DIR", "KIPLY_APPLICATIONS_DIR")


def at(day: str, hour: int = 9, minute: int = 0, second: float = 0) -> float:
    d = dt.datetime.strptime(day, "%Y-%m-%d").replace(hour=hour, minute=minute)
    return d.timestamp() + second


class Clock:
    """The tracker's clock: Thursday 2026-12-03 15:00 local unless moved."""

    def __init__(self, t: float | None = None) -> None:
        self.t = at(THU, 15, 0) if t is None else t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class Response:
    def __init__(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.status = status
        self.header_list = headers
        self.headers = {k.lower(): v for k, v in headers}
        self.body = body

    @property
    def json(self):
        return json.loads(self.body or b"null")

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    @property
    def error_code(self) -> str | None:
        try:
            return self.json["error"]["code"]
        except (ValueError, KeyError, TypeError):
            return None


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def fast_op_factory(cfg: dict) -> openproject.OpenProjectClient:
    """Like ``openproject.make_client`` but without retries and back-off sleeps, so failure tests stay fast."""
    if not str(config.get(cfg, "openproject.base_url") or "").strip():
        raise openproject.OPAuthError("OpenProject is not set up", code="not_configured")
    key, _source = config.get_api_key(cfg)
    if not key:
        raise openproject.OPAuthError("OpenProject API key is not configured", code="not_configured")
    return openproject.OpenProjectClient(
        config.get(cfg, "openproject.base_url"), key, timeout=5, retries=0, sleep=lambda s: None,
        allowed_project_ids=config.get(cfg, "openproject.allowed_project_ids", []),
        trusted_hosts=config.get(cfg, "openproject.trusted_hosts"))


class Harness:
    def __init__(self, test: unittest.TestCase, *, fake_op: bool = False, clock: Clock | None = None,
                 background: bool = False, tracker_kwargs: dict | None = None, fast_op: bool = True) -> None:
        self.test = test
        self.clock = clock or Clock()
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self._saved_env = {k: os.environ.get(k) for k in ENV_VARS}
        test.addCleanup(self._restore_env)
        for k in ENV_VARS:
            os.environ.pop(k, None)
        (self.root / "home").mkdir()
        os.environ["HOME"] = str(self.root / "home")  # '~' must never resolve to the real home in a test
        os.environ["KIPLY_CONFIG_DIR"] = str(self.root / "cfg")
        os.environ["KIPLY_DATA_DIR"] = str(self.root / "data")
        os.environ["KIPLY_VSCODE_DIR"] = str(self.root / "vscode")
        os.environ["KIPLY_APPLICATIONS_DIR"] = str(self.root / "applications")
        for name in ("cfg", "data"):  # as the daemon's first run leaves them
            (self.root / name).mkdir(mode=0o700)
            os.chmod(self.root / name, 0o700)
        (self.root / "repos").mkdir()
        (self.root / "vscode").mkdir()
        self._reset_config_state()
        resolver.invalidate_caches()
        self.fake: FakeOP | None = None
        if fake_op:
            os.environ["KIPLY_ALLOW_INSECURE_OP"] = "1"
            self.fake = FakeOP(clock=lambda: self.clock()).start()
            test.addCleanup(self.fake.stop)
            # one old entry of the user: the client seeds its activity catalogue from it instead of probing 1..200
            self.fake.add_time_entry("2026-10-20", 60, 1652, activity=ACT_ENG)
        # nothing outside the temp tree may be scanned or contacted
        config.update({"git": {"roots": [str(self.root / "repos")]}, "github": {"enabled": False}})
        if self.fake is not None:
            # nothing is preconfigured: the URL of the fake and the scope (its three root projects) are set explicitly
            config.update({"openproject": {"base_url": self.fake.base_url, "allowed_project_ids": list(ROOTS)}})
            config.set_api_key(self.fake.api_key)
        self.logs = LogCapture()
        self.logger = logging.getLogger("kiply")
        self._old_level = self.logger.level
        self.logger.addHandler(self.logs)
        self.logger.setLevel(logging.DEBUG)
        test.addCleanup(self._unhook_logs)
        kwargs = {"sessionizer_kwargs": {"notifier": lambda *a: None, "lock_check": lambda: False}}
        if fast_op:
            kwargs["op_factory"] = fast_op_factory
        kwargs.update(tracker_kwargs or {})
        self.tracker = app.Tracker(clock=self.clock, background=background, **kwargs)
        self.server = server.make_server(self.tracker, port=0)
        self.port = self.server.server_address[1]
        self.tracker.start(self.port)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)
        self.thread.start()
        test.addCleanup(self.stop)
        self._conns: list[sqlite3.Connection] = []
        self.responses: list[tuple[str, str, Response]] = []
        test.addCleanup(self._close_conns)

    # ------------------------------------------------------------------ environment
    @staticmethod
    def _reset_config_state() -> None:
        config._tokens.clear()
        config._cache.update(key=None, cfg=None, warned=None)

    def _restore_env(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._reset_config_state()

    def _unhook_logs(self) -> None:
        self.logger.removeHandler(self.logs)
        self.logger.setLevel(self._old_level)

    def stop(self) -> None:
        self.server.shutdown()
        self.thread.join(5)
        self.server.server_close()
        self.tracker.stop()

    # ------------------------------------------------------------------ tokens
    @property
    def ui_token(self) -> str:
        return config.ui_token()

    @property
    def ingest_token(self) -> str:
        return config.ingest_token()

    @property
    def mcp_token(self) -> str:
        return config.mcp_token()

    # ------------------------------------------------------------------ http
    def request(self, method: str, path: str, body=None, *, token: str | None = "ui", headers: dict | None = None,
                content_type: str | None = "application/json", raw_body: bytes | None = None,
                timeout: float = 15) -> Response:
        hdrs: dict[str, str] = {}
        if isinstance(token, tuple):  # ("ingest", "<value>"): an explicit ingest token header
            hdrs["X-Kiply-Token"] = token[1]
        elif token == "ui":
            hdrs["Authorization"] = "Bearer " + self.ui_token
        elif token == "ingest":
            hdrs["X-Kiply-Token"] = self.ingest_token
        elif token == "mcp":
            hdrs["Authorization"] = "Bearer " + self.mcp_token
        elif token:
            hdrs["Authorization"] = "Bearer " + token
        data = raw_body
        if data is None and body is not None:
            data = json.dumps(body).encode()
        if data is None and method in ("POST", "PUT", "PATCH", "DELETE"):
            data = b""
        if data is not None and content_type:
            hdrs["Content-Type"] = content_type
        hdrs.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            out = Response(resp.status, resp.getheaders(), resp.read())
            self.responses.append((method, path, out))
            return out
        finally:
            conn.close()

    def get(self, path: str, **kw) -> Response:
        return self.request("GET", path, **kw)

    def post(self, path: str, body=None, **kw) -> Response:
        return self.request("POST", path, {} if body is None else body, **kw)

    def raw(self, data: bytes, *, read_timeout: float = 5.0, shutdown_write: bool = False) -> bytes:
        """Send raw bytes and return everything the server answers before closing."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=read_timeout) as sock:
            sock.sendall(data)
            if shutdown_write:
                sock.shutdown(socket.SHUT_WR)
            chunks = []
            try:
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            except (TimeoutError, ConnectionResetError):
                pass
            return b"".join(chunks)

    def raw_request(self, lines: list[str], body: bytes = b"") -> tuple[int, dict, bytes]:
        """A hand-written HTTP/1.1 request (for duplicate or odd headers). Returns (status, headers, body)."""
        data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
        out = self.raw(data)
        head, _, rest = out.partition(b"\r\n\r\n")
        first, *hdr_lines = head.decode("latin-1").split("\r\n")
        status = int(first.split()[1]) if first.startswith("HTTP/") else 0
        hdrs = {}
        for line in hdr_lines:
            k, _, v = line.partition(":")
            hdrs[k.strip().lower()] = v.strip()
        return status, hdrs, rest

    def host_line(self) -> str:
        return f"Host: 127.0.0.1:{self.port}"

    # ------------------------------------------------------------------ database
    def db(self) -> sqlite3.Connection:
        conn = db.connect(self.tracker.db_path)
        self._conns.append(conn)
        return conn

    def _close_conns(self) -> None:
        for c in self._conns:
            try:
                c.close()
            except sqlite3.Error:
                pass

    def add_segment(self, start: float, end: float, *, app: str = "vscode", project: str = "atlas", kind: str = "active",
                    title: str | None = None, facets: dict | None = None, ctx_key: str | None = None,
                    label: str | None = None) -> int:
        f = {"app": app, "track": "foreground"}
        if app == "vscode":
            f["project"] = project
        f.update(facets or {})
        ctx = ctx_key or (f"vscode|project={project}" if app == "vscode" else f"{app}|x")
        conn = self.db()
        cur = conn.execute(
            "INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets,title,row_key)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (dt.datetime.fromtimestamp(start).strftime("%Y-%m-%d"), start, end, kind, app,
             label or (f"VS Code · {project}" if app == "vscode" else app), ctx, json.dumps(f, sort_keys=True), title,
             f"k{start}"))
        return int(cur.lastrowid)

    def add_meeting(self, start: float, end: float, title: str = "Weekly sync", *, closed: int = 1,
                    app: str = "teams", evidence: str = '["title","mic"]') -> int:
        conn = self.db()
        facets = {"app": "meeting", "track": "meeting", "meeting_app": app, "meeting": title}
        cur = conn.execute(
            "INSERT INTO meetings(day,start_ts,end_ts,app,title,label,ctx_key,facets,evidence,closed)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (dt.datetime.fromtimestamp(start).strftime("%Y-%m-%d"), start, end, app, title, f"Meeting · {title}",
             f"meeting|{app}|{title}", json.dumps(facets, sort_keys=True), evidence, closed))
        return int(cur.lastrowid)

    # ------------------------------------------------------------------ payloads
    def window_payload(self, *, ts: float | None = None, title: str = "main.c - atlas - Visual Studio Code",
                       wm_class: str = "code", locked: bool = False, idle_ms: int = 100, wid: int = 1, **extra) -> dict:
        win = {"id": wid, "wm_class": wm_class, "app_id": None, "title": title, "pid": 4242, "workspace": 0,
               "minimized": False}
        out = {"v": 1, "ts": self.clock() if ts is None else ts, "reason": "heartbeat", "locked": locked,
               "idle_ms": idle_ms, "focus": win, "windows": [win]}
        out.update(extra)
        return out

    def browser_payload(self, *, ts: float | None = None, url: str = "https://github.com/AcmeLabs/atlas/pull/482",
                        title: str = "Add CSV export to reports", instance: str = "7f6c1d0e-0000-4000-8000-000000000001",
                        **extra) -> dict:
        out = {"v": 1, "ts": self.clock() if ts is None else ts, "reason": "heartbeat", "browser": "chrome",
               "instance": instance, "label": "Work", "focused_window_id": 12,
               "windows": [{"id": 12, "type": "normal", "focused": True, "incognito": False, "state": "normal",
                            "tabs": [{"id": 3, "index": 0, "active": True, "pinned": False, "audible": False,
                                      "url": url, "title": title}]}]}
        out.update(extra)
        return out


def weekdays_before_today(n: int) -> list[str]:
    """The ``n`` most recent weekdays strictly before the real today, oldest first (push plans use the real clock)."""
    out = []
    d = dt.date.today() - dt.timedelta(days=1)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y-%m-%d"))
        d -= dt.timedelta(days=1)
    return sorted(out)
