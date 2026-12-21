#!/usr/bin/env python3
"""Mock Kiply daemon for the Chrome extension tests (stdlib only).

It is deliberately as STRICT as the real daemon will be (docs/CONTRACT-ingest.md, SPEC section 6), so that
an extension that only works against a lenient mock fails here:

  * NO CORS headers on any response; OPTIONS (and every other unsupported method) answers 405, so a
    request that needs a preflight can never succeed;
  * exactly one Host header equal to 127.0.0.1:<port> or localhost:<port>, else 400;
  * POST /api/ingest/browser: no query string on the URL (the token is header-only, 400), X-Kiply-Token (401),
    Content-Type application/json (415),
    Content-Length required (411), at most 1 MiB (413), valid JSON, strict payload validation, and the
    daemon's timestamp window server_now - 600 <= ts <= server_now + 5 (400);
    success answers {"ok": true, "server_ts": ..., "paused_until": <unix seconds or null>};
  * GET /api/health: 200 {"ok": true, "version": ...} without a token; 401 with a wrong token;
    200 with "authenticated": true for the right one.

It records everything it receives so a test can assert on it, can be stopped and restarted on the same
port (a daemon restart), can answer every ingest POST with a fixed status, and can run a hook when it
rejects a token (the paired-flow test uses it to rewrite pairing.json "while" the token is rotated).

Also contains MockSite, a tiny web server whose pages have predictable titles, so the test can navigate
real tabs to http://127.0.0.1:<port>/<anything>?query#fragment, and write_pairing(), which writes
pairing.json the way the daemon does (atomically, mode 0600).

Run it by hand:  python3 mock_ingest_server.py --port 8731 --token <64 hex> [--pairing-dir DIR]
"""
import argparse
import json
import os
import re
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 1024 * 1024
WINDOW_TYPES = {"normal", "popup", "app", "devtools"}
WINDOW_STATES = {"normal", "minimized", "maximized", "fullscreen", "locked-fullscreen"}
TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")
TS_PAST_S = 600  # the daemon accepts server_now - 600 <= ts <= server_now + 5
TS_FUTURE_S = 5


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def write_pairing(directory, url, token):
    """Write pairing.json the way the daemon does: atomically, mode 0600, {"url", "token"}."""
    path = os.path.join(directory, "pairing.json")
    tmp = os.path.join(directory, ".pairing.json.tmp")
    with open(tmp, "w") as f:
        json.dump({"url": url, "token": token}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def validate_browser_payload(p):
    """Return a list of contract violations (empty list = valid)."""
    errs = []
    if not isinstance(p, dict):
        return ["body is not an object"]
    if p.get("v") != 1:
        errs.append("v != 1")
    if not _is_num(p.get("ts")):
        errs.append("ts is not a number")
    if not isinstance(p.get("reason"), str):
        errs.append("reason is not a string")
    if p.get("browser") != "chrome":
        errs.append("browser != chrome")
    inst = str(p.get("instance"))
    try:
        uuid.UUID(inst)
        if len(inst) > 64:
            errs.append("instance is longer than 64 characters")
    except ValueError:
        errs.append("instance is not a UUID")
    if p.get("label") is not None and not isinstance(p.get("label"), str):
        errs.append("label is neither string nor null")
    fw = p.get("focused_window_id")
    if fw is not None and not isinstance(fw, int):
        errs.append("focused_window_id is neither int nor null")
    wins = p.get("windows")
    if not isinstance(wins, list):
        return errs + ["windows is not a list"]
    if len(wins) > 300:
        errs.append("more than 300 windows")
    ids = [w.get("id") for w in wins if isinstance(w, dict)]
    if fw is not None and fw not in ids:
        errs.append("focused_window_id does not refer to a window in the list")
    for w in wins:
        if not isinstance(w, dict):
            errs.append("window is not an object")
            continue
        if not isinstance(w.get("id"), int):
            errs.append("window.id is not int")
        if w.get("type") not in WINDOW_TYPES:
            errs.append("window.type invalid: %r" % (w.get("type"),))
        if not isinstance(w.get("focused"), bool):
            errs.append("window.focused is not bool")
        if (w.get("id") == fw) != (w.get("focused") is True) and fw is not None:
            errs.append("focused flag inconsistent with focused_window_id")
        if not isinstance(w.get("incognito"), bool):
            errs.append("window.incognito is not bool")
        if w.get("state") not in WINDOW_STATES:
            errs.append("window.state invalid: %r" % (w.get("state"),))
        tabs = w.get("tabs")
        if not isinstance(tabs, list):
            errs.append("window.tabs is not a list")
            continue
        if len(tabs) > 100:
            errs.append("more than 100 tabs in one window")
        for t in tabs:
            if not isinstance(t, dict):
                errs.append("tab is not an object")
                continue
            for k in ("id", "index"):
                if not isinstance(t.get(k), int):
                    errs.append("tab.%s is not int" % k)
            for k in ("active", "pinned", "audible"):
                if not isinstance(t.get(k), bool):
                    errs.append("tab.%s is not bool" % k)
            for k in ("url", "title"):
                if k not in t or not (t[k] is None or isinstance(t[k], str)):
                    errs.append("tab.%s is neither string nor null" % k)
        actives = [t for t in tabs if isinstance(t, dict) and t.get("active")]
        if tabs and len(actives) != 1:
            errs.append("window %r has %d active tabs" % (w.get("id"), len(actives)))
    return errs


class MockDaemon:
    """Threaded HTTP server that can be stopped/started repeatedly on one port."""

    def __init__(self, token, host="127.0.0.1", port=0, strict=True, clock=time.time):
        self.token = token
        self.host = host
        self.port = port
        self.strict = strict
        self.clock = clock
        self.force_status = None  # e.g. 503 -> answer every (authenticated) ingest POST with it
        self.paused_until = None  # reported in every ingest answer
        self.mail_details = None  # None: not in the answer (an older daemon); True/False: reported as `mail_details`
        self.teams_call = None  # the same for `teams_call`
        self.on_auth_failure = None  # callable(daemon), run before a 401 on ingest is answered
        self.lock = threading.Lock()
        self.samples = []  # accepted or rejected ingest POSTs, in arrival order
        self.health = []  # GET /api/health requests
        self.options_requests = []  # CORS preflights and every other unsupported method (must stay empty)
        self.rejected_auth = []  # ingest POSTs that failed the token check
        self.protocol_rejects = []  # requests refused for Host / Content-Type / Content-Length reasons
        self.requests = []  # every request: method, path, origin, sec-fetch-site, host
        self._httpd = None
        self._thread = None
        self._conns = set()

    # -- lifecycle --
    def start(self):
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "MockKiply/2"

            def setup(self):
                super().setup()
                with daemon.lock:
                    daemon._conns.add(self.connection)

            def finish(self):
                try:
                    super().finish()
                finally:
                    with daemon.lock:
                        daemon._conns.discard(self.connection)

            def log_message(self, fmt, *args):  # keep the test output clean
                pass

            # The real daemon sends no Access-Control-* header on any response, ever.
            def _send(self, code, obj, extra=None):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _error(self, code, name, message, extra=None):
                self._send(code, {"error": {"code": name, "message": message, "details": {}}}, extra)

            def _token_ok(self):
                return self.headers.get("X-Kiply-Token") == daemon.token

            def _note_request(self):
                with daemon.lock:
                    daemon.requests.append(
                        {
                            "method": self.command,
                            "path": self.path,
                            "origin": self.headers.get("Origin"),
                            "sec_fetch_site": self.headers.get("Sec-Fetch-Site"),
                            "sec_fetch_mode": self.headers.get("Sec-Fetch-Mode"),
                            "host": self.headers.get("Host"),
                        }
                    )

            def _host_ok(self):
                hosts = self.headers.get_all("Host") or []
                if len(hosts) != 1:
                    return False
                return hosts[0].lower() in ("127.0.0.1:%d" % daemon.port, "localhost:%d" % daemon.port)

            def _unsupported(self):
                self._note_request()
                with daemon.lock:
                    daemon.options_requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers)})
                # drain a body, if any, so the keep-alive connection stays in sync
                length = int(self.headers.get("Content-Length") or 0)
                if 0 < length <= MAX_BODY:
                    self.rfile.read(length)
                self._error(405, "method_not_allowed", "method not allowed", {"Allow": "GET, POST"})

            do_OPTIONS = do_PUT = do_PATCH = do_DELETE = _unsupported

            def do_HEAD(self):
                self._unsupported()

            def do_GET(self):
                self._note_request()
                if not self._host_ok():
                    with daemon.lock:
                        daemon.protocol_rejects.append("bad host: %r" % (self.headers.get_all("Host"),))
                    return self._error(400, "bad_host", "unexpected Host header")
                if self.path.split("?")[0] != "/api/health":
                    return self._error(404, "not_found", "not found")
                token = self.headers.get("X-Kiply-Token")
                ok = token == daemon.token
                with daemon.lock:
                    daemon.health.append(
                        {
                            "ts": time.time(),
                            "token": token,
                            "ok": ok if token is not None else None,
                            "origin": self.headers.get("Origin"),
                            "sec_fetch_site": self.headers.get("Sec-Fetch-Site"),
                        }
                    )
                body = {"ok": True, "version": "mock-1"}
                if token is not None:
                    if not ok:
                        return self._error(401, "unauthorized", "bad token")
                    body["authenticated"] = True
                self._send(200, body)

            def do_POST(self):
                self._note_request()
                if not self._host_ok():
                    with daemon.lock:
                        daemon.protocol_rejects.append("bad host: %r" % (self.headers.get_all("Host"),))
                    self.close_connection = True
                    return self._error(400, "bad_host", "unexpected Host header")
                if self.path.split("?")[0] != "/api/ingest/browser":
                    self.close_connection = True
                    return self._error(404, "not_found", "not found")
                if "?" in self.path:
                    # The contract: the token travels in the header only, "never in the URL". The real daemon has no
                    # use for a query string on ingest, so a collector that sends one is broken (or leaking).
                    with daemon.lock:
                        daemon.protocol_rejects.append("query string on an ingest URL")
                    self.close_connection = True
                    return self._error(400, "bad_request", "no query string is accepted on ingest URLs")
                raw_len = self.headers.get("Content-Length")
                chunked = "chunked" in (self.headers.get("Transfer-Encoding") or "").lower()
                rec = {
                    "recv": time.time(),
                    "token": self.headers.get("X-Kiply-Token"),
                    "content_type": self.headers.get("Content-Type"),
                    "content_length": raw_len,
                    "origin": self.headers.get("Origin"),
                    "sec_fetch_site": self.headers.get("Sec-Fetch-Site"),
                    "size": 0,
                    "body": None,
                    "violations": [],
                    "status": None,
                }
                # 1. authentication first, like the real daemon (a wrong token is 401 whatever the body is)
                body_ok = raw_len is not None and raw_len.isdigit() and not chunked
                length = int(raw_len) if body_ok else 0
                if length > MAX_BODY:
                    self.close_connection = True
                    rec["status"] = 413
                    with daemon.lock:
                        daemon.protocol_rejects.append("body too large: %d" % length)
                    return self._error(413, "too_large", "body larger than 1 MiB")
                raw = self.rfile.read(length) if body_ok else b""
                rec["size"] = length
                if not self._token_ok():
                    rec["status"] = 401
                    try:  # kept for the tests (which sample was refused), never validated
                        rec["body"] = json.loads(raw)
                    except ValueError:
                        pass
                    with daemon.lock:
                        daemon.rejected_auth.append(rec)
                    hook = daemon.on_auth_failure
                    if hook is not None:
                        hook(daemon)
                    return self._error(401, "unauthorized", "bad or missing token")
                # 2. protocol requirements
                if not body_ok:
                    rec["status"] = 411
                    with daemon.lock:
                        daemon.protocol_rejects.append("no usable Content-Length")
                    self.close_connection = True
                    return self._error(411, "length_required", "Content-Length is required")
                if (rec["content_type"] or "").split(";")[0].strip().lower() != "application/json":
                    rec["status"] = 415
                    with daemon.lock:
                        daemon.protocol_rejects.append("content type %r" % (rec["content_type"],))
                    return self._error(415, "unsupported_media_type", "Content-Type must be application/json")
                # 3. payload
                try:
                    rec["body"] = json.loads(raw)
                except ValueError:
                    rec["status"] = 400
                    rec["violations"].append("invalid JSON")
                    with daemon.lock:
                        daemon.samples.append(rec)
                    return self._error(400, "bad_json", "invalid json")
                rec["violations"] += validate_browser_payload(rec["body"])
                ts = rec["body"].get("ts") if isinstance(rec["body"], dict) else None
                now = daemon.clock()
                if _is_num(ts) and not (now - TS_PAST_S <= ts <= now + TS_FUTURE_S):
                    rec["violations"].append("bad_ts: %.1f s from the server clock" % (ts - now))
                if daemon.force_status:
                    rec["status"] = daemon.force_status
                elif daemon.strict and rec["violations"]:
                    rec["status"] = 400
                else:
                    rec["status"] = 200
                with daemon.lock:
                    daemon.samples.append(rec)
                if rec["status"] == 200:
                    answer = {"ok": True, "server_ts": now, "paused_until": daemon.paused_until}
                    if daemon.mail_details is not None:
                        answer["mail_details"] = daemon.mail_details
                    if daemon.teams_call is not None:
                        answer["teams_call"] = daemon.teams_call
                    return self._send(200, answer)
                return self._error(rec["status"], "mock_status", "mock status")

        class Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = Server((self.host, self.port), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        """Close the listening socket and every open connection: the daemon is 'down'."""
        if self._httpd is None:
            return
        self._httpd.shutdown()
        self._httpd.server_close()
        with self.lock:
            conns = list(self._conns)
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass
        self._thread.join(timeout=5)
        self._httpd = None

    @property
    def url(self):
        return "http://%s:%d" % (self.host, self.port)

    # -- helpers for assertions --
    def snapshot(self):
        with self.lock:
            return list(self.samples)

    def good_bodies(self):
        return [s["body"] for s in self.snapshot() if s["status"] == 200]

    def wait_for(self, predicate, timeout=10.0, interval=0.1):
        """Poll `predicate(samples)` until truthy; returns its value or None on timeout."""
        end = time.time() + timeout
        while time.time() < end:
            val = predicate(self.snapshot())
            if val:
                return val
            time.sleep(interval)
        return None


class MockSite:
    """Pages with predictable titles: GET /a/b -> <title>Mock /a/b</title>."""

    def __init__(self, host="127.0.0.1", port=0):
        self.host = host
        self.port = port
        self._httpd = None

    def start(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                path = self.path.split("?")[0].split("#")[0]
                body = ("<!doctype html><title>Mock %s</title><h1>%s</h1>" % (path, path)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = Server((self.host, self.port), Handler)
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def url(self, path="/", host=None):
        return "http://%s:%d%s" % (host or self.host, self.port, path)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8731)
    ap.add_argument("--token", default="0" * 64)
    ap.add_argument("--pairing-dir", help="write pairing.json for the extension installed in this directory")
    args = ap.parse_args()
    d = MockDaemon(args.token, port=args.port).start()
    if args.pairing_dir:
        write_pairing(args.pairing_dir, d.url, args.token)
    print("mock daemon on %s" % d.url, flush=True)  # the token is never printed
    seen = 0
    try:
        while True:
            time.sleep(0.5)
            for s in d.snapshot()[seen:]:
                b = s["body"] or {}
                print(time.strftime("%H:%M:%S"), s["status"], b.get("reason"), "windows=%s" % len(b.get("windows", [])), s["violations"] or "", flush=True)
            seen = len(d.snapshot())
    except KeyboardInterrupt:
        pass
    finally:
        d.stop()


if __name__ == "__main__":
    main()
