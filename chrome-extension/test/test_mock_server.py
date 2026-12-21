"""The mock daemon must be as strict as the real one will be, or the e2e proves nothing.

Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_*.py'
"""
import http.client
import json
import os
import stat
import tempfile
import time
import unittest
import uuid

from mock_ingest_server import MockDaemon, write_pairing

TOKEN = "ab" * 32


def sample(**over):
    body = {
        "v": 1,
        "ts": time.time(),
        "reason": "heartbeat",
        "browser": "chrome",
        "instance": str(uuid.uuid4()),
        "label": None,
        "focused_window_id": 1,
        "windows": [
            {
                "id": 1, "type": "normal", "focused": True, "incognito": False, "state": "normal",
                "tabs": [{"id": 2, "index": 0, "active": True, "pinned": False, "audible": False, "url": "https://example.com/", "title": "T"}],
            }
        ],
    }
    body.update(over)
    return body


class MockServerStrictness(unittest.TestCase):
    def setUp(self):
        self.d = MockDaemon(TOKEN).start()
        self.addCleanup(self.d.stop)

    def request(self, method, path, body=None, headers=None, host=None, encode_chunked=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.d.port, timeout=5)
        self.addCleanup(conn.close)
        headers = dict(headers or {})
        if host is not None:
            conn.putrequest(method, path, skip_host=True)
            conn.putheader("Host", host)
            for k, v in headers.items():
                conn.putheader(k, v)
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
        else:
            conn.request(method, path, body=body, headers=headers, encode_chunked=encode_chunked)
        res = conn.getresponse()
        data = res.read()
        return res, data

    def post(self, payload, token=TOKEN, content_type="application/json", **kw):
        headers = {}
        if token is not None:
            headers["X-Kiply-Token"] = token
        if content_type is not None:
            headers["Content-Type"] = content_type
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return self.request("POST", "/api/ingest/browser", raw, headers, **kw)

    def assert_no_cors(self, res):
        for name, _value in res.getheaders():
            self.assertFalse(name.lower().startswith("access-control-"), name)

    def test_health_without_token(self):
        res, data = self.request("GET", "/api/health")
        self.assertEqual(res.status, 200)
        body = json.loads(data)
        self.assertIs(body["ok"], True)
        self.assertIn("version", body)
        self.assertNotIn("authenticated", body)

    def test_health_with_wrong_and_right_token(self):
        res, _ = self.request("GET", "/api/health", headers={"X-Kiply-Token": "0" * 64})
        self.assertEqual(res.status, 401)
        res, data = self.request("GET", "/api/health", headers={"X-Kiply-Token": TOKEN})
        self.assertEqual(res.status, 200)
        self.assertIs(json.loads(data)["authenticated"], True)

    def test_no_cors_header_on_any_answer(self):
        for res in (
            self.request("GET", "/api/health", headers={"Origin": "chrome-extension://abc"})[0],
            self.request("GET", "/api/health", headers={"X-Kiply-Token": "1" * 64})[0],
            self.request("GET", "/nope")[0],
            self.request("OPTIONS", "/api/ingest/browser", headers={"Origin": "chrome-extension://abc", "Access-Control-Request-Method": "POST"})[0],
            self.post(sample())[0],
            self.post(sample(), token=None)[0],
        ):
            self.assert_no_cors(res)

    def test_options_is_405_and_recorded(self):
        res, _ = self.request(
            "OPTIONS", "/api/ingest/browser",
            headers={"Origin": "chrome-extension://abc", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-kiply-token"},
        )
        self.assertEqual(res.status, 405)
        self.assertEqual(len(self.d.options_requests), 1)
        for method in ("PUT", "DELETE", "PATCH"):
            self.assertEqual(self.request(method, "/api/ingest/browser", body=b"{}", headers={"Content-Type": "application/json"})[0].status, 405)

    def test_host_header_must_be_loopback_with_port(self):
        res, _ = self.request("GET", "/api/health", host="evil.example:%d" % self.d.port)
        self.assertEqual(res.status, 400)
        res, _ = self.request("GET", "/api/health", host="localhost:%d" % self.d.port)
        self.assertEqual(res.status, 200)
        res, _ = self.request("GET", "/api/health", host="127.0.0.1")
        self.assertEqual(res.status, 400)

    def test_ingest_requires_token_before_anything_else(self):
        self.assertEqual(self.post(sample(), token=None)[0].status, 401)
        self.assertEqual(self.post(sample(), token="0" * 64)[0].status, 401)
        # a wrong token with a wrong content type is still a 401 (authentication first)
        self.assertEqual(self.post(sample(), token="0" * 64, content_type="text/plain")[0].status, 401)
        self.assertEqual(len(self.d.rejected_auth), 3)
        self.assertEqual(self.d.samples, [])
        self.assertEqual(self.d.rejected_auth[0]["body"]["v"], 1, "the refused sample is kept for the tests")

    def test_token_in_the_url_is_refused(self):
        raw = json.dumps(sample()).encode()
        res, _ = self.request("POST", "/api/ingest/browser?token=" + TOKEN, raw, {"Content-Type": "application/json", "X-Kiply-Token": TOKEN})
        self.assertEqual(res.status, 400)
        self.assertEqual(self.d.samples, [])
        self.assertEqual(len(self.d.protocol_rejects), 1)

    def test_ingest_requires_json_content_type(self):
        self.assertEqual(self.post(sample(), content_type="text/plain")[0].status, 415)
        self.assertEqual(self.post(sample(), content_type=None)[0].status, 415)
        self.assertEqual(self.post(sample(), content_type="application/json; charset=utf-8")[0].status, 200)

    def test_ingest_requires_content_length(self):
        res, _ = self.request(
            "POST", "/api/ingest/browser", body=iter([json.dumps(sample()).encode()]),
            headers={"X-Kiply-Token": TOKEN, "Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            encode_chunked=True,
        )
        self.assertEqual(res.status, 411)

    def test_ingest_rejects_oversized_bodies(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.d.port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/api/ingest/browser")
        conn.putheader("X-Kiply-Token", TOKEN)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(2 * 1024 * 1024))
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)

    def test_success_answer_has_paused_until_and_server_ts(self):
        res, data = self.post(sample())
        self.assertEqual(res.status, 200)
        body = json.loads(data)
        self.assertIs(body["ok"], True)
        self.assertIn("paused_until", body)
        self.assertIsNone(body["paused_until"])
        self.assertAlmostEqual(body["server_ts"], time.time(), delta=5)
        self.d.paused_until = time.time() + 600
        self.assertAlmostEqual(json.loads(self.post(sample())[1])["paused_until"], self.d.paused_until, delta=0.001)

    def test_timestamp_window_is_the_daemons(self):
        now = time.time()
        self.assertEqual(self.post(sample(ts=now - 590))[0].status, 200)
        self.assertEqual(self.post(sample(ts=now - 610))[0].status, 400)
        self.assertEqual(self.post(sample(ts=now + 3))[0].status, 200)
        self.assertEqual(self.post(sample(ts=now + 30))[0].status, 400)
        self.assertTrue(any("bad_ts" in v for s in self.d.snapshot() for v in s["violations"]))

    def test_payload_validation_is_strict(self):
        bad = sample()
        bad["windows"][0]["tabs"][0]["url"] = 5
        self.assertEqual(self.post(bad)[0].status, 400)
        self.assertEqual(self.post(b"{not json")[0].status, 400)
        self.assertEqual(self.post(sample(browser="firefox"))[0].status, 400)
        self.assertEqual(self.post(sample(instance="not-a-uuid"))[0].status, 400)
        two_active = sample()
        two_active["windows"][0]["tabs"].append(dict(two_active["windows"][0]["tabs"][0], id=3, index=1))
        self.assertEqual(self.post(two_active)[0].status, 400)

    def test_daemon_bounds_on_tabs_and_windows_are_enforced(self):
        # Mirrors kiply/api.py MAX_TABS / MAX_WINDOWS. The mock must keep rejecting what the real daemon rejects,
        # or the extension tests could never notice a collector that sends too many tabs (finding INS-1).
        def window(wid, n):
            tabs = [{"id": wid * 1000 + i, "index": i, "active": i == 0, "pinned": False, "audible": False, "url": None, "title": None} for i in range(n)]
            return {"id": wid, "type": "normal", "focused": wid == 1, "incognito": False, "state": "normal", "tabs": tabs}

        self.assertEqual(self.post(sample(windows=[window(1, 100)]))[0].status, 200)
        self.assertEqual(self.post(sample(windows=[window(1, 101)]))[0].status, 400)
        self.assertEqual(self.post(sample(windows=[window(w, 1) for w in range(1, 301)]))[0].status, 200)
        self.assertEqual(self.post(sample(windows=[window(w, 1) for w in range(1, 302)]))[0].status, 400)

    def test_force_status_and_auth_hook(self):
        self.d.force_status = 503
        self.assertEqual(self.post(sample())[0].status, 503)
        self.d.force_status = None
        seen = []
        self.d.on_auth_failure = lambda daemon: seen.append(daemon.port)
        self.assertEqual(self.post(sample(), token="0" * 64)[0].status, 401)
        self.assertEqual(seen, [self.d.port])

    def test_unknown_path_is_404_and_stop_start_keeps_port(self):
        self.assertEqual(self.request("GET", "/api/nothing")[0].status, 404)
        port = self.d.port
        self.d.stop()
        self.d.port = port
        self.d.start()
        self.assertEqual(self.d.port, port)
        self.assertEqual(self.request("GET", "/api/health")[0].status, 200)


class WritePairing(unittest.TestCase):
    def test_atomic_0600_json(self):
        with tempfile.TemporaryDirectory(prefix="kiply-pairing-test.") as tmp:
            path = write_pairing(tmp, "http://127.0.0.1:8731", TOKEN)
            self.assertEqual(os.path.basename(path), "pairing.json")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            with open(path) as f:
                self.assertEqual(json.load(f), {"url": "http://127.0.0.1:8731", "token": TOKEN})
            self.assertEqual(os.listdir(tmp), ["pairing.json"])


if __name__ == "__main__":
    unittest.main()
