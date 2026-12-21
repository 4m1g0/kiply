#!/usr/bin/env python3
"""Mock Kiply ingest server for the GNOME extension test harness.

Implements only the receiving side of docs/CONTRACT-ingest.md that the window collector needs:

  POST /api/ingest/window   header X-Kiply-Token, JSON body <= 1 MiB
  -> 200 {"ok": true, "server_ts": <float>, "paused_until": <float|null>}  /  401 bad token / 400 bad body
  POST /api/ingest/pause    {"v":1,"action":"pause","minutes":N} | {"v":1,"action":"pause","until":"tomorrow"}
                            | {"v":1,"action":"resume"}
  -> 200 {"ok": true, "paused_until": <float|null>}  /  401 / 400 (invalid body)

Like the real daemon it answers window samples while paused (the state is only reported in
``paused_until``). Every accepted or rejected request is recorded in ``MockIngest.requests`` (and
optionally appended to a JSONL file) so tests can assert on exactly what the extension sent.

Test knobs (all thread-safe, change them while the server runs):
  force_status   int | None  -> answer every request with this HTTP status (e.g. 500, 400)
  response_delay float       -> sleep before answering (to exercise slow servers)
  paused_until   float | None -> the pause state reported in every answer (pause requests change it)

Standard library only. Can be used as a module (see harness.py) or run standalone:

  python3 mock_ingest.py --port 18731 --token <hex> --log /tmp/ingest.jsonl
"""

import argparse
import datetime
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 1024 * 1024
WINDOW_PATH = "/api/ingest/window"
PAUSE_PATH = "/api/ingest/pause"
SCREENSHOT_PATH = "/api/ingest/screenshot"
MAX_SCREENSHOT_BODY = 4 * 1024 * 1024


def next_local_midnight(now=None):
    """Unix time of the coming local midnight: what 'until tomorrow' means for the real daemon."""
    now = datetime.datetime.fromtimestamp(now if now is not None else time.time())
    tomorrow = (now + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.timestamp()


def valid_pause_body(body):
    """The contract's three request shapes, strictly."""
    if not isinstance(body, dict) or body.get("v") != 1:
        return False
    action = body.get("action")
    keys = set(body) - {"v"}
    if action == "resume":
        return keys == {"action"}
    if action == "pause":
        if keys == {"action", "minutes"}:
            minutes = body["minutes"]
            return isinstance(minutes, int) and not isinstance(minutes, bool) and 1 <= minutes <= 1440
        return keys == {"action", "until"} and body["until"] == "tomorrow"
    return False


class _Handler(BaseHTTPRequestHandler):
    server_version = "MockIngest/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the test output quiet
        return

    def _reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802 (http.server naming)
        mock = self.server.mock
        received = time.time()
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        record = {
            "recv_ts": received,
            "path": self.path,
            "token": self.headers.get("X-Kiply-Token"),
            "content_type": self.headers.get("Content-Type"),
            "size": len(raw),
            "status": None,
            "body": None,
        }
        try:
            record["body"] = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            record["body"] = None
            record["bad_json"] = True

        if mock.response_delay:
            time.sleep(mock.response_delay)

        pause_state_changed = False
        if mock.force_status is not None:
            status = mock.force_status
            payload = {"ok": False, "error": "forced"}
        elif self.path not in (WINDOW_PATH, PAUSE_PATH, SCREENSHOT_PATH):
            status, payload = 404, {"ok": False, "error": "unknown path"}
        elif mock.token is not None and self.headers.get("X-Kiply-Token") != mock.token:
            status, payload = 401, {"ok": False, "error": "bad token"}
        elif length > (MAX_SCREENSHOT_BODY if self.path == SCREENSHOT_PATH else MAX_BODY):
            status, payload = 413, {"ok": False, "error": "too large"}
        elif record["body"] is None:
            status, payload = 400, {"ok": False, "error": "bad json"}
        elif self.path == PAUSE_PATH and not valid_pause_body(record["body"]):
            status, payload = 400, {"ok": False, "error": "bad pause request"}
        else:
            status = 200
            if self.path == PAUSE_PATH:
                body = record["body"]
                if body["action"] == "resume":
                    mock.paused_until = None
                elif "minutes" in body:
                    mock.paused_until = time.time() + 60 * body["minutes"]
                else:
                    mock.paused_until = next_local_midnight()
                pause_state_changed = True
                payload = {"ok": True, "paused_until": mock.paused_until}
            elif self.path == SCREENSHOT_PATH:
                payload = {"ok": True, "stored": True}
            else:
                payload = {"ok": True, "server_ts": time.time(), "paused_until": mock.paused_until}
                ask = mock.screenshot_request
                request = ask(record["body"]) if callable(ask) else None
                if request is not None:
                    payload["screenshot"] = request

        record["status"] = status
        record["paused_until_after"] = mock.paused_until if pause_state_changed else None
        mock._record(record)
        self._reply(status, payload)


class MockIngest:
    """A restartable mock ingest daemon bound to 127.0.0.1:<port>."""

    def __init__(self, port=0, token="0" * 64, log_path=None):
        self.port = port
        self.token = token
        self.log_path = log_path
        self.force_status = None
        self.response_delay = 0.0
        self.paused_until = None
        # callable(sample body) -> a `screenshot` request to put in that sample's answer, or None
        self.screenshot_request = None
        self.requests = []
        self._lock = threading.Lock()
        self._httpd = None
        self._thread = None

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        if self._httpd is not None:
            return
        httpd = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        httpd.daemon_threads = True
        httpd.allow_reuse_address = True
        httpd.mock = self
        self.port = httpd.server_address[1]
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, name="mock-ingest", daemon=True)
        self._thread.start()

    def stop(self):
        """Stop listening (connections are refused afterwards, like a stopped daemon)."""
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        httpd.shutdown()
        httpd.server_close()
        if self._thread:
            self._thread.join(timeout=5)
        self._thread = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self):
        return self._httpd is not None

    # ------------------------------------------------------------------ recording
    def _record(self, record):
        with self._lock:
            self.requests.append(record)
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")

    def samples(self, since_index=0, accepted_only=True):
        """Return the window samples (parsed bodies) received since ``since_index`` (an index into
        ``requests``, which also holds pause requests)."""
        with self._lock:
            subset = self.requests[since_index:]
        out = []
        for rec in subset:
            if rec["path"] != WINDOW_PATH:
                continue
            if accepted_only and rec["status"] != 200:
                continue
            if rec["body"] is not None:
                out.append(rec["body"])
        return out

    def screenshots(self, since_index=0):
        with self._lock:
            subset = self.requests[since_index:]
        return [rec for rec in subset if rec["path"] == SCREENSHOT_PATH]

    def pause_requests(self, since_index=0):
        with self._lock:
            subset = self.requests[since_index:]
        return [rec for rec in subset if rec["path"] == PAUSE_PATH]

    def count(self):
        with self._lock:
            return len(self.requests)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=18731)
    parser.add_argument("--token", default="0" * 64)
    parser.add_argument("--log", default=None, help="append every request as a JSON line")
    args = parser.parse_args(argv)
    mock = MockIngest(port=args.port, token=args.token, log_path=args.log)
    mock.start()
    print(f"mock ingest listening on {mock.url} (token {args.token[:6]}...)", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        mock.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
