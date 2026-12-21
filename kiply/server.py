"""The HTTP server (docs/SPEC.md section 6 and 6.1): a small, strict, loopback-only front for ``kiply.api``.

Everything a request must pass is checked here, before any handler runs, in this order: ``Host`` (DNS-rebinding),
method, ``Origin`` / ``Sec-Fetch-Site`` (CSRF), authentication (constant-time tokens), then the body (Content-Type,
Content-Length, size, JSON strictness). The server speaks HTTP/1.0 (one request per connection), applies a 10 s socket
timeout and a semaphore of 32 concurrent handlers, sends the same hardening headers on every answer (errors included),
serves the web UI from a map built in memory at start-up, and logs only ``METHOD route-template status`` (plus a few
lifecycle lines).

Any local process can open a connection to 127.0.0.1 without a token, so the cost of a connection is bounded before any
check runs (SEC-01, OPE-08): at most ``MAX_CONNECTIONS`` are accepted at a time (the surplus gets a canned 503 without a
thread being started); the head of a request (request line and headers) must arrive within ``REQUEST_DEADLINE_S`` in
total and fit in ``MAX_HEAD_BYTES``, and a body within ``BODY_DEADLINE_S`` (a socket timeout alone is per ``recv``: one
byte every few seconds never trips it); the drain after an early answer is bounded the same way; and running out of
descriptors backs the accept loop off instead of spinning on it.

Why a hand-rolled layer on ``http.server`` and no framework: the stdlib is the only dependency allowed, and every
check here is a security decision that is easier to audit when it sits in one place.
"""

from __future__ import annotations

import errno
import http.client
import io
import json
import logging
import math
import os
import signal
import socket
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from . import api, config
from .api import ApiError, Ctx, Download, Req
from .app import Tracker

log = logging.getLogger("kiply.server")

SOCKET_TIMEOUT_S = 10
MAX_HANDLERS = 32
BUSY_WAIT_S = 3.0  # how long a request waits for one of the 32 handler slots before getting 503
MAX_CONNECTIONS = 64  # accepted at once (each one is a thread and a descriptor); more are answered 503 and closed at once
REQUEST_DEADLINE_S = 15.0  # the whole head (request line + headers) must have arrived, and the drain of a body must end, by then
BODY_DEADLINE_S = 30.0  # the whole body must have arrived this long after its headers
MAX_HEAD_BYTES = 16 * 1024  # request line excluded (the standard library limits it to 64 KiB with a 414): a browser sends < 4 KiB
ACCEPT_BACKOFF_S = 0.1  # out of descriptors: wait for one to be freed instead of spinning on the listening socket
MAX_JSON_DEPTH = 20
MAX_QUERY_LEN = 2048
MAX_STATIC_BYTES = 8 * 1024 * 1024
MAX_DRAIN_BYTES = 4 * 1024 * 1024
LOOPBACK = "127.0.0.1"
INGEST_TOKEN_HEADER = "X-Kiply-Token"

SECURITY_HEADERS = (
    ("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
)

_MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".json": "application/json; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
         ".ico": "image/x-icon", ".txt": "text/plain; charset=utf-8", ".woff2": "font/woff2"}
_BAD_PATH_TOKENS = ("%2e", "%2f", "%5c", "%00")
_ERROR_CODES = {400: "bad_request", 408: "request_timeout", 411: "length_required", 413: "payload_too_large",
                414: "uri_too_long", 431: "headers_too_large", 501: "not_implemented", 505: "http_version_not_supported"}


def build_static_map(root: Path) -> dict[str, tuple[bytes, str]]:
    """``{url_path: (bytes, mime)}`` for every regular file under ``root`` with a known extension. Built once at start:
    a request can then only ever return one of these byte strings, whatever path it names. Symlinks that leave the root,
    hidden files and unknown extensions are skipped."""
    out: dict[str, tuple[bytes, str]] = {}
    real_root = os.path.realpath(root)
    if not os.path.isdir(real_root):
        return out
    for path in sorted(Path(real_root).rglob("*")):
        try:
            rel = path.relative_to(real_root).as_posix()
            if path.is_symlink() or not path.is_file() or any(part.startswith(".") for part in rel.split("/")):
                continue
            mime = _MIME.get(path.suffix.lower())
            if mime is None or not os.path.realpath(path).startswith(real_root + os.sep):
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if len(data) <= MAX_STATIC_BYTES:
            out["/" + rel] = (data, mime)
    if "/index.html" in out:
        out["/"] = out["/index.html"]
    return out


def _reject_constant(name: str) -> Any:
    raise ValueError("NaN and Infinity are not valid JSON")


def _parse_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("number out of range")
    return value


def _depth_ok(obj: Any, limit: int = MAX_JSON_DEPTH) -> bool:
    stack = [(obj, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            if depth > limit:
                return False
            stack.extend((v, depth + 1) for v in item.values())
        elif isinstance(item, list):
            if depth > limit:
                return False
            stack.extend((v, depth + 1) for v in item)
    return True


def parse_json_body(raw: bytes) -> dict:
    """Strict JSON object: UTF-8, no NaN/Infinity (also not as ``1e999``), nesting at most 20 levels."""
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, parse_constant=_reject_constant, parse_float=_parse_float)
    except RecursionError:
        raise ApiError(400, "bad_json", "the JSON is nested too deeply") from None
    except (UnicodeDecodeError, ValueError):
        raise ApiError(400, "bad_json", "the body is not valid JSON") from None
    if not isinstance(data, dict):
        raise ApiError(400, "bad_json", "the body must be a JSON object")
    if not _depth_ok(data):
        raise ApiError(400, "bad_json", f"the JSON is nested more than {MAX_JSON_DEPTH} levels deep")
    return data


class KiplyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address: tuple[str, int], tracker: Tracker, static: dict | None = None) -> None:
        self.tracker = tracker
        self.static = static if static is not None else build_static_map(tracker.web_dir())
        self.sem = threading.BoundedSemaphore(MAX_HANDLERS)
        self.conn_slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._accept_warned = 0.0
        super().__init__(address, Handler)

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)  # HTTPServer's version does a reverse DNS lookup: not wanted
        self.server_name, self.server_port = self.server_address[0], self.server_address[1]

    def get_request(self) -> tuple[Any, Any]:
        try:
            return super().get_request()
        except OSError as exc:
            if exc.errno in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM):
                # The connection stays in the backlog, so the listening socket stays readable and serve_forever would call
                # accept again at once, for ever, flooding the log and taking a core.
                now = time.monotonic()
                if now - self._accept_warned > 10.0:
                    self._accept_warned = now
                    log.warning("cannot accept connections: %s", errno.errorcode.get(exc.errno, "error"))
                time.sleep(ACCEPT_BACKOFF_S)
            raise

    def process_request(self, request: Any, client_address: Any) -> None:
        """Before a thread exists: a connection beyond the cap is answered and closed on the spot."""
        if not self.conn_slots.acquire(blocking=False):
            self._refuse(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.conn_slots.release()  # the thread never started: its own release will not happen
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.conn_slots.release()

    def _refuse(self, request: Any) -> None:
        body = b'{"error":{"code":"busy","message":"too many connections: try again","details":{}}}'
        head = ["HTTP/1.0 503 Service Unavailable", *(f"{k}: {v}" for k, v in SECURITY_HEADERS),
                "Content-Type: application/json; charset=utf-8", f"Content-Length: {len(body)}", "Retry-After: 1",
                "Connection: close"]
        try:
            request.settimeout(0.2)  # a new connection has an empty send buffer: this cannot really block
            request.sendall(("\r\n".join(head) + "\r\n\r\n").encode("ascii") + body)
        except OSError:
            pass
        self.shutdown_request(request)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        log.warning("connection error: %s", type(exc).__name__)  # class only: no address, no traceback text


class _DeadlineReader(io.RawIOBase):
    """The connection as a raw reader whose every ``recv`` is bounded by what is left of an OVERALL deadline, and which
    counts the bytes of the head. The socket timeout is per ``recv``: a client that sends one byte every few seconds never
    trips it and would keep a thread and a descriptor for ever. Closing it does not close the socket (the server does)."""

    def __init__(self, sock: socket.socket, per_recv: float | None) -> None:
        self._sock = sock
        self._per_recv = per_recv
        self._deadline = time.monotonic() + REQUEST_DEADLINE_S
        self._head_left: int | None = None

    def readable(self) -> bool:
        return True

    def set_deadline(self, seconds: float) -> None:
        self._deadline = time.monotonic() + seconds

    def begin_head(self) -> None:
        self._head_left = MAX_HEAD_BYTES

    def end_head(self) -> None:
        self._head_left = None

    def readinto(self, buf: Any) -> int:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("the request did not arrive in time")
        self._sock.settimeout(left if self._per_recv is None else min(left, self._per_recv))
        n = self._sock.recv_into(buf)
        if self._head_left is not None:
            self._head_left -= n
            if self._head_left < 0:
                raise http.client.LineTooLong("header block")  # parse_request answers 431
        return n


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "Kiply"
    sys_version = ""
    timeout = SOCKET_TIMEOUT_S
    server: KiplyServer

    def version_string(self) -> str:
        return self.server_version  # no Python version, no trailing blank

    def setup(self) -> None:
        super().setup()
        self._reader = _DeadlineReader(self.connection, self.timeout)
        self.rfile.close()  # replace the plain buffered reader by one whose recv calls share one deadline
        self.rfile = io.BufferedReader(self._reader, 4096)  # small read-ahead: the head budget is counted per raw read

    def parse_request(self) -> bool:
        self._reader.begin_head()  # the request line is already read (and bounded to 64 KiB by the base class)
        try:
            return super().parse_request()
        finally:
            self._reader.end_head()

    # ------------------------------------------------------------------ logging (route templates only)
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - signature of the base class
        return

    def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        log.info("%s %s %s", self.command or "-", getattr(self, "_route", "-"), code)

    # ------------------------------------------------------------------ verbs
    def do_GET(self) -> None:
        self._handle()

    do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_GET

    # ------------------------------------------------------------------ sending
    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        try:
            self.connection.settimeout(self.timeout)  # the reader leaves what is left of its deadline on the socket
        except OSError:
            pass
        self.send_response(status)
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._sent = True
        self.close_connection = True

    def _send_json(self, status: int, payload: Any) -> None:
        try:
            body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            log.error("%s %s -> unserialisable response", self.command, getattr(self, "_route", "-"))
            return self._reply_error(ApiError(500, "internal_error", "internal error"))
        self._send(status, body, "application/json; charset=utf-8")

    def _reply_error(self, exc: ApiError) -> None:
        if getattr(self, "_sent", False):
            self.close_connection = True
            return
        payload = {"error": {"code": exc.code, "message": exc.message, "details": exc.details}}
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send(exc.status, body, "application/json; charset=utf-8", exc.headers)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Errors raised by the base class while parsing the request line or headers: same JSON shape and headers."""
        self.close_connection = True
        self._reply_error(ApiError(code, _ERROR_CODES.get(code, f"http_{code}"), "the request could not be processed"))

    def _drain(self) -> None:
        """Read and discard what the client still sends after an early answer (an unread body makes the kernel reset the
        connection and the client may never see the answer). Bounded in size, and in time by the connection's request
        deadline: a client that trickles what is discarded cannot keep the thread."""
        remaining = min(getattr(self, "_unread", 0), MAX_DRAIN_BYTES)
        self._unread = 0
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    # ------------------------------------------------------------------ request pipeline
    def _handle(self) -> None:
        self._route = "-"
        self._unread = 0
        self._sent = False
        sem = self.server.sem
        if not sem.acquire(timeout=BUSY_WAIT_S):
            self._reply_error(ApiError(503, "busy", "too many requests are being handled: try again"))
            return
        try:
            self._process()
        except ApiError as exc:
            self._reply_error(exc)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001 - last line of defence: class and route only, never the text
            log.error("%s %s -> unhandled %s", self.command, self._route, type(exc).__name__)
            try:
                self._reply_error(ApiError(500, "internal_error", "internal error"))
            except OSError:
                self.close_connection = True
        finally:
            sem.release()
        self._drain()

    def _port(self) -> int:
        return self.server.server_address[1]

    def _check_host(self) -> None:
        hosts = self.headers.get_all("Host")
        port = self._port()
        if not hosts or len(hosts) != 1 or hosts[0].strip().lower() not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise ApiError(400, "bad_host", "the Host header must be exactly 127.0.0.1 or localhost with the server port")

    def _check_origin(self) -> None:
        port = self._port()
        origins = self.headers.get_all("Origin")
        if origins is not None and (len(origins) != 1 or origins[0].strip().lower() not in (
                f"http://127.0.0.1:{port}", f"http://localhost:{port}")):
            raise ApiError(403, "bad_origin", "this request does not come from the Kiply page")
        fetch_site = self.headers.get_all("Sec-Fetch-Site")
        if fetch_site is not None and (len(fetch_site) != 1 or fetch_site[0].strip().lower() not in ("same-origin", "none")):
            raise ApiError(403, "bad_origin", "cross-site requests are not allowed")

    def _split_target(self) -> tuple[str, dict]:
        raw = self.path
        if not raw.startswith("/") or raw.startswith("//") or "#" in raw:
            raise ApiError(400, "bad_request", "the request target must be an absolute path")
        path, _, query = raw.partition("?")
        if len(query) > MAX_QUERY_LEN:
            raise ApiError(414, "uri_too_long", "the query string is too long")
        try:
            pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=50, strict_parsing=False)
        except ValueError:
            raise ApiError(400, "bad_request", "the query string is not valid") from None
        out: dict[str, str] = {}
        for key, value in pairs:
            if key in out:
                raise ApiError(400, "bad_request", "a query parameter was repeated")
            out[key] = value
        return path, out

    def _content_length(self) -> int | None:
        if self.headers.get_all("Transfer-Encoding") is not None:
            raise ApiError(400, "bad_request", "Transfer-Encoding is not supported: send a Content-Length")
        values = self.headers.get_all("Content-Length")
        if values is None:
            return None
        if len(values) != 1 or not values[0].strip().isascii() or not values[0].strip().isdigit():
            raise ApiError(400, "bad_request", "Content-Length must be a single whole number")
        return int(values[0].strip())

    def _process(self) -> None:
        self._check_host()
        if self.command == "OPTIONS":
            raise ApiError(405, "method_not_allowed", "OPTIONS is not supported: this server has no CORS")
        path, query = self._split_target()
        length = self._content_length()
        self._unread = length or 0
        if path == "/api" or path.startswith("/api/"):
            self._api(path, query, length)
        else:
            self._static(path)

    # ------------------------------------------------------------------ static files
    def _static(self, path: str) -> None:
        self._route = "static"
        if self.command not in ("GET", "HEAD"):
            raise ApiError(405, "method_not_allowed", "only GET and HEAD are allowed here", headers={"Allow": "GET, HEAD"})
        low = path.lower()
        if "\\" in path or "\x00" in path or ".." in path or any(t in low for t in _BAD_PATH_TOKENS):
            raise ApiError(400, "bad_path", "that path is not allowed")
        entry = self.server.static.get(path)
        if entry is None:
            raise ApiError(404, "not_found", "no such file")
        self._send(200, entry[0], entry[1])

    # ------------------------------------------------------------------ API
    def _token_header(self, name: str) -> str | None:
        values = self.headers.get_all(name)
        if values is None:
            return None
        return values[0] if len(values) == 1 else ""

    def _ingest_token(self) -> str | None:
        """The ingest token the request carries (``X-Kiply-Token``). A repeated header yields ``""``, which no token matches."""
        return self._token_header(INGEST_TOKEN_HEADER)

    def _carries_ingest_header(self) -> bool:
        return self.headers.get_all(INGEST_TOKEN_HEADER) is not None

    def _authenticate(self, auth: str) -> bool:
        """Returns True when a valid ingest token accompanied ``/api/health``; raises 401 for any other failure."""
        if auth == "none":
            return False
        if auth in ("ingest", "health"):
            token = self._ingest_token()
            if token is None and auth == "health":
                return False
            if token is None or not config.ingest_token_matches(token.strip()):
                raise ApiError(401, "bad_token", "missing or wrong ingest token")
            return True
        header = self._token_header("Authorization")
        scheme, _, token = (header or "").partition(" ")
        if auth == "mcp":
            # ``kiply mcp``: its own token, which opens the /api/mcp/* routes and nothing else (the UI token is refused there too)
            if not header or scheme.lower() != "bearer" or not config.mcp_token_matches(token.strip()):
                raise ApiError(401, "unauthorized", "this request needs the Kiply MCP token (it is read by `kiply mcp`)",
                               headers={"WWW-Authenticate": "Bearer"})
            return False
        if not header or scheme.lower() != "bearer" or not config.ui_token_matches(token.strip()):
            raise ApiError(401, "unauthorized", "this request needs the Kiply session token: run `kiply open`",
                           headers={"WWW-Authenticate": "Bearer"})
        return False

    def _read_body(self, route: api.Route, length: int | None) -> dict:
        method = self.command
        if method in ("GET", "HEAD"):
            return {}
        if length is None:
            raise ApiError(411, "length_required", "Content-Length is required")
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json" or len(self.headers.get_all("Content-Type") or []) != 1:
            raise ApiError(415, "unsupported_media_type", "Content-Type must be application/json")
        if length > route.body_limit:
            raise ApiError(413, "payload_too_large", f"the body may be at most {route.body_limit // 1024} KiB")
        self._reader.set_deadline(BODY_DEADLINE_S)  # in total, not per recv
        try:
            raw = self.rfile.read(length) if length else b""
        except TimeoutError:
            self._unread = 0  # the client is not sending: do not wait for it a second time while draining
            raise ApiError(408, "request_timeout", "the body did not arrive in time") from None
        self._unread = 0
        if len(raw) != length:
            raise ApiError(400, "bad_request", "the body is shorter than Content-Length")
        return parse_json_body(raw) if raw else {}

    def _api(self, path: str, query: dict, length: int | None) -> None:
        matches = [(r, m) for r in api.ROUTES if (m := r.regex.fullmatch(path))]
        route = match = None
        auth = "ui"
        allowed: list[str] = []
        if matches:
            allowed = sorted({r.method for r, _ in matches})
            auth = matches[0][0].auth
            self._route = matches[0][0].template
            for r, m in matches:
                if r.method == self.command:
                    route, match, auth = r, m, r.auth
                    break
        else:
            self._route = "/api/-"
        # CSRF defence applies to everything except the collectors (no browser page can reach them) and the Chrome
        # options page's "Test connection" (a token header, which a cross-site page cannot send without a preflight).
        if auth != "ingest" and not (auth == "health" and self._carries_ingest_header()):
            self._check_origin()
        authenticated = self._authenticate(auth)
        if route is None:
            if not matches:
                raise ApiError(404, "not_found", "no such endpoint")
            raise ApiError(405, "method_not_allowed", "this endpoint does not accept that method",
                           headers={"Allow": ", ".join(allowed)})
        body = self._read_body(route, length)
        ctx = Ctx(self.server.tracker, Req(self.command, path, query, body, match.groups()))
        ctx.authenticated = authenticated
        try:
            result = route.handler(ctx)
        finally:
            ctx.close()
        if isinstance(result, Download):
            self._send(200, result.body, result.content_type,
                       {"Content-Disposition": f'attachment; filename="{result.filename}"'})
        elif isinstance(result, api.Inline):
            self._send(200, result.body, result.content_type)
        else:
            self._send_json(result[0], result[1])


# --------------------------------------------------------------------------- entry point


def make_server(tracker: Tracker, host: str = LOOPBACK, port: int = 0, static: dict | None = None) -> KiplyServer:
    """Bind (loopback only) and return the server; the caller starts the tracker and ``serve_forever``."""
    if host not in (LOOPBACK, "localhost"):
        raise ValueError("Kiply only listens on 127.0.0.1")
    return KiplyServer((LOOPBACK, port), tracker, static)


def _fail(message: str, code: int = 2) -> None:
    print(f"kiply: {message}", file=sys.stderr, flush=True)
    raise SystemExit(code)


def run(host: str = LOOPBACK, port: int | None = None) -> None:
    """Run the daemon in the foreground until SIGTERM / SIGINT. Exit code 2 when the port is taken or the host is not
    loopback. SIGHUP reloads the tokens and keeps running."""
    os.umask(0o077)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if host not in (LOOPBACK, "localhost"):
        _fail("refusing to listen on anything but 127.0.0.1")
    try:
        cfg = config.load()
    except (config.ConfigError, ValueError):
        cfg = config.load_cached()  # an invalid config.json is reported as a status warning, not a crash
    use_port = int(port) if port else int(config.get(cfg, "server.port", config.DEFAULT_PORT))
    tracker = Tracker(host=LOOPBACK)
    try:
        srv = make_server(tracker, host, use_port)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            _fail(f"cannot listen on 127.0.0.1:{use_port}: the port is already in use. Is Kiply already running? "
                  "Check with: systemctl --user status kiply")
        _fail(f"cannot listen on 127.0.0.1:{use_port}: {exc.strerror or type(exc).__name__}")
    stopping = threading.Event()

    def on_stop(signum: int, frame: Any) -> None:
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=srv.shutdown, name="kiply-shutdown", daemon=True).start()

    def on_hup(signum: int, frame: Any) -> None:
        threading.Thread(target=tracker.reload, name="kiply-reload", daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, on_stop)
        signal.signal(signal.SIGINT, on_stop)
        signal.signal(signal.SIGHUP, on_hup)
    try:
        tracker.start(srv.server_address[1])
        log.info("listening on 127.0.0.1:%d", srv.server_address[1])
        srv.serve_forever(poll_interval=0.5)
    finally:
        tracker.stop()
        srv.server_close()
        log.info("stopped")
