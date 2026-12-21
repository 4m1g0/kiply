"""The HTTP security matrix of docs/SPEC.md section 6 / 6.1, tested against a real in-process server.

Every check goes over a real socket: the point is what a hostile local process or web page can and cannot do.
The matrix is built from ``api.ROUTES``, so a route added later is covered without touching this file.

Run: ``python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_security_http.py'``
"""

import contextlib
import errno
import io
import json
import re
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from serverkit import MON, THU, TUE, WED, WP_A, Harness, at  # noqa: E402
from kiply import api, config, server  # noqa: E402

SECURITY_HEADERS = {
    "content-security-policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                               "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cross-origin-resource-policy": "same-origin",
    "cross-origin-opener-policy": "same-origin",
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
}


def concrete(template: str) -> str:
    return template.replace("<id>", "1").replace("<date>", TUE).replace("<ref>", "4217")


def ui_routes() -> list[api.Route]:
    return [r for r in api.ROUTES if r.auth == "ui"]


class SecCase(unittest.TestCase):
    fake_op = False

    def setUp(self) -> None:
        self.h = Harness(self, fake_op=self.fake_op)

    def err(self, resp, status: int, code: str):
        self.assertEqual((resp.status, resp.error_code), (status, code), resp.text[:300])

    def headers_ok(self, resp) -> None:
        for name, value in SECURITY_HEADERS.items():
            self.assertEqual(resp.headers.get(name), value, f"{name} on a {resp.status} answer")
        self.assertEqual(resp.headers.get("connection"), "close")
        self.assertFalse([k for k in resp.headers if k.startswith("access-control-")], "no CORS headers")
        self.assertNotIn("server", {k for k in resp.headers if "python" in resp.headers[k].lower()})

    def raw_status(self, data: bytes, **kw) -> tuple[int, dict, bytes]:
        out = self.h.raw(data, **kw)
        head, _, body = out.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        status = int(lines[0].split()[1]) if lines and lines[0].startswith("HTTP/") else 0
        headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        return status, headers, body

    def request_bytes(self, method: str, target: str, *, host: bool = True, extra: list[str] | None = None,
                      body: bytes = b"", version: str = "HTTP/1.0") -> bytes:
        lines = [f"{method} {target} {version}"]
        if host:
            lines.append(self.h.host_line())
        lines += extra or []
        return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body


# --------------------------------------------------------------------------- Host, method, protocol


class HostTests(SecCase):
    def test_host_must_be_exactly_loopback_with_the_server_port(self):
        port = self.h.port
        for good in (f"127.0.0.1:{port}", f"localhost:{port}", f"LOCALHOST:{port}", f" 127.0.0.1:{port} "):
            data = self.request_bytes("GET", "/api/health", host=False, extra=[f"Host: {good}"])
            self.assertEqual(self.raw_status(data)[0], 200, good)
        for bad in ("evil.example", "127.0.0.1", "localhost", f"127.0.0.1:{port + 1}", f"127.0.0.1.evil.example:{port}",
                    f"evil.example:{port}", f"[::1]:{port}", f"0.0.0.0:{port}", f"127.0.0.1:{port}@evil.example",
                    f"user@127.0.0.1:{port}", "", f"127.0.0.2:{port}", f"2130706433:{port}"):
            data = self.request_bytes("GET", "/api/health", host=False, extra=[f"Host: {bad}"])
            status, headers, body = self.raw_status(data)
            self.assertEqual(status, 400, bad)
            self.assertEqual(json.loads(body)["error"]["code"], "bad_host")

    def test_missing_and_duplicate_host(self):
        for data in (self.request_bytes("GET", "/api/health", host=False),
                     self.request_bytes("GET", "/api/health", extra=[self.h.host_line()]),
                     self.request_bytes("GET", "/api/health", extra=[f"Host: evil.example:{self.h.port}"]),
                     self.request_bytes("GET", "/api/health", host=False,
                                        extra=[f"Host: evil.example:{self.h.port}", self.h.host_line()])):
            status, _, body = self.raw_status(data)
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)["error"]["code"], "bad_host")

    def test_host_is_checked_before_everything_else(self):
        """No token, no origin, no body parsing: a rebinding page learns nothing, not even 'unauthorized'."""
        data = self.request_bytes("POST", "/api/assign", host=False, extra=["Host: evil.example", "Origin: http://evil.example",
                                                                            "Content-Length: 2"], body=b"{}")
        status, _, body = self.raw_status(data)
        self.assertEqual((status, json.loads(body)["error"]["code"]), (400, "bad_host"))
        for path in ("/", "/index.html", "/api/nope", "/../x"):
            data = self.request_bytes("GET", path, host=False, extra=["Host: evil.example"])
            self.assertEqual(self.raw_status(data)[0], 400, path)
        data = self.request_bytes("OPTIONS", "/api/status", host=False, extra=["Host: evil.example"])
        self.assertEqual(self.raw_status(data)[0], 400)

    def test_http_1_1_clients_also_work_and_are_closed(self):
        out = self.h.raw(self.request_bytes("GET", "/api/health", version="HTTP/1.1", extra=["Connection: keep-alive"]))
        self.assertTrue(out.startswith(b"HTTP/1.0 200"), out[:40])

    def test_one_request_per_connection(self):
        one = self.request_bytes("GET", "/api/health")
        out = self.h.raw(one + one)
        self.assertEqual(out.count(b"HTTP/1.0 200"), 1)


class MethodTests(SecCase):
    def test_options_is_405_without_any_cors_headers(self):
        for path in ("/api/status", "/api/ingest/window", "/api/health", "/api/session", "/", "/app.js", "/nope"):
            for extra in ({}, {"Origin": f"http://127.0.0.1:{self.h.port}", "Access-Control-Request-Method": "POST"}):
                r = self.h.request("OPTIONS", path, token=None, headers=extra)
                self.err(r, 405, "method_not_allowed")
                self.headers_ok(r)

    def test_options_with_a_valid_token_is_still_405(self):
        self.err(self.h.request("OPTIONS", "/api/status"), 405, "method_not_allowed")
        self.err(self.h.request("OPTIONS", "/api/ingest/window", token="ingest"), 405, "method_not_allowed")

    def test_no_cors_headers_on_any_answer_even_with_an_extension_origin(self):
        r = self.h.get("/api/health", token="ingest", headers={"Origin": "chrome-extension://abcdefghijklmnop"})
        self.assertEqual(r.status, 200)
        self.assertFalse([k for k in r.headers if k.startswith("access-control-")])

    def test_wrong_method_is_405_with_allow(self):
        r = self.h.request("PUT", "/api/status")
        self.err(r, 405, "method_not_allowed")
        self.assertEqual(r.headers["allow"], "GET")
        r = self.h.request("GET", "/api/assign")
        self.err(r, 405, "method_not_allowed")
        self.assertEqual(r.headers["allow"], "POST")
        r = self.h.request("POST", "/api/rules/1", {})
        self.err(r, 405, "method_not_allowed")
        self.assertEqual(r.headers["allow"], "DELETE, PUT")
        self.headers_ok(r)

    def test_method_check_follows_authentication(self):
        """An unauthenticated client cannot even enumerate which methods an endpoint has."""
        self.err(self.h.request("PUT", "/api/status", {}, token=None), 401, "unauthorized")
        self.err(self.h.request("GET", "/api/nope", token=None), 401, "unauthorized")
        self.err(self.h.request("GET", "/api/nope"), 404, "not_found")

    def test_unknown_methods_are_refused_in_the_same_shape(self):
        for method in ("TRACE", "CONNECT", "PROPFIND", "BREW"):
            status, headers, body = self.raw_status(self.request_bytes(method, "/api/status"))
            self.assertIn(status, (400, 405, 501), method)
            self.assertEqual(set(json.loads(body)["error"]), {"code", "message", "details"})
            for name, value in SECURITY_HEADERS.items():
                self.assertEqual(headers.get(name), value, f"{method}: {name}")

    def test_head_has_no_body(self):
        r = self.h.request("HEAD", "/", token=None)  # static files: GET and HEAD
        self.assertEqual((r.status, r.body), (200, b""))
        self.assertGreater(int(r.headers["content-length"]), 100)
        self.headers_ok(r)
        self.assertEqual(self.h.request("HEAD", "/app.js", token=None).body, b"")
        for path in ("/api/status", "/api/health", "/api/assign"):  # the API routes by method: HEAD is not offered
            r = self.h.request("HEAD", path)
            self.assertEqual((r.status, r.body), (405, b""), path)
            self.headers_ok(r)
        r = self.h.request("HEAD", "/api/status", token=None)
        self.assertEqual((r.status, r.body), (401, b""))


class MalformedRequestTests(SecCase):
    def test_garbage_gets_the_standard_shape(self):
        for data in (b"GARBAGE\r\n\r\n", b"\r\n\r\n", b"GET\r\n\r\n", b"GET / HTTP/9.9\r\n\r\n",
                     b"GET /api/status HTTP/1.0\r\nbroken header line\r\n\r\n"):
            out = self.h.raw(data, read_timeout=3)
            if not out:
                continue  # closing without an answer is acceptable
            status, headers, body = self.raw_status(data)
            self.assertGreaterEqual(status, 400)
            self.assertLess(status, 600)
            for name, value in SECURITY_HEADERS.items():
                self.assertEqual(headers.get(name), value, f"{data!r}: {name}")
            self.assertEqual(set(json.loads(body)["error"]), {"code", "message", "details"})

    def test_overlong_request_line_and_header_flood(self):
        status, headers, body = self.raw_status(self.request_bytes("GET", "/" + "a" * 70000))
        self.assertEqual(status, 414)
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        status, _, body = self.raw_status(self.request_bytes("GET", "/api/health", extra=[f"X-F{i}: v" for i in range(150)]))
        self.assertEqual(status, 431)
        status, _, _ = self.raw_status(self.request_bytes("GET", "/api/health", extra=["X-Big: " + "v" * 70000]))
        self.assertEqual(status, 431)

    def test_request_target_forms(self):
        for target in ("http://127.0.0.1/", "//etc/passwd", "*", "api/health", "/api/health#frag", "/a b"):
            status, _, body = self.raw_status(self.request_bytes("GET", target))
            self.assertIn(status, (400, 404), target)
        # the standard library folds a leading '//' into '/': the target can then only name a (missing) static file
        status, _, _ = self.raw_status(self.request_bytes("GET", "//127.0.0.1/api/health"))
        self.assertIn(status, (400, 404))

    def test_query_string_hygiene(self):
        self.err(self.h.get("/api/days?from=%s&to=%s&from=%s" % (MON, THU, MON)), 400, "bad_request")  # repeated key
        self.err(self.h.get("/api/days?" + "a" * 2049), 414, "uri_too_long")
        many = "&".join(f"k{i}=1" for i in range(60))
        self.err(self.h.get("/api/days?" + many), 400, "bad_request")
        self.assertEqual(self.h.get(f"/api/days?from={MON}&to={THU}&unknown=1").status, 200)

    def test_each_connection_is_independent_of_a_hung_one(self):
        with socket.create_connection(("127.0.0.1", self.h.port)) as hung:
            hung.sendall(b"GET /api/health HTTP/1.0\r\n")  # never finished
            self.assertEqual(self.h.get("/api/health", token=None).status, 200)

    def test_socket_timeout_is_10_seconds_and_works(self):
        self.assertEqual(server.Handler.timeout, 10)
        self.assertEqual(server.SOCKET_TIMEOUT_S, 10)
        self.assertEqual(server.Handler.protocol_version, "HTTP/1.0")
        with mock.patch.object(server.Handler, "timeout", 0.15):
            with socket.create_connection(("127.0.0.1", self.h.port), timeout=5) as s:
                s.sendall(b"GET /api/health HTTP/1.0\r\nHost: ")  # a client that stalls inside the header block
                data = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            self.assertNotIn(b" 200 ", data[:20])  # nothing is served; the server hung up by itself
            with socket.create_connection(("127.0.0.1", self.h.port), timeout=5) as s:
                s.sendall(self.request_bytes("POST", "/api/pause", extra=["Content-Type: application/json",
                                                                           "Authorization: Bearer " + self.h.ui_token,
                                                                           "Content-Length: 50"], body=b'{"min'))
                data = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            self.assertTrue(data.startswith(b"HTTP/1.0 408"), data[:60])

    def test_at_most_32_handlers_at_once(self):
        sem = self.h.server.sem
        self.assertEqual(sem._value, 32)  # noqa: SLF001
        taken = [sem.acquire(timeout=1) for _ in range(32)]
        self.addCleanup(lambda: [sem.release() for ok in taken if ok])
        self.assertTrue(all(taken))
        with mock.patch.object(server, "BUSY_WAIT_S", 0.05):
            r = self.h.get("/api/health", token=None)
        self.err(r, 503, "busy")
        self.headers_ok(r)


# --------------------------------------------------------------------------- Origin, Fetch Metadata


class OriginTests(SecCase):
    def origins(self):
        p = self.h.port
        return f"http://127.0.0.1:{p}", f"http://localhost:{p}"

    def test_a_foreign_origin_is_refused_on_every_ui_route(self):
        for route in ui_routes():
            for origin in ("https://evil.example", "null", f"http://127.0.0.1:{self.h.port + 1}", "http://127.0.0.1",
                           f"https://127.0.0.1:{self.h.port}", f"http://127.0.0.1.evil.example:{self.h.port}",
                           "chrome-extension://abcdefghijklmnopabcdefghijklmnop", ""):
                r = self.h.request(route.method, concrete(route.template), {} if route.method != "GET" else None,
                                   headers={"Origin": origin})
                self.err(r, 403, "bad_origin")
                self.headers_ok(r)

    def test_cross_site_fetch_metadata_is_refused_on_every_ui_route(self):
        for route in ui_routes():
            for site in ("cross-site", "same-site", "bogus", ""):
                r = self.h.request(route.method, concrete(route.template), {} if route.method != "GET" else None,
                                   headers={"Sec-Fetch-Site": site})
                self.err(r, 403, "bad_origin")

    def test_the_origin_check_comes_before_authentication(self):
        r = self.h.get("/api/status", token=None, headers={"Origin": "https://evil.example"})
        self.err(r, 403, "bad_origin")  # not 401: the page learns nothing about whether it holds a token
        r = self.h.post("/api/assign", {}, token="wrong", headers={"Sec-Fetch-Site": "cross-site"})
        self.err(r, 403, "bad_origin")

    def test_the_same_origin_is_accepted(self):
        for origin in self.origins():
            for site in ("same-origin", "none"):
                r = self.h.get("/api/status", headers={"Origin": origin, "Sec-Fetch-Site": site})
                self.assertEqual(r.status, 200, (origin, site))
        self.assertEqual(self.h.get("/api/status", headers={"Origin": self.origins()[0].upper().replace("HTTP", "http")}).status, 200)

    def test_duplicate_origin_headers_are_refused(self):
        o = self.origins()[0]
        data = self.request_bytes("GET", "/api/status", extra=[f"Origin: {o}", f"Origin: {o}",
                                                                "Authorization: Bearer " + self.h.ui_token])
        self.assertEqual(self.raw_status(data)[0], 403)
        data = self.request_bytes("GET", "/api/status", extra=["Sec-Fetch-Site: same-origin", "Sec-Fetch-Site: same-origin",
                                                                "Authorization: Bearer " + self.h.ui_token])
        self.assertEqual(self.raw_status(data)[0], 403)

    def test_pairing_endpoint_is_protected_against_csrf_too(self):
        nonce = config.create_open_nonce()
        r = self.h.post("/api/session", {"nonce": nonce}, token=None, headers={"Origin": "https://evil.example"})
        self.err(r, 403, "bad_origin")
        self.assertEqual(self.h.post("/api/session", {"nonce": nonce}, token=None).status, 200)  # not burnt by the refusal

    def test_collectors_are_exempt_because_no_page_can_reach_them_without_a_token(self):
        for origin in ("chrome-extension://abcdefghijklmnopabcdefghijklmnop", "null", "https://evil.example"):
            r = self.h.post("/api/ingest/browser", self.h.browser_payload(), token="ingest", headers={"Origin": origin})
            self.assertEqual(r.status, 200, origin)
        # ... but the token is still required, whatever the origin says
        r = self.h.post("/api/ingest/browser", self.h.browser_payload(), token=None,
                        headers={"Origin": f"http://127.0.0.1:{self.h.port}"})
        self.err(r, 401, "bad_token")

    def test_health_from_a_page_without_a_token_is_not_open_to_other_origins(self):
        self.err(self.h.get("/api/health", token=None, headers={"Origin": "https://evil.example"}), 403, "bad_origin")
        self.assertEqual(self.h.get("/api/health", token=None).status, 200)
        # the extension options page tests its connection with a token header, which a web page cannot send
        r = self.h.get("/api/health", token="ingest", headers={"Origin": "chrome-extension://abcdefghijklmnop"})
        self.assertEqual((r.status, r.json["authenticated"]), (200, True))

    def test_static_files_are_not_subject_to_the_origin_check(self):
        self.assertEqual(self.h.get("/", token=None, headers={"Sec-Fetch-Site": "none"}).status, 200)


# --------------------------------------------------------------------------- authentication


class AuthTests(SecCase):
    def test_every_ui_route_needs_the_ui_token(self):
        self.assertGreater(len(ui_routes()), 30)
        for route in ui_routes():
            path, body = concrete(route.template), ({} if route.method != "GET" else None)
            r = self.h.request(route.method, path, body, token=None)
            self.err(r, 401, "unauthorized")
            self.assertEqual(r.headers["www-authenticate"], "Bearer")
            self.headers_ok(r)
            self.err(self.h.request(route.method, path, body, token="ingest"), 401, "unauthorized")
            self.err(self.h.request(route.method, path, body, token="0" * 64), 401, "unauthorized")
            self.err(self.h.request(route.method, path, body, token=None, headers={"X-Kiply-Token": self.h.ui_token}),
                     401, "unauthorized")
            self.err(self.h.request(route.method, path + ("&" if "?" in path else "?") + "token=" + self.h.ui_token,
                                    body, token=None), 401, "unauthorized")

    def test_every_ingest_route_needs_the_ingest_token(self):
        routes = [r for r in api.ROUTES if r.auth == "ingest"]
        self.assertEqual(sorted(r.template for r in routes),
                         ["/api/ingest/agent", "/api/ingest/browser", "/api/ingest/pause", "/api/ingest/screenshot",
                          "/api/ingest/window"])
        for route in routes:
            for kw in ({"token": None}, {"token": "ui"}, {"token": None, "headers": {"X-Kiply-Token": "0" * 64}},
                       {"token": None, "headers": {"X-Kiply-Token": ""}},
                       {"token": None, "headers": {"X-Kiply-Token": self.h.ui_token}},
                       {"token": None, "headers": {"X-Kiply-Token": self.h.ingest_token[:-1]}},
                       {"token": None, "headers": {"X-Kiply-Token": self.h.ingest_token + "0"}}):
                r = self.h.request(route.method, route.template, {}, **kw)
                self.err(r, 401, "bad_token")
            r = self.h.request("POST", route.template + "?token=" + self.h.ingest_token, {}, token=None)
            self.err(r, 401, "bad_token")  # never accepted from the query string

    def test_duplicate_token_headers_are_refused(self):
        t = self.h.ingest_token
        for lines in ([f"X-Kiply-Token: {t}", f"X-Kiply-Token: {t}"], ["X-Kiply-Token: wrong", f"X-Kiply-Token: {t}"],
                      [f"X-Kiply-Token: {t}", "X-Kiply-Token: wrong"]):
            data = self.request_bytes("POST", "/api/ingest/pause",
                                      extra=lines + ["Content-Type: application/json", "Content-Length: 2"], body=b"{}")
            self.assertEqual(self.raw_status(data)[0], 401, lines)
            data = self.request_bytes("GET", "/api/health", extra=lines)
            self.assertEqual(self.raw_status(data)[0], 401, lines)

    def test_the_token_header_compares_in_constant_time(self):
        compared: list[bytes] = []
        real = config.secrets.compare_digest

        def spy(a, b):
            compared.append(bytes(b))
            return real(a, b)

        with mock.patch.object(config.secrets, "compare_digest", side_effect=spy):
            self.h.post("/api/ingest/pause", {"action": "resume"}, token=None, headers={"X-Kiply-Token": "0" * 64})
        self.assertEqual(compared, [self.h.ingest_token.encode()])

    def test_tokens_are_not_interchangeable(self):
        self.assertNotEqual(self.h.ui_token, self.h.ingest_token)
        self.err(self.h.get("/api/status", token=self.h.ingest_token), 401, "unauthorized")
        self.err(self.h.post("/api/ingest/pause", {"action": "resume"}, token=("ingest", self.h.ui_token)), 401, "bad_token")

    def test_authorization_header_forms(self):
        ok = "Bearer " + self.h.ui_token
        for value in ("bearer " + self.h.ui_token, "BEARER " + self.h.ui_token):
            self.assertEqual(self.h.get("/api/status", token=None, headers={"Authorization": value}).status, 200)
        for value in (self.h.ui_token, "Basic " + self.h.ui_token, "Token " + self.h.ui_token, "Bearer", "Bearer ",
                      "Bearer x", ok[:-1], ok + "0", "Bearer  ", "Digest " + self.h.ui_token, "Bearer\t" + self.h.ui_token):
            self.err(self.h.get("/api/status", token=None, headers={"Authorization": value}), 401, "unauthorized")
        data = self.request_bytes("GET", "/api/status", extra=[f"Authorization: {ok}", f"Authorization: {ok}"])
        self.assertEqual(self.raw_status(data)[0], 401)  # two Authorization headers are ambiguous: refused
        data = self.request_bytes("GET", "/api/status", extra=[f"Authorization: Bearer wrong", f"Authorization: {ok}"])
        self.assertEqual(self.raw_status(data)[0], 401)

    def test_duplicate_ingest_token_headers_are_refused(self):
        t = self.h.ingest_token
        data = self.request_bytes("POST", "/api/ingest/pause", extra=[f"X-Kiply-Token: {t}", f"X-Kiply-Token: {t}",
                                                                       "Content-Type: application/json", "Content-Length: 2"], body=b"{}")
        self.assertEqual(self.raw_status(data)[0], 401)

    def test_authentication_comes_before_the_body_is_looked_at(self):
        r = self.h.post("/api/assign", None, token=None, raw_body=b"{not json", content_type="text/plain")
        self.err(r, 401, "unauthorized")
        r = self.h.post("/api/ingest/window", None, token=None, raw_body=b"x" * 2_000_000)
        self.err(r, 401, "bad_token")

    def test_session_token_is_never_returned_by_another_endpoint(self):
        for route in ui_routes():
            if route.method != "GET":
                continue
            r = self.h.request("GET", concrete(route.template))
            self.assertNotIn(self.h.ui_token, r.text, route.template)
        self.assertNotIn(self.h.ui_token, self.h.get("/api/settings/connection-info").text)

    def test_constant_time_comparison_is_used(self):
        import inspect
        self.assertIn("compare_digest", inspect.getsource(config.ingest_token_matches))
        self.assertIn("compare_digest", inspect.getsource(config.ui_token_matches))

    def test_token_rotation_takes_effect_on_reload(self):
        old = self.h.ui_token
        config.rotate_tokens()
        self.h.tracker.reload()
        self.err(self.h.get("/api/status", token=old), 401, "unauthorized")
        self.assertEqual(self.h.get("/api/status", token=config.ui_token()).status, 200)


# --------------------------------------------------------------------------- bodies


class BodyTests(SecCase):
    def post_raw(self, path: str, body: bytes, *, ctype: str | None = "application/json", token: str = "ui", extra=None,
                 method: str = "POST"):
        extra = list(extra or [])
        if ctype is not None:
            extra.append("Content-Type: " + ctype)
        extra.append("Content-Length: %d" % len(body))
        extra.append({"ui": "Authorization: Bearer " + self.h.ui_token, "mcp": "Authorization: Bearer " + self.h.mcp_token}.get(
            token, "X-Kiply-Token: " + self.h.ingest_token))
        return self.raw_status(self.request_bytes(method, path, extra=extra, body=body))

    def test_content_type_must_be_json(self):
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x",
                      "application/jsonx", "application/json-patch+json", "text/json", "", "json", "*/*", None):
            status, _, body = self.post_raw("/api/pause", b'{"minutes": 5}', ctype=ctype)
            self.assertEqual(status, 415, ctype)
            self.assertEqual(json.loads(body)["error"]["code"], "unsupported_media_type")
        for ctype in ("application/json", "application/json; charset=utf-8", "APPLICATION/JSON", " application/json ;x=y"):
            self.assertEqual(self.post_raw("/api/pause", b'{"minutes": 5}', ctype=ctype)[0], 200, ctype)
        status, _, _ = self.post_raw("/api/pause", b'{"minutes": 5}', extra=["Content-Type: application/json"])
        self.assertEqual(status, 415)  # two Content-Type headers
        status, _, _ = self.post_raw("/api/ingest/pause", b'{"action": "resume"}', ctype="text/plain", token="ingest")
        self.assertEqual(status, 415)

    def test_every_non_get_route_demands_content_type_and_length(self):
        for route in [r for r in api.ROUTES if r.method != "GET"]:
            auth = {"X-Kiply-Token": self.h.ingest_token} if route.auth == "ingest" else (
                {} if route.auth == "none" else {"Authorization": "Bearer " + (self.h.mcp_token if route.auth == "mcp" else self.h.ui_token)})
            conn = []
            lines = [f"{route.method} {concrete(route.template)} HTTP/1.0", self.h.host_line()] + [f"{k}: {v}" for k, v in auth.items()]
            status, _, body = self.raw_status(("\r\n".join(lines) + "\r\n\r\n").encode())
            self.assertEqual(status, 411, route.template)
            status, _, body = self.raw_status(("\r\n".join(lines + ["Content-Length: 2"]) + "\r\n\r\n{}").encode())
            self.assertEqual(status, 415, route.template)

    def test_content_length_is_required_and_strict(self):
        for value in ("abc", "-1", "+5", "1.5", "0x10", "1 2", "", "１２", "5, 5"):
            data = self.request_bytes("POST", "/api/pause", extra=["Content-Type: application/json",
                                                                   "Authorization: Bearer " + self.h.ui_token,
                                                                   f"Content-Length: {value}"], body=b'{"minutes":5}')
            status, _, body = self.raw_status(data, shutdown_write=True)
            self.assertEqual(status, 400, value)
        data = self.request_bytes("POST", "/api/pause", extra=["Content-Type: application/json", "Content-Length: 13",
                                                                "Content-Length: 13",
                                                                "Authorization: Bearer " + self.h.ui_token],
                                  body=b'{"minutes":5}')
        self.assertEqual(self.raw_status(data)[0], 400)

    def test_transfer_encoding_is_rejected(self):
        chunked = b"d\r\n{\"minutes\":5}\r\n0\r\n\r\n"
        for extra in (["Transfer-Encoding: chunked"], ["Transfer-Encoding: chunked", "Content-Length: 13"],
                      ["Transfer-Encoding: identity"], ["Transfer-Encoding: gzip, chunked"],
                      ["Content-Length: 13", "Transfer-Encoding: chunked"]):
            for path, auth in (("/api/pause", "Authorization: Bearer " + self.h.ui_token),
                               ("/api/ingest/pause", "X-Kiply-Token: " + self.h.ingest_token)):
                data = self.request_bytes("POST", path, extra=["Content-Type: application/json", auth] + extra, body=chunked)
                status, _, body = self.raw_status(data)
                self.assertEqual(status, 400, (path, extra))
                self.assertEqual(json.loads(body)["error"]["code"], "bad_request")
        self.assertIsNone(self.h.tracker.paused_until())  # nothing was executed

    def test_body_size_limits(self):
        pad = lambda n: json.dumps({"x": "a" * n}).encode()
        # UI: 256 KiB
        body = pad(256 * 1024 + 10)
        self.assertGreater(len(body), 256 * 1024)
        status, _, out = self.post_raw("/api/pause", body)
        self.assertEqual((status, json.loads(out)["error"]["code"]), (413, "payload_too_large"))
        body = pad(256 * 1024 - 100)
        self.assertLess(len(body), 256 * 1024)
        self.assertNotEqual(self.post_raw("/api/pause", body)[0], 413)
        # ingest: 1 MiB
        big = pad(1024 * 1024 + 10)
        status, _, out = self.post_raw("/api/ingest/window", big, token="ingest")
        self.assertEqual((status, json.loads(out)["error"]["code"]), (413, "payload_too_large"))
        mid = pad(600 * 1024)  # over the UI limit, under the ingest limit
        self.assertEqual(self.post_raw("/api/ingest/window", mid, token="ingest")[0], 400)  # parsed, then refused by validation
        self.assertEqual(self.post_raw("/api/pause", mid)[0], 413)

    def test_declared_size_is_refused_before_it_is_read(self):
        data = self.request_bytes("POST", "/api/pause", extra=["Content-Type: application/json",
                                                               "Authorization: Bearer " + self.h.ui_token,
                                                               "Content-Length: 99999999999999999999"])
        status, _, body = self.raw_status(data, shutdown_write=True)
        self.assertEqual((status, json.loads(body)["error"]["code"]), (413, "payload_too_large"))

    def test_short_body_is_a_400(self):
        data = self.request_bytes("POST", "/api/pause", extra=["Content-Type: application/json", "Content-Length: 40",
                                                               "Authorization: Bearer " + self.h.ui_token], body=b'{"min')
        status, _, body = self.raw_status(data, shutdown_write=True)
        self.assertEqual((status, json.loads(body)["error"]["code"]), (400, "bad_request"))

    def test_extra_bytes_after_the_body_are_ignored_not_executed(self):
        pipelined = b'{"minutes":5}' + b"POST /api/pause HTTP/1.0\r\n\r\n"
        data = self.request_bytes("POST", "/api/pause", extra=["Content-Type: application/json", "Content-Length: 13",
                                                               "Authorization: Bearer " + self.h.ui_token], body=pipelined)
        out = self.h.raw(data)
        self.assertEqual(out.count(b"HTTP/1.0 "), 1)

    def test_json_must_be_strict(self):
        bad = [b"", b"{", b"[]", b"[1]", b'"s"', b"5", b"null", b"true", b'{"a": NaN}', b'{"a": Infinity}',
               b'{"a": -Infinity}', b'{"a": 1e999}', b'{"a": -1e999}', b"{'a': 1}", b'{"a": 1,}', b'{"a": 01}',
               b'\xef\xbb\xbf{"a": 1}', b'{"a": "\xff"}', b'{"a": 1} trailing', b'{"a": 1}{"b": 2}', b"\x00",
               b'{"minutes": 5} // comment']
        for body in bad:
            status, _, out = self.post_raw("/api/pause", body)
            if body == b"":
                self.assertEqual(status, 400, body)  # an empty body is an empty request: missing fields
                self.assertEqual(json.loads(out)["error"]["code"], "bad_request")
                continue
            self.assertEqual(status, 400, body)
            self.assertEqual(json.loads(out)["error"]["code"], "bad_json", body)
        self.assertEqual(self.post_raw("/api/pause", b'{"minutes": 5}')[0], 200)

    def test_nan_cannot_reach_a_handler_through_any_route(self):
        for route in [r for r in api.ROUTES if r.method != "GET"]:
            for body in (b'{"ts": NaN, "start": NaN, "end": Infinity, "minutes": NaN}', b'{"a": 1e999}'):
                status, _, out = self.post_raw(concrete(route.template), body, method=route.method,
                                               token={"ingest": "ingest", "mcp": "mcp"}.get(route.auth, "ui"))
                if route.auth == "none":
                    continue
                self.assertEqual((status, json.loads(out)["error"]["code"]), (400, "bad_json"), route.template)

    def test_nesting_is_limited_to_20_levels(self):
        def nested(depth: int) -> bytes:
            return b'{"a":' * depth + b"1" + b"}" * depth

        status, _, out = self.post_raw("/api/settings", nested(21), method="PUT")
        self.assertEqual((status, json.loads(out)["error"]["code"]), (400, "bad_json"))
        status, _, out = self.post_raw("/api/pause", b'{"minutes": 5, "x": ' + b"[" * 25 + b"]" * 25 + b"}")
        self.assertEqual((status, json.loads(out)["error"]["code"]), (400, "bad_json"))
        status, _, out = self.post_raw("/api/settings", nested(20), method="PUT")
        self.assertNotEqual(json.loads(out)["error"]["code"], "bad_json")  # depth 20 is parsed (and refused as a setting)

    def test_extremely_deep_json_cannot_crash_the_server(self):
        for body in (b'{"a":' * 150000 + b"1" + b"}" * 150000, b'{"a": ' + b"[" * 150000 + b"]" * 150000 + b"}"):
            status, _, out = self.post_raw("/api/pause", body)
            self.assertIn(status, (400, 413))
        self.assertEqual(self.h.get("/api/health", token=None).status, 200)

    def test_huge_number_literals_are_refused_or_handled(self):
        status, _, out = self.post_raw("/api/pause", b'{"minutes": ' + b"9" * 5000 + b"}")
        self.assertIn(status, (200, 400))
        self.assertEqual(self.h.get("/api/health", token=None).status, 200)

    def test_get_with_a_body_is_not_processed(self):
        data = self.request_bytes("GET", "/api/status", extra=["Content-Length: 5", "Authorization: Bearer " + self.h.ui_token],
                                  body=b"hello")
        self.assertEqual(self.raw_status(data)[0], 200)


class StrictFlagTests(SecCase):
    """Security-relevant flags must be exactly JSON ``true``; nothing truthy-ish may pass."""

    fake_op = True
    TRUTHY = ("true", "True", "1", 1, 1.0, "yes", "on", [True], {"v": True}, [], {}, "")

    def test_confirm_flags(self):
        h = self.h
        h.add_segment(at(TUE, 9), at(TUE, 10), title="TitleToScrub")
        for value in self.TRUTHY:
            self.err(h.post("/api/maintenance/scrub", {"match": "TitleToScrub", "confirm": value}), 400, "confirm_required")
            self.err(h.post("/api/integrations/vscode/apply", {"confirm": value}), 400, "confirm_required")
            self.err(h.post("/api/push/execute", {"plan_id": "p_x", "confirm": value}), 400, "confirm_required")
            r = h.post("/api/maintenance/purge", {"before": TUE, "confirm": value})
            self.assertTrue(r.status == 400 or r.json["dry_run"] is True, (value, r.text[:200]))
        self.assertEqual(h.db().execute("SELECT COUNT(*) FROM segments WHERE title IS NOT NULL").fetchone()[0], 1)
        self.assertEqual(list((h.root / "vscode").iterdir()), [])
        self.assertEqual(h.fake.posts, [])

    def test_safety_confirmation_in_settings(self):
        for value in self.TRUTHY:
            r = self.h.request("PUT", "/api/settings", {"push": {"allow_weekends": True}, "confirm_safety_change": value})
            self.err(r, 400, "bad_settings")
        self.assertFalse(config.get(config.load(), "push.allow_weekends"))

    def test_other_flags_reject_non_booleans(self):
        for value in ("true", 1, "yes", [], {"a": 1}):
            self.assertEqual(self.h.post(f"/api/days/{TUE}/dismiss", {"dismissed": value}).status, 400)
            self.assertEqual(self.h.post("/api/assign", {"action": "ignore", "persist": value,
                                                          "clauses": [{"app": "vscode"}]}).status, 400)
            self.assertEqual(self.h.post("/api/push/preview", {"from": MON, "to": WED, "include_today": value}).status, 400)
            self.assertEqual(self.h.post("/api/pause", {"resume": value}).status, 400)


class RangeBoundsTests(SecCase):
    def test_huge_and_hostile_ranges(self):
        for q in ("from=2000-01-01&to=2100-12-31", "from=0000-01-01&to=9999-12-31", "from=2025-01-01&to=2026-12-31",
                  f"from={THU}&to={MON}", "from=%00&to=%00", "from=2026-12-01&to=2026-12-01%0a", "from=2026-1-1&to=2026-12-3",
                  "from=%D9%A1%D9%A2%D9%A3%D9%A4-12-01&to=2026-12-03"):  # Arabic-Indic digits are not accepted
            r = self.h.get("/api/days?" + q)
            self.assertEqual((r.status, r.error_code), (400, "bad_range"), q)
        r = self.h.post("/api/push/preview", {"from": "2026-10-01", "to": "2026-12-03"})
        self.assertEqual(r.status, 400)  # over 31 days (and OpenProject is not even configured here)

    def test_ranges_lists_are_bounded(self):
        rng = {"start": at(TUE, 9), "end": at(TUE, 10)}
        r = self.h.post("/api/unassign", {"ranges": [rng] * 1001})
        self.err(r, 400, "bad_range")
        r = self.h.post("/api/unassign", {"ranges": [rng] * 1000})
        self.assertEqual(r.status, 200)
        for bad in ({"start": 1e300, "end": 2e300}, {"start": -1e300, "end": 1}):
            self.err(self.h.post("/api/unassign", {"ranges": [bad]}), 400, "bad_range")


# --------------------------------------------------------------------------- static files


class StaticTests(SecCase):
    def test_traversal_and_encoded_variants_are_refused(self):
        targets = ["/../../etc/passwd", "/..%2f..%2fetc/passwd", "/%2e%2e/%2e%2e/etc/passwd", "/%2E%2E%2Fetc/passwd",
                   "/..\\..\\etc\\passwd", "/%5c..%5cetc", "/%5C", "/views/../index.html", "/views/%2e%2e/index.html",
                   "/index.html%00.png", "/%00", "/....//....//etc/passwd", "/..;/etc/passwd", "/app.js/..",
                   "/./index.html", "/views/./timeline.js"]
        for target in targets:
            status, headers, body = self.raw_status(self.request_bytes("GET", target))
            self.assertIn(status, (400, 404), target)
            self.assertNotIn(b"root:", body)
            self.assertEqual(headers.get("x-frame-options"), "DENY", target)
        self.assertEqual(self.raw_status(self.request_bytes("GET", "/..%2f"))[0], 400)

    def test_raw_nul_and_backslash_in_the_path(self):
        for target in ("/index.html\x00", "/a\\b"):
            status, _, _ = self.raw_status(self.request_bytes("GET", target))
            self.assertIn(status, (400, 404))

    def test_only_get_and_head(self):
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            r = self.h.request(method, "/", {}, token=None)
            self.err(r, 405, "method_not_allowed")
            self.assertEqual(r.headers["allow"], "GET, HEAD")

    def test_unknown_and_hidden_paths(self):
        for path in ("/nope", "/views", "/views/", "/.git/config", "/.env", "/server.py", "/api", "/static/x"):
            r = self.h.get(path, token=None)
            self.assertIn(r.status, (401, 404), path)
            self.headers_ok(r)

    def test_assets_are_served_with_the_right_type(self):
        r = self.h.get("/app.js", token=None)
        self.assertEqual(r.headers["content-type"], "text/javascript; charset=utf-8")
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        r = self.h.get("/styles.css", token=None)
        self.assertEqual(r.headers["content-type"], "text/css; charset=utf-8")
        self.assertEqual(self.h.get("/views/timeline.js", token=None).status, 200)

    def test_the_map_is_built_at_start_and_files_cannot_escape_the_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "web"
            (root / "sub").mkdir(parents=True)
            (root / "index.html").write_text("<html>home</html>")
            (root / "sub" / "a.js").write_text("a")
            (root / "sub" / "b.bin").write_text("unknown extension")
            (root / ".hidden.js").write_text("hidden")
            (root / ".dir").mkdir()
            (root / ".dir" / "x.js").write_text("hidden dir")
            outside = Path(tmp) / "secret.js"
            outside.write_text("SECRET")
            (root / "link.js").symlink_to(outside)
            (root / "dirlink").symlink_to(Path(tmp), target_is_directory=True)
            built = server.build_static_map(root)
            self.assertEqual(sorted(built), ["/", "/index.html", "/sub/a.js"])
            self.assertEqual(built["/"][0], b"<html>home</html>")
            with mock.patch.object(server, "MAX_STATIC_BYTES", 3):
                self.assertEqual(sorted(server.build_static_map(root)), ["/sub/a.js"])
            self.assertEqual(server.build_static_map(Path(tmp) / "missing"), {})

    def test_files_added_after_start_are_not_served(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<html>v1</html>")
            srv = server.make_server(self.h.tracker, port=0, static=server.build_static_map(root))
            import threading
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)
            t.start()
            try:
                port = srv.server_address[1]
                (root / "index.html").write_text("<html>v2 changed on disk</html>")
                (root / "new.js").write_text("late")
                import http.client
                for path, expected in (("/", b"<html>v1</html>"), ("/new.js", None)):
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        c.request("GET", path)
                        resp = c.getresponse()
                        body = resp.read()
                    finally:
                        c.close()
                    self.assertEqual(resp.status, 200 if expected else 404)
                    if expected:
                        self.assertEqual(body, expected)
            finally:
                srv.shutdown()
                t.join(5)
                srv.server_close()

    def test_binding_is_loopback_only(self):
        self.assertEqual(self.h.server.server_address[0], "127.0.0.1")
        for host in ("0.0.0.0", "", "::", "192.168.1.5", "example.com"):
            with self.assertRaises(ValueError):
                server.make_server(self.h.tracker, host=host, port=0)


# --------------------------------------------------------------------------- headers on every answer


class HeaderTests(SecCase):
    def test_security_headers_on_every_kind_of_answer(self):
        h = self.h
        answers = [
            h.get("/api/health", token=None), h.get("/api/status"), h.get("/api/status", token=None),
            h.get("/api/nope"), h.request("PUT", "/api/status", {}), h.request("OPTIONS", "/api/status"),
            h.get("/api/status", headers={"Origin": "https://evil.example"}), h.get("/api/day?date=bad"),
            h.post("/api/pause", None, raw_body=b"{", content_type="application/json"),
            h.post("/api/pause", {"minutes": 5}), h.post("/api/pause", {}, content_type="text/plain"),
            h.get("/", token=None), h.get("/app.js", token=None), h.get("/missing.js", token=None),
            h.request("HEAD", "/", token=None), h.request("POST", "/", {}, token=None),
            h.get(f"/api/export?from={MON}&to={THU}"), h.get(f"/api/export?from={MON}&to={THU}&format=json"),
            h.post("/api/ingest/window", h.window_payload(), token="ingest"),
            h.post("/api/ingest/window", h.window_payload(), token=None),
        ]
        statuses = {a.status for a in answers}
        self.assertTrue({200, 400, 401, 403, 404, 405, 415} <= statuses, statuses)
        for a in answers:
            self.headers_ok(a)

    def test_json_content_type_on_api_answers(self):
        for r in (self.h.get("/api/status"), self.h.get("/api/status", token=None), self.h.get("/api/nope"),
                  self.h.get("/api/health", token=None)):
            self.assertEqual(r.headers["content-type"], "application/json; charset=utf-8")

    def test_error_body_shape(self):
        for r in (self.h.get("/api/status", token=None), self.h.get("/api/nope"), self.h.get("/api/day?date=x"),
                  self.h.request("PUT", "/api/status", {})):
            body = r.json
            self.assertEqual(list(body), ["error"])
            self.assertEqual(set(body["error"]), {"code", "message", "details"})
            self.assertRegex(body["error"]["code"], r"^[a-z][a-z0-9_]*$")
            self.assertIsInstance(body["error"]["message"], str)
            self.assertIsInstance(body["error"]["details"], dict)

    def test_no_server_banner_or_python_version(self):
        r = self.h.get("/api/health", token=None)
        self.assertNotIn("python", json.dumps(r.header_list).lower())
        self.assertEqual(r.headers.get("server"), "Kiply")

    def test_internal_errors_hide_details(self):
        with mock.patch.object(api, "h_status", side_effect=RuntimeError("secret-internal-detail /home/user/x")):
            routes = tuple(api.Route(r.method, r.template, api.h_status if r.template == "/api/status" else r.handler,
                                     r.auth, r.regex, r.body_limit) for r in api.ROUTES)
            with mock.patch.object(api, "ROUTES", routes):
                r = self.h.get("/api/status")
        self.err(r, 500, "internal_error")
        self.assertNotIn("secret-internal-detail", r.text)
        self.assertNotIn("/home/user", r.text)
        self.assertNotIn("secret-internal-detail", self.h.logs.text)
        self.assertIn("RuntimeError", self.h.logs.text)  # the class name is logged, never the text
        self.assertEqual(self.h.get("/api/status").status, 200)  # the server survived


# --------------------------------------------------------------------------- secrets and logs


class SecretsTests(SecCase):
    fake_op = True

    def sweep(self) -> list[str]:
        """Drive a representative mix of successful and failing calls with unmistakable canary strings."""
        h = self.h
        self.title = "CANARY-TITLE-7f3a9c"
        self.url = "https://canary-host-7f3a9c.example/path-7f3a9c?q=7f3a9c"
        h.add_segment(at(TUE, 9), at(TUE, 11), title=self.title)
        for back in (30, 20, 10, 0):
            h.post("/api/ingest/window", h.window_payload(ts=h.clock() - back, title=self.title + " - atlas - Visual Studio Code"),
                   token="ingest")
        h.post("/api/ingest/browser", h.browser_payload(url=self.url, title=self.title), token="ingest")
        h.post("/api/ingest/window", h.window_payload(ts=0), token="ingest")
        h.post("/api/assign", {"action": "assign", "persist": True, "clauses": [{"app": "vscode", "project": "atlas"}],
                               "wp": {"id": WP_A, "subject": self.title}})
        h.post("/api/blocks", {"start": at(TUE, 14), "end": at(TUE, 15), "title": self.title})
        for path in ("/api/status", f"/api/day?date={TUE}", f"/api/days?from={MON}&to={THU}", "/api/settings",
                     "/api/rules", f"/api/activities?from={MON}&to={THU}", "/api/open", "/api/diagnostics/titles",
                     "/api/op/work-packages", "/api/op/work-packages/4217", "/api/op/activities?wp_id=4217",
                     "/api/pushes", "/api/integrations/vscode", f"/api/export?from={MON}&to={THU}",
                     f"/api/suggestions?from={MON}&to={THU}"):
            h.get(path)
        h.post("/api/op/test", {})
        h.post("/api/op/test", {"api_key": "candidate-key-0123456789", "base_url": h.fake.base_url})
        h.post("/api/push/preview", {"from": MON, "to": WED})
        h.request("PUT", "/api/settings", {"push": {"round_minutes": 30}})
        h.request("PUT", "/api/settings", {"openproject": {"api_key": "another-secret-key-0123456789"}})
        h.request("PUT", "/api/settings", {"server": {"port": 1}})
        h.fake.inject("drop", method="GET", path=r"/work_packages", times=None)
        h.get("/api/op/work-packages")
        h.post("/api/assign", {"action": "assign", "persist": True, "clauses": [{"app": "vscode", "project": "x"}],
                               "wp": {"id": WP_A}})
        h.fake.clear_injections()
        h.fake.inject("status", method="GET", path=r"/work_packages", times=None, code=401)
        h.get("/api/op/work-packages")
        h.get("/api/status", token="wrong")
        h.get("/api/status", headers={"Origin": "https://evil.example"})
        h.get(f"/api/day?date={self.title}")
        return [t for _m, _p, r in h.responses for t in (r.text,)]

    def test_no_secret_in_any_response_body_or_header(self):
        self.sweep()
        h = self.h
        secrets = {"OpenProject API key": h.fake.api_key, "candidate key": "candidate-key-0123456789",
                   "replacement key": "another-secret-key-0123456789"}
        for method, path, r in h.responses:
            haystack = r.text + json.dumps(r.header_list)
            for name, secret in secrets.items():
                self.assertNotIn(secret, haystack, f"{name} in {method} {path}")
            if path != "/api/settings/connection-info":
                self.assertNotIn(h.ingest_token, haystack, f"ingest token in {method} {path}")
            self.assertNotIn(h.ui_token, haystack, f"UI token in {method} {path}")
            self.assertNotIn(h.fake.base_url, r.text if r.status >= 400 else "", f"OP URL in error {method} {path}")

    def test_the_connection_info_endpoint_returns_only_the_ingest_token(self):
        r = self.h.get("/api/settings/connection-info")
        self.assertEqual(set(r.json), {"url", "token"})
        self.assertEqual(r.json["token"], self.h.ingest_token)
        self.assertNotIn(self.h.ui_token, r.text)

    def test_logs_carry_only_method_route_and_status(self):
        self.sweep()
        log_text = self.h.logs.text
        pattern = re.compile(r"^(?:[A-Z]+|-) (?:/[a-z0-9/<>_.-]*|static|-) [0-9]{3}$")
        request_lines = [rec for rec in self.h.logs.lines if re.match(r"^[A-Z-]+ \S+ \d{3}$", rec)]
        self.assertGreater(len(request_lines), 25)
        for line in request_lines:
            self.assertRegex(line, pattern)
        for needle in ("CANARY", "7f3a9c", "canary-host", self.h.fake.api_key, self.h.ingest_token, self.h.ui_token,
                       "candidate-key", "another-secret-key", "Bearer", "evil.example", "?q=", "from=", "date="):
            self.assertNotIn(needle, log_text, needle)

    def test_route_templates_not_concrete_paths_are_logged(self):
        self.h.post(f"/api/days/{TUE}/dismiss", {"dismissed": False})
        self.h.request("DELETE", "/api/rules/4242")
        self.h.get("/api/op/work-packages/APEX-17")
        text = self.h.logs.text
        self.assertIn("POST /api/days/<date>/dismiss 200", text)
        self.assertIn("DELETE /api/rules/<id> 404", text)
        self.assertIn("GET /api/op/work-packages/<ref> 200", text)
        self.assertNotIn(TUE, text)
        self.assertNotIn("4242", text)
        self.assertNotIn("APEX-17", text)

    def test_nothing_is_written_to_stderr_by_the_http_layer(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), contextlib.redirect_stdout(io.StringIO()):
            self.h.get("/api/status")
            self.h.get("/api/status", token=None)
            self.h.get("/nope", token=None)
            self.h.raw(b"GARBAGE\r\n\r\n")
            self.h.request("OPTIONS", "/api/status")
        self.assertEqual(buf.getvalue(), "")

    def test_invalid_titles_and_urls_are_not_logged_when_ingest_fails(self):
        payload = self.h.browser_payload(url="https://canary-host-7f3a9c.example/x", title="CANARY-TITLE-7f3a9c")
        payload["ts"] = 0
        self.h.post("/api/ingest/browser", payload, token="ingest")
        payload["ts"] = self.h.clock()
        payload["instance"] = "bad instance with spaces"
        self.h.post("/api/ingest/browser", payload, token="ingest")
        self.assertNotIn("CANARY", self.h.logs.text)
        self.assertNotIn("canary-host", self.h.logs.text)

    def test_key_is_never_returned_when_saved_or_read_back(self):
        key = "never-return-this-key-0123456789"
        r = self.h.request("PUT", "/api/settings", {"openproject": {"api_key": key}})
        self.assertNotIn(key, r.text)
        for path in ("/api/settings", "/api/status"):
            self.assertNotIn(key, self.h.get(path).text)
        self.assertNotIn("api_key\":", self.h.get("/api/settings").text.replace("api_key_set", "").replace("api_key_source", ""))
        self.assertNotIn(key, self.h.logs.text)
        self.assertNotIn(key, config.config_file().read_text())

    def test_private_files_are_owner_only(self):
        for path in (config.config_file(), config.secrets_file(), config.token_file(), config.ui_token_file(),
                     config.extension_file()):
            if path.exists():
                self.assertEqual(path.stat().st_mode & 0o077, 0, path.name)


# --------------------------------------------------------------------------- SEC-01 / OPE-08: bounded resources


class ResourceLimitTests(unittest.TestCase):
    """Any local process can reach 127.0.0.1 without a token. The 32-slot semaphore was taken only after the headers had
    been read, a thread was started for every accepted connection, and the 10 s timeout applied to each ``recv``: one byte
    every few seconds held a thread and a descriptor for ever, and at the descriptor limit the accept loop spun."""

    def trickle_until_closed(self, port: int, head: bytes, *, every: float = 0.2, limit: float = 6.0) -> float | None:
        """Send ``head`` then one byte every ``every`` seconds; the time until the server hangs up, or None."""
        with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
            s.sendall(head)
            s.settimeout(every)
            start = time.monotonic()
            while time.monotonic() - start < limit:
                try:
                    chunk = s.recv(4096)  # an error answer may arrive first: keep reading until the end of the stream
                except TimeoutError:
                    chunk = None
                except OSError:
                    return time.monotonic() - start
                if chunk == b"":
                    return time.monotonic() - start
                try:
                    s.sendall(b"a")
                except OSError:
                    return time.monotonic() - start
        return None

    def test_the_header_block_is_bounded(self):
        h = Harness(self)
        pad = ["X-Pad-%d: %s" % (i, "v" * 900) for i in range(40)]  # about 37 KB in 40 lines: under http.client's own limits
        data = ("GET /api/health HTTP/1.0\r\n" + h.host_line() + "\r\n" + "\r\n".join(pad) + "\r\n\r\n").encode()
        out = h.raw(data)
        self.assertTrue(out.startswith(b"HTTP/1.0 431"), out[:40])
        self.assertIn(b"headers_too_large", out)
        self.assertEqual(h.get("/api/health", token=None).status, 200)
        # a browser's real header block is a few hundred bytes: well inside the bound
        modest = ["User-Agent: " + "Mozilla/5.0 " * 20, "Accept: */*", "Accept-Language: en", "Referer: http://127.0.0.1/",
                  "Cookie: " + "a=b; " * 100]
        status, _, _ = h.raw_request(["GET /api/health HTTP/1.0", h.host_line(), *modest])
        self.assertEqual(status, 200)

    def test_a_client_that_trickles_its_headers_is_cut_off_at_the_total_deadline(self):
        with mock.patch.object(server, "REQUEST_DEADLINE_S", 1.0):
            h = Harness(self)
            closed = self.trickle_until_closed(h.port, b"GET /api/health HTTP/1.0\r\nX-Slow: ")
        self.assertIsNotNone(closed, "the connection stayed open for 6 s: one byte per recv defeats the per-recv timeout")
        self.assertLess(closed, 3.0)

    def test_a_slow_body_gives_its_handler_slot_back(self):
        with mock.patch.object(server, "BODY_DEADLINE_S", 1.0):
            h = Harness(self)
            head = ("POST /api/ingest/window HTTP/1.0\r\n" + h.host_line() + "\r\nX-Kiply-Token: " + h.ingest_token
                    + "\r\nContent-Type: application/json\r\nContent-Length: 5000\r\n\r\n").encode()
            with socket.create_connection(("127.0.0.1", h.port), timeout=2) as s:
                s.sendall(head)
                end = time.monotonic() + 0.5
                while time.monotonic() < end:
                    s.sendall(b" ")
                    time.sleep(0.1)
                self.assertEqual(h.server.sem._value, 31, "the slow body holds a slot while it is allowed to")  # noqa: SLF001
                end = time.monotonic() + 1.7
                try:
                    while time.monotonic() < end:
                        s.sendall(b" ")
                        time.sleep(0.1)
                except OSError:
                    pass  # the server already hung up: fine
                self.assertEqual(h.server.sem._value, 32, "the slot was not given back after the body deadline")  # noqa: SLF001
        self.assertEqual(h.post("/api/ingest/window", h.window_payload(), token="ingest").status, 200)

    def test_the_drain_after_an_early_answer_is_bounded_too(self):
        with mock.patch.object(server, "REQUEST_DEADLINE_S", 1.0):
            h = Harness(self)
            head = ("POST /api/assign HTTP/1.0\r\n" + h.host_line() + "\r\nContent-Type: application/json\r\n"
                    "Content-Length: 100000\r\n\r\n").encode()  # no token: answered 401 at once, the body is drained
            closed = self.trickle_until_closed(h.port, head)
        self.assertIsNotNone(closed, "an unauthenticated client kept a thread for ever by trickling the body that is drained")
        self.assertLess(closed, 3.0)

    def test_a_slow_reader_still_gets_the_whole_answer_after_the_head_deadline_ran_down(self):
        """The reader shrinks the socket timeout to what is left of the head deadline; a response written with that timeout
        would be cut for a client that is slow to read it."""
        with mock.patch.object(server, "REQUEST_DEADLINE_S", 1.5):
            h = Harness(self)
            h.server.static["/big.txt"] = (b"x" * 7_000_000, "text/plain; charset=utf-8")
            s = socket.socket()
            self.addCleanup(s.close)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)  # the answer cannot fit in the buffers: the server blocks
            s.settimeout(10)
            s.connect(("127.0.0.1", h.port))
            s.sendall(("GET /big.txt HTTP/1.0\r\n" + h.host_line() + "\r\n\r\n").encode())
            time.sleep(2.2)  # longer than the 1.5 s the deadline had left when the last byte of the head arrived
            total = 0
            while True:
                chunk = s.recv(1 << 16)
                if not chunk:
                    break
                total += len(chunk)
        self.assertGreater(total, 7_000_000, "the answer was cut short")

    def test_a_refused_oversized_head_still_gets_its_answer(self):
        """The head is cut off after 16 KiB, long before the client has finished sending; the 431 must still arrive."""
        h = Harness(self)
        pad = "".join("X-Pad-%d: %s\r\n" % (i, "v" * 900) for i in range(600))  # about 540 KB
        data = ("GET /api/health HTTP/1.0\r\n" + h.host_line() + "\r\n" + pad + "\r\n").encode()
        for _ in range(5):
            out = h.raw(data)
            self.assertTrue(out.startswith(b"HTTP/1.0 431"), out[:40])

    def test_connections_are_capped_before_a_thread_exists(self):
        with mock.patch.object(server, "MAX_CONNECTIONS", 4):
            h = Harness(self)
        time.sleep(0.2)
        base = threading.active_count()
        socks = [socket.create_connection(("127.0.0.1", h.port)) for _ in range(12)]
        self.addCleanup(lambda: [s.close() for s in socks])
        time.sleep(0.6)
        self.assertLessEqual(threading.active_count() - base, 4)
        hung_up = 0
        for s in socks:
            s.settimeout(0.3)
            try:
                data = s.recv(4000)
            except TimeoutError:
                continue  # an accepted, idle connection: it is waiting for its request
            except ConnectionResetError:
                hung_up += 1
                continue
            if data.startswith(b"HTTP/1.0 503"):
                self.assertIn(b"X-Frame-Options: DENY", data, "the canned answer carries the same hardening headers")
                self.assertIn(b'"code":"busy"', data)
            if data == b"" or data.startswith(b"HTTP/1.0 503"):
                hung_up += 1
        self.assertGreaterEqual(hung_up, 8, "the surplus connections must be refused at once, not queued")
        for s in socks:
            s.close()
        for _ in range(30):  # the idle ones are gone: the daemon answers again
            if h.get("/api/health", token=None, timeout=2).status == 200:
                break
            time.sleep(0.1)
        self.assertEqual(h.get("/api/health", token=None).status, 200)

    def test_the_connection_slot_is_given_back_when_the_request_ends(self):
        with mock.patch.object(server, "MAX_CONNECTIONS", 2):
            h = Harness(self)
        for _ in range(8):  # more requests than slots, one after the other: a leaked slot would refuse the third
            self.assertEqual(h.get("/api/health", token=None).status, 200)

    def test_a_thread_that_cannot_be_started_gives_its_connection_slot_back(self):
        with mock.patch.object(server, "MAX_CONNECTIONS", 2):
            h = Harness(self)
        with mock.patch.object(socketserver.ThreadingMixIn, "process_request", side_effect=RuntimeError("cannot start thread")):
            for _ in range(6):  # more failures than slots: a leaked slot would leave the server refusing everything
                with socket.create_connection(("127.0.0.1", h.port), timeout=2) as s:
                    s.settimeout(1)
                    with contextlib.suppress(OSError):
                        s.recv(10)
        for _ in range(4):
            self.assertEqual(h.get("/api/health", token=None).status, 200)

    def test_out_of_descriptors_does_not_spin_the_accept_loop(self):
        h = Harness(self)
        calls: list[int] = []

        def failing(self_):
            calls.append(1)
            raise OSError(errno.EMFILE, "Too many open files")

        with mock.patch.object(socketserver.TCPServer, "get_request", failing):
            pending = socket.create_connection(("127.0.0.1", h.port))  # stays in the backlog: the listener stays readable
            self.addCleanup(pending.close)
            time.sleep(0.6)
            n = len(calls)
        self.assertGreater(n, 0)
        self.assertLess(n, 25, f"{n} accept attempts in 0.6 s: the loop is busy-waiting on EMFILE")


if __name__ == "__main__":
    unittest.main()
