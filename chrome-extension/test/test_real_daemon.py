"""The extension's expectations against the REAL daemon (kiply/server.py), no browser involved.

Starts the daemon as a subprocess with temp config/data dirs and a free loopback port, with
`integrations.chrome_extension_dir` pointing at a staged copy of the extension, then checks:

  * the daemon writes extension.json (mode 0600, {"url", "token"}) into its config directory, install.sh makes
    pairing.json (next to manifest.json) a symbolic link to it (the daemon is never allowed to write into the
    extension directory), and the extension's own parser (lib/config.js, run with Node) accepts what it reads
    through that link, including after a daemon restart (the token must survive);
  * the headers real Chrome sends (Origin: chrome-extension://<id>, Sec-Fetch-Site) are accepted by ingest;
  * GET /api/health, the ingest answers (paused_until), 401/415/400 semantics, OPTIONS 405 without CORS headers.

Skipped when kiply/server.py does not exist (the daemon is written by another engineer) or Node is missing.
Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_real_daemon.py'
"""
import http.client
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
EXT = os.path.dirname(HERE)
ROOT = os.path.dirname(EXT)
sys.path.insert(0, os.path.join(EXT, "tools"))
import pack_extension  # noqa: E402

from test_mock_server import sample  # noqa: E402

EXT_ID = "debanjbhijimpnbnpdjaenfkjpjajfpe"
HAS_DAEMON = os.path.exists(os.path.join(ROOT, "kiply", "server.py")) and os.path.exists(os.path.join(ROOT, "kiply", "app.py"))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Daemon:
    """The real daemon in its own process group; only that exact PID is ever signalled."""

    def __init__(self, config_dir, data_dir, port, home):
        self.config_dir, self.data_dir, self.port, self.home = config_dir, data_dir, port, home
        self.proc = None
        self.log = None

    def start(self):
        code = "import sys; sys.path.insert(0, %r); from kiply.cli import main; sys.exit(main(['serve']))" % ROOT
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.home,
            "KIPLY_CONFIG_DIR": self.config_dir,
            "KIPLY_DATA_DIR": self.data_dir,
            "KIPLY_PORT": str(self.port),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.log = open(os.path.join(self.home, "daemon.log"), "ab")
        self.proc = subprocess.Popen([sys.executable, "-I", "-c", code], env=env, stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log, start_new_session=True)
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("daemon exited early: %s" % self.read_log())
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("daemon did not start: %s" % self.read_log())

    def read_log(self):
        try:
            with open(os.path.join(self.home, "daemon.log"), "rb") as f:
                return f.read()[-800:].decode("utf-8", "replace")
        except OSError:
            return ""

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.log is not None:
            self.log.close()
            self.log = None


def link_pairing(ext_dir, config_dir, timeout=10.0):
    """Do what install.sh does: wait until the daemon has written extension.json, then make the extension's
    pairing.json a link to it. Returns the path of the link."""
    target = os.path.abspath(os.path.join(config_dir, "extension.json"))
    deadline = time.time() + timeout
    while not os.path.exists(target) and time.time() < deadline:
        time.sleep(0.1)
    link = os.path.join(ext_dir, "pairing.json")
    if not os.path.islink(link):
        os.symlink(target, link)
    return link


@unittest.skipUnless(HAS_DAEMON, "kiply/server.py does not exist yet")
@unittest.skipUnless(shutil.which("node"), "node is not installed")
class RealDaemon(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kiply-real-daemon.")
        cls.ext = os.path.join(cls.tmp, "chrome-extension")
        for rel in pack_extension.runtime_files(EXT):
            os.makedirs(os.path.dirname(os.path.join(cls.ext, rel)), exist_ok=True)
            shutil.copy2(os.path.join(EXT, rel), os.path.join(cls.ext, rel))
        cls.config_dir = os.path.join(cls.tmp, "config")
        cls.data_dir = os.path.join(cls.tmp, "data")
        home = os.path.join(cls.tmp, "home")
        for d in (cls.config_dir, cls.data_dir, home):
            os.makedirs(d, mode=0o700)
        with open(os.path.join(cls.config_dir, "config.json"), "w") as f:
            json.dump({"integrations": {"chrome_extension_dir": cls.ext}}, f)
        cls.port = free_port()
        cls.daemon = Daemon(cls.config_dir, cls.data_dir, cls.port, home)
        try:
            cls.daemon.start()
        except Exception:
            cls.tearDownClass()
            raise
        cls.pairing_path = link_pairing(cls.ext, cls.config_dir)

    @classmethod
    def tearDownClass(cls):
        cls.daemon.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- helpers --
    def pairing(self):
        with open(self.pairing_path) as f:
            return json.load(f)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request(method, path, body=body, headers=headers or {})
        res = conn.getresponse()
        data = res.read()
        return res, data

    def ingest(self, payload, token=None, content_type="application/json", extra=None):
        headers = {"Content-Type": content_type} if content_type else {}
        headers["X-Kiply-Token"] = token if token is not None else self.pairing()["token"]
        headers.update(extra or {})
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return self.request("POST", "/api/ingest/browser", raw, headers)

    def parse_with_extension_code(self, text):
        """Run lib/config.js parsePairing (the exact code the extension runs) on `text`."""
        script = "import {parsePairing} from %s; process.stdout.write(JSON.stringify(parsePairing(process.argv[1])))" % json.dumps("file://" + os.path.join(EXT, "lib", "config.js"))
        out = subprocess.run(["node", "--input-type=module", "-e", script, text], capture_output=True, text=True, timeout=30, check=True)
        return json.loads(out.stdout)

    def build_with_extension_code(self, windows, last_focused_id=None):
        """Run lib/privacy.js buildPayload + fitPayload (the exact code the service worker runs) on Chrome-shaped `windows`."""
        base = "file://" + os.path.join(EXT, "lib")
        script = (
            "import {buildPayload, fitPayload} from %s; import {MAX_BODY_BYTES} from %s;"
            "const a = JSON.parse(process.argv[1]);"
            "const p = buildPayload({windows: a.windows, settings: {label: '', sendQueryStrings: false, trackIncognito: false},"
            " instance: a.instance, ts: Date.now() / 1000, reason: 'tab', lastFocusedId: a.lastFocusedId});"
            "process.stdout.write(JSON.stringify(fitPayload(p, MAX_BODY_BYTES)))"
        ) % (json.dumps(base + "/privacy.js"), json.dumps(base + "/config.js"))
        arg = json.dumps({"windows": windows, "instance": str(uuid.uuid4()), "lastFocusedId": last_focused_id})
        out = subprocess.run(["node", "--input-type=module", "-e", script, arg], capture_output=True, text=True, timeout=30, check=True)
        return json.loads(out.stdout)

    # -- pairing.json (a link to the daemon's extension.json) --
    def test_pairing_file_next_to_the_manifest(self):
        self.assertTrue(os.path.islink(self.pairing_path), "install.sh makes pairing.json a link")
        self.assertEqual(os.path.realpath(self.pairing_path), os.path.realpath(os.path.join(self.config_dir, "extension.json")))
        self.assertTrue(os.path.exists(self.pairing_path), "the daemon did not write extension.json")
        self.assertTrue(os.path.exists(os.path.join(self.ext, "manifest.json")))
        self.assertEqual(stat.S_IMODE(os.stat(self.pairing_path).st_mode), 0o600)
        data = self.pairing()
        self.assertEqual(set(data), {"url", "token"})
        self.assertEqual(data["url"], "http://127.0.0.1:%d" % self.port)
        self.assertRegex(data["token"], r"^[0-9a-f]{64}$")

    def test_the_extensions_own_parser_accepts_it(self):
        with open(self.pairing_path) as f:
            text = f.read()
        parsed = self.parse_with_extension_code(text)
        self.assertEqual(parsed["state"], "ok", parsed)
        self.assertEqual(parsed["url"], "http://127.0.0.1:%d" % self.port)
        self.assertEqual(parsed["token"], self.pairing()["token"])

    def test_the_daemon_writes_nothing_into_the_extension_directory(self):
        """The directory holds code Chrome runs: the only thing in it that is not a source file is the link."""
        sources = set(pack_extension.runtime_files(EXT))
        present = set()
        for base, _dirs, files in os.walk(self.ext):
            for name in files:
                present.add(os.path.relpath(os.path.join(base, name), self.ext))
        self.assertEqual(present - sources, {"pairing.json"})

    def test_no_temp_file_is_left_behind_and_nothing_is_packaged(self):
        leftovers = [n for n in os.listdir(self.ext) if n.startswith(".pairing")]
        self.assertEqual(leftovers, [])
        self.assertEqual([n for n in os.listdir(self.config_dir) if n.startswith(".extension")], [])
        names = pack_extension.runtime_files(self.ext)
        self.assertFalse([n for n in names if "pairing" in n], names)

    # -- health --
    def test_health_contract(self):
        res, data = self.request("GET", "/api/health")
        self.assertEqual(res.status, 200)
        body = json.loads(data)
        self.assertIs(body["ok"], True)
        self.assertIn("version", body)
        self.assertNotIn("authenticated", body)
        res, _ = self.request("GET", "/api/health", headers={"X-Kiply-Token": "0" * 64})
        self.assertEqual(res.status, 401)
        res, data = self.request("GET", "/api/health", headers={"X-Kiply-Token": self.pairing()["token"]})
        self.assertEqual(res.status, 200)
        self.assertIs(json.loads(data)["authenticated"], True)

    def test_health_accepts_what_the_options_page_sends(self):
        """Chrome sends no Origin and Sec-Fetch-Site: none for the options page's fetch (measured in run_e2e.py)."""
        res, _ = self.request("GET", "/api/health", headers={"X-Kiply-Token": self.pairing()["token"], "Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "cors"})
        self.assertEqual(res.status, 200)

    # -- ingest --
    def test_ingest_answer_has_paused_until(self):
        res, data = self.ingest(sample())
        self.assertEqual(res.status, 200, data)
        body = json.loads(data)
        self.assertIs(body["ok"], True)
        self.assertIn("paused_until", body)
        self.assertIsNone(body["paused_until"])
        self.assertAlmostEqual(body["server_ts"], time.time(), delta=5)

    def test_ingest_accepts_what_the_service_worker_sends(self):
        for extra in (
            {"Origin": "chrome-extension://%s" % EXT_ID},
            {"Origin": "chrome-extension://%s" % EXT_ID, "Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "cors"},
            {"Origin": "chrome-extension://%s" % EXT_ID, "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"},
        ):
            res, data = self.ingest(sample(), extra=extra)
            self.assertEqual(res.status, 200, (extra, data))

    def test_token_and_payload_semantics_the_extension_relies_on(self):
        self.assertEqual(self.ingest(sample(), token="0" * 64)[0].status, 401, "wrong token -> 401 (retried by the extension)")
        res, _ = self.request("POST", "/api/ingest/browser", json.dumps(sample()).encode(), {"Content-Type": "application/json"})
        self.assertEqual(res.status, 401, "missing token -> 401")
        res, data = self.ingest(sample(ts=time.time() - 700))
        self.assertEqual((res.status, json.loads(data)["error"]["code"]), (400, "bad_ts"), "stale -> 400 (dropped by the extension)")
        self.assertEqual(self.ingest(sample(ts=time.time() - 560))[0].status, 200, "560 s old is accepted: the extension's 570 s limit is inside the daemon's 600 s")
        self.assertEqual(self.ingest(sample(windows="not a list"))[0].status, 400)
        self.assertEqual(self.ingest(b"{not json")[0].status, 400)
        self.assertEqual(self.ingest(sample(), content_type="text/plain")[0].status, 415)

    def test_oversized_tabs_and_titles_are_accepted_after_truncation(self):
        body = sample()
        body["windows"][0]["tabs"][0]["title"] = "t" * 300  # the extension cuts titles at 300
        body["windows"][0]["tabs"][0]["url"] = "https://example.com/" + "p" * 1900
        self.assertEqual(self.ingest(body)[0].status, 200)

    @staticmethod
    def chrome_window(wid, n, active=0, focused=False):
        tabs = [{"id": wid * 10000 + i, "index": i, "active": i == active, "pinned": i < 3, "audible": False,
                 "url": "https://example.com/%d/%d?q=1" % (wid, i), "title": "tab %d" % i} for i in range(n)]
        return {"id": wid, "type": "normal", "focused": focused, "incognito": False, "state": "normal", "tabs": tabs}

    def test_a_window_with_many_tabs_is_accepted_once_the_extension_has_clamped_it(self):
        # The daemon answers 400 (never retried by the extension) when one window has more than 100 tabs, and the
        # whole sample is lost with it: what lib/privacy.js emits for a big window must be a 200.
        for n in (100, 101, 150, 500):
            windows = [self.chrome_window(1, n, active=n // 2, focused=True), self.chrome_window(2, 4)]
            payload = self.build_with_extension_code(windows, last_focused_id=1)
            self.assertLessEqual(max(len(w["tabs"]) for w in payload["windows"]), 100, n)
            res, data = self.ingest(payload)
            self.assertEqual(res.status, 200, (n, data))
        # sanity: the unclamped window really is refused, so the assertion above has teeth
        raw = self.build_with_extension_code([self.chrome_window(1, 100, focused=True)])
        raw["windows"][0]["tabs"] += [dict(raw["windows"][0]["tabs"][1], id=900000 + i, index=100 + i, active=False) for i in range(5)]
        res, data = self.ingest(raw)
        self.assertEqual((res.status, json.loads(data)["error"]["code"]), (400, "bad_payload"))

    def test_more_than_300_windows_are_accepted_once_the_extension_has_clamped_them(self):
        windows = [self.chrome_window(i, 1, focused=(i == 320)) for i in range(1, 321)]
        payload = self.build_with_extension_code(windows, last_focused_id=320)
        self.assertEqual(len(payload["windows"]), 300)
        self.assertEqual(payload["focused_window_id"], 320)
        res, data = self.ingest(payload)
        self.assertEqual(res.status, 200, data)

    def open_tab_items(self):
        """The tab items of GET /api/open (what the daemon stored of the browser samples), read with the UI token of the temp tree."""
        with open(os.path.join(self.config_dir, "ui-token")) as f:
            ui = f.read().strip()
        res, data = self.request("GET", "/api/open", headers={"Authorization": "Bearer " + ui})
        self.assertEqual(res.status, 200, data)
        return [i for g in json.loads(data)["groups"] for i in g["items"] if i.get("kind") == "tab"]

    def test_the_focused_window_of_a_big_sample_is_stored(self):
        # WIN: 120 windows whose focused window has the highest id. The daemon once kept only the first 50 windows
        # of the list (the extension sends them sorted by id), so the focused window never reached the stored state.
        windows = [self.chrome_window(i, 1, focused=(i == 120)) for i in range(1, 121)]
        for tab in windows[-1]["tabs"]:
            tab["url"] = "https://focused.example.org/page"
        payload = self.build_with_extension_code(windows, last_focused_id=120)
        self.assertEqual(len(payload["windows"]), 120)
        self.assertEqual(payload["focused_window_id"], 120)
        res, data = self.ingest(payload)
        self.assertEqual(res.status, 200, data)
        items = [i for i in self.open_tab_items() if i["instance"] == payload["instance"]]
        focused = [i for i in items if i["focused"]]
        self.assertEqual([(i["window_id"], i["domain"]) for i in focused], [(120, "focused.example.org")])
        self.assertEqual(sorted(i["window_id"] for i in items), list(range(1, 121)), "every window of the sample is stored")

    def test_the_focused_window_survives_the_extensions_own_cut_and_is_stored(self):
        # 320 windows: the extension cuts to 300 (focused kept), the daemon stores all 300 including the focused one.
        windows = [self.chrome_window(i, 1, focused=(i == 320)) for i in range(1, 321)]
        for tab in windows[-1]["tabs"]:
            tab["url"] = "https://focused.example.org/page"
        payload = self.build_with_extension_code(windows, last_focused_id=320)
        self.assertEqual(len(payload["windows"]), 300)
        res, data = self.ingest(payload)
        self.assertEqual(res.status, 200, data)
        items = [i for i in self.open_tab_items() if i["instance"] == payload["instance"]]
        self.assertEqual(len(items), 300)
        self.assertEqual([i["window_id"] for i in items if i["focused"]], [320])

    def test_pause_is_reported_in_ingest_answers(self):
        token = self.pairing()["token"]
        res, data = self.request("POST", "/api/ingest/pause", json.dumps({"v": 1, "action": "pause", "minutes": 5}).encode(), {"Content-Type": "application/json", "X-Kiply-Token": token})
        self.assertEqual(res.status, 200, data)
        try:
            res, data = self.ingest(sample())
            self.assertEqual(res.status, 200, "a paused daemon still answers 200 so the collector keeps its queue empty")
            until = json.loads(data)["paused_until"]
            self.assertIsInstance(until, (int, float))
            self.assertAlmostEqual(until, time.time() + 300, delta=10)
        finally:
            self.request("POST", "/api/ingest/pause", json.dumps({"v": 1, "action": "resume"}).encode(), {"Content-Type": "application/json", "X-Kiply-Token": token})
        self.assertIsNone(json.loads(self.ingest(sample())[1])["paused_until"])

    # -- no CORS --
    def test_no_cors_and_options_is_405(self):
        origin = {"Origin": "chrome-extension://%s" % EXT_ID}
        answers = [
            self.request("OPTIONS", "/api/ingest/browser", headers=dict(origin, **{"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-kiply-token,content-type"}))[0],
            self.request("GET", "/api/health", headers=origin)[0],
            self.ingest(sample(), extra=origin)[0],
            self.ingest(sample(), token="0" * 64, extra=origin)[0],
        ]
        self.assertEqual(answers[0].status, 405)
        for res in answers:
            self.assertFalse([n for n, _ in res.getheaders() if n.lower().startswith("access-control-")], res.status)

    # -- restart keeps the token (the extension cannot re-read anything but pairing.json) --
    def test_zz_restart_keeps_the_token_and_rewrites_the_file(self):
        before = self.pairing()
        os.unlink(os.path.join(self.config_dir, "extension.json"))  # the link dangles until the daemon writes it again
        self.daemon.stop()
        self.daemon.start()
        deadline = time.time() + 10
        while not os.path.exists(self.pairing_path) and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(os.path.islink(self.pairing_path), "the link itself is not touched by the daemon")
        self.assertTrue(os.path.exists(self.pairing_path), "extension.json is written again on every start")
        self.assertEqual(self.pairing(), before, "the ingest token survives a restart (only `rotate-tokens` changes it)")
        with open(self.pairing_path) as f:
            self.assertEqual(self.parse_with_extension_code(f.read())["state"], "ok")


@unittest.skipUnless(HAS_DAEMON, "kiply/server.py does not exist yet")
class BoundsStayInSync(unittest.TestCase):
    """WIN: the extension, the ingest API and the sessionizer must agree on how many windows and tabs a sample has.

    The sessionizer once kept 50 browser windows while the API accepted 300 and the extension sends 300, so a
    sample with more than 50 windows silently lost the windows after the 50th (the focused one included)."""

    @staticmethod
    def extension_constant(name):
        import re
        with open(os.path.join(EXT, "lib", "config.js")) as f:
            m = re.search(r"^export const %s = (\d+);" % name, f.read(), re.M)
        assert m, name
        return int(m.group(1))

    def test_windows_and_tabs_caps_are_equal_everywhere(self):
        sys.path.insert(0, ROOT)
        try:
            from kiply import api, sessionizer
        finally:
            sys.path.remove(ROOT)
        self.assertEqual(self.extension_constant("MAX_WINDOWS"), api.MAX_WINDOWS)
        self.assertEqual(self.extension_constant("MAX_TABS_PER_WINDOW"), api.MAX_TABS)
        self.assertEqual(sessionizer._MAX_BROWSER_WINDOWS, api.MAX_WINDOWS, "the sessionizer keeps every window the API accepts")
        self.assertEqual(sessionizer._MAX_TABS, api.MAX_TABS)


if __name__ == "__main__":
    unittest.main()
