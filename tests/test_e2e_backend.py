"""End-to-end tests of the backend: the REAL daemon (``python3 -m kiply serve``) driven over HTTP.

Each test starts its own daemon process in a temporary tree (own HOME, config and data directories, a free port, a PATH of
logging shims, ``TZ=Europe/Madrid``) and, where needed, the fake OpenProject of ``tests/fake_op_server.py``. The history is
seeded by ``tests/day_simulator.py`` (real sessionizer, real classifier) in a previous calendar week, so the numbers asserted
here are checked against ORACLES that recompute the expected timeline straight from the stored rows (``e2e/world.py``) and
against constants that follow from the scenario definition, never against values copied from the daemon's own output.

Never touched: the real OpenProject, systemd, GNOME, Chrome, ``~/.config/kiply``. Child daemons are stopped through their
own Popen handle. Run alone with::

    python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_e2e_backend*.py' -v
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
import signal
import sys
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e import world  # noqa: E402
from e2e.daemon import Daemon  # noqa: E402
from e2e import helpers  # noqa: E402
from e2e.helpers import (ACT_ENG, ATLAS, GITHUB, HARBOR, WP_A, WP_B, WP_NOLOG, WP_OTHER, WP_OUT, assert_close,  # noqa: E402
                         assert_no_secrets, full_request, grep_files, make_fake, quanta_minutes, sqlite_files, wait_for)
from kiply import __version__, timeutil  # noqa: E402

_OLD_TZ: list = []


def setUpModule() -> None:
    _OLD_TZ.append(world.use_timezone())
    world.history()  # built once, in parallel child processes (about 6 s)


def tearDownModule() -> None:
    world.restore_timezone(_OLD_TZ.pop())


def D() -> world.Dates:
    return world.history().dates


def total_over(d: Daemon, days: list[str], key: str) -> float:
    rows = d.ok(d.get(f"/api/days?from={min(days)}&to={max(days)}"))["days"]
    return sum(r[key] for r in rows if r["date"] in days)


# ===================================================================================================== first run


class FirstRunTest(unittest.TestCase):
    """A daemon that has never run: what the status says is left to do, the private files, pairing, the 401 semantics."""

    def setUp(self) -> None:
        self.d = Daemon(self, bare=True).start()

    def test_fresh_install_reports_what_is_left_to_do(self):
        d = self.d
        st = d.ok(d.get("/api/status"))
        self.assertEqual(st["version"], __version__)
        rows = {r["id"]: r for r in st["setup"]}
        self.assertEqual([r["id"] for r in st["setup"]],
                         ["daemon", "window_source", "browser_source", "openproject", "git_roots", "calendar", "vscode"])
        self.assertEqual(rows["daemon"]["state"], "ok")
        self.assertEqual((rows["window_source"]["state"], rows["window_source"]["detail"]),
                         ("todo", "GNOME extension not connected"))
        self.assertIn("Log out and back in once", rows["window_source"]["action"])
        self.assertEqual(rows["browser_source"]["state"], "optional")
        self.assertIn("chrome://extensions", rows["browser_source"]["action"])
        self.assertEqual((rows["openproject"]["state"], rows["openproject"]["detail"], rows["openproject"]["action"]),
                         ("todo", "OpenProject host not trusted yet (and 3 more steps)",
                          "In a terminal: kiply config trust-host <host>"))
        self.assertEqual(rows["git_roots"]["state"], "optional")
        self.assertEqual(rows["calendar"]["state"], "optional")
        self.assertEqual((st["openproject"]["configured"], st["openproject"]["user"], st["openproject"]["api_key_source"]),
                         (False, None, None))
        tr = st["tracker"]
        self.assertEqual((tr["window_source"]["connected"], tr["browser_source"]["connected"], tr["current"], tr["meeting"],
                          tr["idle"], tr["locked"]), (False, False, None, None, False, False))
        self.assertIsNone(st["paused_until"])
        self.assertEqual(st["warnings"], [])
        self.assertEqual(st["paths"], {"config_dir": str(d.cfg_dir), "data_dir": str(d.data_dir),
                                       "db": str(d.data_dir / "kiply.db")})
        self.assertLess(st["uptime_s"], 30)

    def test_empty_history_views_are_zero_not_errors(self):
        d, today = self.d, timeutil.today()
        day = d.ok(d.get(f"/api/day?date={today}"))
        self.assertEqual((day["slices"], day["meetings"], day["first_ts"], day["last_ts"]), ([], [], None, None))
        self.assertEqual(set(day["totals"].values()), {0})
        days = d.ok(d.get(f"/api/days?from={timeutil.add_days(today, -6)}&to={today}"))["days"]
        self.assertEqual([r["date"] for r in days], list(timeutil.iter_days(timeutil.add_days(today, -6), today)))
        self.assertTrue(all(r["tracked_s"] == 0 and r["pushable_s"] == 0 for r in days))
        self.assertEqual(d.ok(d.get(f"/api/activities?from={today}&to={today}"))["groups"], [])
        self.assertEqual(d.ok(d.get(f"/api/suggestions?from={today}&to={today}"))["suggestions"], [])
        self.assertEqual(d.ok(d.get("/api/rules"))["rules"], [])
        self.assertEqual(d.ok(d.get("/api/pushes"))["pushes"], [])
        # no key: every OpenProject-backed endpoint says so instead of failing obscurely
        self.assertEqual(d.err(d.get("/api/op/work-packages?q=x"), 400, "op_not_configured")["error"]["code"], "op_not_configured")
        self.assertEqual(d.ok(d.post("/api/op/test"))["code"], "not_configured")
        self.assertEqual(d.ok(d.post("/api/op/test", {"api_key": "candidate-key-0123456789"})),
                         {"ok": False, "code": "not_configured", "message": "Enter the OpenProject URL first"})

    def test_files_are_private_and_the_collector_file_matches(self):
        d = self.d
        modes = {p.name: p.stat().st_mode & 0o777 for p in (d.cfg_dir / "ingest-token", d.cfg_dir / "ui-token",
                                                            d.cfg_dir / "extension.json", d.data_dir / "kiply.db")}
        self.assertEqual(modes, {"ingest-token": 0o600, "ui-token": 0o600, "extension.json": 0o600, "kiply.db": 0o600})
        self.assertEqual(d.cfg_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(d.data_dir.stat().st_mode & 0o777, 0o700)
        self.assertRegex(d.ingest_token, r"^[0-9a-f]{64}$")
        self.assertRegex(d.ui_token, r"^[0-9a-f]{64}$")
        self.assertNotEqual(d.ingest_token, d.ui_token)
        self.assertEqual(json.loads((d.cfg_dir / "extension.json").read_text()),
                         {"url": f"http://127.0.0.1:{d.port}", "token": d.ingest_token})
        self.assertFalse((d.cfg_dir / "secrets.json").exists(), "no key was given: no secrets file")
        self.assertFalse((d.cfg_dir / "config.json").exists(), "the daemon does not write defaults to config.json")

    def test_pairing_with_kiply_open_exchanges_a_single_use_nonce(self):
        d = self.d
        proc = d.cli("open")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = d.sh.calls_of("xdg-open")
        self.assertEqual(len(calls), 1)
        # the opener is handed a private local page, never the nonce (argv is readable by every local user); the page sends
        # the browser to the URL that carries it in the fragment
        self.assertTrue(calls[0][0].startswith("file:///"), calls)
        self.assertNotIn("nonce", calls[0][0])
        page = Path(urllib.parse.urlsplit(calls[0][0]).path).read_text(encoding="utf-8")
        m = re.search(rf'location\.replace\("http://127\.0\.0\.1:{d.port}/#nonce=([A-Za-z0-9_-]{{16,}})"\)', page)
        self.assertIsNotNone(m, page)
        nonce = m.group(1)
        self.assertNotIn(nonce, proc.stdout + proc.stderr, "the nonce is only in the URL handed to the browser")
        # without a token nothing is served
        self.err = d.err
        d.err(d.get("/api/status", token=None), 401, "unauthorized")
        # a wrong nonce gives nothing, and (SEC-02) a flood of them cannot lock the user out of `kiply open`
        for i in range(25):
            d.err(d.post("/api/session", {"nonce": ("A%d" % i) * 11}, token=None), 401, "bad_nonce")
        got = d.ok(d.post("/api/session", {"nonce": nonce}, token=None))
        self.assertEqual(got, {"token": d.ui_token})
        d.err(d.post("/api/session", {"nonce": nonce}, token=None), 401, "bad_nonce")  # single use
        self.assertFalse((d.cfg_dir / "open-nonce").exists())
        # the exchanged token opens the API
        d.ok(d.get("/api/status", token=got["token"]))
        d.err(d.post("/api/session", {}, token=None), 400, "bad_request")
        d.err(d.post("/api/session", {"nonce": "x"}, token=None), 400, "bad_request")
        assert_no_secrets(self, d)

    def test_nonce_expires_after_60_seconds(self):
        d = self.d
        nonce_file = d.cfg_dir / "open-nonce"
        d.cli("open")
        data = json.loads(nonce_file.read_text())
        self.assertTrue(59 <= data["expires"] - time.time() <= 61)
        data["expires"] = time.time() - 1
        nonce_file.write_text(json.dumps(data))
        d.err(d.post("/api/session", {"nonce": data["nonce"]}, token=None), 401, "bad_nonce")

    def test_the_two_tokens_are_not_interchangeable_and_401_is_for_tokens_only(self):
        d = self.d
        d.ok(d.get("/api/health", token=None))
        ok = d.ok(d.get("/api/health", token="ingest"))
        self.assertEqual((ok["ok"], ok["authenticated"]), (True, True))
        d.err(d.get("/api/health", token=None, headers={"X-Kiply-Token": "0" * 64}), 401, "bad_token")
        sample = {"v": 1, "ts": time.time(), "reason": "heartbeat", "locked": False, "idle_ms": 1, "focus": None, "windows": None}
        d.err(d.post("/api/ingest/window", sample, token=None), 401, "bad_token")
        d.err(d.post("/api/ingest/window", sample, token=None, headers={"X-Kiply-Token": d.ui_token}), 401, "bad_token")
        d.err(d.post("/api/ingest/window", sample, token=None, headers={"Authorization": "Bearer " + d.ingest_token}), 401,
              "bad_token")
        d.err(d.get("/api/status", token=d.ingest_token), 401, "unauthorized")
        d.err(d.get("/api/status", token="ingest"), 401, "unauthorized")
        d.err(d.get("/api/settings/connection-info", token="ingest"), 401, "unauthorized")
        d.err(d.get("/api/status?token=" + d.ui_token, token=None), 401, "unauthorized")  # never accepted from the URL
        d.err(d.post("/api/ingest/window", sample, token=None, headers={"X-Kiply-Token": d.ingest_token + "0"}), 401,
              "bad_token")
        # the collectors drop every non-401 4xx: a bad payload is never a 401
        r = d.post("/api/ingest/window", dict(sample, idle_ms=-1), token="ingest")
        self.assertEqual((r.status, r.code), (400, "bad_payload"))
        info = d.ok(d.get("/api/settings/connection-info"))
        self.assertEqual(info, {"url": f"http://127.0.0.1:{d.port}", "token": d.ingest_token})
        assert_no_secrets(self, d)

    def test_host_and_origin_checks(self):
        d = self.d
        for host in (f"evil.example:{d.port}", "127.0.0.1", f"127.0.0.1:{d.port + 1}", f"localhost.evil.example:{d.port}"):
            conn = http.client.HTTPConnection("127.0.0.1", d.port, timeout=5)
            try:
                conn.putrequest("GET", "/api/health", skip_host=True)
                conn.putheader("Host", host)
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 400, host)
            finally:
                conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", d.port, timeout=5)
        try:
            conn.putrequest("GET", "/api/health", skip_host=True)
            conn.putheader("Host", f"localhost:{d.port}")
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
        finally:
            conn.close()
        d.err(d.get("/api/status", headers={"Origin": "https://evil.example"}), 403, "bad_origin")
        d.err(d.get("/api/status", headers={"Sec-Fetch-Site": "cross-site"}), 403, "bad_origin")
        d.ok(d.get("/api/status", headers={"Origin": f"http://127.0.0.1:{d.port}", "Sec-Fetch-Site": "same-origin"}))
        d.err(d.request("OPTIONS", "/api/status", token=None), 405)
        resp = d.get("/api/status")
        for header in ("access-control-allow-origin", "access-control-allow-methods"):
            self.assertNotIn(header, resp.headers)
        self.assertEqual(resp.headers["cache-control"], "no-store")
        self.assertEqual(resp.headers["x-content-type-options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", resp.headers["content-security-policy"])

    def test_the_single_page_app_is_served_without_a_token_and_contains_no_secret(self):
        d = self.d
        page = d.get("/", token=None)
        self.assertEqual(page.status, 200)
        self.assertIn("text/html", page.headers["content-type"])
        for name in ("/app.js", "/styles.css"):
            r = d.get(name, token=None)
            self.assertEqual(r.status, 200, name)
            self.assertNotIn(d.ui_token, r.text)
            self.assertNotIn(d.ingest_token, r.text)
        for path in ("/../config.json", "/%2e%2e/%2e%2e/etc/passwd", "/..%5cconfig.json", "/app.js%00.png"):
            self.assertIn(d.get(path, token=None).status, (400, 404), path)
        self.assertEqual(d.get("/nope.js", token=None).status, 404)


# ===================================================================================================== live ingest


def gwin(title: str = "main.c - atlas - atlas - Visual Studio Code", wid: int = 1, wm: str = "code",
         app_id: str | None = "com.visualstudio.code") -> dict:
    return {"id": wid, "wm_class": wm, "app_id": app_id, "title": title, "pid": 4242, "workspace": 0, "minimized": False}


def wsample(ts: float, *, idle_ms: float | None = 200, locked: bool = False, title: str = "main.c - atlas - atlas - Visual Studio Code",
            focus: dict | None | str = "default", windows: list | None | str = "default", **extra) -> dict:
    win = gwin(title)
    out = {"v": 1, "ts": ts, "reason": "heartbeat", "locked": locked, "idle_ms": idle_ms,
           "focus": win if focus == "default" else focus, "windows": [win] if windows == "default" else windows}
    out.update(extra)
    return out


def bsample(ts: float, tabs: list[dict], *, focused: int | None = 12, incognito: bool = False, wtype: str = "normal",
            instance: str = "7f6c1d0e-0000-4000-8000-000000000001", label: str | None = "Work") -> dict:
    return {"v": 1, "ts": ts, "reason": "heartbeat", "browser": "chrome", "instance": instance, "label": label,
            "focused_window_id": focused,
            "windows": [{"id": 12, "type": wtype, "focused": focused == 12, "incognito": incognito, "state": "normal", "tabs": tabs}]}


def tab(url: str | None, title: str | None, *, active: bool = True, tid: int = 3) -> dict:
    return {"id": tid, "index": 0, "active": active, "pinned": False, "audible": False, "url": url, "title": title}


class IngestTest(unittest.TestCase):
    """Live samples through the HTTP API with the collectors' timestamps (back-dated: the daemon orders by ``ts``)."""

    def setUp(self) -> None:
        self.d = Daemon(self, config={"tracking": {"idle_threshold_s": 20}}).start()

    def rows(self, table: str = "segments"):
        return [dict(r) for r in self.d.query(f"SELECT * FROM {table} ORDER BY id")]

    def send(self, payload: dict, path: str = "/api/ingest/window"):
        return self.d.post(path, payload, token="ingest")

    def test_window_samples_build_an_exact_active_idle_locked_timeline(self):
        d, t0 = self.d, time.time() - 540
        for i in range(25):  # 0..120 s active
            r = self.send(wsample(t0 + 5 * i))
            self.assertEqual(r.status, 200, r.text)
        body = r.json
        self.assertEqual(set(body), {"ok", "server_ts", "paused_until", "pause_reason"})
        self.assertTrue(body["ok"] and body["paused_until"] is None and body["pause_reason"] is None)
        self.assertAlmostEqual(body["server_ts"], time.time(), delta=5)
        for i in range(25, 38):  # the user stops touching the machine at t0+120: idle_ms grows with the clock
            t = t0 + 5 * i
            self.send(wsample(t, idle_ms=(t - (t0 + 120)) * 1000 + 200))
        for i in range(38, 45):  # then the screen locks (the focus still names the last window)
            t = t0 + 5 * i
            self.send(wsample(t, idle_ms=(t - (t0 + 120)) * 1000 + 200, locked=True))
        for i in range(45, 50):  # and the user is back
            self.send(wsample(t0 + 5 * i))
        rows = self.rows()
        self.assertEqual([(r["kind"], r["ctx_key"]) for r in rows],
                         [("active", "vscode|project=atlas"), ("idle", "idle"), ("locked", "locked"),
                          ("active", "vscode|project=atlas")])
        got = [(round(r["start_ts"] - t0, 3), round(r["end_ts"] - t0, 3)) for r in rows]
        # idle is detected on the first sample whose idle_ms exceeds the 20 s threshold (t0+140, idle_ms 20.2 s) and the
        # active row is trimmed back retroactively to t - idle_ms = t0 + 119.8
        self.assertEqual(got, [(0.0, 119.8), (119.8, 190.0), (190.0, 225.0), (225.0, 245.0)])
        days = sorted({timeutil.local_day(t0), timeutil.local_day(t0 + 245)})
        self.assertAlmostEqual(total_over(d, days, "tracked_s"), 245.0, delta=0.002)
        self.assertAlmostEqual(total_over(d, days, "idle_s"), 70.2, delta=0.002)
        st = d.ok(d.get("/api/status"))["tracker"]
        self.assertTrue(st["window_source"]["connected"])
        self.assertFalse(st["locked"])
        self.assertEqual((st["current"]["app"], st["current"]["ctx_key"], st["current"]["clause"]),
                         ("vscode", "vscode|project=atlas", {"app": "vscode", "project": "atlas"}))
        rows_for_day = d.ok(d.get(f"/api/day?date={timeutil.local_day(t0 + 245)}"))
        self.assertEqual({s["kind"] for s in rows_for_day["slices"]} - {"active", "idle", "locked"}, set())

    def test_late_and_out_of_order_samples_are_processed_in_ts_order(self):
        t0 = time.time() - 300
        order = [0, 5, 10, 20, 15, 25, 30]  # 20 arrives before 15 (a queued sample replayed late)
        for k in order:
            self.assertEqual(self.send(wsample(t0 + k)).status, 200)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["end_ts"] - rows[0]["start_ts"], 30.0, delta=0.002)

    def test_a_gap_of_more_than_max_gap_is_not_attributed(self):
        t0 = time.time() - 300
        for k in (0, 5, 10, 15, 20, 25):
            self.send(wsample(t0 + k))
        for k in (90, 95, 100):  # the collector was down for 65 s: nothing is attributed to the gap
            self.send(wsample(t0 + k))
        rows = self.rows()
        self.assertEqual([(round(r["start_ts"] - t0, 3), round(r["end_ts"] - t0, 3)) for r in rows], [(0.0, 25.0), (90.0, 100.0)])
        days = sorted({timeutil.local_day(t0), timeutil.local_day(t0 + 100)})
        self.assertAlmostEqual(total_over(self.d, days, "tracked_s"), 35.0, delta=0.002)

    def test_timestamp_and_payload_bounds(self):
        d, now = self.d, time.time()
        for ts in (now - 601, now + 6, 0, now - 86400 * 365):
            r = self.send(wsample(ts))
            self.assertEqual((r.status, r.code), (400, "bad_ts"), ts)
        for ts in (now - 590, now + 3):
            self.assertEqual(self.send(wsample(ts)).status, 200, ts)
        for ts in ("1796306400", None, True, [1], {"a": 1}):
            r = self.send(dict(wsample(now - 5), ts=ts))
            self.assertEqual((r.status, r.code), (400, "bad_payload"), ts)
        for idle in (-1, 7 * 86400 * 1000 + 1, "5"):
            r = self.send(wsample(now - 4, idle_ms=idle))
            self.assertEqual((r.status, r.code), (400, "bad_payload"), idle)
        self.assertEqual(self.send(wsample(now - 3, idle_ms=None)).status, 200)
        r = self.send(wsample(now - 2, windows=[gwin(wid=i) for i in range(301)]))
        self.assertEqual((r.status, r.code), (400, "bad_payload"))
        self.assertEqual(self.send(wsample(now - 2, windows=[gwin(wid=i) for i in range(300)])).status, 200)
        r = self.send(bsample(now - 2, [tab("https://example.com/", "x", tid=i, active=False) for i in range(101)]), "/api/ingest/browser")
        self.assertEqual((r.status, r.code), (400, "bad_payload"))
        for instance in ("", "a b", "x" * 65, "../etc", None, 7):
            r = self.send(dict(bsample(now - 2, []), instance=instance), "/api/ingest/browser")
            self.assertEqual((r.status, r.code), (400, "bad_payload"), instance)
        self.assertEqual(self.send(dict(bsample(now - 2, [], instance="u" * 64)), "/api/ingest/browser").status, 200)
        # unknown extra fields are ignored (forward compatibility)
        self.assertEqual(self.send(wsample(now - 1, future_field={"a": [1, 2]})).status, 200)
        # 1 MiB cap, JSON only, a Content-Length is required
        big = self.d.request("POST", "/api/ingest/window", token="ingest", raw_body=b'{"v":1,"pad":"' + b"x" * (1024 * 1024) + b'"}')
        self.assertEqual(big.status, 413)
        self.assertEqual(self.d.request("POST", "/api/ingest/window", wsample(now), token="ingest", content_type="text/plain").status, 415)
        self.assertEqual(self.d.request("POST", "/api/ingest/window", token="ingest", raw_body=b"{not json").status, 400)
        self.assertEqual(self.d.request("POST", "/api/ingest/window", token="ingest", raw_body=b'{"ts": NaN}').status, 400)
        assert_no_secrets(self, d)

    def test_long_titles_are_truncated_not_rejected(self):
        now = time.time() - 30
        r = self.send(wsample(now, title="x" * 600 + " - Visual Studio Code", windows=[gwin("y" * 700)]))
        self.assertEqual(r.status, 200)
        for t in (r_["title"] for r_ in self.rows() if r_["title"]):
            self.assertLessEqual(len(t), 512)

    def test_browser_samples_are_joined_to_the_focused_chrome_window(self):
        d, now = self.d, time.time() - 120
        url, title = "https://github.com/AcmeLabs/atlas/pull/482?token=SECRETQUERY#discussion_r1", "Add CSV export to reports by x · Pull Request #482"
        for i in range(0, 25, 5):
            self.assertEqual(self.send(bsample(now + i, [tab(url, title)]), "/api/ingest/browser").status, 200)
            self.send(wsample(now + i + 0.1, title=title + " - Google Chrome", focus=gwin(title + " - Google Chrome", 7, "google-chrome", "google-chrome"),
                              windows=[gwin(title + " - Google Chrome", 7, "google-chrome", "google-chrome")]))
        st = d.ok(d.get("/api/status"))["tracker"]
        self.assertTrue(st["browser_source"]["connected"])
        self.assertEqual([i["label"] for i in st["browser_source"]["instances"]], ["Work"])
        self.assertEqual(st["current"]["ctx_key"], "chrome|domain=github.com")
        seg = [r for r in self.rows() if r["app"] == "chrome"]
        self.assertEqual(len(seg), 1)
        facets = json.loads(seg[0]["facets"])
        self.assertEqual(facets["domain"], "github.com")
        self.assertEqual(facets["url"], "https://github.com/AcmeLabs/atlas/pull/482", "query and fragment are never stored")
        self.assertNotIn("SECRETQUERY", json.dumps([dict(r) for r in self.rows("segments")] + self.rows("tab_spans")))
        # a Chrome window the extension does not know (another profile): recorded as unmatched with no title
        self.send(wsample(now + 30, title="Private banking tab - Google Chrome", focus=gwin("Private banking tab - Google Chrome", 8, "google-chrome", "google-chrome"),
                          windows=[gwin("Private banking tab - Google Chrome", 8, "google-chrome", "google-chrome")]))
        self.send(wsample(now + 35, title="Private banking tab - Google Chrome", focus=gwin("Private banking tab - Google Chrome", 8, "google-chrome", "google-chrome"),
                          windows=[gwin("Private banking tab - Google Chrome", 8, "google-chrome", "google-chrome")]))
        self.send(bsample(now + 34, [tab(url, title)]), "/api/ingest/browser")
        unmatched = [r for r in self.rows() if r["ctx_key"] == "chrome|unmatched"]
        self.assertEqual(len(unmatched), 1)
        self.assertIsNone(unmatched[0]["title"])

    def test_incognito_and_internal_pages_leave_no_trace(self):
        now = time.time() - 120
        incog = bsample(now, [tab(None, None)], incognito=True)
        self.assertEqual(self.send(incog, "/api/ingest/browser").status, 200)
        inc_title = "Secret plans - Google Chrome (Incognito)"
        for i in range(0, 20, 5):
            w = gwin(inc_title, 9, "google-chrome", "google-chrome")
            self.send(wsample(now + i, title=inc_title, focus=w, windows=[w]))
            self.send(bsample(now + i + 0.1, [tab("chrome://settings/passwords", "Passwords")]), "/api/ingest/browser")
        blob = json.dumps({t: self.rows(t) for t in ("segments", "window_spans", "tab_spans")}, default=str)
        for needle in ("Secret plans", "Incognito", "settings/passwords", "Passwords"):
            self.assertNotIn(needle, blob)
        seg = self.rows()
        self.assertEqual({r["ctx_key"] for r in seg}, {"private"})
        self.assertEqual(seg[0]["title"], None)

    def test_pause_and_resume_through_both_surfaces(self):
        d = self.d
        t0 = time.time()
        out = d.ok(d.post("/api/ingest/pause", {"v": 1, "action": "pause", "minutes": 10}, token="ingest"))
        self.assertTrue(out["ok"])
        self.assertAlmostEqual(out["paused_until"], t0 + 600, delta=5)
        self.assertEqual(d.ok(d.get("/api/status"))["paused_until"], out["paused_until"])
        before = len(self.rows())
        r = self.send(wsample(time.time() - 5))
        self.assertEqual(r.status, 200, "collectors keep getting 200 and learn about the pause from the answer")
        self.assertEqual(r.json["paused_until"], out["paused_until"])
        self.send(wsample(time.time() - 4))
        self.assertEqual(len(self.rows()), before, "samples are ignored while paused (a gap)")
        self.assertEqual(self.rows("window_spans"), [])
        out = d.ok(d.post("/api/pause", {"until": "tomorrow"}))
        self.assertEqual(out["paused_until"], timeutil.next_midnight(time.time()))
        out = d.ok(d.post("/api/pause", {"resume": True}))
        self.assertIsNone(out["paused_until"])
        # (a pause is a gap and resets the reordering journal: only samples newer than the signal poller's last poll count)
        t1 = time.time()
        for k in (0.0, 2.0, 4.0):
            self.send(wsample(t1 + k))
        self.assertEqual(len(self.rows()), 1)
        for body in ({}, {"action": "stop"}, {"action": "pause"}, {"action": "pause", "minutes": 0}, {"action": "pause", "minutes": 1441},
                     {"action": "pause", "minutes": "5"}, {"action": "pause", "minutes": True}, {"action": "pause", "until": "next week"}):
            self.assertEqual(d.post("/api/ingest/pause", dict({"v": 1}, **body), token="ingest").status, 400, body)
        self.assertEqual(d.post("/api/pause", {"minutes": 0}).status, 400)
        self.assertEqual(d.post("/api/pause", {"minutes": 1441}).status, 400)
        self.assertEqual(d.post("/api/pause", {}).status, 400)
        self.assertEqual(d.ok(d.post("/api/ingest/pause", {"v": 1, "action": "resume"}, token="ingest"))["paused_until"], None)


# ===================================================================================================== history views


def by_ctx(slices: list[world.OSlice], *, track: str = "foreground", kind: str = "active") -> dict[str, float]:
    out: dict[str, float] = {}
    for s in slices:
        if s.kind == kind and s.track == track:
            out[s.ctx_key] = out.get(s.ctx_key, 0.0) + s.seconds
    return out


class HistoryViewsTest(unittest.TestCase):
    """The read-only views of a seeded week, compared with an independent recomputation from the stored rows."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.owner = helpers.SharedOwner()
        cls.fake = make_fake(cls.owner)
        cls.d = Daemon(cls.owner, seed_db=world.history().db, fake_op=cls.fake).start()
        cls.dates = D()
        cls.conn = cls.d.db()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.owner.doCleanups()

    def oracle(self, day: str) -> list[world.OSlice]:
        return world.oracle_slices(self.conn, day)

    def test_every_seeded_day_matches_the_oracle_to_the_millisecond_rounding(self):
        d, dates = self.d, self.dates
        for day in dates.all_history_days:
            with self.subTest(day=day):
                got = d.ok(d.get(f"/api/day?date={day}"))
                ora = world.oracle_totals(self.oracle(day))
                self.assertEqual(got["date"], day)
                self.assertEqual(got["timezone"], "Europe/Madrid")
                for key in ("tracked_s", "idle_s", "locked_s", "active_s", "meeting_s"):
                    assert_close(self, got["totals"][key], ora[key], 0.05, f"{key} on {day}")
                t = got["totals"]
                self.assertEqual((t["assigned_s"], t["pushed_s"], t["pushable_s"], t["ignored_s"]), (0, 0, 0, 0))
                assert_close(self, t["unassigned_s"], t["billable_s"], 0.001)
                assert_close(self, t["billable_s"], t["active_s"], 0.001)
                assert_close(self, sum(a["seconds"] for a in got["by_app"]), t["active_s"], 0.05)
                assert_close(self, sum(s["seconds"] for s in got["slices"]), t["tracked_s"], 0.05, "the slices add up to the total")
                self.assertGreater(t["tracked_s"], 0)

    def test_the_standard_day_follows_its_scenario_definition(self):
        d, day = self.d, self.dates.mon
        got = d.ok(d.get(f"/api/day?date={day}"))
        t = got["totals"]
        # day_simulator "standard": idle 14:00-15:00 (trimmed back to the last input), locked 15:00-15:10, the daemon is down
        # 15:35-15:55, stand-up 08:30-08:45 and weekly 16:00-17:00 detected from mic + speaker (weak meetings)
        self.assertAlmostEqual(t["idle_s"], 3600, delta=1)
        self.assertAlmostEqual(t["locked_s"], 600, delta=1)
        self.assertAlmostEqual(t["tracked_s"], (17 * 3600 + 10 * 60) - (8 * 3600 + 25 * 60) - 20 * 60, delta=15)  # 08:25-17:10 minus 20 min down
        self.assertEqual([(m["title"], m["app"], m["evidence"], m["weak"]) for m in got["meetings"]],
                         [("Daily stand-up meeting", "teams", ["mic", "speaker"], True), ("Weekly review", "teams", ["mic", "speaker"], True)])
        self.assertAlmostEqual(got["meetings"][0]["seconds"], 900, delta=2)
        self.assertAlmostEqual(got["meetings"][1]["seconds"], 3600, delta=2)
        self.assertAlmostEqual(t["meeting_s"], got["meetings"][0]["seconds"] + got["meetings"][1]["seconds"], delta=0.01)
        gaps = got["quality"]["gaps"]
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["reason"], "no_data")
        self.assertAlmostEqual(gaps[0]["end"] - gaps[0]["start"], 1200, delta=10)
        self.assertEqual(got["quality"]["chrome_without_site_s"], 0)
        by_app = {a["app"]: a["seconds"] for a in got["by_app"]}
        self.assertEqual(sorted(by_app), ["chrome", "meeting", "private", "teams", "terminal", "vscode"])
        self.assertAlmostEqual(by_app["private"], 120, delta=1)       # 12:00-12:02 the password manager
        self.assertAlmostEqual(by_app["terminal"], 1680, delta=1)     # 12:02-12:30
        self.assertAlmostEqual(by_app["chrome"], 4500, delta=1)       # 10:30-11:15 and 13:15-13:45
        # the private window carries no title at all
        private = [s for s in got["slices"] if s["app"] == "private"]
        self.assertTrue(private)
        for s in private:
            self.assertIsNone(s["title"])
            self.assertEqual(s["label"], "Private")
            self.assertNotIn("title", s["facets"])
            self.assertNotIn("url", s["facets"])
        # the first/last timestamps are the data, not midnight
        self.assertAlmostEqual(got["first_ts"], world.at(day, 8, 25), delta=1)
        self.assertAlmostEqual(got["last_ts"], world.at(day, 17, 10), delta=10)

    def test_the_dst_day_counts_real_seconds_not_wall_clock_hours(self):
        d, dates = self.d, self.dates
        lo, hi = timeutil.day_bounds(dates.dst)
        self.assertEqual(round(hi - lo), dates.dst_length_s)
        self.assertIn(dates.dst_length_s, (82800, 90000))
        start = dt.datetime.strptime(dates.dst_start_utc, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
        got = d.ok(d.get(f"/api/day?date={dates.dst}"))
        # three real hours across the change are 3 h of work, although the wall clock moved by 2 h or 4 h
        self.assertEqual(got["totals"]["tracked_s"], 10800)
        self.assertEqual((got["first_ts"], got["last_ts"]), (start, start + 10800))
        self.assertEqual(got["quality"]["gaps"], [])
        self.assertEqual(len(got["slices"]), 1)
        wall = dt.datetime.fromtimestamp(start + 10800) - dt.datetime.fromtimestamp(start)
        self.assertEqual(wall.total_seconds(), 10800 + (-3600 if dates.dst_length_s == 90000 else 3600))
        rows = d.ok(d.get(f"/api/days?from={timeutil.add_days(dates.dst, -1)}&to={timeutil.add_days(dates.dst, 1)}"))["days"]
        self.assertEqual([(r["date"], r["tracked_s"]) for r in rows],
                         [(timeutil.add_days(dates.dst, -1), 0), (dates.dst, 10800), (timeutil.add_days(dates.dst, 1), 0)])
        self.assertTrue(rows[1]["is_weekend"])  # DST changes are on Sundays
        act = d.ok(d.get(f"/api/activities?from={dates.dst}&to={dates.dst}"))
        self.assertEqual([(g["app"], g["seconds"]) for g in act["groups"]], [("vscode", 10800)])
        # the export says when, unambiguously: local time WITH its UTC offset (a fall-back repeats an hour of wall clock)
        (row,) = d.ok(d.get(f"/api/export?from={dates.dst}&to={dates.dst}&format=json"))["rows"]
        start_at, end_at = dt.datetime.fromisoformat(row["start"]), dt.datetime.fromisoformat(row["end"])
        self.assertIsNotNone(start_at.tzinfo)
        self.assertEqual((start_at.timestamp(), end_at.timestamp()), (start, start + 10800))
        self.assertNotEqual(start_at.utcoffset(), end_at.utcoffset(), "the offset changes across the DST switch")
        csv_rows = list(__import__("csv").reader(d.get(f"/api/export?from={dates.dst}&to={dates.dst}&format=csv").text.splitlines()))
        self.assertEqual(csv_rows[0][:4], ["date", "start", "end", "seconds"], "the CSV columns stay")
        self.assertEqual(csv_rows[1][1:3], [row["start"], row["end"]])

    def test_the_days_view_is_zero_filled_and_flags_weekends(self):
        d, dates = self.d, self.dates
        frm, to = timeutil.add_days(dates.mon, -2), dates.today
        rows = d.ok(d.get(f"/api/days?from={frm}&to={to}"))["days"]
        self.assertEqual([r["date"] for r in rows], list(timeutil.iter_days(frm, to)))
        for r in rows:
            self.assertEqual(r["is_weekend"], timeutil.is_weekend(r["date"]), r["date"])
            self.assertFalse(r["dismissed"])
            if r["date"] in dates.weekdays:
                assert_close(self, r["tracked_s"], world.oracle_totals(self.oracle(r["date"]))["tracked_s"], 0.05)
        sat = next(r for r in rows if r["date"] == dates.sat)
        self.assertEqual((sat["tracked_s"], sat["is_weekend"], sat["unassigned_s"]), (3600, True, 3600))
        empty = next(r for r in rows if r["date"] == dates.sun)
        self.assertEqual({k: v for k, v in empty.items() if k.endswith("_s")}, {k: 0 for k in empty if k.endswith("_s")})
        for q in ("from=2026-12-03&to=2026-12-02", "from=2026-1-1&to=2026-12-02", "from=x&to=y", "from=1999-12-31&to=2000-01-02",
                  f"from={timeutil.add_days(dates.today, -400)}&to={dates.today}", "from=2026-02-30&to=2026-03-01", ""):
            self.assertEqual(d.get("/api/days?" + q).status, 400, q)
        self.assertEqual(d.get(f"/api/days?from={timeutil.add_days(dates.today, -399)}&to={dates.today}").status, 200)

    def test_every_activity_node_carries_the_clause_that_selects_exactly_its_time(self):
        d, day = self.d, self.dates.mon
        tree = d.ok(d.get(f"/api/activities?from={day}&to={day}"))
        ora = self.oracle(day)
        want_fg, want_meet = by_ctx(ora), by_ctx(ora, track="meeting")
        totals = world.oracle_totals(ora)
        assert_close(self, sum(g["seconds"] for g in tree["groups"]), totals["active_s"], 0.05)
        nodes = [n for g in tree["groups"] for n in g["nodes"]]
        self.assertEqual({g["app"] for g in tree["groups"]}, {"vscode", "chrome", "meeting", "terminal", "teams", "private"})
        for g in tree["groups"]:
            assert_close(self, g["seconds"], sum(n["seconds"] for n in g["nodes"]), 0.01)
            self.assertEqual((g["assigned_s"], g["unassigned_s"], g["ignored_s"], g["pushed_s"]), (0, g["seconds"], 0, 0))
        for n in nodes:
            want = (want_meet if n["track"] == "meeting" else want_fg)[n["ctx_key"]]
            assert_close(self, n["seconds"], want, 0.05, n["ctx_key"])
            self.assertIsNone(n["assignment"])
            for child in n["children"]:
                if child["level"] == "nested":   # in front during a meeting: assigned with it, never on its own (SPEC §5.4)
                    self.assertEqual((n["track"], child["nested"], child["assignable"], child["clause"]),
                                     ("meeting", True, False, None))
                    self.assertLessEqual(child["seconds"], n["seconds"] + 0.05)
                    continue
                self.assertEqual(child["level"], "detail")
                for k, v in n["clause"].items():
                    self.assertEqual(child["clause"][k], v, "a detail clause extends its context clause")
                self.assertGreater(len(child["clause"]), len(n["clause"]))
            prev = d.ok(d.post("/api/rules/preview", {"clauses": [n["clause"]], "from": day, "to": day}))
            assert_close(self, prev["seconds"], n["seconds"], 0.05, "rule preview of " + n["ctx_key"])
        # the project nodes of VS Code are exactly the scripted ones
        vs = next(g for g in tree["groups"] if g["app"] == "vscode")
        self.assertEqual({n["ctx_key"] for n in vs["nodes"]}, {"vscode|project=atlas", "vscode|project=harbor"})
        self.assertTrue(all(n["level"] == "context" for n in nodes))
        # idle, locked and Kiply's own UI are never listed
        self.assertFalse([n for n in nodes if n["ctx_key"] in ("idle", "locked", "kiply")])
        self.assertEqual(d.ok(d.get(f"/api/activities?from={day}&to={day}"))["from"], day)

    def test_suggestions_are_evidence_based_and_never_applied(self):
        d, day = self.d, self.dates.mon
        sugg = d.ok(d.get(f"/api/suggestions?from={day}&to={day}"))["suggestions"]
        self.assertTrue(sugg)
        ctx_s = by_ctx(self.oracle(day))
        for s in sugg:
            if s.get("kind", "context") == "context":
                self.assertGreaterEqual(s["seconds"], 300, "only contexts of at least 5 minutes are suggested")
        keys = {s["ctx_key"] for s in sugg if s.get("kind", "context") == "context"}
        self.assertNotIn("private", keys)  # 120 s
        atlas = [s for s in sugg if s.get("ctx_key") == "vscode|project=atlas" and "branch" in s["clause"]]
        self.assertTrue(atlas, sugg)
        top = atlas[0]
        self.assertEqual(top["clause"]["branch"], "task/apex-17-add-csv-export-to-reports")
        self.assertTrue(top["strong"])
        self.assertEqual(top["candidates"][0]["wp_key"], "APEX-17")
        self.assertEqual(top["candidates"][0]["wp_id"], WP_A)
        self.assertTrue(any("branch" in r for r in top["candidates"][0]["reasons"]), top["candidates"][0])
        self.assertTrue(0 < top["candidates"][0]["score"] <= 1)
        self.assertLessEqual(top["seconds"], ctx_s["vscode|project=atlas"] + 0.05)
        harbor = [s for s in sugg if s.get("ctx_key") == "vscode|project=harbor" and "branch" in s["clause"]]
        self.assertTrue(harbor)
        self.assertEqual(harbor[0]["candidates"][0]["wp_key"], "APEX-18")
        # "never applied automatically"
        self.assertEqual(total_over(d, [day], "assigned_s"), 0)
        self.assertEqual(d.ok(d.get("/api/rules"))["rules"], [])

    def test_open_windows_snapshot_gives_clauses_for_rules(self):
        d, ts = self.d, world.at(self.dates.mon, 11, 20)
        snap = d.ok(d.get(f"/api/open?ts={ts}"))
        self.assertEqual(snap["ts"], ts)
        items = [i for g in snap["groups"] for i in g["items"]]
        self.assertTrue(items)
        self.assertIn("vscode", {g["app"] for g in snap["groups"]})
        for i in items:
            self.assertIsInstance(i["clause"], dict)
            self.assertIn("app", i["clause"])
            self.assertTrue(i["id"].startswith(("w:", "t:")))
        self.assertEqual(d.get("/api/open?ts=abc").status, 400)
        self.assertEqual(d.get("/api/open?ts=nan").status, 400)

    def test_export_matches_the_day_and_is_download_safe(self):
        d, day = self.d, self.dates.tue
        out = d.get(f"/api/export?from={day}&to={day}&format=json")
        self.assertEqual(out.status, 200)
        self.assertEqual(out.headers["content-disposition"], f'attachment; filename="kiply-{day}_{day}.json"')
        rows = out.json["rows"]
        assert_close(self, sum(r["seconds"] for r in rows), d.ok(d.get(f"/api/day?date={day}"))["totals"]["tracked_s"], 0.05)
        self.assertEqual({r["kind"] for r in rows}, {"active", "idle", "locked"})
        csv_out = d.get(f"/api/export?from={day}&to={day}&format=csv")
        self.assertTrue(csv_out.text.startswith("date,start,end,seconds,kind,track,app,context,wp_id,wp_key,wp_subject,source,pushed\r\n"))
        self.assertEqual(d.get(f"/api/export?from={day}&to={day}&format=xml").status, 400)
        self.assertEqual(d.get(f"/api/export?from={day}&to=x").status, 400)

    def test_diagnostics_and_vscode_setup_are_read_only_until_confirmed(self):
        d = self.d
        self.assertEqual(d.ok(d.get("/api/diagnostics/titles")), {"titles": []})
        info = d.ok(d.get("/api/integrations/vscode"))
        self.assertFalse(info["configured"])
        self.assertIn("window.title", info["proposed"])
        d.err(d.post("/api/integrations/vscode/apply", {}), 400, "confirm_required")
        d.err(d.post("/api/integrations/vscode/apply", {"confirm": "true"}), 400, "confirm_required")
        d.err(d.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")  # no VS Code user dir here
        self.assertFalse(Path(info["settings_path"]).exists())


# ===================================================================================================== assignment workflow


class FlowCase(unittest.TestCase):
    """A fresh daemon on the seeded week plus the fake OpenProject (key configured)."""

    def setUp(self) -> None:
        self.dates = D()
        self.fake = make_fake(self)
        self.d = Daemon(self, seed_db=world.history().db, fake_op=self.fake).start()
        self.conn = self.d.db()

    # -- oracle shortcuts
    def slices(self, day: str) -> list[world.OSlice]:
        return world.oracle_slices(self.conn, day)

    def secs(self, day: str, clause: dict, track: str = "foreground") -> float:
        return world.clause_seconds(self.slices(day), clause, track=track)

    # -- api shortcuts
    def day(self, day: str) -> dict:
        return self.d.ok(self.d.get(f"/api/day?date={day}"))

    def totals(self, day: str) -> dict:
        return self.day(day)["totals"]

    def nodes(self, frm: str, to: str | None = None) -> dict[str, dict]:
        tree = self.d.ok(self.d.get(f"/api/activities?from={frm}&to={to or frm}"))
        return {n["ctx_key"]: n for g in tree["groups"] for n in g["nodes"]}

    def assign(self, clauses=None, wp: int | None = WP_A, *, status: int = 200, **kw) -> dict:
        body: dict = {"action": "assign", "persist": True}
        if clauses is not None:
            body["clauses"] = clauses
        if wp is not None:
            body["wp"] = {"id": wp}
        body.update(kw)
        return self.d.ok(self.d.post("/api/assign", body), status)

    def rules(self) -> list[dict]:
        return self.d.ok(self.d.get("/api/rules"))["rules"]

    def assigned_to(self, day: str) -> dict[int, float]:
        return {b["wp_id"]: b["seconds"] for b in self.day(day)["by_wp"]}


class AssignmentWorkflowTest(FlowCase):
    def test_core_requirement_a_rule_made_on_day_1_assigns_day_2_with_other_titles_but_a_one_off_does_not_carry_over(self):
        d, dates = self.d, self.dates
        mon, tue = dates.mon, dates.tue
        nodes = self.nodes(mon)
        atlas_clause, github_clause = nodes["vscode|project=atlas"]["clause"], nodes["chrome|domain=github.com"]["clause"]
        harbor_clause = nodes["vscode|project=harbor"]["clause"]
        self.assertEqual((atlas_clause, github_clause, harbor_clause), (ATLAS, GITHUB, HARBOR))
        # --- day 1: assign the windows permanently, from Monday on ("Apply to: Monday of this week"). The client may lie about the WP.
        res = self.assign([atlas_clause, github_clause], WP_A, applies_from=mon, activity_id=ACT_ENG, name="Atlas backend work")
        self.assign([harbor_clause], WP_B, applies_from=mon, activity_id=ACT_ENG)
        res_body = d.ok(d.post("/api/assign", {"action": "assign", "persist": True, "clauses": [atlas_clause, github_clause],
                                               "wp": {"id": WP_A, "key": "EVIL-1", "subject": "forged", "project_id": 1},
                                               "applies_from": mon, "activity_id": ACT_ENG}))
        self.assertTrue(res_body["noop"], "the same clauses and the same work package again change nothing")
        rule = res["rule"]
        self.assertEqual(rule["wp"], {"id": WP_A, "key": "APEX-17", "subject": "Add CSV export to reports",
                                      "project_id": 320, "project_name": "Apex Platform"})
        self.assertEqual((rule["name"], rule["applies_from"], rule["applies_until"], rule["activity_id"], rule["origin"]),
                         ("Atlas backend work", mon, None, ACT_ENG, "manual"))
        self.assertEqual(res["warnings"], [])
        want_day = {day: self.secs(day, ATLAS) + self.secs(day, GITHUB) for day in dates.weekdays + [dates.sat]}
        self.assertEqual(sorted(res["impact"]["days"]), sorted(dates.weekdays + [dates.sat]))
        for day, s in want_day.items():
            assert_close(self, res["impact"]["days"][day], s, 0.05, "impact on " + day)
        self.assertEqual(res["impact"]["unpushed_days"], 6)
        assert_close(self, res["affected_s"], sum(want_day.values()), 0.1)
        # --- day 1 numbers
        t1 = self.totals(mon)
        harbor_mon = self.secs(mon, HARBOR)
        assert_close(self, t1["assigned_s"], want_day[mon] + harbor_mon, 0.05)
        assert_close(self, t1["unassigned_s"], t1["billable_s"] - t1["assigned_s"], 0.001)
        got = self.assigned_to(mon)
        assert_close(self, got[WP_A], want_day[mon], 0.05)
        assert_close(self, got[WP_B], harbor_mon, 0.05)
        # --- day 2: the same windows, other titles
        seg = lambda day, ctx: [r["title"] for r in d.query("SELECT DISTINCT title FROM segments WHERE day = ? AND ctx_key = ? AND title IS NOT NULL", (day, ctx))]
        for ctx in ("vscode|project=atlas", "vscode|project=harbor"):
            monday_titles, tuesday_titles = set(seg(mon, ctx)), set(seg(tue, ctx))
            self.assertTrue(monday_titles and tuesday_titles)
            self.assertTrue(monday_titles.isdisjoint(tuesday_titles), (ctx, monday_titles, tuesday_titles))
        pages = lambda day: {json.loads(r["facets"])["page_title"] for r in d.query(
            "SELECT facets FROM segments WHERE day = ? AND ctx_key = 'chrome|domain=github.com'", (day,))}
        self.assertTrue(pages(mon) - pages(tue) and pages(tue) - pages(mon), (pages(mon), pages(tue)))  # the PR page was re-titled
        self.assertEqual({r["ctx_key"] for r in d.query("SELECT ctx_key FROM segments WHERE day = ?", (mon,))},
                         {r["ctx_key"] for r in d.query("SELECT ctx_key FROM segments WHERE day = ?", (tue,))})
        day2 = self.day(tue)
        t2 = day2["totals"]
        self.assertEqual(t2["assigned_s"], t1["assigned_s"])
        assert_close(self, t2["assigned_s"], want_day[tue] + self.secs(tue, HARBOR), 0.05)
        self.assertEqual(self.assigned_to(tue), got)
        for s in day2["slices"]:
            if s["app"] == "vscode" and s["facets"]["project"] == "atlas" or s["facets"].get("domain") == "github.com":
                a = s["assignment"]
                self.assertEqual((a["source"], a["rule_id"], a["action"], a["wp_id"], a["wp_key"]), ("rule", rule["id"], "assign", WP_A, "APEX-17"))
                self.assertTrue(a["wp_label"].startswith("#4217 Add CSV export to reports"))
                self.assertTrue(s["billable"] and not s["pushed"])
            elif s["app"] in ("teams", "terminal", "private") or s["kind"] != "active":
                self.assertIsNone(s["assignment"], (s["app"], s["kind"]))
        # the weekend and the days after Monday are covered, the DST day (before the rule's first day) is not
        self.assertEqual(self.totals(dates.sat)["assigned_s"], 3600)
        self.assertEqual(self.totals(dates.dst)["assigned_s"], 0)
        self.assertEqual(self.totals(dates.dst)["unassigned_s"], 10800)
        # --- a one-off manual assignment on Monday only
        term = nodes["terminal|cwd=/home/robin/projects/atlas"]["clause"]
        before_tue = self.totals(tue)["assigned_s"]
        one_off = self.assign([term], WP_B, persist=False, scope={"from": mon, "to": mon})
        n_term = len([s for s in self.slices(mon) if s.facets.get("app") == "terminal"])
        self.assertEqual((one_off["rule"], one_off["created_rule_ids"], one_off["manual_count"]), (None, [], n_term))
        assert_close(self, one_off["affected_s"], self.secs(mon, {"app": "terminal"}), 0.05)
        assert_close(self, self.totals(mon)["assigned_s"], t1["assigned_s"] + self.secs(mon, {"app": "terminal"}), 0.05)
        manual = [s for s in self.day(mon)["slices"] if s["app"] == "terminal"]
        self.assertTrue(manual and all(s["assignment"]["source"] == "manual" and s["assignment"]["wp_id"] == WP_B for s in manual))
        self.assertEqual(self.totals(tue)["assigned_s"], before_tue, "the one-off is not carried to Tuesday")
        self.assertTrue(all(s["assignment"] is None for s in self.day(tue)["slices"] if s["app"] == "terminal"))
        self.assertEqual(len(self.rules()), 2, "no rule was created by the one-off")
        # --- everything survives a restart (rules and manual assignments live in the database)
        before = {day: self.totals(day) for day in dates.weekdays + [dates.sat, dates.dst]}
        d.restart()
        self.conn = d.db()
        for day, t in before.items():
            self.assertEqual(self.totals(day), t, day)
        self.assertEqual(len(self.rules()), 2)

    def test_a_day_that_arrives_after_the_rule_is_assigned_as_it_happens(self):
        d, dates = self.d, self.dates
        self.assign([ATLAS, GITHUB], WP_A, applies_from=dates.mon)
        t0 = time.time() - 25  # the header chip shows the assignment only while the data is fresh
        title = "scheduler_tick.c - atlas - atlas - Visual Studio Code"  # a title no seeded day ever had
        for i in range(0, 25, 5):
            d.post("/api/ingest/window", wsample(t0 + i, title=title, windows=[gwin(title)], focus=gwin(title)), token="ingest")
        st = d.ok(d.get("/api/status"))["tracker"]["current"]
        self.assertEqual((st["ctx_key"], st["assignment"]["source"], st["assignment"]["wp_id"], st["assignment"]["wp_key"]),
                         ("vscode|project=atlas", "rule", WP_A, "APEX-17"))
        days = sorted({timeutil.local_day(t0), timeutil.local_day(t0 + 20)})
        self.assertAlmostEqual(total_over(d, days, "assigned_s"), 20.0, delta=0.002)
        self.assertAlmostEqual(total_over(d, days, "unassigned_s"), 0.0, delta=0.002)

    def test_assign_by_clause_in_a_scope_and_by_exact_ranges(self):
        d, dates = self.d, self.dates
        wed = dates.wed
        # a range of exactly 10 minutes of pure VS Code (08:45-10:30 has no meeting), no rule involved
        a, b = world.at(wed, 9, 0), world.at(wed, 9, 10)
        out = self.assign(None, WP_B, persist=False, ranges=[{"start": a, "end": b, "track": "foreground"}])
        self.assertEqual((out["manual_count"], out["created_rule_ids"], out["rule"]), (1, [], None))
        self.assertEqual(out["affected_s"], 600)
        self.assertEqual(self.totals(wed)["assigned_s"], 600)
        self.assertEqual(self.assigned_to(wed), {WP_B: 600})
        # a hole in the middle: 09:03-09:07 is removed again, two pieces of 3 minutes stay
        removed = d.ok(d.post("/api/unassign", {"ranges": [{"start": world.at(wed, 9, 3), "end": world.at(wed, 9, 7)}]}))
        self.assertEqual(removed, {"removed": 1})
        self.assertEqual(self.totals(wed)["assigned_s"], 360)
        rows = d.query("SELECT start_ts, end_ts FROM manual_assignments ORDER BY start_ts")
        self.assertEqual([(r["start_ts"], r["end_ts"]) for r in rows], [(a, world.at(wed, 9, 3)), (world.at(wed, 9, 7), b)])
        # a foreground-only range over a stretch that is a meeting does not touch the meeting; track "meeting" does
        m_a, m_b = world.at(wed, 8, 31), world.at(wed, 8, 41)
        self.assign(None, WP_B, persist=False, ranges=[{"start": m_a, "end": m_b, "track": "foreground"}])
        self.assertEqual(self.totals(wed)["assigned_s"], 360)
        self.assign(None, WP_B, persist=False, ranges=[{"start": m_a, "end": m_b, "track": "meeting"}])
        self.assertEqual(self.totals(wed)["assigned_s"], 960)
        meeting = self.day(wed)["meetings"][0]
        self.assertEqual(meeting["assignment"], {"mixed": True}, "a meeting that is only partly assigned")
        # clauses + scope: exactly the matching slices of the scope, not later days
        out = self.assign([{"app": "terminal"}], WP_A, persist=False, scope={"from": wed, "to": wed})
        want = self.secs(wed, {"app": "terminal"})
        assert_close(self, out["affected_s"], want, 0.05)
        assert_close(self, self.totals(wed)["assigned_s"], 960 + want, 0.05)
        self.assertEqual(self.totals(dates.thu)["assigned_s"], 0)
        # a persistent rule built from ranges: the rule AND the manual assignments
        both = self.assign([ATLAS], WP_A, persist=True, applies_from=dates.thu,
                           ranges=[{"start": world.at(dates.fri, 9, 0), "end": world.at(dates.fri, 9, 5), "track": "foreground"}])
        self.assertEqual((len(both["created_rule_ids"]), both["manual_count"]), (1, 1))
        # validation: nothing malformed reaches the database
        n_manual = len(d.query("SELECT id FROM manual_assignments"))
        now = time.time()
        bad = [{"ranges": [{"start": b, "end": a}]}, {"ranges": [{"start": a, "end": a}]},
               {"ranges": [{"start": now - 500 * 86400, "end": now - 499 * 86400}]}, {"ranges": [{"start": now, "end": now + 3 * 86400}]},
               {"ranges": [{"start": a, "end": b, "track": "sideways"}]}, {"ranges": [{"start": "x", "end": b}]},
               {"ranges": "nope"},
               {"ranges": [{"start": a + i, "end": a + i + 1} for i in range(1001)]},
               {"clauses": [{"nonsense": "x"}], "persist": True}, {"clauses": [{"app": "x" * 201}], "persist": True},
               {"clauses": [{"app": {"op": "regex", "value": ".*"}}], "persist": True},
               {"clauses": [{"title": {"op": "contains", "value": "x"}}], "persist": True},
               {"clauses": [ATLAS], "persist": False}, {"clauses": [ATLAS], "persist": "yes"}, {}]
        for extra in bad:
            body = {"action": "assign", "wp": {"id": WP_A}, "persist": False}
            body.update(extra)
            r = d.post("/api/assign", body)
            self.assertEqual(r.status, 400, (extra, r.text[:200]))
        self.assertEqual(len(d.query("SELECT id FROM manual_assignments")), n_manual)
        self.assertEqual(d.post("/api/assign", {"action": "assign", "persist": True, "clauses": [ATLAS]}).status, 400)
        self.assertEqual(d.post("/api/assign", {"action": "assign", "persist": True, "clauses": [ATLAS], "wp": {"id": 99999999}}).code, "wp_not_found")
        self.assertEqual(d.post("/api/assign", {"action": "assign", "persist": True, "clauses": [ATLAS], "wp": {"id": "4217"}}).status, 400)
        self.assertEqual(d.post("/api/assign", {"action": "delete", "clauses": [ATLAS]}).status, 400)

    def test_ignore_removes_time_from_billable_and_can_be_undone(self):
        d, dates = self.d, self.dates
        mon = dates.mon
        nodes = self.nodes(mon)
        teams = [n["clause"] for k, n in nodes.items() if k.startswith("teams|")]
        self.assertEqual(len(teams), 3)
        out = self.assign(teams, None, action="ignore", applies_from=mon)
        self.assertEqual((out["rule"]["action"], out["rule"]["wp"]), ("ignore", None))
        want = sum(self.secs(mon, c) for c in teams)
        t = self.totals(mon)
        assert_close(self, t["ignored_s"], want, 0.05)
        assert_close(self, t["billable_s"], t["active_s"] - want, 0.05)
        self.assertEqual((t["assigned_s"], t["pushable_s"]), (0, 0))
        assert_close(self, t["unassigned_s"], t["billable_s"], 0.001)
        tree = self.nodes(mon)
        for k, n in tree.items():
            if k.startswith("teams|"):
                assert_close(self, n["ignored_s"], n["seconds"], 0.001)
                self.assertEqual((n["assigned_s"], n["unassigned_s"]), (0, 0))
        ignored = [s for s in self.day(mon)["slices"] if s["app"] == "teams"]
        self.assertTrue(ignored and all(s["assignment"]["action"] == "ignore" and not s["billable"] for s in ignored))
        # ignoring needs no work package and never forges one
        self.assertEqual(d.post("/api/assign", {"action": "ignore", "persist": True, "clauses": [teams[0]], "wp": {"id": WP_A}}).status, 200)
        # undo restores the previous state exactly
        d.ok(d.post("/api/assign/undo", {"created_rule_ids": out["created_rule_ids"], "created_manual_ids": out["created_manual_ids"],
                                         "replaced": out["replaced"]}))
        for r in self.rules():
            if r["action"] == "ignore" and out["rule"]["id"] == r["id"]:
                self.fail("the undone rule is still there")

    def test_undo_removes_what_an_assign_created_and_restores_what_it_replaced(self):
        d, dates = self.d, self.dates
        mon = dates.mon
        first = self.assign([ATLAS], WP_A, applies_from=mon)
        a_s = self.secs(mon, ATLAS)
        self.assertEqual(self.assigned_to(mon).keys(), {WP_A})
        # the same context to another work package replaces the clause of the first rule (same clause, other target)
        second = self.assign([ATLAS], WP_B, applies_from=mon)
        self.assertEqual(second["replaced_rule_ids"], [first["rule"]["id"]])
        assert_close(self, self.assigned_to(mon)[WP_B], a_s, 0.05)
        self.assertNotIn(WP_A, self.assigned_to(mon))
        d.ok(d.post("/api/assign/undo", {"created_rule_ids": second["created_rule_ids"], "created_manual_ids": second["created_manual_ids"],
                                         "replaced": second["replaced"]}))
        got = self.assigned_to(mon)
        self.assertEqual(set(got), {WP_A}, "undo brings the first target back")
        assert_close(self, got[WP_A], a_s, 0.05)
        self.assertEqual(len(self.rules()), 1)
        # undo of a manual assignment
        ranges = [{"start": world.at(mon, 9, 0), "end": world.at(mon, 9, 10), "track": "foreground"}]
        man = self.assign(None, WP_B, persist=False, ranges=ranges)
        assert_close(self, self.assigned_to(mon)[WP_B], 600, 0.001)
        d.ok(d.post("/api/assign/undo", {"created_manual_ids": man["created_manual_ids"]}))
        self.assertNotIn(WP_B, self.assigned_to(mon))
        for body in ({"created_rule_ids": "x"}, {"created_rule_ids": [0]}, {"created_manual_ids": [True]}, {"replaced": "x"}):
            self.assertEqual(d.post("/api/assign/undo", body).status, 400, body)

    def test_rule_edit_with_from_day_closes_the_old_rule_and_starts_a_new_one(self):
        d, dates = self.d, self.dates
        mon, tue, wed = dates.mon, dates.tue, dates.wed
        rule = self.assign([ATLAS], WP_A, applies_from=mon, activity_id=ACT_ENG)["rule"]
        nex = {day: self.secs(day, ATLAS) for day in dates.weekdays + [dates.sat]}
        # semantic change (another work package) from Wednesday on: history before is untouched
        out = d.ok(d.put(f"/api/rules/{rule['id']}", {"wp": {"id": WP_B}, "from_day": wed}))["rule"]
        self.assertNotEqual(out["id"], rule["id"])
        self.assertEqual((out["applies_from"], out["applies_until"], out["wp"]["id"], out["closed_rule_id"]), (wed, None, WP_B, rule["id"]))
        old = d.ok(d.get("/api/rules"))["rules"]
        by_id = {r["id"]: r for r in old}
        self.assertEqual((by_id[rule["id"]]["applies_from"], by_id[rule["id"]]["applies_until"], by_id[rule["id"]]["wp"]["id"]), (mon, tue, WP_A))
        for day in (mon, tue):
            assert_close(self, self.assigned_to(day)[WP_A], nex[day], 0.05)
            self.assertNotIn(WP_B, self.assigned_to(day))
        for day in (wed, dates.thu, dates.fri, dates.sat):
            assert_close(self, self.assigned_to(day)[WP_B], nex[day], 0.05)
            self.assertNotIn(WP_A, self.assigned_to(day))
        # rule preview: the claimed time over the whole week equals the oracle, for the old and the new rule
        prev_old = d.ok(d.get(f"/api/rules/{rule['id']}/preview?from={mon}&to={dates.sun}"))
        assert_close(self, prev_old["seconds"], nex[mon] + nex[tue], 0.05)
        prev_new = d.ok(d.get(f"/api/rules/{out['id']}/preview?from={mon}&to={dates.sun}"))
        assert_close(self, prev_new["seconds"], sum(nex[x] for x in (wed, dates.thu, dates.fri, dates.sat)), 0.05)
        # from_day null = edit in place for all history; same id, nothing closed
        inplace = d.ok(d.put(f"/api/rules/{out['id']}", {"wp": {"id": WP_A}, "from_day": None}))["rule"]
        self.assertEqual((inplace["id"], inplace["wp"]["id"], inplace["closed_rule_id"]), (out["id"], WP_A, None))
        # non-semantic edits are in place whatever from_day says
        named = d.ok(d.put(f"/api/rules/{out['id']}", {"name": "Renamed", "comment": "Firmware work", "from_day": dates.fri}))["rule"]
        self.assertEqual((named["id"], named["name"], named["comment"]), (out["id"], "Renamed", "Firmware work"))
        self.assertEqual(len(self.rules()), 2)
        off = d.ok(d.put(f"/api/rules/{out['id']}", {"enabled": False}))["rule"]
        self.assertFalse(off["enabled"])
        self.assertNotIn(WP_A, self.assigned_to(dates.thu))
        d.ok(d.put(f"/api/rules/{out['id']}", {"enabled": True}))
        self.assertIn(WP_A, self.assigned_to(dates.thu))
        # validation and deletion
        self.assertEqual(d.put("/api/rules/99999", {"name": "x"}).status, 404)
        self.assertEqual(d.put(f"/api/rules/{out['id']}", {"bogus": 1}).status, 400)
        self.assertEqual(d.put(f"/api/rules/{out['id']}", {"clauses": [{"nonsense": "x"}]}).status, 400)
        self.assertEqual(d.put(f"/api/rules/{out['id']}", {"from_day": "yesterday"}).status, 400)
        d.ok(d.delete(f"/api/rules/{out['id']}"))
        self.assertEqual(d.delete(f"/api/rules/{out['id']}").status, 404)
        self.assertNotIn(WP_A, self.assigned_to(dates.thu))
        self.assertEqual(self.totals(dates.thu)["assigned_s"], 0)

    def test_a_more_specific_rule_beats_a_general_one_and_a_manual_assignment_beats_both(self):
        d, dates = self.d, self.dates
        mon = dates.mon
        self.assign([{"app": "chrome"}], WP_A, applies_from=mon)
        self.assign([GITHUB], WP_B, applies_from=mon)
        chrome_all, gh = self.secs(mon, {"app": "chrome"}), self.secs(mon, GITHUB)
        got = self.assigned_to(mon)
        assert_close(self, got[WP_B], gh, 0.05)
        assert_close(self, got[WP_A], chrome_all - gh, 0.05)
        a, b = world.at(mon, 10, 30), world.at(mon, 10, 40)  # the first 10 minutes of Chrome: github 5 min, other sites 5 min
        in_range = lambda clause: sum(max(0.0, min(s.end, b) - max(s.start, a)) for s in self.slices(mon)
                                      if s.kind == "active" and s.track == "foreground"
                                      and all(str(s.facets.get(k, "")).lower() == str(v).lower() for k, v in clause.items()))
        gh_in, chrome_in = in_range(GITHUB), in_range({"app": "chrome"})
        self.assertAlmostEqual(chrome_in, 600, delta=0.5)
        self.assertAlmostEqual(gh_in, 300, delta=0.5)
        self.assign(None, WP_A, persist=False, ranges=[{"start": a, "end": b, "track": "foreground"}])
        got = self.assigned_to(mon)
        assert_close(self, got[WP_B], gh - gh_in, 0.05)
        assert_close(self, got[WP_A], chrome_all - gh + gh_in, 0.05)

    def test_manual_blocks_override_idle_and_gaps_and_can_be_edited_and_deleted(self):
        d, dates = self.d, self.dates
        wed = dates.wed
        before = self.day(wed)
        idle_before, meet_before = before["totals"]["idle_s"], before["totals"]["meeting_s"]
        gap_before = sum(g["end"] - g["start"] for g in before["quality"]["gaps"])
        # a work block over the lunch idle stretch, with a work package
        a, b = world.at(wed, 14, 10), world.at(wed, 14, 50)
        out = d.ok(d.post("/api/blocks", {"start": a, "end": b, "title": "Customer workshop", "wp": {"id": WP_B}}), 201)
        mid = out["meeting"]["id"]
        self.assertEqual((out["meeting"]["title"], out["meeting"]["app"], out["meeting"]["seconds"]), ("Customer workshop", "manual", 2400))
        row = d.query("SELECT * FROM meetings WHERE id = ?", (mid,))[0]
        self.assertEqual((row["app"], row["closed"], json.loads(row["evidence"]), row["label"]), ("manual", 1, ["manual"], "Meeting · Customer workshop"))
        t = self.totals(wed)
        assert_close(self, t["idle_s"], idle_before - 2400, 0.05)
        assert_close(self, t["meeting_s"], meet_before + 2400, 0.05)
        self.assertEqual(t["assigned_s"], 2400)
        self.assertEqual(t["tracked_s"], before["totals"]["tracked_s"], "idle time became meeting time: the total does not change")
        ora = world.oracle_totals(self.slices(wed))
        assert_close(self, t["idle_s"], ora["idle_s"], 0.05)
        assert_close(self, t["meeting_s"], ora["meeting_s"], 0.05)
        m = next(x for x in self.day(wed)["meetings"] if x["id"] == mid)
        self.assertEqual((m["app"], m["evidence"], m["weak"], m["assignment"]["wp_id"], m["assignment"]["source"]), ("manual", ["manual"], False, WP_B, "manual"))
        # a block over the window where the daemon was down (no data at all)
        g_a, g_b = world.at(wed, 15, 40), world.at(wed, 15, 50)
        d.ok(d.post("/api/blocks", {"start": g_a, "end": g_b, "title": "Offline call"}), 201)
        t2 = self.totals(wed)
        assert_close(self, t2["tracked_s"], before["totals"]["tracked_s"] + 600, 0.05)
        gaps = self.day(wed)["quality"]["gaps"]
        assert_close(self, sum(g["end"] - g["start"] for g in gaps), gap_before - 600, 0.5)
        self.assertEqual(len(gaps), 2)
        # edit: shorten and rename; the label is recomputed by enrich
        d.ok(d.patch(f"/api/meetings/{mid}", {"end": world.at(wed, 14, 40), "title": "Workshop with the customer"}))
        row = d.query("SELECT * FROM meetings WHERE id = ?", (mid,))[0]
        self.assertEqual((row["title"], row["end_ts"] - row["start_ts"], row["label"]), ("Workshop with the customer", 1800, "Meeting · Workshop with the customer"))
        # the assignment created with the block follows it (no orphan left over 14:40-14:50)
        self.assertEqual([(r["start_ts"], r["end_ts"], r["track"]) for r in d.query("SELECT * FROM manual_assignments")],
                         [(a, world.at(wed, 14, 40), "meeting")])
        self.assertEqual(self.totals(wed)["assigned_s"], 1800)
        d.ok(d.patch(f"/api/meetings/{mid}", {"end": world.at(wed, 14, 45)}))  # a lengthened block is assigned as a whole
        self.assertEqual(self.totals(wed)["assigned_s"], 2100)
        d.ok(d.patch(f"/api/meetings/{mid}", {"end": world.at(wed, 14, 40)}))
        # delete takes the block's own assignment with it
        d.ok(d.delete(f"/api/meetings/{mid}"))
        self.assertEqual(d.query("SELECT id FROM manual_assignments"), [])
        t3 = self.totals(wed)
        self.assertEqual(t3["assigned_s"], 0)
        assert_close(self, t3["idle_s"], idle_before, 0.05)
        # a block across midnight is split into two rows, one per local day
        out = d.ok(d.post("/api/blocks", {"start": world.at(dates.thu, 23, 0), "end": world.at(dates.thu, 23, 0) + 7200, "title": "Night maintenance"}), 201)
        self.assertEqual([m["seconds"] for m in out["meetings"]], [3600, 3600])
        self.assertEqual([r["day"] for r in d.query("SELECT day FROM meetings WHERE title = 'Night maintenance' ORDER BY start_ts")],
                         [dates.thu, dates.fri])
        # validation
        for body in ({"start": b, "end": a, "title": "x"}, {"start": a, "end": a, "title": "x"}, {"start": a, "end": b, "title": ""},
                     {"start": a, "end": b, "title": "x" * 201}, {"start": a, "end": b}, {"start": a, "end": a + 25 * 3600, "title": "x"},
                     {"start": a, "end": b, "title": "x", "wp": {"id": "4217"}}, {"start": "a", "end": b, "title": "x"}):
            self.assertEqual(d.post("/api/blocks", body).status, 400, body)
        self.assertEqual(d.delete("/api/meetings/99999").status, 404)
        self.assertEqual(d.patch("/api/meetings/99999", {"title": "x"}).status, 404)

    def test_meeting_detection_and_assignment_by_rule(self):
        d, dates = self.d, self.dates
        mon, tue = dates.mon, dates.tue
        day = self.day(mon)
        weekly = next(m for m in day["meetings"] if m["title"] == "Weekly review")
        nodes = self.nodes(mon)
        clause = nodes["meeting|teams|Weekly review"]["clause"]
        self.assertEqual(clause, {"app": "meeting", "meeting_app": "teams", "meeting": "Weekly review"})
        res = self.assign([clause], WP_B, applies_from=mon, activity_id=ACT_ENG)
        self.assertEqual(res["warnings"], [])
        for dd in (mon, tue):
            m = next(x for x in self.day(dd)["meetings"] if x["title"] == "Weekly review")
            self.assertEqual((m["assignment"]["wp_id"], m["assignment"]["source"]), (WP_B, "rule"))
            assert_close(self, self.assigned_to(dd)[WP_B], self.secs(dd, {"app": "meeting", "meeting": "Weekly review"}, track="meeting"), 0.05)
            standup = next(x for x in self.day(dd)["meetings"] if x["title"] == "Daily stand-up meeting")
            self.assertIsNone(standup["assignment"])
        self.assertAlmostEqual(weekly["seconds"], 3600, delta=2)
        # the meeting is an overlapping track: the foreground app during the meeting is not double counted
        t = self.totals(mon)
        ora = world.oracle_totals(self.slices(mon))
        assert_close(self, t["tracked_s"], ora["tracked_s"], 0.05)
        # with meeting_overrides_foreground off, detected meetings are informational (not billable, not assignable)
        d.ok(d.put("/api/settings", {"meetings": {"meeting_overrides_foreground": False}}))
        info = self.day(mon)
        self.assertTrue(all(s["billable"] is False and s["assignment"] is None for s in info["slices"] if s["track"] == "meeting"))
        self.assertNotIn(WP_B, self.assigned_to(mon))
        self.assertTrue(all(m["informational"] for m in info["meetings"]))
        d.ok(d.put("/api/settings", {"meetings": {"meeting_overrides_foreground": True}}))
        self.assertIn(WP_B, self.assigned_to(mon))

    def test_a_context_in_an_out_of_scope_work_package_is_assigned_with_a_warning(self):
        res = self.assign([ATLAS], WP_OUT, applies_from=self.dates.mon)
        self.assertEqual(res["warnings"], ["out_of_scope"])
        self.assertEqual(res["rule"]["wp"]["key"], "OTH-1")
        self.assertIn(WP_OUT, self.assigned_to(self.dates.mon))

    def test_export_cells_cannot_inject_formulas(self):
        d, mon = self.d, self.dates.mon
        self.fake.work_packages[WP_A]["subject"] = "=HYPERLINK(\"http://evil.example\")"
        self.assign([ATLAS], WP_A, applies_from=mon)
        csv_out = d.get(f"/api/export?from={mon}&to={mon}&format=csv").text
        self.assertIn("'=HYPERLINK", csv_out)
        for line in csv_out.splitlines()[1:]:
            for cell in __import__("csv").reader([line]).__next__():
                self.assertFalse(cell[:1] in ("=", "+", "@", "\t") , cell)


# ===================================================================================================== push


class PushCase(FlowCase):
    """The seeded week with two permanent rules: VS Code atlas + github.com -> APEX-17, VS Code harbor -> APEX-18."""

    def setUp(self) -> None:
        super().setUp()
        d, mon = self.d, self.dates.mon
        self.rule_a = self.assign([ATLAS, GITHUB], WP_A, applies_from=mon, activity_id=ACT_ENG)["rule"]
        self.rule_b = self.assign([HARBOR], WP_B, applies_from=mon, activity_id=ACT_ENG)["rule"]

    # -- what the schedule says every full day holds (identical on every simulated weekday)
    def secs_a(self, day: str) -> float:
        return self.secs(day, ATLAS) + self.secs(day, GITHUB)

    def secs_b(self, day: str) -> float:
        return self.secs(day, HARBOR)

    def minutes(self, day: str) -> dict[int, int]:
        return quanta_minutes({WP_A: self.secs_a(day), WP_B: self.secs_b(day)})

    def preview(self, frm: str, to: str | None = None, **kw) -> dict:
        return self.d.ok(self.d.post("/api/push/preview", dict({"from": frm, "to": to or frm}, **kw)))

    def execute(self, plan: dict, status: int = 200, **kw) -> dict:
        return self.d.ok(self.d.post("/api/push/execute", full_request(plan, **kw)), status)

    def ledger(self) -> list[dict]:
        return self.d.ok(self.d.get("/api/pushes"))["pushes"]

    def entry(self, plan: dict, day: str, wp: int) -> dict:
        return next(e for e in plan["entries"] if (e["date"], e["wp"]["id"]) == (day, wp))

    def db_rows(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self.d.query(sql, args)]


class PushFlowTest(PushCase):
    def test_full_flow_preview_edit_confirm_execute_ledger_and_second_preview_shows_only_new_time(self):
        d, fake, dates = self.d, self.fake, self.dates
        mon, tue = dates.mon, dates.tue
        want = {day: self.minutes(day) for day in (mon, tue)}
        self.assertEqual(want[mon], {WP_A: 210, WP_B: 60})
        # --- preview: exact numbers, nothing written
        plan = self.preview(mon, tue)
        self.assertRegex(plan["plan_id"], r"^p_[A-Za-z0-9_-]{20,}$")
        self.assertEqual([(e["date"], e["wp"]["id"], e["minutes"], e["include"]) for e in plan["entries"]],
                         [(mon, WP_A, 210, True), (mon, WP_B, 60, True), (tue, WP_A, 210, True), (tue, WP_B, 60, True)])
        e1 = plan["entries"][0]
        self.assertEqual((e1["wp"]["key"], e1["wp"]["in_scope"], e1["wp"]["can_log_time"], e1["activity"], e1["comment"], e1["comment_origin"]),
                         ("APEX-17", True, True, {"id": ACT_ENG, "name": "Engineering"}, "VS Code, Chrome", "generated"))
        self.assertEqual(e1["hours"], 3.5)
        assert_close(self, e1["seconds"], self.secs_a(mon), 1.0)
        self.assertEqual([(s["label"], s["track"]) for s in e1["sources"]],
                         [("VS Code · atlas", "foreground"), ("Chrome · github.com", "foreground")])
        self.assertEqual((e1["warnings"], e1["errors"], e1["error_codes"], e1["already_on_wp_hours"]), ([], [], [], 0))
        for day in (mon, tue):
            pd = next(x for x in plan["days"] if x["date"] == day)
            total_s = self.secs_a(day) + self.secs_b(day)
            self.assertEqual((pd["tracked_minutes"], pd["planned_minutes"], pd["already_logged_minutes"], pd["pending_ledger_minutes"], pd["cap_minutes"],
                              pd["remaining_minutes"], pd["over_cap_by_minutes"]), (round(total_s / 60), 270, 0, 0, 510, 240, 0))
            self.assertEqual((pd["is_weekend"], pd["is_today"], pd["flagged"], pd["dismissed"], pd["ledger_fetch_failed"]), (False,) * 5)
            assert_close(self, plan["unassigned"]["by_day"][day], self.totals(day)["unassigned_s"], 0.001)
        self.assertEqual(plan["totals"], {"entries": 4, "minutes": 540})
        self.assertEqual(plan["matrix"]["rows"][0]["minutes"], {mon: 210, tue: 210})
        self.assertEqual(plan["matrix"]["rows"][1]["minutes"], {mon: 60, tue: 60})
        self.assertEqual((plan["blocking_errors"], plan["first_push"]), ([], True))
        self.assertTrue(any("first push is limited to a single entry" in n for n in plan["notices"]))
        self.assertEqual(plan["settings"], {"round_minutes": 15, "round_mode": "nearest", "cap_hours": 8.5, "allow_weekends": False, "comment_detail": "apps"})
        self.assertEqual(fake.posts, [], "a preview writes nothing")
        # --- the first push ever is limited to one entry: a refusal that keeps the plan usable
        err = d.err(d.post("/api/push/execute", full_request(plan)), 400, "first_push_single_entry")
        self.assertEqual(fake.posts, [])
        self.assertEqual(self.ledger(), [])
        # --- confirm must be exactly true; the plan is not consumed by refusals
        for confirm in (False, None, "true", 1, "yes", [True]):
            d.err(d.post("/api/push/execute", full_request(plan, only=["e1"], confirm=confirm)), 400, "confirm_required")
        self.assertEqual(fake.posts, [])
        # --- edit and send one entry (the user rewrote the comment)
        res = self.execute(plan, only=["e1"], edits={"e1": {"comment": "Implemented the CSV export view"}})
        self.assertEqual((res["created"], res["failed"], res["unknown"]), (1, 0, 0))
        self.assertEqual([(r["id"], r["status"]) for r in res["results"]], [("e1", "created"), ("e2", "skipped"), ("e3", "skipped"), ("e4", "skipped")])
        self.assertEqual(len(fake.posts), 1)
        post = fake.posts[0]
        self.assertEqual((post["spentOn"], post["hours"], post["comment"]), (mon, "PT3H30M", {"format": "plain", "raw": "Implemented the CSV export view"}))
        self.assertEqual(post["_links"]["entity"]["href"], f"/api/v3/work_packages/{WP_A}")
        self.assertEqual(post["_links"]["activity"]["href"], f"/api/v3/time_entries/activities/{ACT_ENG}")
        self.assertEqual(post["_links"]["user"]["href"], "/api/v3/users/42", "only the key owner's own id may appear")
        op_id = res["results"][0]["op_time_entry_id"]
        self.assertEqual((fake.entries[op_id]["spentOn"], fake.entries[op_id]["hours"], fake.entries[op_id]["user"], fake.entries[op_id]["wp"]),
                         (mon, "PT3H30M", 42, WP_A))
        # --- ledger and views
        led = self.ledger()
        self.assertEqual([(p["status"], p["wp_id"], p["minutes"], p["spent_on"], p["op_time_entry_id"], p["comment"]) for p in led],
                         [("created", WP_A, 210, mon, op_id, "Implemented the CSV export view")])
        self.assertTrue(led[0]["entry_link"].endswith(f"/time_entries/{op_id}"))
        assert_close(self, led[0]["seconds"], self.secs_a(mon), 0.05)
        t = self.totals(mon)
        assert_close(self, t["pushed_s"], self.secs_a(mon), 0.05)
        assert_close(self, t["pushable_s"], self.secs_b(mon), 0.05)
        pushed = [s for s in self.day(mon)["slices"] if s["pushed"]]
        self.assertTrue(pushed)
        for s in pushed:
            a = s["assignment"]
            self.assertEqual((a["source"], a["push_id"], a["wp_id"], a["wp_key"], a["comment"]), ("push", led[0]["id"], WP_A, "APEX-17", "Implemented the CSV export view"))
        # even if the rule changes afterwards, pushed time keeps the work package of the ledger
        d.ok(d.put(f"/api/rules/{self.rule_a['id']}", {"wp": {"id": WP_B}, "from_day": None}))
        self.assertTrue(all(s["assignment"]["wp_id"] == WP_A for s in self.day(mon)["slices"] if s["pushed"]))
        d.ok(d.put(f"/api/rules/{self.rule_a['id']}", {"wp": {"id": WP_A}, "from_day": None}))
        # --- second preview: only new time; the hours already in OpenProject come from OpenProject itself
        plan2 = self.preview(mon, tue)
        self.assertEqual((plan2["first_push"], plan2["totals"]), (False, {"entries": 3, "minutes": 330}))
        self.assertEqual([(e["date"], e["wp"]["id"], e["minutes"]) for e in plan2["entries"]], [(mon, WP_B, 60), (tue, WP_A, 210), (tue, WP_B, 60)])
        pm = next(x for x in plan2["days"] if x["date"] == mon)
        self.assertEqual((pm["already_logged_minutes"], pm["pending_ledger_minutes"], pm["remaining_minutes"]), (210, 0, 510 - 210 - 60))
        self.assertEqual(next(x for x in plan2["days"] if x["date"] == tue)["already_logged_minutes"], 0)
        self.assertEqual(plan2["notices"], [])
        # (observed behaviour: the 55 minutes left on Monday are "only 55 min tracked on a weekday", so Monday needs the
        # per-day confirmation again although 3h30 of it are already in OpenProject)
        self.assertEqual((pm["flagged"], pm["flag_reason"]), (True, f"Only {round(self.secs_b(mon) / 60)} min tracked on a weekday"))
        d.err(d.post("/api/push/execute", full_request(plan2)), 400, "validation_failed")
        self.assertEqual(len(fake.posts), 1)
        # --- the second push: three entries, the user cuts one of them to 3h15 (1-minute granularity is honoured)
        res2 = self.execute(plan2, confirm_days=[mon], edits={"e2": {"minutes": 195, "comment": "Reviewed the CSV export pull request"}})
        self.assertEqual((res2["created"], res2["failed"], res2["unknown"]), (3, 0, 0))
        self.assertEqual([(p["spentOn"], p["hours"], p["_links"]["entity"]["href"][-4:]) for p in fake.posts],
                         [(mon, "PT3H30M", "4217"), (mon, "PT1H", "4218"), (tue, "PT3H15M", "4217"), (tue, "PT1H", "4218")])
        self.assertEqual(len(self.ledger()), 4)
        self.assertTrue(all(p["status"] == "created" and p["op_time_entry_id"] for p in self.ledger()))
        self.assertEqual(len({p["op_time_entry_id"] for p in self.ledger()}), 4)
        # the earliest 195 minutes of the 12596 s were consumed; the rest (14.93 min) stays available and rounds to one quantum
        plan3 = self.preview(mon, tue)
        remainder = self.secs_a(tue) - 195 * 60
        self.assertEqual([(e["date"], e["wp"]["id"], e["minutes"]) for e in plan3["entries"]], [(tue, WP_A, 15)])
        assert_close(self, plan3["entries"][0]["seconds"], remainder, 1.0)
        self.assertEqual(plan3["entries"][0]["already_on_wp_hours"], 3.25)
        self.assertTrue(any("Already logged on this work package that day" in w for w in plan3["entries"][0]["warnings"]))
        self.assertEqual(plan3["unplanned"]["small_s"], 0)
        assert_close(self, self.totals(tue)["pushable_s"], remainder, 0.05)
        assert_close(self, self.totals(mon)["pushable_s"], 0, 0.05)
        assert_close(self, self.totals(tue)["pushed_s"], 195 * 60 + self.secs_b(tue), 0.05)
        pt = next(x for x in plan3["days"] if x["date"] == tue)
        self.assertEqual(pt["already_logged_minutes"], 195 + 60)
        # the push to OpenProject never carried anything but the allowed fields
        for p in fake.posts:
            self.assertEqual(set(p), {"spentOn", "hours", "comment", "_links"})
        assert_no_secrets(self, d)

    def test_executing_the_same_plan_twice_replays_and_never_posts_twice(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        plan = self.preview(mon)
        first = self.execute(plan, only=["e1"])
        again = self.execute(plan, only=["e1"])
        self.assertEqual(first, again)
        self.assertEqual(len(fake.posts), 1)
        self.assertEqual(len(self.ledger()), 1)
        d.err(d.post("/api/push/execute", {"plan_id": "p_unknown", "confirm": True}), 409, "plan_expired")
        for plan_id in (None, "", 5):
            d.err(d.post("/api/push/execute", {"plan_id": plan_id, "confirm": True}), 400, "bad_request")

    def test_double_click_and_concurrent_execute_post_exactly_once_per_entry(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        plan = self.preview(mon)
        fake.inject("sleep", method="POST", path=r"/time_entries$", phase="before", seconds=1.2, times=1)  # the POST takes a while
        results: list = []
        gate = threading.Barrier(6)

        def click():
            gate.wait()
            results.append(d.post("/api/push/execute", full_request(plan, only=["e1"]), timeout=30))

        threads = [threading.Thread(target=click) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(40)
        self.assertEqual(len(results), 6)
        statuses = sorted(r.status for r in results)
        self.assertEqual(len(fake.posts), 1, "exactly one POST for the one entry")
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(self.ledger()[0]["status"], "created")
        for r in results:
            if r.status == 409:
                self.assertEqual(r.code, "plan_in_progress")
            else:
                self.assertEqual(r.status, 200, r.text[:300])
        winners = [r.json for r in results if r.status == 200]
        self.assertTrue(winners, statuses)
        self.assertTrue(all(w == winners[0] for w in winners), "late clickers get the stored results, not a second run")
        self.assertGreaterEqual(statuses.count(409), 3, statuses)
        # two previews taken before either was sent: the second one is stale once the first ran
        plan_a, plan_b = self.preview(self.dates.tue), self.preview(self.dates.tue)
        self.execute(plan_a, only=["e1"])
        err = d.err(d.post("/api/push/execute", full_request(plan_b, only=["e1"])), 409, "plan_stale")
        self.assertEqual(err["error"]["details"]["stale_reasons"][0]["code"], "interval_pushed")
        self.assertEqual(len(fake.posts), 2)
        self.assertEqual(len(self.ledger()), 2)

    def test_execute_validates_the_edited_values_and_rebuilds_everything_from_the_plan(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        plan = self.preview(mon)

        def body(**edit):
            return full_request(plan, only=["e1"], edits={"e1": edit})

        for edit in ({"minutes": 0}, {"minutes": 1441}, {"minutes": True}, {"minutes": 12.5}, {"minutes": "60"}, {"activity_id": 999999},
                     {"activity_id": 24}, {"comment": "x" * 3000}, {"include": "yes"}):
            r = d.post("/api/push/execute", body(**edit))
            self.assertIn(r.status, (400, 409), (edit, r.text[:200]))
        bad = full_request(plan, only=["e1"])
        bad["entries"].append(dict(bad["entries"][0]))
        self.assertEqual(d.post("/api/push/execute", bad).status, 400, "duplicate entry id")
        bad = full_request(plan, only=["e1"])
        bad["entries"].append(dict(bad["entries"][0], id="e99"))
        self.assertEqual(d.post("/api/push/execute", bad).status, 400, "unknown entry id")
        bad = full_request(plan, only=["e1"])
        bad["entries"].pop()
        self.assertEqual(d.post("/api/push/execute", bad).status, 400, "missing entry")
        bad = full_request(plan, only=["e1"])
        bad["entries"][0].update(wp_id=WP_OUT, spent_on="2026-01-01", intervals=[[0, 1]])
        self.assertEqual(d.post("/api/push/execute", bad).status, 400, "the request may not name another work package or date")
        self.assertEqual(fake.posts, [])
        self.assertEqual(d.post("/api/push/execute", dict(full_request(plan, only=["e1"]), extra=1)).status, 400)
        # a valid edit goes through and the work package and day still come from the plan
        res = self.execute(plan, only=["e1"], edits={"e1": {"minutes": 200}})
        self.assertEqual(res["created"], 1)
        self.assertEqual((fake.posts[0]["spentOn"], fake.posts[0]["hours"], fake.posts[0]["_links"]["entity"]["href"][-4:]), (mon, "PT3H20M", "4217"))

    def test_crash_after_the_post_was_accepted_is_reconciled_at_restart_without_a_second_post(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        plan = self.preview(mon)
        fake.inject("sleep", method="POST", path=r"/time_entries$", phase="after", seconds=4.0, times=1)  # recorded, answer withheld
        outcome: dict = {}

        def run():
            try:
                outcome["resp"] = d.post("/api/push/execute", full_request(plan, only=["e1"]), timeout=30)
            except OSError as exc:
                outcome["error"] = exc

        t = threading.Thread(target=run)
        t.start()
        wait_for(lambda: len(fake.posts) == 1, 10, what="the POST to reach OpenProject")
        self.assertEqual([r["status"] for r in d.query("SELECT status FROM pushes")], ["pending"], "reserved before the POST left")
        self.assertEqual(len(d.query("SELECT id FROM pushed_intervals")) > 0, True)
        d.kill()  # the daemon dies between the POST and its answer
        t.join(15)
        self.assertIn("error", outcome, "the client sees a dropped connection")
        d.start()  # reconcile runs in the start-up job
        row = wait_for(lambda: [r for r in d.query("SELECT * FROM pushes WHERE status = 'created'")], 15, what="the pending push to be reconciled")[0]
        ids = list(fake.entries)
        new_ids = [i for i in ids if fake.entries[i]["spentOn"] == mon and fake.entries[i]["wp"] == WP_A]
        self.assertEqual(len(new_ids), 1)
        self.assertEqual(row["op_time_entry_id"], new_ids[0])
        self.assertEqual(len(fake.posts), 1, "the POST is never retried")
        self.assertEqual([p["status"] for p in self.ledger()], ["created"])
        # the time stays consumed: the next preview only offers what was not part of the push
        plan2 = self.preview(mon)
        self.assertEqual([(e["wp"]["id"]) for e in plan2["entries"]], [WP_B])
        self.assertEqual(len(fake.posts), 1)

    def test_crash_before_the_post_arrives_leaves_an_unknown_push_the_user_can_release(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        plan = self.preview(mon)
        fake.inject("sleep", method="POST", path=r"/time_entries$", phase="before", seconds=2.0, times=1)
        outcome: dict = {}

        def run():
            try:
                outcome["resp"] = d.post("/api/push/execute", full_request(plan, only=["e1"]), timeout=30)
            except OSError as exc:
                outcome["error"] = exc

        t = threading.Thread(target=run)
        t.start()
        wait_for(lambda: d.query("SELECT 1 FROM pushes WHERE status = 'pending'"), 10, what="the reservation")
        # kill only once the POST has reached the fake (it holds it for two seconds): killing right after the reservation
        # raced with the daemon sending the request, and a POST that never left makes the wait below time out under load
        wait_for(lambda: fake.requests_to("POST", r"/time_entries$"), 10, what="the POST to reach the fake")
        d.kill()
        t.join(15)
        # the request that was in flight is still delivered to the fake later; what this test models is "it never arrived"
        wait_for(lambda: len(fake.posts) == 1, 10, what="the fake to finish the delayed request")
        for eid in [i for i, e in fake.entries.items() if e["spentOn"] == mon and e["wp"] == WP_A]:
            fake.delete_time_entry(eid)
        d.start()
        row = wait_for(lambda: [r for r in d.query("SELECT * FROM pushes WHERE status = 'unknown'")], 15, what="reconcile to mark it unknown")[0]
        self.assertIn("interrupted", row["error"])
        self.assertEqual(self.ledger()[0]["status"], "unknown")
        # the interval is not offered again while the outcome is unknown (nothing may be logged twice)
        self.assertEqual([e["wp"]["id"] for e in self.preview(mon)["entries"]], [WP_B])
        # confirm with an id that does not exist is refused, then the user decides: release the time
        d.err(d.post(f"/api/pushes/{row['id']}/resolve", {"action": "confirm", "confirm": True, "op_time_entry_id": 987654}), 409)
        d.err(d.post(f"/api/pushes/{row['id']}/resolve", {"action": "release"}), 400)
        d.err(d.post(f"/api/pushes/{row['id']}/resolve", {"action": "release", "confirm": "true"}), 400)  # strict boolean
        rel = d.ok(d.post(f"/api/pushes/{row['id']}/resolve", {"action": "release", "confirm": True}))
        self.assertEqual(rel["status"], "released")
        self.assertEqual(sorted(e["wp"]["id"] for e in self.preview(mon)["entries"]), [WP_A, WP_B])
        self.assertEqual(self.totals(mon)["pushed_s"], 0)
        self.assertEqual(self.fake.entries.keys() & {e for e in fake.entries if fake.entries[e]["wp"] == WP_A and fake.entries[e]["spentOn"] == mon}, set())

    def test_an_unknown_push_can_be_marked_as_created_when_the_entry_exists(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        plan = self.preview(mon)
        fake.inject("status", method="POST", path=r"/time_entries$", code=500, times=1)  # a 5xx: the outcome cannot be proven
        res = self.execute(plan, only=["e1"])
        self.assertEqual((res["created"], res["failed"], res["unknown"]), (0, 0, 1))
        self.assertEqual(len(fake.posts), 0)
        pid = res["results"][0]["push_id"]
        self.assertEqual(self.ledger()[0]["status"], "unknown")
        # the user finds the entry in OpenProject (here: it exists) and confirms it
        eid = fake.add_time_entry(mon, 210, WP_A, activity=ACT_ENG, comment="found it")
        out = d.ok(d.post(f"/api/pushes/{pid}/resolve", {"action": "confirm", "confirm": True, "op_time_entry_id": eid}))
        self.assertEqual((out["status"], out["op_time_entry_id"]), ("created", eid))
        self.assertEqual(self.preview(mon)["entries"][0]["wp"]["id"], WP_B, "the time stays consumed")

    def test_release_and_verify_after_the_entry_was_deleted_in_openproject(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        res = self.execute(self.preview(mon), only=["e1"])
        push_id, op_id = res["results"][0]["push_id"], res["results"][0]["op_time_entry_id"]
        rng = {"from": mon, "to": self.dates.tue}
        ver = d.ok(d.post("/api/pushes/verify", rng))
        self.assertEqual((ver["checked"], ver["missing_in_op"], ver["needs_resolution"]), (1, [], []))
        d.err(d.post(f"/api/pushes/{push_id}/resolve", {"action": "release"}), 409, "entry_still_exists")
        d.err(d.post(f"/api/pushes/{push_id}/resolve", {"action": "release", "confirm": True}), 409, "entry_still_exists")
        self.assertEqual(self.totals(mon)["pushed_s"] > 0, True)
        fake.delete_time_entry(op_id)  # the user deletes it in OpenProject
        ver = d.ok(d.post("/api/pushes/verify", rng))
        self.assertEqual((ver["checked"], ver["missing_in_op"]), (1, [push_id]))
        row = next(p for p in self.ledger() if p["id"] == push_id)
        self.assertEqual(row["status"], "created", "verify only reports: nothing is changed or re-pushed automatically")
        self.assertEqual(len(fake.posts), 1)
        out = d.ok(d.post(f"/api/pushes/{push_id}/resolve", {"action": "release"}))
        self.assertEqual(out["status"], "released")
        self.assertEqual(self.totals(mon)["pushed_s"], 0)
        assert_close(self, self.totals(mon)["pushable_s"], self.secs_a(mon) + self.secs_b(mon), 0.05)
        again = self.preview(mon)
        self.assertEqual([(e["wp"]["id"], e["minutes"]) for e in again["entries"]], [(WP_A, 210), (WP_B, 60)])
        self.assertEqual(len(fake.posts), 1, "release is local only and never writes to OpenProject")
        self.assertEqual(len(fake.requests_to("DELETE", ".*")), 0)
        for body in ({"action": "delete"}, {}):
            self.assertEqual(d.post(f"/api/pushes/{push_id}/resolve", body).status, 400, body)
        d.err(d.post("/api/pushes/9999/resolve", {"action": "release", "confirm": True}), 404, "not_found")
        for body in ({}, {"from": mon}, {"from": self.dates.wed, "to": mon}):
            d.err(d.post("/api/pushes/verify", body), 400, "bad_range")


# ===================================================================================================== push safety


def down(fake) -> None:
    """OpenProject unavailable for time entries: 503 with ``Retry-After: 0`` (the client retries at once instead of sleeping 1 s + 2 s)."""
    fake.inject("status", code=503, headers={"Retry-After": "0"}, method="GET", path=r"/time_entries$", times=None)


def audit_rows(d: Daemon) -> list[dict]:
    return [dict(r) for r in d.query("SELECT * FROM kiply_push_audit ORDER BY id")]


class PushSafetyTest(PushCase):
    """The company rules around a push: the daily cap, weekends, holidays, scope, permissions, a flaky OpenProject."""

    def push_first_entry(self, day: str, wp: int = WP_A, **kw) -> dict:
        """Gets past the first-ever-push guard with one real entry (every later push may carry several)."""
        plan = self.preview(day)
        eid = self.entry(plan, day, wp)["id"]
        res = self.execute(plan, only=[eid], **kw)
        self.assertEqual(res["created"], 1)
        return res

    # ---------------------------------------------------------------------------------------------- the 8.5 h cap
    def test_the_cap_counts_every_page_of_the_hours_already_logged_in_openproject(self):
        d, fake, dates = self.d, self.fake, self.dates
        mon, tue = dates.mon, dates.tue
        for _ in range(500):  # one full page of 500 (PAGE_SIZE_ENTRIES) on Monday ...
            fake.add_time_entry(mon, 1, WP_OTHER, activity=ACT_ENG)
        fake.add_time_entry(tue, 300, WP_OTHER, activity=ACT_ENG)  # ... and the 501st entry, on page 2, on Tuesday
        plan = self.preview(mon, tue)
        pages = [r["query"].get("offset") for r in fake.requests_to("GET", r"/time_entries$") if "spent_on" in r["query"].get("filters", "")]
        self.assertIn("2", pages, "the second page of time entries was requested")
        days = {x["date"]: x for x in plan["days"]}
        self.assertEqual((days[mon]["already_logged_minutes"], days[mon]["over_cap_by_minutes"]), (500, 500 + 270 - 510))
        self.assertEqual((days[tue]["already_logged_minutes"], days[tue]["over_cap_by_minutes"]), (300, 300 + 270 - 510),
                         "a figure computed from page 1 alone would say 0 here and let the push through")
        for e in plan["entries"]:
            self.assertIn("over_cap", e["error_codes"], e["id"])
            self.assertIn("cap", e["allowed_overrides"])
        self.assertEqual(plan["blocking_error_codes"], ["over_cap", "over_cap"])
        self.assertEqual(sorted(b[:10] for b in plan["blocking_errors"]), [mon, tue])
        # both Tuesday entries together are 60 minutes over: nothing is sent
        res = self.d.post("/api/push/execute", full_request(plan, only=["e3", "e4"]))
        body = d.err(res, 400, "validation_failed")
        self.assertEqual(sorted(e["code"] for e in body["error"]["details"]["errors"]), ["over_cap", "over_cap"])
        self.assertEqual(fake.posts, [])
        # the user drops the second entry: 300 + 210 is exactly 8h30, which the cap allows (the rule is "more than")
        out = self.execute(plan, only=["e3"])
        self.assertEqual((out["created"], fake.posts[0]["hours"], fake.posts[0]["spentOn"]), (1, "PT3H30M", tue))
        # the day is now full: the next preview refuses the 60 minutes, and the figure includes the entry the app made
        plan2 = self.preview(tue)
        self.assertEqual(next(x for x in plan2["days"] if x["date"] == tue)["already_logged_minutes"], 300 + 210)
        e = self.entry(plan2, tue, WP_B)
        self.assertEqual(e["error_codes"], ["over_cap"])
        self.assertEqual(next(x for x in plan2["days"] if x["date"] == tue)["over_cap_by_minutes"], 60)
        d.err(d.post("/api/push/execute", full_request(plan2)), 400, "validation_failed")
        self.assertEqual(len(fake.posts), 1)
        assert_no_secrets(self, d)

    def test_hours_from_the_app_itself_count_and_the_cap_boundary_is_exact(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        self.push_first_entry(mon)  # 3h30 on APEX-17 made by the app
        fake.add_time_entry(mon, 245, WP_OTHER, activity=ACT_ENG)  # 4h05 logged by hand somewhere else
        plan = self.preview(mon)
        pm = next(x for x in plan["days"] if x["date"] == mon)
        self.assertEqual((pm["already_logged_minutes"], pm["planned_minutes"], pm["over_cap_by_minutes"]), (210 + 245, 60, 5))
        e = self.entry(plan, mon, WP_B)
        self.assertEqual(e["error_codes"], ["over_cap"])
        self.assertIn("Over the daily cap of 8h 30m by 5m", e["errors"][0])
        # the edited minutes are validated again at execute: 56 is one over, 55 is exactly the cap
        err = d.err(d.post("/api/push/execute", full_request(plan, confirm_days=[mon], edits={e["id"]: {"minutes": 56}})), 400, "validation_failed")
        self.assertEqual([x["code"] for x in err["error"]["details"]["errors"]], ["over_cap"])
        self.assertEqual(len(fake.posts), 1)
        out = self.execute(plan, confirm_days=[mon], edits={e["id"]: {"minutes": 55}})
        self.assertEqual((out["created"], fake.posts[-1]["hours"]), (1, "PT55M"))
        self.assertEqual(sum(x["minutes"] for x in self.ledger() if x["status"] == "created"), 210 + 55)
        # a day with 8h30 in OpenProject cannot take one more quantum, however it is edited
        plan2 = self.preview(mon)
        for e2 in plan2["entries"]:
            self.assertIn("over_cap", e2["error_codes"])

    def test_the_cap_override_is_per_entry_audited_and_never_written_to_the_settings(self):
        d, fake, tue = self.d, self.fake, self.dates.tue
        fake.add_time_entry(tue, 480, WP_OTHER, activity=ACT_ENG)
        plan = self.preview(tue)
        e1 = self.entry(plan, tue, WP_A)
        self.assertEqual(e1["error_codes"], ["over_cap"])
        # an override that the preview does not offer is refused outright
        d.err(d.post("/api/push/execute", full_request(plan, only=[e1["id"]], edits={e1["id"]: {"overrides": ["weekend"]}})), 400, "override_not_allowed")
        d.err(d.post("/api/push/execute", full_request(plan, only=[e1["id"]], edits={e1["id"]: {"overrides": ["bogus"]}})), 400, "bad_request")
        self.assertEqual(fake.posts, [])
        res = self.execute(plan, only=[e1["id"]], edits={e1["id"]: {"overrides": ["cap"]}})
        self.assertEqual((res["created"], len(fake.posts)), (1, 1))
        rows = audit_rows(d)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["wp_id"], rows[0]["spent_on"], rows[0]["minutes"], json.loads(rows[0]["overrides_requested"]),
                          json.loads(rows[0]["overrides_used"])), (WP_A, tue, 210, ["cap"], ["cap"]))
        self.assertEqual(rows[0]["push_id"], self.ledger()[0]["id"])
        settings = d.ok(d.get("/api/settings"))
        self.assertEqual(settings["push"]["max_hours_per_day"], 8.5)
        self.assertFalse(settings["push"]["allow_weekends"])
        cfg_file = json.loads((d.cfg_dir / "config.json").read_text())
        self.assertNotIn("max_hours_per_day", cfg_file.get("push", {}))

    def test_time_logged_by_someone_else_after_the_preview_makes_the_plan_stale_only_when_it_matters(self):
        d, fake, tue = self.d, self.fake, self.dates.tue
        plan = self.preview(tue)  # 270 minutes planned, nothing logged
        fake.add_time_entry(tue, 10, WP_OTHER, activity=ACT_ENG)  # 10 + 270 is still under the cap: the plan stands
        out = self.execute(plan, only=["e1"])
        self.assertEqual(out["created"], 1)
        plan2 = self.preview(self.dates.wed)
        fake.add_time_entry(self.dates.wed, 250, WP_OTHER, activity=ACT_ENG)  # 250 + 270 is 10 over: the premise of the preview changed
        err = d.err(d.post("/api/push/execute", full_request(plan2)), 409, "plan_stale")
        self.assertEqual([(r["code"], r["entry_id"]) for r in err["error"]["details"]["stale_reasons"]],
                         [("day_total_changed", "e1"), ("day_total_changed", "e2")])
        self.assertEqual(len(fake.posts), 1)
        plan3 = self.preview(self.dates.wed)
        self.assertEqual(next(x for x in plan3["days"] if x["date"] == self.dates.wed)["over_cap_by_minutes"], 10)

    def test_the_day_total_is_fetched_again_before_every_post(self):
        d, fake, tue = self.d, self.fake, self.dates.tue
        self.push_first_entry(self.dates.mon)
        plan = self.preview(tue)
        self.assertEqual([e["minutes"] for e in plan["entries"]], [210, 60])
        real_post, calls = fake._post, []

        def post_then_someone_logs_time(h, path, body):
            out = real_post(h, path, body)
            calls.append(path)
            if len(calls) == 1:
                fake.add_time_entry(tue, 260, WP_OTHER, activity=ACT_ENG)  # a colleague's tool, between our two requests
            return out

        fake._post = post_then_someone_logs_time
        res = self.execute(plan)
        self.assertEqual([r["status"] for r in res["results"]], ["created", "skipped"])
        self.assertIn("daily cap", res["results"][1]["error"])
        self.assertIn("7h 50m already logged", res["results"][1]["error"])
        self.assertEqual(len(fake.posts), 2, "Monday's entry and Tuesday's first one; the second Tuesday entry never left")
        self.assertEqual([p["status"] for p in self.ledger()], ["created", "created"])

    # ---------------------------------------------------------------------------------------------- weekends, holidays, leave
    def test_weekends_need_an_explicit_per_entry_override_that_is_audited(self):
        d, fake, sat = self.d, self.fake, self.dates.sat
        plan = self.preview(sat)
        self.assertEqual([(e["date"], e["wp"]["id"], e["minutes"], e["include"]) for e in plan["entries"]], [(sat, WP_A, 60, False)])
        e = plan["entries"][0]
        self.assertEqual((e["error_codes"], e["allowed_overrides"]), (["weekend"], ["cap", "weekend"]))
        ps = plan["days"][0]
        self.assertEqual((ps["is_weekend"], ps["flagged"]), (True, False))
        self.assertEqual((plan["unplanned"]["weekend_s"], plan["totals"]), (3600, {"entries": 0, "minutes": 0}))
        self.assertEqual(e["errors"], ["Weekend day: logging time on weekends is blocked"])
        # ticking the entry without the override is refused
        d.err(d.post("/api/push/execute", full_request(plan, only=["e1"])), 400, "validation_failed")
        self.assertEqual(fake.posts, [])
        out = self.execute(plan, only=["e1"], edits={"e1": {"overrides": ["weekend"]}})
        self.assertEqual((out["created"], fake.posts[0]["spentOn"], fake.posts[0]["hours"]), (1, sat, "PT1H"))
        row = audit_rows(d)[0]
        self.assertEqual((json.loads(row["overrides_requested"]), json.loads(row["overrides_used"]), row["spent_on"]), (["weekend"], ["weekend"], sat))
        self.assertFalse(d.ok(d.get("/api/settings"))["push"]["allow_weekends"], "an override is never persisted")
        # the time was consumed by the push, so there is nothing left to offer for that Saturday
        again = self.preview(sat)
        self.assertEqual((again["entries"], again["unplanned"]["weekend_s"]), ([], 0))

    def test_holidays_leave_and_short_days_need_the_day_to_be_confirmed(self):
        d, fake, dates = self.d, self.fake, self.dates
        fake.holidays[dates.wed] = "Local festival"
        fake.leave.append((dates.thu, dates.thu, "Annual leave"))
        # a Friday with only half an hour of work (a manual block, no other data)
        d.ok(d.post("/api/blocks", {"start": world.at(dates.quiet_fri, 10, 0), "end": world.at(dates.quiet_fri, 10, 30), "title": "Short task",
                                    "wp": {"id": WP_B}}), 201)
        plan = self.preview(dates.quiet_fri, dates.thu)
        days = {x["date"]: x for x in plan["days"]}
        self.assertEqual((days[dates.wed]["flagged"], days[dates.wed]["flag_reason"]), (True, "Looks like a holiday: Local festival"))
        self.assertEqual((days[dates.thu]["flagged"], days[dates.thu]["flag_reason"]), (True, "Looks like leave: you have time off registered for this day"))
        self.assertEqual((days[dates.quiet_fri]["flagged"], days[dates.quiet_fri]["flag_reason"]), (True, "Only 30 min tracked on a weekday"))
        for normal in (dates.mon, dates.tue):
            self.assertFalse(days[normal]["flagged"], normal)
        # without confirm_days nothing is sent; naming a different day does not help either
        e_fri = self.entry(plan, dates.quiet_fri, WP_B)
        err = d.err(d.post("/api/push/execute", full_request(plan, only=[e_fri["id"]])), 400, "validation_failed")
        self.assertEqual([x["code"] for x in err["error"]["details"]["errors"]], ["day_unconfirmed"])
        d.err(d.post("/api/push/execute", full_request(plan, only=[e_fri["id"]], confirm_days=[dates.thu])), 400, "validation_failed")
        self.assertEqual(fake.posts, [])
        # a malformed confirm_days is a bad request, not a silent confirmation
        for bad in ("2026-01-01", [5], {"a": 1}):
            d.err(d.post("/api/push/execute", full_request(plan, only=[e_fri["id"]], confirm_days=bad)), 400, "bad_request")
        out = self.execute(plan, only=[e_fri["id"]], confirm_days=[dates.quiet_fri])
        self.assertEqual((out["created"], fake.posts[0]["hours"], fake.posts[0]["spentOn"]), (1, "PT30M", dates.quiet_fri))
        self.assertEqual(audit_rows(d)[0]["day_confirmed"], 1)
        # the holiday and the leave day each need their own confirmation (each is a separate plan: one entry per push is enough here)
        plan2 = self.preview(dates.wed, dates.thu)
        both = [e["id"] for e in plan2["entries"] if e["date"] == dates.wed]
        res = d.post("/api/push/execute", full_request(plan2, only=both, confirm_days=[dates.thu]))
        d.err(res, 400, "validation_failed")
        res2 = self.execute(plan2, only=both, confirm_days=[dates.wed])
        self.assertEqual((res2["created"], res2["failed"]), (len(both), 0))
        self.assertEqual({p["spentOn"] for p in fake.posts[1:]}, {dates.wed})

    # ---------------------------------------------------------------------------------------------- scope and permission
    def test_out_of_scope_is_blocked_and_the_per_entry_override_is_audited_but_can_log_time_false_is_final(self):
        d, fake, dates = self.d, self.fake, self.dates
        thu0, fri0 = timeutil.add_days(dates.quiet_fri, -1), dates.quiet_fri
        for day, wp in ((thu0, WP_NOLOG), (fri0, WP_OUT)):
            d.ok(d.post("/api/blocks", {"start": world.at(day, 9, 0), "end": world.at(day, 12, 0), "title": "Work", "wp": {"id": wp}}), 201)
        plan = self.preview(thu0, fri0)
        nolog, out_of_scope = self.entry(plan, thu0, WP_NOLOG), self.entry(plan, fri0, WP_OUT)
        self.assertEqual((nolog["wp"]["in_scope"], nolog["wp"]["can_log_time"]), (True, False))
        self.assertEqual((out_of_scope["wp"]["in_scope"], out_of_scope["error_codes"]), (False, ["out_of_scope"]))
        self.assertIn("cannot_log_time", nolog["error_codes"])
        self.assertNotIn("scope", nolog["allowed_overrides"])
        self.assertIn("scope", out_of_scope["allowed_overrides"])
        # no override can fix the missing permission; naming one is refused outright
        d.err(d.post("/api/push/execute", full_request(plan, only=[nolog["id"]], confirm_days=[thu0, fri0],
                                                       edits={nolog["id"]: {"overrides": ["scope"]}})), 400, "override_not_allowed")
        for ov in ([], ["cap"]):
            err = d.err(d.post("/api/push/execute", full_request(plan, only=[nolog["id"]], confirm_days=[thu0, fri0],
                                                                 edits={nolog["id"]: {"overrides": ov}})), 400, "validation_failed")
            self.assertIn("cannot_log_time", [x["code"] for x in err["error"]["details"]["errors"]])
        # the out-of-scope one: blocked without the override ...
        err = d.err(d.post("/api/push/execute", full_request(plan, only=[out_of_scope["id"]], confirm_days=[thu0, fri0])), 400, "validation_failed")
        self.assertEqual([x["code"] for x in err["error"]["details"]["errors"]], ["out_of_scope"])
        self.assertEqual(fake.posts, [])
        # ... and sent with it, for that entry only
        res = self.execute(plan, only=[out_of_scope["id"]], confirm_days=[thu0, fri0], edits={out_of_scope["id"]: {"overrides": ["scope"]}})
        self.assertEqual((res["created"], fake.posts[0]["_links"]["entity"]["href"]), (1, f"/api/v3/work_packages/{WP_OUT}"))
        row = audit_rows(d)[0]
        self.assertEqual((row["wp_id"], json.loads(row["overrides_requested"]), json.loads(row["overrides_used"]), row["day_confirmed"]),
                         (WP_OUT, ["scope"], ["scope"], 1))
        self.assertEqual(d.ok(d.get("/api/settings"))["openproject"]["allowed_project_ids"], [100, 200, 300], "the scope itself is untouched")
        # the override is never written to the settings: config.json still holds the scope the test configured
        self.assertEqual(json.loads((d.cfg_dir / "config.json").read_text())["openproject"]["allowed_project_ids"], [100, 200, 300])
        # the next preview offers the override again: nothing was remembered
        plan2 = self.preview(thu0, fri0)
        self.assertEqual([(e["date"], e["error_codes"][0]) for e in plan2["entries"]], [(thu0, "cannot_log_time")])  # Friday's time was pushed

    def test_a_work_package_that_leaves_the_scope_after_the_preview_makes_the_plan_stale(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        plan = self.preview(mon)
        self.assertEqual(self.entry(plan, mon, WP_B)["error_codes"], [])
        fake.work_packages[WP_B]["project"] = 700  # moved to the other department while the plan was on screen
        fake.work_packages[WP_B]["updatedAt"] += 1
        err = d.err(d.post("/api/push/execute", full_request(plan, only=["e2"], confirm_days=[mon])), 409, "plan_stale")
        self.assertEqual([r["code"] for r in err["error"]["details"]["stale_reasons"]], ["wp_changed"])
        self.assertEqual(fake.posts, [])
        fresh = self.preview(mon)
        self.assertEqual(self.entry(fresh, mon, WP_B)["error_codes"], ["out_of_scope"])

    # ---------------------------------------------------------------------------------------------- fail closed
    def test_when_openproject_cannot_say_how_much_is_logged_nothing_is_sent_and_no_override_helps(self):
        d, fake, tue = self.d, self.fake, self.dates.tue
        plan = self.preview(tue)
        self.assertFalse(plan["days"][0]["ledger_fetch_failed"])
        down(fake)
        e1 = plan["entries"][0]["id"]
        err = d.err(d.post("/api/push/execute", full_request(plan, only=[e1], edits={e1: {"overrides": ["cap"]}})), 400, "validation_failed")
        self.assertEqual([x["code"] for x in err["error"]["details"]["errors"]], ["cannot_verify_hours"])
        self.assertEqual(fake.posts, [])
        # a preview made in the same state says so and offers no cap override
        broken = self.preview(tue)
        self.assertTrue(broken["days"][0]["ledger_fetch_failed"])
        for e in broken["entries"]:
            self.assertEqual(e["error_codes"], ["cannot_verify_hours"])
            self.assertNotIn("cap", e["allowed_overrides"])
        self.assertTrue(broken["blocking_errors"])
        d.err(d.post("/api/push/execute", full_request(broken, only=["e1"])), 400, "validation_failed")
        self.assertEqual((fake.posts, self.ledger()), ([], []))
        fake.clear_injections()
        res = self.execute(self.preview(tue), only=["e1"])
        self.assertEqual((res["created"], len(fake.posts)), (1, 1), "after the outage the same user flow works again")

    def test_partial_pages_are_never_trusted_to_compute_the_cap(self):
        d, fake, tue = self.d, self.fake, self.dates.tue
        fake.add_time_entry(tue, 400, WP_OTHER, activity=ACT_ENG)
        real = fake._time_entries
        modes = {"mode": "short"}

        def partial(q):
            out = real(q)
            if "spent_on" in q.get("filters", ""):
                if modes["mode"] == "short":  # promises two entries, delivers none
                    out["total"] = out["total"] + 1
                elif modes["mode"] == "empty":  # the page is silently empty
                    out["_embedded"]["elements"], out["count"] = [], 0
                else:  # a second page that disagrees about the total
                    out["total"] = out["total"] + (1 if q.get("offset") == "2" else 0)
            return out

        fake._time_entries = partial
        for mode in ("short", "empty"):
            modes["mode"] = mode
            plan = self.preview(tue)
            self.assertTrue(plan["days"][0]["ledger_fetch_failed"], mode)
            self.assertTrue(all("cannot_verify_hours" in e["error_codes"] and "cap" not in e["allowed_overrides"] for e in plan["entries"]), mode)
            d.err(d.post("/api/push/execute", full_request(plan, only=["e1"])), 400, "validation_failed")
            d.err(d.post("/api/push/execute", full_request(plan, only=["e1"], edits={"e1": {"overrides": ["cap"]}})), 400, "override_not_allowed")
        self.assertEqual(fake.posts, [])
        fake._time_entries = real
        plan = self.preview(tue)
        self.assertFalse(plan["days"][0]["ledger_fetch_failed"])
        self.assertEqual(plan["days"][0]["already_logged_minutes"], 400)

    def test_openproject_going_down_between_the_preview_and_the_post_sends_nothing_more(self):
        d, fake, tue = self.d, self.fake, self.dates.tue
        self.push_first_entry(self.dates.mon)
        plan = self.preview(tue)
        real_post, calls = fake._post, []

        def die_after_first(h, path, body):
            out = real_post(h, path, body)
            calls.append(1)
            if len(calls) == 1:
                down(fake)
            return out

        fake._post = die_after_first
        res = self.execute(plan)
        self.assertEqual([r["status"] for r in res["results"]], ["created", "skipped"])
        self.assertIn("cannot verify hours", res["results"][1]["error"])
        self.assertEqual(len(fake.posts), 2)

    def test_an_unreachable_openproject_makes_the_preview_fail_cleanly_without_touching_the_ledger(self):
        d, fake, tue = self.d, self.fake, self.dates.tue
        fake.inject("drop", times=None)
        d.err(d.post("/api/push/preview", {"from": tue, "to": tue}), 502, "op_unreachable")
        self.assertEqual(self.ledger(), [])
        self.assertEqual(fake.posts, [])
        fake.clear_injections()
        self.assertEqual(self.preview(tue)["totals"]["entries"], 2)
        assert_no_secrets(self, d)


# ===================================================================================================== comment policy


class CommentPolicyTest(PushCase):
    """SPEC 8.11: only an allowlist of facts ever reaches the comment of a time entry; Spanish text needs an acknowledgement."""

    FORBIDDEN = ("Ana Torres", "Luis Navarro", "Weekly review", "stand-up", "Daily", "/home", "robin", "main.c", "Private", "private", "Idle", "Locked",
                 "bitwarden", "pull", "issues", "https", "?", "=")

    def everything_to(self, wp: int) -> None:
        mon = self.dates.mon
        for clause in ({"app": "chrome"}, {"app": "teams"}, {"app": "terminal"}, {"app": "private"},
                       {"app": "meeting", "meeting_app": "teams", "meeting": "Weekly review"}):
            self.assign([clause], wp, applies_from=mon, activity_id=ACT_ENG)

    def test_detail_levels_and_the_allowlist_of_facts(self):
        d, mon = self.d, self.dates.mon
        self.everything_to(WP_B)
        by = {}
        for detail in ("none", "apps", "contexts"):
            plan = self.preview(mon, comment_detail=detail)
            by[detail] = {e["wp"]["id"]: e["comment"] for e in plan["entries"]}
            self.assertEqual(plan["settings"]["comment_detail"], detail)
        self.assertEqual(by["none"], {WP_A: "", WP_B: ""})
        # apps: names of applications only, most time first; the meeting appears as the literal "Meeting (Teams)"
        self.assertEqual(by["apps"][WP_A], "VS Code, Chrome")
        self.assertEqual(by["contexts"][WP_A], "VS Code: atlas; Chrome: github.com")
        b_apps = [x.strip() for x in by["apps"][WP_B].split(",")]
        self.assertEqual(sorted(b_apps), sorted(["VS Code", "Chrome", "Terminal", "Teams", "Meeting (Teams)"]))
        self.assertEqual(len(b_apps), len(set(b_apps)))
        # contexts: the project and at most three domains per browser, never a chat, a path, a title or a person
        b = by["contexts"][WP_B]
        self.assertEqual(b.split("; ")[0], "Meeting (Teams)", "the hour-long meeting is the biggest item")
        self.assertIn("VS Code: harbor", b)
        self.assertRegex(b, r"Chrome: [a-z0-9.-]+(, [a-z0-9.-]+){0,2}(;|$)")
        self.assertIn("Meeting (Teams)", b)
        for text in (*by["apps"].values(), *by["contexts"].values()):
            for bad in self.FORBIDDEN:
                self.assertNotIn(bad, text, f"{bad!r} must never be sent to OpenProject")
            self.assertLessEqual(len(text), 255)
        # every rendered comment is made only of allowlisted words
        allowed = r"(VS Code|Chrome|Terminal|Teams|Meeting \(Teams\)|atlas|harbor|[a-z0-9.-]+\.[a-z]+)"
        for text in by["contexts"].values():
            for part in re.split(r"[;,]\s*", text):
                self.assertRegex(part.split(": ")[-1], "^" + allowed + "$", part)
        # an unknown detail level is rejected, not defaulted
        d.err(d.post("/api/push/preview", {"from": mon, "to": mon, "comment_detail": "everything"}), 400, "bad_request")
        # a setting changes the default, a preview parameter overrides it for that plan only
        d.ok(d.put("/api/settings", {"push": {"comment_detail": "contexts"}}))
        self.assertEqual(self.preview(mon)["entries"][0]["comment"], "VS Code: atlas; Chrome: github.com")
        self.assertEqual(self.preview(mon, comment_detail="none")["entries"][0]["comment"], "")

    def test_an_empty_comment_is_sent_as_empty_and_edits_are_normalised(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        plan = self.preview(mon, comment_detail="none")
        res = self.execute(plan, only=["e1"])
        self.assertEqual(res["created"], 1)
        self.assertEqual(fake.posts[0]["comment"], {"format": "plain", "raw": ""})
        plan2 = self.preview(mon)
        e = self.entry(plan2, mon, WP_B)
        messy = "Fixed\nthe\treconnect \x07 bug ‮ now" + " x" * 200
        self.execute(plan2, only=[e["id"]], confirm_days=[mon], edits={e["id"]: {"comment": messy, "minutes": 60}})
        raw = fake.posts[1]["comment"]["raw"]
        self.assertTrue(raw.startswith("Fixed the reconnect bug now x x"), raw)
        self.assertLessEqual(len(raw), 255)
        self.assertGreaterEqual(len(raw), 250)
        self.assertTrue(raw.endswith("…"))
        self.assertNotRegex(raw, r"[\x00-\x1f‮]")
        self.assertEqual(next(p for p in self.ledger() if p["wp_id"] == WP_B)["comment"], raw, "the ledger keeps what was really sent")

    def test_text_that_looks_spanish_needs_an_acknowledgement_the_generated_comment_never_does(self):
        d, fake, mon = self.d, self.fake, self.dates.mon
        self.assign([HARBOR], WP_B, applies_from=mon, activity_id=ACT_ENG, comment="Revision de la tarea con el equipo")
        plan = self.preview(mon)
        e_b, e_a = self.entry(plan, mon, WP_B), self.entry(plan, mon, WP_A)
        self.assertEqual((e_b["comment"], e_b["comment_origin"]), ("Revision de la tarea con el equipo", "rule"))
        self.assertEqual(e_a["comment_origin"], "generated")
        err = d.err(d.post("/api/push/execute", full_request(plan, only=[e_b["id"]], confirm_days=[mon])), 400, "validation_failed")
        self.assertEqual([x["code"] for x in err["error"]["details"]["errors"]], ["language_ack"])
        # a typed comment is checked the same way: one non-ASCII letter is enough
        err = d.err(d.post("/api/push/execute", full_request(plan, only=[e_a["id"]], edits={e_a["id"]: {"comment": "Implemented the cola de mensajes ñ"}})), 400,
                    "validation_failed")
        self.assertEqual([x["code"] for x in err["error"]["details"]["errors"]], ["language_ack"])
        # ack_language must be a real boolean
        d.err(d.post("/api/push/execute", full_request(plan, only=[e_a["id"]], edits={e_a["id"]: {"ack_language": "true"}})), 400, "bad_request")
        self.assertEqual(fake.posts, [])
        # acknowledged: sent as written, and the audit table says it was acknowledged
        self.execute(plan, only=[e_b["id"]], confirm_days=[mon], edits={e_b["id"]: {"ack_language": True}})
        self.assertEqual(fake.posts[0]["comment"]["raw"], "Revision de la tarea con el equipo")
        row = audit_rows(d)[0]
        self.assertEqual((row["ack_language"], row["comment_edited"]), (1, 0))
        # an English edit of a rule comment needs nothing
        plan2 = self.preview(self.dates.tue)
        e = self.entry(plan2, self.dates.tue, WP_B)
        self.execute(plan2, only=[e["id"]], edits={e["id"]: {"comment": "Reviewed the reconnect handling"}})
        self.assertEqual(fake.posts[1]["comment"]["raw"], "Reviewed the reconnect handling")
        self.assertEqual(audit_rows(d)[1]["comment_edited"], 1)


# ===================================================================================================== settings safety


class SettingsSafetyTest(unittest.TestCase):
    """PUT /api/settings and /api/op/test: company rules cannot be relaxed by accident, the API key only ever goes one way."""

    def setUp(self) -> None:
        self.fake = make_fake(self)
        # the synthetic production host is trusted (as `kiply config trust-host` leaves it), so the hostile variants of
        # it below are refused for their shape, not merely for an unknown host
        self.d = Daemon(self, fake_op=self.fake, config={"openproject": {"trusted_hosts": ["openproject.acme.example"]}}).start()
        self.base = self.fake.base_url

    def put(self, body, status: int = 200):
        resp = self.d.put("/api/settings", body)
        return self.d.ok(resp, status) if status == 200 else self.d.err(resp, status, "bad_settings")

    def current(self) -> dict:
        return self.d.ok(self.d.get("/api/settings"))

    def config_file(self) -> dict:
        return json.loads((self.d.cfg_dir / "config.json").read_text())

    def test_relaxing_a_company_rule_needs_confirm_safety_change_to_be_exactly_true(self):
        d = self.d
        before = self.current()
        relaxations = [{"push": {"allow_weekends": True}}, {"push": {"max_hours_per_day": 9}},
                       {"openproject": {"allowed_project_ids": [100]}}, {"openproject": {"allowed_project_ids": [100, 200, 300, 700]}}]
        for patch in relaxations:
            for confirm in (None, False, "true", 1, "yes", [True], {"a": 1}):
                body = dict(patch)
                if confirm is not None:
                    body["confirm_safety_change"] = confirm
                err = self.put(body, 400)
                self.assertIn("confirm_safety_change", err["error"]["message"], (patch, confirm))
        self.assertEqual(self.current(), before, "a refused patch changes nothing")
        # with a real true each of them goes through, and only what was asked changes
        self.put({"push": {"allow_weekends": True}, "confirm_safety_change": True})
        self.assertTrue(self.current()["push"]["allow_weekends"])
        self.assertTrue(self.config_file()["push"]["allow_weekends"])
        self.assertNotIn("confirm_safety_change", json.dumps(self.config_file()), "the confirmation itself is never stored")
        self.put({"push": {"allow_weekends": False}})  # tightening needs no confirmation
        self.assertFalse(self.current()["push"]["allow_weekends"])
        # the cap: lowering, and moving up to the company value, are free; going above it is not
        self.put({"push": {"max_hours_per_day": 7}})
        self.put({"push": {"max_hours_per_day": 8.5}})
        self.put({"push": {"max_hours_per_day": 9}}, 400)
        self.put({"push": {"max_hours_per_day": 9}, "confirm_safety_change": True})
        self.assertEqual(self.current()["push"]["max_hours_per_day"], 9)
        self.put({"push": {"max_hours_per_day": 9.5}}, 400)
        self.put({"push": {"max_hours_per_day": 8.5}})
        # the scope: a reordering of the same ids is not a change; a different set is
        self.put({"openproject": {"allowed_project_ids": [300, 100, 200]}})
        self.put({"openproject": {"allowed_project_ids": [100]}, "confirm_safety_change": True})
        self.assertEqual(self.current()["openproject"]["allowed_project_ids"], [100])
        self.put({"openproject": {"allowed_project_ids": [100, 200, 300]}, "confirm_safety_change": True})

    def test_what_cannot_be_patched_and_invalid_values_leave_the_settings_untouched(self):
        d = self.d
        before = self.current()
        bad = [{"server": {"port": 9999}}, {"openproject": {"trusted_hosts": ["evil.example"]}}, {"integrations": {"chrome_extension_dir": "/tmp/x"}},
               {"push": {"nope": 1}}, {"nope": {"a": 1}}, {"push": {"allow_weekends": "yes"}}, {"push": {"max_hours_per_day": -1}},
               {"push": {"max_hours_per_day": True}}, {"push": {"round_mode": "sideways"}}, {"push": {"comment_detail": "everything"}},
               {"tracking": {"idle_threshold_s": True}}, {"tracking": {"idle_threshold_s": 0}}, {"tracking": {"ignore_apps": "bitwarden"}},
               {"openproject": {"allowed_project_ids": []}}, {"openproject": {"allowed_project_ids": ["100"]}},
               {"ui": {"theme": "dark"}, "server": {"port": 1}}]  # the last one carries a valid leaf next to an invalid one
        for body in bad:
            self.put(body, 400)
        self.assertEqual(self.current(), before)
        self.assertEqual(d.put("/api/settings", [1]).status, 400)
        self.assertEqual(d.put("/api/settings", {}).status, 200, "an empty patch is a no-op")
        self.assertEqual(self.current(), before)
        self.assertEqual(self.current()["ui"]["theme"], "auto")

    def test_the_base_url_must_be_a_trusted_host_and_a_new_origin_forgets_the_key(self):
        d, fake = self.d, self.fake
        for url in ("https://evil.example", "http://evil.example", "https://openproject.acme.example.evil.example", "ftp://127.0.0.1",
                    "https://user:pw@openproject.acme.example", "https://openproject.acme.example/?a=1", "https://openproject.acme.example/#x",
                    "http://openproject.acme.example", "https://évil.example", ""):
            self.put({"openproject": {"base_url": url}}, 400)
        self.assertEqual(self.current()["openproject"]["base_url"], self.base)
        self.assertTrue(self.current()["openproject"]["api_key_set"])
        port = fake.port
        # the same origin (a trailing slash) keeps the key ...
        self.put({"openproject": {"base_url": self.base + "/"}})
        self.assertTrue(self.current()["openproject"]["api_key_set"])
        # ... another origin (even a trusted one) drops it: the key was issued by the old server
        out = self.put({"openproject": {"base_url": f"http://localhost:{port}"}})
        self.assertFalse(out["openproject"]["api_key_set"])
        self.assertIsNone(out["openproject"]["api_key_source"])
        secrets_file = json.loads((d.cfg_dir / "secrets.json").read_text())
        self.assertNotIn("openproject_api_key", secrets_file)
        self.assertEqual(self.current()["openproject"]["base_url"], f"http://localhost:{port}")
        # with a new key in the same patch the key is kept
        out = self.put({"openproject": {"base_url": self.base, "api_key": fake.api_key}})
        self.assertTrue(out["openproject"]["api_key_set"])
        self.assertEqual(json.loads((d.cfg_dir / "secrets.json").read_text())["openproject_api_key"], fake.api_key)
        res = d.ok(d.post("/api/op/test", {}))
        self.assertEqual(res["ok"], True)

    def test_the_api_key_is_write_only_private_and_validated(self):
        d, fake = self.d, self.fake
        new_key = "wo-key-0123456789abcdef-NEVER-ECHO"
        out = self.put({"openproject": {"api_key": new_key}})
        self.assertTrue(out["openproject"]["api_key_set"])
        self.assertNotIn("api_key", out["openproject"])
        self.assertNotIn(new_key, json.dumps(out) + json.dumps(self.current()))
        sec = d.cfg_dir / "secrets.json"
        self.assertEqual(oct(sec.stat().st_mode & 0o777), "0o600")
        self.assertEqual(json.loads(sec.read_text())["openproject_api_key"], new_key)
        self.assertNotIn(new_key, (d.cfg_dir / "config.json").read_text())
        for p in d.cfg_dir.iterdir():
            if p.name != "secrets.json":
                self.assertNotIn(new_key.encode(), p.read_bytes(), p.name)
        # the saved key is wrong for the fake: the connection test says so, without echoing anything
        res = d.ok(d.post("/api/op/test", {}))
        self.assertEqual((res["ok"], res.get("code")), (False, "auth"))
        self.assertNotIn(new_key, json.dumps(res))
        # the flags the UI sends back with the settings are ignored, never stored as a key
        self.put({"openproject": {"api_key_set": False, "api_key_source": "x", "request_timeout_s": 15}})
        self.assertTrue(self.current()["openproject"]["api_key_set"])
        self.assertNotIn("api_key_set", self.config_file().get("openproject", {}))
        # format: printable ASCII without spaces, 1-256 characters, text
        for bad in ("two words", "x" * 257, "tab\tkey", "ñandu", 5, None, ["k"]):
            body = {"openproject": {"api_key": bad}}
            self.put(body, 400)
        self.assertEqual(json.loads(sec.read_text())["openproject_api_key"], new_key)
        # an empty string clears it; an absent key leaves it alone
        self.put({"openproject": {"api_key": fake.api_key}})
        out = self.put({"ui": {"theme": "dark"}})
        self.assertTrue(out["openproject"]["api_key_set"])
        out = self.put({"openproject": {"api_key": ""}})
        self.assertFalse(out["openproject"]["api_key_set"])
        self.assertNotIn("openproject_api_key", json.loads(sec.read_text()))
        res = d.ok(d.post("/api/op/test", {}))
        self.assertEqual((res["ok"], res["code"]), (False, "not_configured"))
        self.put({"openproject": {"api_key": fake.api_key}})
        self.assertTrue(d.ok(d.post("/api/op/test", {}))["ok"])
        logs = d.stderr() + d.stdout()
        self.assertNotIn(new_key, logs)
        assert_no_secrets(self, d)
        self.assertEqual(d.ok(d.get("/api/status"))["setup"][3]["state"], "ok")

    def test_the_connection_test_never_sends_the_saved_key_to_another_address(self):
        import base64
        d, fake = self.d, self.fake
        other = "typed-in-the-form-key-777"

        def last_auth() -> str:
            return base64.b64decode(fake.requests[-1]["auth"].split()[1]).decode()

        # the start-up job learns the project identifiers and then asks who the key belongs to: let it finish, or its last
        # request (with the SAVED key) can land after the one under test and be mistaken for it
        self.assertTrue(wait_for(lambda: fake.requests_to("GET", r"/users/me"), 10), "the start-up job never finished")
        res = d.ok(d.post("/api/op/test", {"api_key": other}))
        self.assertEqual((res["ok"], res.get("code")), (False, "auth"))
        self.assertEqual(last_auth(), "apikey:" + other, "the typed key is the one that is tested")
        n = len(fake.requests)
        res = d.ok(d.post("/api/op/test", {"api_key": other, "base_url": "https://evil.example"}))
        self.assertEqual((res["ok"], res["code"]), (False, "untrusted_host"))
        self.assertIn("trusted", res["message"])
        res = d.ok(d.post("/api/op/test", {"api_key": other, "base_url": "https://user@openproject.acme.example"}))
        self.assertEqual((res["ok"], res["code"]), (False, "untrusted_host"))
        self.assertEqual(len(fake.requests), n, "nothing was sent anywhere for an unacceptable URL")
        d.err(d.post("/api/op/test", {"base_url": f"http://localhost:{fake.port}"}), 400, "bad_request")  # a URL needs its own key
        d.err(d.post("/api/op/test", {"api_key": other, "extra": 1}), 400, "bad_request")
        d.err(d.post("/api/op/test", {"api_key": 5}), 400, "bad_request")
        res = d.ok(d.post("/api/op/test", {"api_key": "two words"}))
        self.assertEqual((res["ok"], res["code"]), (False, "auth"))
        self.assertEqual(len(fake.requests), n)
        res = d.ok(d.post("/api/op/test", {"api_key": fake.api_key, "base_url": f"http://localhost:{fake.port}"}))
        self.assertTrue(res["ok"])
        self.assertEqual(last_auth(), "apikey:" + fake.api_key)
        # a throw-away test stores nothing
        self.assertEqual(self.current()["openproject"]["base_url"], self.base)
        self.assertEqual(json.loads((d.cfg_dir / "secrets.json").read_text())["openproject_api_key"], fake.api_key)
        self.assertNotIn(other, d.stderr() + d.stdout())


# ===================================================================================================== maintenance


class MaintenanceTest(PushCase):
    """Purge (dry run first) and scrub: they remove tracked data, never the ledger, the rules or the manual assignments."""

    def counts(self) -> dict[str, int]:
        tables = ("segments", "window_spans", "tab_spans", "meetings", "evidence", "pushed_intervals", "pushes", "rules", "manual_assignments",
                  "kiply_push_audit")
        return {t: self.d.query(f"SELECT COUNT(*) FROM {t}")[0][0] for t in tables}

    def test_purge_is_a_dry_run_until_confirmed_and_never_touches_the_ledger_the_rules_or_manual_assignments(self):
        d, dates = self.d, self.dates
        mon, tue = dates.mon, dates.tue
        self.push_one = self.preview(mon)
        self.execute(self.push_one, only=["e1"])  # a ledger row and its pushed intervals on Monday
        d.ok(d.post("/api/assign", {"action": "assign", "persist": False, "wp": {"id": WP_B},
                                    "ranges": [{"start": world.at(mon, 9, 0), "end": world.at(mon, 9, 10)}]}))
        before = self.counts()
        self.assertGreater(before["pushed_intervals"], 0)
        self.assertGreater(before["manual_assignments"], 0)
        monday_pushable = self.totals(mon)["pushable_s"]
        # validation: before is a past date, text, not today
        for bad in ({}, {"before": "x"}, {"before": dates.today}, {"before": timeutil.add_days(dates.today, 3)}, {"before": 5}):
            self.assertEqual(d.post("/api/maintenance/purge", bad).status, 400, bad)
        d.err(d.post("/api/maintenance/purge", {"before": tue, "confirm": "true"}), 400, "bad_request")
        # the dry run counts and does not delete: with or without an explicit false
        for body in ({"before": tue}, {"before": tue, "confirm": False}):
            dry = d.ok(d.post("/api/maintenance/purge", body))
            self.assertEqual((dry["dry_run"], dry["before"], dry["vacuumed"]), (True, tue, False))
            self.assertEqual(self.counts(), before)
        cut = timeutil.day_bounds(tue)[0]
        want_segments = d.query("SELECT COUNT(*) FROM segments WHERE end_ts <= ?", (cut,))[0][0]
        self.assertEqual(dry["counts"]["segments"], want_segments)
        self.assertEqual(dry["total"], sum(dry["counts"].values()))
        self.assertGreater(want_segments, 0)
        # what a purge would destroy: Monday's assigned-but-unpushed time, and the same for every other earlier day
        rows = d.ok(d.get(f"/api/days?from={timeutil.add_days(dates.dst, -1)}&to={mon}"))["days"]
        assert_close(self, dry["unpushed_assigned_s"], sum(r["pushable_s"] for r in rows), 0.01)
        assert_close(self, dry["unpushed_assigned_s"], monday_pushable, 0.01)
        # the real thing
        done = d.ok(d.post("/api/maintenance/purge", {"before": tue, "confirm": True}))
        self.assertEqual((done["dry_run"], done["counts"]["segments"], done["vacuumed"]), (False, want_segments, True))
        after = self.counts()
        for table in ("pushes", "rules", "manual_assignments", "kiply_push_audit"):
            self.assertEqual(after[table], before[table], table + " must survive a purge")
        self.assertEqual(after["pushed_intervals"], 0, "only the intervals of days that no longer exist go with them")
        self.assertEqual(d.query("SELECT COUNT(*) FROM segments WHERE end_ts <= ?", (cut,))[0][0], 0)
        self.assertEqual(d.query("SELECT COUNT(*) FROM segments WHERE start_ts >= ?", (cut,))[0][0], before["segments"] - done["counts"]["segments"]
                         - d.query("SELECT COUNT(*) FROM segments WHERE start_ts < ? AND end_ts > ?", (cut, cut))[0][0])
        self.assertEqual(self.day(mon)["slices"], [])
        self.assertEqual(self.ledger()[0]["spent_on"], mon)
        self.assertEqual(self.ledger()[0]["status"], "created")
        self.assertEqual(len(self.day(tue)["slices"]) > 0, True)
        # the next purge has nothing left to remove
        again = d.ok(d.post("/api/maintenance/purge", {"before": tue, "confirm": True}))
        self.assertEqual(again["total"], 0)
        self.assertEqual(d.query("PRAGMA integrity_check")[0][0], "ok")

    def push_first(self, day: str):
        plan = self.preview(day)
        return self.execute(plan, only=["e1"])

    def test_scrub_removes_the_text_everywhere_and_keeps_the_ledger(self):
        d, dates = self.d, self.dates
        mon = dates.mon
        self.push_first(mon)
        before = self.counts()
        probe = "Weekly review"
        self.assertGreater(d.query("SELECT COUNT(*) FROM meetings WHERE title = ?", (probe,))[0][0], 0)
        d.err(d.post("/api/maintenance/scrub", {"match": probe}), 400, "confirm_required")
        d.err(d.post("/api/maintenance/scrub", {"match": probe, "confirm": "true"}), 400, "confirm_required")
        for bad in ("", "a", " ", "x" * 201):
            self.assertEqual(d.post("/api/maintenance/scrub", {"match": bad, "confirm": True}).status, 400, bad)
        self.assertEqual(d.post("/api/maintenance/scrub", {"match": 5, "confirm": True}).status, 400)
        self.assertEqual(self.counts(), before, "nothing was scrubbed by the refused calls")
        time_keys = ("tracked_s", "active_s", "meeting_s", "billable_s", "idle_s", "locked_s")
        totals_before = {k: self.totals(mon)[k] for k in time_keys}
        res = d.ok(d.post("/api/maintenance/scrub", {"match": probe.upper(), "confirm": True}))
        self.assertGreater(res["neutralised"], 0)
        self.assertIs(res["wal_truncated"], True)
        self.assertNotIn(probe, json.dumps(res), "the matched text is not echoed")
        self.assertEqual(d.query("SELECT COUNT(*) FROM meetings WHERE title LIKE '%weekly review%'")[0][0], 0)
        after = self.counts()
        for table in ("pushes", "rules", "manual_assignments", "pushed_intervals", "kiply_push_audit"):
            self.assertEqual(after[table], before[table], table)
        # PRV-002: the text goes, the time stays (the Settings dialogs promise "time totals stay")
        self.assertEqual(after["meetings"], before["meetings"])
        self.assertEqual({k: self.totals(mon)[k] for k in time_keys}, totals_before)
        self.assertEqual(grep_files(sqlite_files(d.data_dir), [probe.encode(), probe.upper().encode()]), {}, "gone from the file and the WAL")
        self.assertNotIn(probe, json.dumps(self.day(mon)))


# ===================================================================================================== privacy audit


TEAMS_PWA = "ompifgpmddkgmclendfeacglnodjjndh"


class PrivacyAuditTest(unittest.TestCase):
    """SPEC section 5.1/12: what must never be stored is searched for in the raw bytes of the SQLite file, its WAL, the logs and
    every answer of the API: while the daemon runs, after SIGTERM and after a restart. A positive control proves the search works."""

    NEEDLES = ("bitwarden", "com.bitwarden.desktop", "SECRET-VAULT-77", "SECRET-QUERY-55", "SECRET-FRAG", "a@b.example", "SECRET-INCOGNITO-TITLE", "SECRET-SUBJECT-OUTLOOK",
               "AAMk-SECRET-OUTLOOK-ID", "SECRET-GOOGLE", "signin", "SECRET-TEAMS-RAW-99", "SECRET-CHROME-UNMATCHED", "SECRET-OUTLOOK-APP")
    CONTROLS = ("positive_control_marker.c", "PositiveControl PR title")

    def setUp(self) -> None:
        self.d = Daemon(self).start()

    def scene(self, t: float, n: int, title: str, wm: str, app_id: str | None = None, *, tabs: list[dict] | None = None, incognito: bool = False,
              wid: int = 1) -> float:
        """``n`` heartbeats, 5 s apart, of one focused window (plus the matching browser state); returns the next free ts."""
        for i in range(n):
            w = gwin(title, wid, wm, app_id)
            r = self.d.post("/api/ingest/window", wsample(t + 5 * i, title=title, focus=w, windows=[w]), token="ingest")
            self.assertEqual(r.status, 200, r.text)
            if tabs is not None:
                r = self.d.post("/api/ingest/browser", bsample(t + 5 * i + 0.1, tabs, incognito=incognito), token="ingest")
                self.assertEqual(r.status, 200, r.text)
        return t + 5 * n

    def drive(self) -> tuple[float, float]:
        t0 = time.time() - 450
        t = t0
        t = self.scene(t, 7, "positive_control_marker.c - atlas - atlas - Visual Studio Code", "code", "com.visualstudio.code")
        t = self.scene(t, 6, "Bitwarden - SECRET-VAULT-77 login", "bitwarden", "com.bitwarden.desktop", wid=2)
        pr_url = "https://github.com/AcmeLabs/atlas/pull/482?token=SECRET-QUERY-55&email=a@b.example#frag-SECRET-FRAG"
        pr_title = "PositiveControl PR title · Pull Request #482"
        t = self.scene(t, 6, pr_title + " - Google Chrome", "google-chrome", "google-chrome", tabs=[tab(pr_url, pr_title)], wid=3)
        t = self.scene(t, 6, "SECRET-INCOGNITO-TITLE - Google Chrome (Incognito)", "google-chrome", "google-chrome", tabs=[tab(None, None)], incognito=True, wid=4)
        ol_title = "SECRET-SUBJECT-OUTLOOK - Outlook"
        t = self.scene(t, 6, ol_title + " - Google Chrome", "google-chrome", "google-chrome",
                       tabs=[tab("https://outlook.office.com/mail/inbox/id/AAMk-SECRET-OUTLOOK-ID?x=1", ol_title)], wid=5)
        t = self.scene(t, 6, "Re: SECRET-SUBJECT-OUTLOOK-2 | Outlook", "outlook", None, wid=6)
        t = self.scene(t, 6, "Sign in SECRET-GOOGLE-TITLE - Google Chrome", "google-chrome", "google-chrome",
                       tabs=[tab("https://accounts.google.com/signin?SECRET-GOOGLE-Q=1", "Sign in SECRET-GOOGLE-TITLE")], wid=7)
        t = self.scene(t, 6, "Weird thing SECRET-TEAMS-RAW-99 - Microsoft Teams", f"crx_{TEAMS_PWA}", f"chrome-{TEAMS_PWA}-Default", wid=8)
        w = "SECRET-CHROME-UNMATCHED - Google Chrome"
        t = self.scene(t, 6, w, "google-chrome", "google-chrome", wid=9)  # a Chrome window the extension knows nothing about
        t = self.scene(t, 6, "SECRET-OUTLOOK-APP", "Microsoft-Outlook", "com.microsoft.outlook", wid=10)
        self.assertLess(t, time.time() + 4)
        return t0, t

    def hits(self) -> dict[str, list[str]]:
        d = self.d
        files = [p for p in sqlite_files(d.data_dir)] + [d.err_path, d.out_path]
        files += [p for p in d.cfg_dir.iterdir() if p.is_file()] + [p for p in d.data_dir.iterdir() if p.is_file()]
        return grep_files(sorted(set(files)), [n.encode() for n in self.NEEDLES + self.CONTROLS])

    def test_nothing_private_is_stored_logged_or_served_and_the_search_itself_works(self):
        d = self.d
        t0, t1 = self.drive()
        days = sorted({timeutil.local_day(t0), timeutil.local_day(t1)})
        # the views, over every day involved
        bodies = []
        for day in days:
            bodies.append(d.get(f"/api/day?date={day}").text)
            bodies.append(d.get(f"/api/activities?from={day}&to={day}").text)
        bodies += [d.get(f"/api/export?from={days[0]}&to={days[-1]}&format=csv").text, d.get(f"/api/export?from={days[0]}&to={days[-1]}&format=json").text,
                   d.get("/api/status").text, d.get("/api/open").text, d.get("/api/suggestions").text]
        blob = "\n".join(bodies) + "\n".join(resp.text for _m, p, resp in d.responses if not p.startswith("/api/diagnostics"))
        for needle in self.NEEDLES:
            self.assertNotIn(needle, blob, f"{needle} reached an API answer")
        for control in self.CONTROLS:  # the visible text of ordinary windows is stored: the search is able to find things
            self.assertIn(control, blob)
        found = self.hits()
        self.assertEqual({k for k in found if k in self.NEEDLES}, set(), f"private text on disk or in the logs: {found}")
        self.assertEqual({k for k in found if k in self.CONTROLS}, set(self.CONTROLS), "the positive controls must be found in the raw files")
        # what was recorded instead: private/redacted contexts with no title, no url
        rows = [dict(r) for r in d.query("SELECT * FROM segments")]
        by_ctx = {r["ctx_key"] for r in rows}
        self.assertIn("private", by_ctx)
        self.assertTrue(all(r["title"] is None for r in rows if r["ctx_key"] == "private"))
        self.assertTrue({"outlook|section=mail", "outlook|section=other"} <= by_ctx, by_ctx)  # Outlook is recorded as an app, never by subject
        for r in rows:
            if r["app"] in ("outlook", "private"):
                self.assertIsNone(r["title"], r["ctx_key"])
        for table in ("segments", "window_spans"):  # an ignored app is "Private, nothing else stored": not even which application it was
            private = [tuple(r) for r in d.query(f"SELECT wm_class, app_id, pid, title FROM {table} WHERE ctx_key = 'private'")]
            self.assertTrue(private, table)
            self.assertEqual(set(private), {(None, None, None, None)}, table)
        urls = [r[0] for r in d.query("SELECT url FROM tab_spans WHERE url IS NOT NULL")]
        self.assertTrue(urls)
        self.assertTrue(all("?" not in u and "#" not in u for u in urls), urls)
        titles = [r[0] for r in d.query("SELECT title FROM tab_spans WHERE title IS NOT NULL")]
        self.assertTrue(all("SECRET" not in t for t in titles))
        # the unclassified-title diagnostics are an in-memory ring: they may show a raw Teams title now but never persist it
        ring = d.ok(d.get("/api/diagnostics/titles"))["titles"]
        self.assertEqual(sorted(t["app"] for t in ring), ["outlook", "teams"])
        self.assertIn("SECRET-TEAMS-RAW-99", json.dumps(ring), "the tuning aid does show the raw title for now ...")
        # SIGTERM: a clean exit, the main file alone is current (checkpointed), and the same search is still clean
        code = d.stop()
        self.assertEqual(code, 0)
        self.assertIn("stopped", d.stderr())
        data_only = [d.data_dir / "kiply.db"]
        self.assertEqual(grep_files(data_only, [c.encode() for c in self.CONTROLS]).keys(), set(self.CONTROLS),
                         "after a graceful stop the main database file holds the data without the WAL")
        self.assertEqual({k for k in self.hits() if k in self.NEEDLES}, set())
        d.start()
        self.assertEqual({k for k in self.hits() if k in self.NEEDLES}, set())
        self.assertEqual(d.ok(d.get("/api/diagnostics/titles"))["titles"], [], "... but only in memory: a restart forgets it")
        assert_no_secrets(self, d)

    def test_a_redaction_added_later_can_scrub_what_was_already_stored(self):
        d = self.d
        t = time.time() - 120
        self.scene(t, 8, "Quarterly numbers SECRET-LATER-1 - Google Chrome", "google-chrome", "google-chrome",
                   tabs=[tab("https://example.org/finance/report", "Quarterly numbers SECRET-LATER-1")], wid=3)
        self.assertIn(b"SECRET-LATER-1", b"".join(p.read_bytes() for p in sqlite_files(d.data_dir) if p.exists()))
        d.ok(d.put("/api/settings", {"tracking": {"redact_title_globs": ["*SECRET-LATER-1*"]}}))
        before = d.query("SELECT COUNT(*) FROM tab_spans")[0][0]
        res = d.ok(d.post("/api/maintenance/scrub", {"match": "SECRET-LATER-1", "confirm": True}))
        self.assertGreater(res["deleted"], 0)
        self.assertLess(d.query("SELECT COUNT(*) FROM tab_spans")[0][0], before)
        self.assertEqual(grep_files(sqlite_files(d.data_dir), [b"SECRET-LATER-1"]), {})
        # and from now on that title is stored as Private
        self.scene(time.time() - 60, 6, "Quarterly numbers SECRET-LATER-1 - Google Chrome", "google-chrome", "google-chrome",
                   tabs=[tab("https://example.org/finance/report", "Quarterly numbers SECRET-LATER-1")], wid=3)
        self.assertEqual(grep_files(sqlite_files(d.data_dir), [b"SECRET-LATER-1"]), {})


# ===================================================================================================== persistence


class PersistenceTest(unittest.TestCase):
    """SIGTERM and SIGKILL in the middle of a working session, restart, pause: nothing acknowledged is lost, open rows continue or close."""

    def setUp(self) -> None:
        self.d = Daemon(self).start()
        self.t0 = time.time() - 300

    def send(self, k: float, **kw) -> None:
        r = self.d.post("/api/ingest/window", wsample(self.t0 + k, **kw), token="ingest")
        self.assertEqual(r.status, 200, r.text)

    def rows(self, table: str = "segments") -> list[tuple]:
        return [(r["kind"], round(r["start_ts"] - self.t0, 3), round(r["end_ts"] - self.t0, 3)) for r in self.d.query(f"SELECT * FROM {table} ORDER BY id")]

    def test_sigterm_flushes_and_an_open_row_continues_when_the_next_sample_matches_within_max_gap(self):
        d = self.d
        for k in range(0, 50, 5):
            self.send(k)
        self.assertEqual(self.rows(), [("active", 0.0, 45.0)])
        self.assertEqual(d.stop(), 0, d.stderr()[-400:])
        self.assertNotIn("Traceback", d.stderr())
        import shutil
        import sqlite3
        copy = d.root / "main-only.db"
        shutil.copyfile(d.data_dir / "kiply.db", copy)  # the main file without its WAL
        conn = sqlite3.connect(copy)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*), MAX(end_ts) - MIN(start_ts) FROM segments").fetchone()[0], 1)
        finally:
            conn.close()
        d.start()
        self.assertEqual(self.rows(), [("active", 0.0, 45.0)], "the restart did not touch the stored row")
        for k in range(50, 70, 5):  # the same window, within max_gap_s of the stored end: the row continues
            self.send(k)
        self.assertEqual(self.rows(), [("active", 0.0, 65.0)])
        for k in range(100, 115, 5):  # 35 s after the last sample: a gap, so a new row (the old one keeps its end)
            self.send(k)
        self.assertEqual(self.rows(), [("active", 0.0, 65.0), ("active", 100.0, 110.0)])
        self.assertEqual(d.query("PRAGMA integrity_check")[0][0], "ok")

    def test_a_crash_loses_nothing_that_was_acknowledged_and_a_different_window_after_restart_starts_a_new_row(self):
        d = self.d
        for k in range(0, 30, 5):
            self.send(k)
        before = self.rows()
        self.assertEqual(before, [("active", 0.0, 25.0)])
        d.kill()
        d.start()
        self.assertEqual(self.rows(), before, "write-through: every acknowledged sample survived SIGKILL")
        self.send(30, title="other.c - harbor - harbor - Visual Studio Code")  # another project right after the restart
        self.send(35, title="other.c - harbor - harbor - Visual Studio Code")
        self.send(40, title="other.c - harbor - harbor - Visual Studio Code")
        got = [(r["ctx_key"], round(r["start_ts"] - self.t0, 3), round(r["end_ts"] - self.t0, 3)) for r in d.query("SELECT * FROM segments ORDER BY id")]
        self.assertEqual(got[0], ("vscode|project=atlas", 0.0, 25.0))
        self.assertEqual(got[1][0], "vscode|project=harbor")
        self.assertAlmostEqual(got[1][1], 30.0, delta=0.002)
        self.assertAlmostEqual(got[1][2], 40.0, delta=0.002)
        self.assertEqual(len(got), 2)

    def test_the_pause_survives_a_restart_and_a_crash(self):
        d = self.d
        out = d.ok(d.post("/api/pause", {"minutes": 30}))
        until = out["paused_until"]
        self.assertAlmostEqual(until, time.time() + 1800, delta=5)
        for how in ("term", "kill"):
            if how == "term":
                d.restart()
            else:
                d.kill()
                d.start()
            self.assertEqual(d.ok(d.get("/api/status"))["paused_until"], until, how)
            r = d.post("/api/ingest/window", wsample(time.time()), token="ingest")
            self.assertEqual((r.status, r.json["paused_until"]), (200, until))
            self.assertEqual(self.rows(), [])
        d.ok(d.post("/api/pause", {"resume": True}))
        d.restart()
        self.assertIsNone(d.ok(d.get("/api/status"))["paused_until"])
        self.assertEqual(d.query("SELECT value FROM meta WHERE key = 'paused_until'"), [])
        # an expired pause is dropped on its own
        d.ok(d.post("/api/ingest/pause", {"v": 1, "action": "pause", "minutes": 1}, token="ingest"))
        import sqlite3
        conn = sqlite3.connect(d.data_dir / "kiply.db", timeout=10)
        try:
            conn.execute("UPDATE meta SET value = ? WHERE key = 'paused_until'", (str(time.time() - 5),))
            conn.commit()
        finally:
            conn.close()
        d.restart()
        self.assertIsNone(d.ok(d.get("/api/status"))["paused_until"])


# ===================================================================================================== performance


class PerformanceTest(unittest.TestCase):
    """A month of simulated data (22 replicated working days plus the seeded week): exact figures and generous latency bounds."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.owner = helpers.SharedOwner()
        cls.hist = world.month_history(22)
        cls.dates = cls.hist.dates
        cls.fake = make_fake(cls.owner)
        cls.d = Daemon(cls.owner, seed_db=cls.hist.db, fake_op=cls.fake).start()
        cls.conn = cls.d.db()
        mon = cls.dates.mon
        for clauses, wp in (([ATLAS, GITHUB], WP_A), ([HARBOR], WP_B)):
            body = {"action": "assign", "persist": True, "clauses": clauses, "wp": {"id": wp}, "applies_from": timeutil.add_days(mon, -40), "activity_id": ACT_ENG}
            cls.d.ok(cls.d.post("/api/assign", body))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.owner.doCleanups()

    def timed(self, path: str, *, post: dict | None = None) -> tuple[dict, float]:
        t = time.perf_counter()
        resp = self.d.post(path, post) if post is not None else self.d.get(path)
        took = time.perf_counter() - t
        return self.d.ok(resp), took

    def days_with_data(self) -> list[str]:
        return [x[0] for x in self.d.query("SELECT DISTINCT day FROM segments ORDER BY day")]

    def workdays(self) -> list[str]:
        return [x for x in self.days_with_data() if timeutil.parse_day(x).weekday() < 5]

    def test_a_month_of_days_is_exact_and_fast(self):
        d, mon = self.d, self.dates.mon
        days = [x for x in self.workdays() if x >= timeutil.add_days(mon, -40)]
        self.assertGreaterEqual(len(days), 27)  # 22 replicated weekdays + Monday to Friday of the seeded week
        want = world.oracle_totals(world.oracle_slices(self.conn, mon))
        slow = []
        for day in days:
            got, took = self.timed(f"/api/day?date={day}")
            slow.append(took)
            assert_close(self, got["totals"]["tracked_s"], want["tracked_s"], 0.05, day)  # the v2 days differ in titles, not in durations
            assert_close(self, got["totals"]["idle_s"], want["idle_s"], 0.05, day)
            assert_close(self, got["totals"]["meeting_s"], want["meeting_s"], 0.05, day)
        self.assertLess(max(slow), 3.0, f"slowest cold /api/day: {max(slow):.2f}s")
        self.assertLess(sum(slow) / len(slow), 1.0)
        _, warm = self.timed(f"/api/day?date={mon}")
        self.assertLess(warm, 1.0)
        first, last = timeutil.add_days(mon, -40), self.dates.sun
        rows, took = self.timed(f"/api/days?from={first}&to={last}")
        self.assertLess(took, 5.0, f"/api/days over 6 weeks: {took:.2f}s")
        self.assertEqual(len(rows["days"]), (timeutil.parse_day(last) - timeutil.parse_day(first)).days + 1)
        tracked = {r["date"]: r["tracked_s"] for r in rows["days"]}
        for day in days:
            assert_close(self, tracked[day], want["tracked_s"], 0.05, day)
        extra = [x for x in self.days_with_data() if first <= x <= last and x not in days]  # the Saturday and, maybe, the DST night
        self.assertIn(self.dates.sat, extra)
        self.assertEqual({k for k, v in tracked.items() if v > 0}, set(days) | set(extra))
        tree, took = self.timed(f"/api/activities?from={first}&to={last}")
        self.assertLess(took, 5.0, f"/api/activities over 6 weeks: {took:.2f}s")
        atlas = next(n for g in tree["groups"] for n in g["nodes"] if n["ctx_key"] == "vscode|project=atlas")
        want_atlas = sum(world.clause_seconds(world.oracle_slices(self.conn, x), ATLAS) for x in days + extra)
        assert_close(self, atlas["seconds"], want_atlas, 0.5)

    def test_the_push_preview_of_a_month_is_exact_and_fast(self):
        d, fri = self.d, self.dates.fri
        first = timeutil.add_days(fri, -30)  # the longest range a preview accepts: 31 days
        plan, took = self.timed("/api/push/preview", post={"from": first, "to": fri})
        self.assertLess(took, 8.0, f"push preview over 31 days: {took:.2f}s")
        in_range = [x for x in self.days_with_data() if first <= x <= fri]
        weekdays = [x for x in in_range if timeutil.parse_day(x).weekday() < 5]
        self.assertGreaterEqual(len(weekdays), 20)
        want = []
        for day in weekdays:
            sl = world.oracle_slices(self.conn, day)
            a = world.clause_seconds(sl, ATLAS) + world.clause_seconds(sl, GITHUB)
            b = world.clause_seconds(sl, HARBOR)
            want += [(day, wp, m) for wp, m in sorted(quanta_minutes({WP_A: a, WP_B: b}).items())]
        got = [(e["date"], e["wp"]["id"], e["minutes"]) for e in plan["entries"] if e["include"]]
        self.assertEqual(got, want)
        self.assertEqual(plan["totals"], {"entries": len(want), "minutes": sum(m for _d, _w, m in want)})
        self.assertEqual(plan["blocking_errors"], [])
        weekend = [e for e in plan["entries"] if not e["include"]]
        self.assertEqual(sorted({e["date"] for e in weekend}), sorted(x for x in in_range if timeutil.parse_day(x).weekday() >= 5 and x >= timeutil.add_days(self.dates.mon, -40)))
        self.assertTrue(all(e["error_codes"] == ["weekend"] for e in weekend))
        # the resolver itself, without HTTP or JSON, for a bound that excludes the server's overhead
        from kiply import config, resolver
        cfg = config.DEFAULTS
        t = time.perf_counter()
        for day in weekdays[:10]:
            resolver.build_day(self.conn, cfg, day)
        per_day = (time.perf_counter() - t) / 10
        self.assertLess(per_day, 1.0, f"resolver.build_day: {per_day:.3f}s per day")

    def test_dense_days_with_thousands_of_rows_each_stay_within_bounds(self):
        """22 days of 4800 rows (a context change every 6 s for 8 hours, 105600 rows): the arithmetic is exact by construction."""
        import shutil
        import sqlite3
        base = Path(self.hist.root) / "dense.db"
        shutil.copyfile(self.hist.db, base)
        ctxs = [("vscode", "vscode|project=atlas", {"app": "vscode", "project": "atlas"}), ("vscode", "vscode|project=harbor", {"app": "vscode", "project": "harbor"}),
                ("chrome", "chrome|domain=github.com", {"app": "chrome", "domain": "github.com"}),
                ("chrome", "chrome|domain=docs.python.org", {"app": "chrome", "domain": "docs.python.org"}),
                ("terminal", "terminal|cwd=/work/atlas", {"app": "terminal", "cwd": "/work/atlas"}),
                ("teams", "teams|chat=Ana Torres", {"app": "teams", "chat": "Ana Torres"})]
        first = timeutil.add_days(self.dates.mon, -120)
        days = [x for x in (timeutil.add_days(first, i) for i in range(40)) if timeutil.parse_day(x).weekday() < 5][:22]
        conn = sqlite3.connect(base)
        try:
            rows = []
            for day in days:
                t0 = world.at(day, 9, 0)
                for i in range(4800):
                    app, key, facets = ctxs[i % 6]
                    rows.append((day, t0 + 6 * i, t0 + 6 * (i + 1), "active", app, key.split("|", 1)[1], key, json.dumps(facets), f"k{i % 6}"))
            conn.executemany("INSERT INTO segments(day, start_ts, end_ts, kind, app, label, ctx_key, facets, row_key) VALUES (?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(len(rows), 22 * 4800)
        fake = make_fake(self)
        d = Daemon(self, seed_db=base, fake_op=fake, config={"tracking": {"retention_days": 900}}).start()
        for clauses, wp in (([ATLAS, GITHUB], WP_A), ([HARBOR], WP_B)):
            t = time.perf_counter()
            d.ok(d.post("/api/assign", {"action": "assign", "persist": True, "clauses": clauses, "wp": {"id": wp}, "applies_from": first, "activity_id": ACT_ENG}))
            self.assertLess(time.perf_counter() - t, 10.0, "assigning a rule that touches 22 dense days")
        d.restart()  # nothing cached
        cold = []
        for day in days:
            t = time.perf_counter()
            got = d.ok(d.get(f"/api/day?date={day}"))
            cold.append(time.perf_counter() - t)
            self.assertEqual((got["totals"]["tracked_s"], got["totals"]["idle_s"], got["totals"]["assigned_s"]), (28800, 0, 4800 * 3), day)
            self.assertEqual({b["wp_id"]: b["seconds"] for b in got["by_wp"]}, {WP_A: 9600, WP_B: 4800}, day)
        self.assertLess(max(cold), 3.0, f"slowest dense /api/day: {max(cold):.2f}s")
        self.assertLess(sum(cold) / len(cold), 1.0)
        t = time.perf_counter()
        rows_days = d.ok(d.get(f"/api/days?from={days[0]}&to={days[-1]}"))["days"]
        self.assertLess(time.perf_counter() - t, 5.0)
        self.assertEqual(sorted(r["date"] for r in rows_days if r["tracked_s"] > 0), days)
        t = time.perf_counter()
        tree = d.ok(d.get(f"/api/activities?from={days[0]}&to={days[-1]}"))
        self.assertLess(time.perf_counter() - t, 5.0)
        nodes = {n["ctx_key"]: n["seconds"] for g in tree["groups"] for n in g["nodes"]}
        self.assertEqual({k: nodes[k] for k, *_ in [(c[1],) for c in ctxs]}, {c[1]: 4800 * 22 for c in ctxs})
        t = time.perf_counter()
        plan = d.ok(d.post("/api/push/preview", {"from": days[0], "to": days[-1]}))
        self.assertLess(time.perf_counter() - t, 8.0, "push preview of 22 dense days")
        self.assertEqual(len(plan["entries"]), 44)
        want = quanta_minutes({WP_A: 9600, WP_B: 4800})
        self.assertEqual(want, {WP_A: 165, WP_B: 75})
        self.assertEqual(sorted((e["date"], e["wp"]["id"], e["minutes"]) for e in plan["entries"]),
                         sorted((day, wp, m) for day in days for wp, m in want.items()))


# ===================================================================================================== VS Code setup


class VSCodeSetupTest(unittest.TestCase):
    """"Set up VS Code" edits the user's settings.json only after a real confirmation, keeps comments and never replaces a title."""

    ORIGINAL = '{\n  // my editor\n  "editor.fontSize": 14,\n  "files.autoSave": "afterDelay", // keep\n}\n'

    def setUp(self) -> None:
        self.d = Daemon(self).start()
        self.user = self.d.vscode_dir / "User"
        self.user.mkdir()
        self.settings = self.user / "settings.json"

    def test_apply_inserts_the_title_template_with_a_backup_and_keeps_the_rest_of_the_file(self):
        d = self.d
        self.settings.write_text(self.ORIGINAL)
        os.chmod(self.settings, 0o640)
        info = d.ok(d.get("/api/integrations/vscode"))
        self.assertEqual((info["has_window_title"], info["configured"], info["reason"]), (False, False, None))
        self.assertTrue(info["can_apply"])
        self.assertEqual(self.settings.read_text(), self.ORIGINAL, "the preview writes nothing")
        d.err(d.post("/api/integrations/vscode/apply", {"confirm": 1}), 400, "confirm_required")
        self.assertEqual(self.settings.read_text(), self.ORIGINAL)
        out = d.ok(d.post("/api/integrations/vscode/apply", {"confirm": True}))
        self.assertTrue(out["applied"])
        after = self.settings.read_text()
        template = info["proposed"]["window.title"]
        self.assertIn("${rootName}", template, "the recommended title names the workspace folder (what Kiply reads back)")
        self.assertIn('"window.title": ' + json.dumps(template), after)
        self.assertIn("// my editor", after)
        self.assertIn('"files.autoSave": "afterDelay", // keep', after)
        self.assertEqual(oct(self.settings.stat().st_mode & 0o777), "0o640", "permissions are kept")
        backups = sorted(p for p in self.user.iterdir() if p.name.endswith(".bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), self.ORIGINAL)
        self.assertEqual([p.name for p in self.user.iterdir() if p.name.endswith(".tmp")], [])
        # it is configured now, and a second apply refuses instead of stacking another key
        info = d.ok(d.get("/api/integrations/vscode"))
        self.assertTrue(info["has_window_title"])
        d.err(d.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")
        self.assertEqual(self.settings.read_text(), after)
        self.assertEqual(len([p for p in self.user.iterdir() if p.name.endswith(".bak")]), 1)

    def test_the_finish_setup_card_lists_the_opt_in_until_it_is_applied(self):
        """G2 against a real daemon process: ``status.setup`` has a ``vscode`` row, optional before the opt-in and ok at once
        after it (the 10 s cache of the row is dropped by the apply), and applying changes only that row."""
        d = self.d
        self.settings.write_text(self.ORIGINAL)

        def rows() -> dict:
            return {r["id"]: r for r in d.ok(d.get("/api/status"))["setup"]}

        before = rows()
        self.assertEqual((before["vscode"]["state"], before["vscode"]["action"]),
                         ("optional", "Settings → Integrations → Set up VS Code"))
        d.ok(d.post("/api/integrations/vscode/apply", {"confirm": True}))
        after = rows()
        self.assertEqual((after["vscode"]["state"], after["vscode"]["action"]), ("ok", None))
        self.assertEqual({k: v for k, v in after.items() if k != "vscode"},
                         {k: v for k, v in before.items() if k != "vscode"})

    def test_an_existing_title_is_never_replaced_and_a_broken_file_is_left_alone(self):
        d = self.d
        custom = '{"window.title": "my own title"}\n'
        self.settings.write_text(custom)
        info = d.ok(d.get("/api/integrations/vscode"))
        self.assertEqual((info["has_window_title"], info["configured"], info["can_apply"]), (True, False, False))
        d.err(d.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")
        self.assertEqual(self.settings.read_text(), custom)
        broken = '{"editor.fontSize": 14,, "x": }'
        self.settings.write_text(broken)
        self.assertFalse(d.ok(d.get("/api/integrations/vscode"))["can_apply"])
        d.err(d.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")
        self.assertEqual(self.settings.read_text(), broken)
        self.assertEqual([p.name for p in self.user.iterdir()], ["settings.json"], "no backup or temp file for a refused change")
        self.settings.unlink()  # no settings.json at all: it is created
        out = d.ok(d.post("/api/integrations/vscode/apply", {"confirm": True}))
        self.assertTrue(out["applied"])
        self.assertIn("window.title", json.loads(self.settings.read_text()))
