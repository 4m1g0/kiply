"""A REAL ``python3 -m kiply serve`` child process in a temp tree, plus a tiny HTTP client for it.

Everything the daemon can touch is redirected: HOME, the config and data directories, the VS Code and PWA directories and
a PATH that holds only logging shims (no real ``pactl``, ``systemctl``, ``notify-send``, ``git``...). The only network
peer is the fake OpenProject of ``tests/fake_op_server.py`` (``KIPLY_ALLOW_INSECURE_OP=1`` allows plain http to
loopback). The child is stopped through its own Popen handle, never by name.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fake_op_server import ROOTS  # noqa: E402
from shimenv import ShimEnv  # noqa: E402

TZ_NAME = "Europe/Madrid"
START_TIMEOUT_S = 20.0


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Resp:
    def __init__(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.status = status
        self.headers = {k.lower(): v for k, v in headers}
        self.body = body

    @property
    def json(self):
        return json.loads(self.body or b"null")

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    @property
    def code(self) -> str | None:
        try:
            return self.json["error"]["code"]
        except (ValueError, KeyError, TypeError):
            return None


class Daemon:
    """One daemon process on a free port. ``seed_db`` (a SQLite file) is copied into the data directory before the first
    start, so every test begins from the same history without re-simulating it. ``bare`` writes no config.json at all (a
    first run); otherwise the config pins git roots to an empty temp dir, disables GitHub and raises the retention so the
    DST day of last winter is still inside it."""

    def __init__(self, test: unittest.TestCase, *, seed_db: str | os.PathLike | None = None, config: dict | None = None,
                 fake_op=None, configure_op: bool = True, extra_env: dict | None = None, bare: bool = False) -> None:
        self.test = test
        self.sh = ShimEnv()
        test.addCleanup(self.sh.close)
        self.root = self.sh.root
        self.cfg_dir = self.root / "cfg"
        self.data_dir = self.root / "data"
        self.vscode_dir = self.root / "vscode"
        self.apps_dir = self.root / "applications"
        self.repos = self.root / "repos"
        for d in (self.cfg_dir, self.data_dir):
            d.mkdir(mode=0o700)
            os.chmod(d, 0o700)
        for d in (self.vscode_dir, self.apps_dir, self.repos):
            d.mkdir()
        self.fake = fake_op
        self.port = free_port()
        self.proc: subprocess.Popen | None = None
        self._group_open = False
        self.err_path = self.root / "daemon.err"
        self.out_path = self.root / "daemon.out"
        self.extra_env = dict(extra_env or {})
        self.responses: list[tuple[str, str, Resp]] = []
        self._conns: list[sqlite3.Connection] = []
        test.addCleanup(self._close_conns)
        if seed_db is not None:
            shutil.copyfile(seed_db, self.data_dir / "kiply.db")
            os.chmod(self.data_dir / "kiply.db", 0o600)
        overrides: dict = {"git": {"roots": [str(self.repos)]}, "github": {"enabled": False},
                           "tracking": {"retention_days": 400}}
        if fake_op is not None and configure_op:
            overrides["openproject"] = {"base_url": fake_op.base_url, "allowed_project_ids": list(ROOTS)}
            (self.cfg_dir / "secrets.json").write_text(json.dumps({"openproject_api_key": fake_op.api_key}) + "\n")
            os.chmod(self.cfg_dir / "secrets.json", 0o600)
        merged = {} if bare else _deep_merge(overrides, config or {})
        if merged:
            (self.cfg_dir / "config.json").write_text(json.dumps(merged, indent=1) + "\n")
            os.chmod(self.cfg_dir / "config.json", 0o600)
        test.addCleanup(self._cleanup)

    # ------------------------------------------------------------------ process
    def env(self) -> dict[str, str]:
        env = self.sh.env(KIPLY_CONFIG_DIR=str(self.cfg_dir), KIPLY_DATA_DIR=str(self.data_dir),
                          KIPLY_PORT=str(self.port), KIPLY_VSCODE_DIR=str(self.vscode_dir),
                          KIPLY_APPLICATIONS_DIR=str(self.apps_dir), KIPLY_ALLOW_INSECURE_OP="1",
                          TZ=TZ_NAME, PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1")
        env.update(self.extra_env)
        return env

    def start(self) -> "Daemon":
        assert self.proc is None or self.proc.poll() is not None, "already running"
        err = open(self.err_path, "ab")
        out = open(self.out_path, "ab")
        try:
            # Its own session, so that everything the daemon spawns (the pactl and loginctl shims) is in one process group
            # that stop() can end together with it: a shim forked just before a SIGKILL would otherwise outlive the daemon
            # and append to shim.log after the temp tree was removed ("Directory not empty" at teardown).
            self.proc = subprocess.Popen([sys.executable, "-B", "-m", "kiply", "serve", "--port", str(self.port)],
                                         cwd=ROOT, env=self.env(), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                         start_new_session=True)
            self._group_open = True
        finally:
            err.close()
            out.close()
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self.test.fail(f"the daemon exited with {self.proc.returncode}: {self.stderr()[-800:]}")
            try:
                if self.request("GET", "/api/health", token=None).status == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.05)
        self.test.fail("the daemon did not answer /api/health in time")

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self, sig: int = signal.SIGTERM, timeout: float = 15.0) -> int | None:
        """Signal the child and wait for it. Returns its exit code (None when it was not running)."""
        proc = self.proc
        if proc is None:
            return None
        if proc.poll() is None:
            proc.send_signal(sig)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        self._end_group(proc)
        return proc.returncode

    def _end_group(self, proc: subprocess.Popen) -> None:
        """SIGKILL whatever the daemon left running in its process group (once per start, so a recycled pid is never hit)."""
        if not self._group_open:
            return
        self._group_open = False
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def _cleanup(self) -> None:
        """End of a test: SIGKILL the child (a graceful stop waits for the server's 0.5 s poll tick, which would cost about half
        a second per test; the shutdown tests cover SIGTERM on purpose) and fail the test when the log shows a crashed thread."""
        self.stop(signal.SIGKILL, timeout=5)
        self.test.assertNotIn("Traceback (most recent call last)", self.stderr(), "the daemon logged an unexpected exception")

    def kill(self) -> None:
        """SIGKILL: a crash. Nothing is flushed."""
        self.stop(signal.SIGKILL, timeout=5)

    def restart(self, sig: int = signal.SIGTERM) -> "Daemon":
        self.stop(sig)
        return self.start()

    def stderr(self) -> str:
        return self.err_path.read_text(errors="replace") if self.err_path.exists() else ""

    def stdout(self) -> str:
        return self.out_path.read_text(errors="replace") if self.out_path.exists() else ""

    # ------------------------------------------------------------------ secrets on disk (read by the test, never printed)
    @property
    def ui_token(self) -> str:
        return (self.cfg_dir / "ui-token").read_text().strip()

    @property
    def ingest_token(self) -> str:
        return (self.cfg_dir / "ingest-token").read_text().strip()

    # ------------------------------------------------------------------ http
    def request(self, method: str, path: str, body=None, *, token: str | None = "ui", headers: dict | None = None,
                content_type: str | None = "application/json", raw_body: bytes | None = None, timeout: float = 30) -> Resp:
        hdrs: dict[str, str] = {}
        if token == "ui":
            hdrs["Authorization"] = "Bearer " + self.ui_token
        elif token == "ingest":
            hdrs["X-Kiply-Token"] = self.ingest_token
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
            out = Resp(resp.status, resp.getheaders(), resp.read())
        finally:
            conn.close()
        self.responses.append((method, path, out))
        return out

    def get(self, path: str, **kw) -> Resp:
        return self.request("GET", path, **kw)

    def post(self, path: str, body=None, **kw) -> Resp:
        return self.request("POST", path, {} if body is None else body, **kw)

    def put(self, path: str, body=None, **kw) -> Resp:
        return self.request("PUT", path, {} if body is None else body, **kw)

    def patch(self, path: str, body=None, **kw) -> Resp:
        return self.request("PATCH", path, {} if body is None else body, **kw)

    def delete(self, path: str, **kw) -> Resp:
        return self.request("DELETE", path, **kw)

    def ok(self, resp: Resp, status: int = 200):
        self.test.assertEqual(resp.status, status, resp.text[:600])
        return resp.json

    def err(self, resp: Resp, status: int, code: str | None = None) -> dict:
        self.test.assertEqual(resp.status, status, resp.text[:600])
        if code is not None:
            self.test.assertEqual(resp.code, code, resp.text[:600])
        return resp.json

    # ------------------------------------------------------------------ database (read-only view of the daemon's file)
    def db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.data_dir / 'kiply.db'}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        self._conns.append(conn)
        return conn

    def query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        conn = self.db()
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()
            self._conns.remove(conn)

    def _close_conns(self) -> None:
        for c in self._conns:
            try:
                c.close()
            except sqlite3.Error:
                pass
        self._conns.clear()

    # ------------------------------------------------------------------ CLI against this daemon
    def cli(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-B", "-m", "kiply", *args], cwd=ROOT, env=self.env(), capture_output=True,
                              text=True, check=False, timeout=timeout, stdin=subprocess.DEVNULL)

    # ------------------------------------------------------------------ everything that must never leak
    def secrets(self) -> list[str]:
        out = []
        for name in ("ingest-token", "ui-token"):
            p = self.cfg_dir / name
            if p.exists():
                out.append(p.read_text().strip())
        if self.fake is not None:
            out.append(self.fake.api_key)
        return out


def _deep_merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out
