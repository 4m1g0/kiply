"""The CLI against a REAL daemon process (``python3 -m kiply serve``), in temp directories on a free port.

Skipped while ``kiply/server.py`` does not exist. It checks the seams between cli.py and the server: the
health, session, status, pause and SIGHUP behaviour the CLI relies on. The daemon is our own child process:
it is stopped through its Popen handle (never by name) and everything lives in a temporary tree with a PATH of
logging shims, so nothing can reach the real systemd, GNOME or OpenProject.

``KIPLY_LIVE_ROOT`` points the test at another source tree (used to exercise this file against a stand-in
daemon while the real one is being written).
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from shimenv import ROOT as REPO_ROOT, ShimEnv  # noqa: E402

TREE = Path(os.environ.get("KIPLY_LIVE_ROOT") or REPO_ROOT)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless((TREE / "kiply" / "server.py").exists(), "kiply/server.py does not exist yet")
class LiveDaemonTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sh = ShimEnv()
        self.addCleanup(self.sh.close)
        self.cfg = self.sh.root / "cfg"
        self.data = self.sh.root / "data"
        self.port = free_port()
        self.env = self.sh.env(KIPLY_CONFIG_DIR=str(self.cfg), KIPLY_DATA_DIR=str(self.data),
                               KIPLY_PORT=str(self.port), PYTHONDONTWRITEBYTECODE="1")
        self.err = open(self.sh.root / "daemon.err", "wb")
        self.addCleanup(self.err.close)
        self.proc = subprocess.Popen([sys.executable, "-m", "kiply", "serve", "--port", str(self.port)], cwd=TREE,
                                     env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self.err)
        self.addCleanup(self._stop)
        self._wait_for_health()

    def _stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)

    def _wait_for_health(self) -> None:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self.fail(f"the daemon exited with {self.proc.returncode}: "
                          f"{(self.sh.root / 'daemon.err').read_text(errors='replace')[-500:]}")
            try:
                if self.http("GET", "/api/health")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.1)
        self.fail("the daemon did not answer /api/health within 15 s")

    # -- helpers -------------------------------------------------------------------------------

    def http(self, method: str, path: str, body: object = None, headers: dict | None = None) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode()
        hdrs = {"Content-Type": "application/json"} if body is not None else {}
        hdrs.update(headers or {})
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=hdrs)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
            exc.close()
        try:
            return status, json.loads(raw or b"{}")
        except ValueError:
            return status, {}

    def kiply(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-B", "-m", "kiply", *args], cwd=TREE, env=self.env, capture_output=True,
                              text=True, check=False, timeout=60, stdin=subprocess.DEVNULL)

    def token(self, name: str) -> str:
        return (self.cfg / name).read_text().strip()

    # -- tests ---------------------------------------------------------------------------------

    def test_doctor_sees_the_running_daemon(self):
        proc = self.kiply("doctor", "--json", "--skip-op-test")
        self.assertIn(proc.returncode, (0, 1, 2), proc.stderr)
        result = json.loads(proc.stdout)
        states = {item["id"]: item["state"] for item in result["setup"]}
        self.assertEqual(states["port"], "ok", result)
        self.assertEqual(states["health"], "ok", result)
        self.assertEqual(states["ui_session"], "ok", result)
        self.assertEqual(states["permissions"], "ok", result)
        self.assertNotIn(self.token("ingest-token"), proc.stdout + proc.stderr)
        self.assertNotIn(self.token("ui-token"), proc.stdout + proc.stderr)

    def test_open_pairs_through_a_single_use_nonce(self):
        proc = self.kiply("open")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        urls = self.sh.opened_urls()
        self.assertEqual(len(urls), 1)
        match = re.fullmatch(rf"http://127\.0\.0\.1:{self.port}/#nonce=([A-Za-z0-9_-]{{16,}})", urls[0])
        self.assertIsNotNone(match, urls)
        nonce = match.group(1)
        # SEC-03: no argv of the opener may carry the nonce (every local user can read /proc/<pid>/cmdline)
        self.assertEqual([arg for call in self.sh.calls_of("xdg-open") for arg in call if "nonce" in arg], [])
        status, body = self.http("POST", "/api/session", {"nonce": nonce})
        self.assertEqual(status, 200)
        self.assertEqual(body.get("token"), self.token("ui-token"))
        status, _ = self.http("POST", "/api/session", {"nonce": nonce})
        self.assertIn(status, (400, 401, 403), "a nonce must work only once")

    def test_show_token_matches_what_the_daemon_accepts(self):
        proc = self.kiply("show-token", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        printed = re.search(r"^token: (\S+)$", proc.stdout, flags=re.M).group(1)
        status, body = self.http("GET", "/api/health", headers={"X-Kiply-Token": printed})
        self.assertEqual((status, body.get("authenticated")), (200, True))
        self.assertNotIn(self.token("ui-token"), proc.stdout)  # the UI token is never shown

    def test_pause_and_resume_reach_the_daemon(self):
        proc = self.kiply("pause", "30m")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("paused", proc.stdout.lower())
        proc = self.kiply("pause", "until-tomorrow")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.kiply("resume")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("resumed", proc.stdout.lower())

    def test_rotate_tokens_followed_by_sighup_switches_the_daemon_to_the_new_tokens(self):
        old_ingest, old_ui = self.token("ingest-token"), self.token("ui-token")
        self.sh.set_state("service-active")  # so the CLI believes the service is running and "signals" it (a shim)
        proc = self.kiply("rotate-tokens")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        new_ingest = self.token("ingest-token")
        self.assertNotEqual(new_ingest, old_ingest)
        self.assertNotEqual(self.token("ui-token"), old_ui)
        self.assertEqual(json.loads((self.cfg / "extension.json").read_text())["token"], new_ingest)
        self.assertEqual(self.sh.calls_of("systemctl")[-1][:3], ["--user", "kill", "--signal=SIGHUP"])
        os.kill(self.proc.pid, signal.SIGHUP)  # what `systemctl --user kill --signal=SIGHUP` would deliver
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self.fail("the daemon died on SIGHUP: it must reload its tokens instead")
            try:
                old_status, _ = self.http("GET", "/api/health", headers={"X-Kiply-Token": old_ingest})
                new_status, _ = self.http("GET", "/api/health", headers={"X-Kiply-Token": new_ingest})
            except OSError:
                self.fail("the daemon stopped answering after SIGHUP: it must reload its tokens instead of dying")
            if (old_status, new_status) == (401, 200):
                return
            time.sleep(0.1)
        self.fail(f"after SIGHUP the daemon still answers old={old_status} new={new_status} (expected 401 and 200)")


if __name__ == "__main__":
    unittest.main()
