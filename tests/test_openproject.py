"""OpenProject client: transport hardening, the request gate, every read method and the one guarded write.

Everything runs against tests/fake_op_server.py (loopback, ``KIPLY_ALLOW_INSECURE_OP=1``); the real OpenProject is
never contacted.  This suite is part of the safety net of the whole product: the client is the only code that can
write to a shared company system."""

import base64
import copy
import gzip
import io
import json
import logging
import os
import pickle
import random
import ssl
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_op_server import FakeOP, ROOTS, fmt_hours  # noqa: E402
from kiply import config  # noqa: E402
from kiply import openproject as opmod  # noqa: E402
from kiply.openproject import (  # noqa: E402
    OPAmbiguousError, OPApprovalError, OPAuthError, OPConflictError, OPError, OPNetworkError, OPNotFound,
    OPPermissionError, OPQueryError, OPRequestRefused, OPValidationError, OpenProjectClient)

OP_HOST = "openproject.acme.example"  # the synthetic OpenProject host a user would trust (nothing is trusted by default)


class ManualClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def flt(*items):
    return json.dumps(list(items))


class Base(unittest.TestCase):
    API_KEY = "fake-api-key-0123456789abcdef"

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in ("KIPLY_ALLOW_INSECURE_OP", "HTTP_PROXY", "http_proxy",
                                                          "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")}
        os.environ["KIPLY_ALLOW_INSECURE_OP"] = "1"
        self.addCleanup(self._restore_env)
        self.fake = FakeOP(self.API_KEY).start()
        self.addCleanup(self.fake.stop)
        self.clock = ManualClock()
        self.sleeps = []
        self.client = self.make()

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def make(self, **kw):
        kw.setdefault("timeout", 3)
        kw.setdefault("allowed_project_ids", ROOTS)
        kw.setdefault("retries", 0)
        kw.setdefault("sleep", self.sleeps.append)
        kw.setdefault("clock", self.clock)
        return OpenProjectClient(kw.pop("base_url", self.fake.base_url), kw.pop("api_key", self.API_KEY), **kw)

    def count(self, method, path_re):
        return len(self.fake.requests_to(method, path_re))

    def approval(self, **over):
        values = dict(plan_id="p_testplan", entry_id="e1", push_id=1, wp_id=4217, project_id=320, user_id=42,
                      spent_on="2026-12-01", minutes=75, activity_id=116)
        values.update(over)
        return opmod.mint_approval(**values)

    def post_entry(self, client=None, **over):
        """Mint an approval and POST exactly what it approves."""
        values = dict(wp_id=4217, project_id=320, spent_on="2026-12-01", minutes=75, activity_id=116)
        values.update(over)
        comment = values.pop("comment", "Implement the CSV export")
        a = self.approval(**values)
        return (client or self.client).create_time_entry(a, a.wp_id, a.spent_on, a.minutes, comment, a.activity_id)


# ====================================================================== construction and transport


class ConstructionTest(Base):
    def test_base_url_goes_through_validate_base_url(self):
        key = self.API_KEY
        trusted = [OP_HOST]
        for bad in ("https://evil.example", "http://openproject.acme.example", "https://apikey:K@openproject.acme.example",
                    "https://openproject.acme.example@evil.example", "https://openproject.acme.example/?a=1",
                    "ftp://openproject.acme.example", "", "http://evil.example"):
            with self.assertRaises(config.ConfigError, msg=bad):
                OpenProjectClient(bad, key, trusted_hosts=trusted)
        with self.assertRaises(config.ConfigError):  # nothing is trusted by default
            OpenProjectClient("https://openproject.acme.example", key)
        os.environ.pop("KIPLY_ALLOW_INSECURE_OP")
        with self.assertRaises(config.ConfigError):  # loopback http needs the explicit test flag
            OpenProjectClient("http://127.0.0.1:9999", key)
        os.environ["KIPLY_ALLOW_INSECURE_OP"] = "1"
        OpenProjectClient("http://127.0.0.1:9999", key)
        with self.assertRaises(config.ConfigError):
            OpenProjectClient("http://evil.example", key)  # the flag only ever applies to loopback
        c = OpenProjectClient("https://openproject.acme.example/", key, trusted_hosts=trusted)
        self.assertEqual(c.base_url, "https://openproject.acme.example")
        with self.assertRaises(config.ConfigError):  # trusting one host trusts no other
            OpenProjectClient("https://other.example.org", key, trusted_hosts=trusted)
        OpenProjectClient("https://other.example.org", key, trusted_hosts=["other.example.org"])

    def test_api_key_validation_and_strip(self):
        for bad in ("", "   ", None, "has space", "tab\tkey", "naïve-key", "x" * 257, "line\nbreak", 123):
            with self.assertRaises(OPAuthError, msg=repr(bad)):
                self.make(api_key=bad)
        # leading/trailing whitespace and the trailing newline of a key file are stripped (they would make it a 401)
        c = self.make(api_key="  " + self.API_KEY + "\n")
        self.assertEqual(c.me()["id"], 42)

    def test_timeout_is_clamped_to_30_seconds(self):
        self.assertEqual(self.make(timeout=999).timeout, 30.0)
        self.assertEqual(self.make(timeout=0.5).timeout, 0.5)
        for bad in (-1, 0, float("nan"), "x", None):
            self.assertEqual(self.make(timeout=bad).timeout, 20.0, msg=repr(bad))

    def test_allowed_project_ids_must_be_integers(self):
        for bad in ([True], ["100"], [1.5]):
            with self.assertRaises(ValueError):
                self.make(allowed_project_ids=bad)

    def test_opener_has_no_redirects_no_proxies_and_verified_tls(self):
        handlers = self.client._opener.handlers
        redirects = [h for h in handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
        self.assertEqual([type(h) for h in redirects], [opmod.NoRedirectHandler])
        proxies = [h for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertTrue(all(h.proxies == {} for h in proxies))  # an empty ProxyHandler is inert: no env proxies
        https = [h for h in handlers if isinstance(h, urllib.request.HTTPSHandler)]
        self.assertEqual(len(https), 1)
        ctx = https[0]._context
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertFalse(any(isinstance(h, urllib.request.HTTPBasicAuthHandler) for h in handlers))
        self.assertFalse(any(isinstance(h, urllib.request.HTTPCookieProcessor) for h in handlers))

    def test_environment_proxies_are_ignored(self):
        for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
            os.environ[var] = "http://127.0.0.1:9"  # a closed port: using it would fail the request
        self.assertEqual(self.make().me()["id"], 42)

    def test_secret_holder_cannot_be_copied_or_pickled_and_repr_hides_the_key(self):
        c = self.client
        for fn in (pickle.dumps, copy.copy, copy.deepcopy):
            with self.assertRaises(TypeError):
                fn(c)
        text = repr(c) + str(c)
        self.assertNotIn(self.API_KEY, text)
        self.assertNotIn(base64.b64encode(("apikey:" + self.API_KEY).encode()).decode(), text)
        self.assertIn("127.0.0.1", text)
        a = self.approval()
        self.assertNotIn(self.API_KEY, repr(a))

    def test_authorization_header_is_basic_apikey_and_nothing_else_leaks(self):
        self.client.me()
        rec = self.fake.requests[-1]
        self.assertEqual(rec["auth"], "Basic " + base64.b64encode(("apikey:" + self.API_KEY).encode()).decode())
        self.assertIn("gzip", rec["accept_encoding"])


class RequestGateTest(Base):
    def test_only_get_api_v3_and_post_time_entries_pass(self):
        c = self.client
        refused = [
            ("DELETE", "/api/v3/time_entries/1"), ("PUT", "/api/v3/time_entries/1"), ("PATCH", "/api/v3/time_entries/1"),
            ("HEAD", "/api/v3/users/me"), ("OPTIONS", "/api/v3/users/me"), ("POST", "/api/v3/work_packages"),
            ("POST", "/api/v3/time_entries/form"), ("POST", "/api/v3/time_entries/"), ("POST", "/api/v3/time_entries?x=1"),
            ("POST", "/api/v3/time_entries/1"), ("POST", "/api/v3/users/me"), ("POST", "/api/v3/work_packages/4217/form"),
            ("GET", "/api/v2/users/me"), ("GET", "/users/me"), ("GET", "api/v3/users/me"), ("GET", "/api/v3"),
            ("GET", "/api/v3/../../etc/passwd"), ("GET", "/api/v3/%2e%2e/users/me"), ("GET", "/api/v3/./users/me"),
            ("GET", "/api/v3/users/me\n"), ("GET", "/api/v3/users/me\r\nX-Evil: 1"), ("GET", "/api/v3/users/me#frag"),
            ("GET", "http://evil.example/api/v3/users/me"), ("GET", "//evil.example/api/v3/users/me"),
            ("GET", "/api/v3/users/me with space"), ("GET", ""), ("GET", None),
        ]
        for method, path in refused:
            with self.assertRaises(OPRequestRefused, msg=f"{method} {path!r}"):
                c._request(method, path)
        self.assertEqual(self.fake.requests, [])  # nothing reached the server

    def test_get_methods_accepted_case_insensitively_for_the_verb(self):
        self.assertEqual(self.client._request("get", "/api/v3/users/me")["id"], 42)

    def test_post_to_time_entries_needs_the_exact_path_and_is_only_possible_through_the_gate(self):
        data = self.client._request("POST", "/api/v3/time_entries", body={
            "spentOn": "2026-12-01", "hours": "PT15M", "comment": {"format": "plain", "raw": ""},
            "_links": {"entity": {"href": "/api/v3/work_packages/4217"}, "project": {"href": "/api/v3/projects/320"},
                       "user": {"href": "/api/v3/users/42"}}})
        self.assertEqual(data["_type"], "TimeEntry")

    def test_every_public_method_only_issues_get_requests_except_create(self):
        c = self.client
        fake = self.fake
        fake.add_time_entry("2026-12-01", 60, 4217, activity=116)
        c.me(); c.scope_project_ids(); c.available_project_ids(); c.project_identifiers()
        c.search_work_packages("export", scope="all"); c.search_work_packages("", scope="mine")
        c.search_work_packages("", scope="recent")
        c.get_work_package(4217); c.get_work_package("APEX-17"); c.resolve_key("apex-18")
        c.work_packages_by_ids([4217, 4218]); c.time_entries("2026-12-01", "2026-12-02")
        c.logged_minutes_by_day("2026-12-01", "2026-12-02"); c.activities_for(4217)
        c.time_entry_exists(3000); c.calendar("2026-12-01", "2026-12-05"); c.test_connection()
        self.assertTrue(fake.requests)
        self.assertEqual({r["method"] for r in fake.requests}, {"GET"})
        self.assertEqual(fake.posts, [])


class RedirectTest(Base):
    def setUp(self):
        super().setUp()
        self.other = FakeOP("other-key-000000000000").start()  # "another host" that must never be contacted
        self.addCleanup(self.other.stop)

    def test_redirect_to_another_host_raises_and_the_key_is_never_forwarded(self):
        self.fake.inject("redirect", location=self.other.base_url + "/api/v3/users/me", path="/users/me", times=None)
        with self.assertRaises(OPNetworkError) as cm:
            self.client.me()
        self.assertIn("unexpected redirect", str(cm.exception))
        self.assertEqual(self.other.requests, [])
        self.assertEqual(self.count("GET", "/users/me"), 1)  # not retried, not followed

    def test_every_redirect_status_is_refused(self):
        for code in (301, 302, 303, 307, 308):
            self.fake.clear_injections()
            self.fake.inject("redirect", location="/api/v3/users/42", code=code, path="/users/me")
            with self.assertRaises(OPNetworkError, msg=str(code)):
                self.client.me()
        for code in (300, 304, 305):  # statuses urllib would not even follow
            self.fake.clear_injections()
            self.fake.inject("status", code=code, body=b"", path="/users/me")
            with self.assertRaises(OPNetworkError, msg=str(code)):
                self.client.me()
        self.assertEqual(self.other.requests, [])

    def test_redirect_on_the_post_is_ambiguous_not_followed(self):
        self.fake.inject("redirect", location=self.other.base_url + "/api/v3/time_entries", method="POST", code=307)
        with self.assertRaises(OPAmbiguousError):
            self.post_entry()
        self.assertEqual(self.other.requests, [])
        self.assertEqual(self.count("POST", "/time_entries"), 1)


class ResponseHandlingTest(Base):
    def test_response_cap_is_5_mib(self):
        self.assertEqual(opmod.MAX_RESPONSE_BYTES, 5 * 1024 * 1024)

    def test_oversized_content_length_is_rejected_without_reading(self):
        self.fake.inject("oversize", path="/users/me", size=opmod.MAX_RESPONSE_BYTES + 1)
        with self.assertRaises(OPNetworkError) as cm:
            self.client.me()
        self.assertIn("too large", str(cm.exception))

    def test_oversized_stream_without_content_length_is_cut_off(self):
        self.fake.inject("oversize_stream", path="/users/me", chunks=120)  # 120 x 64 KiB = 7.5 MiB
        with self.assertRaises(OPNetworkError) as cm:
            self.client.me()
        self.assertIn("too large", str(cm.exception))

    def test_gzip_is_decoded_and_bombs_are_capped(self):
        for n in range(1200):
            self.fake.add_time_entry("2026-12-01", 1, 4217, comment="x" * 40)
        entries = self.client.time_entries("2026-12-01", "2026-12-01")
        self.assertEqual(len(entries), 1200)  # large pages travel gzip-compressed by the fake
        self.fake.inject("gzipbomb", path="/users/me")
        with self.assertRaises(OPNetworkError) as cm:
            self.client.me(refresh=True)
        self.assertIn("too large", str(cm.exception))
        self.fake.inject("badgzip", path="/users/me")
        with self.assertRaises(OPNetworkError):
            self.client.me(refresh=True)

    def test_malformed_truncated_and_non_object_bodies_raise_network_error(self):
        self.fake.inject("malformed", path="/users/me")
        with self.assertRaises(OPNetworkError) as cm:
            self.client.me()
        self.assertIn("unparsable", str(cm.exception))
        self.fake.inject("truncate", path="/users/me")
        with self.assertRaises(OPNetworkError):
            self.client.me()
        self.fake.inject("status", code=200, body=b"[1, 2]", path="/users/me")
        with self.assertRaises(OPNetworkError):
            self.client.me()
        self.fake.inject("status", code=200, body=b'{"id": NaN}', path="/users/me")
        with self.assertRaises(OPNetworkError):  # NaN/Infinity constants are rejected
            self.client.me()
        self.fake.inject("status", code=200, body=b"\xff\xfe", path="/users/me")
        with self.assertRaises(OPNetworkError):
            self.client.me()

    def test_timeout_on_a_get_is_a_network_error_and_is_not_retried(self):
        c = self.make(timeout=0.15, retries=2)
        self.fake.inject("sleep", seconds=0.6, path="/users/me", times=None)
        started = time.monotonic()
        with self.assertRaises(OPNetworkError) as cm:
            c.me()
        self.assertIn("timed out", str(cm.exception))
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(self.count("GET", "/users/me"), 1)

    def test_slow_drip_is_cut_by_the_total_time_budget(self):
        c = self.make(timeout=0.15)
        self.fake.inject("slow", path="/users/me", interval=0.05, count=60)
        started = time.monotonic()
        with self.assertRaises(OPNetworkError) as cm:
            c.me()
        self.assertIn("too slow", str(cm.exception))
        self.assertLess(time.monotonic() - started, 2.0)

    def test_dropped_connection_is_a_network_error(self):
        self.fake.inject("drop", path="/users/me")
        with self.assertRaises(OPNetworkError) as cm:
            self.client.me()
        self.assertIn("connection lost", str(cm.exception))

    def test_connection_refused(self):
        c = self.make()
        self.fake.stop()
        with self.assertRaises(OPNetworkError) as cm:
            c.me()
        self.assertIn("refused", str(cm.exception))
        self.assertEqual(c.test_connection(), {"ok": False, "code": "network", "message": "OpenProject is unreachable"})


class ErrorMappingTest(Base):
    def err(self, code, body=None, path="/users/me", **kw):
        self.fake.clear_injections()
        self.fake.inject("status", code=code, body=body if body is not None else {}, path=path, **kw)

    def test_status_to_exception_mapping(self):
        cases = [(400, OPQueryError), (401, OPAuthError), (403, OPPermissionError), (404, OPNotFound),
                 (409, OPConflictError), (422, OPValidationError)]
        for code, cls in cases:
            self.err(code, {"_type": "Error", "errorIdentifier": "urn:openproject-org:api:v3:errors:Foo",
                            "message": "nope"})
            with self.assertRaises(cls, msg=str(code)) as cm:
                self.client.me()
            self.assertEqual((cm.exception.status, cm.exception.code), (code, "Foo"))
            self.assertEqual(str(cm.exception), f"OpenProject HTTP {code}: nope")
        for code in (500, 502, 503, 504, 429):
            self.err(code, {"message": "server trouble"})
            with self.assertRaises(OPNetworkError, msg=str(code)) as cm:
                self.client.me()
            self.assertEqual(cm.exception.status, code)
        self.err(418, {"message": "teapot"})
        with self.assertRaises(OPError) as cm:
            self.client.me()
        self.assertEqual(type(cm.exception), OPError)

    def test_messages_are_truncated_cleaned_and_never_include_raw_bodies(self):
        self.err(404, {"message": "x" * 1000})
        with self.assertRaises(OPNotFound) as cm:
            self.client.me()
        self.assertLessEqual(len(str(cm.exception)), len("OpenProject HTTP 404: ") + 300)
        self.err(404, {"message": "a\r\nb\x00c\x1b[31md e   f"})
        with self.assertRaises(OPNotFound) as cm:
            self.client.me()
        self.assertEqual(str(cm.exception), "OpenProject HTTP 404: a b c [31md e f")
        self.err(404, b"<html>SECRET-HTML-BODY internal host db01</html>")
        with self.assertRaises(OPNotFound) as cm:
            self.client.me()
        self.assertEqual(str(cm.exception), "OpenProject HTTP 404")
        self.err(403, {"message": 12345})
        with self.assertRaises(OPPermissionError) as cm:
            self.client.me()
        self.assertEqual(str(cm.exception), "OpenProject HTTP 403")

    def test_the_key_is_scrubbed_even_when_a_server_echoes_it(self):
        b64 = base64.b64encode(("apikey:" + self.API_KEY).encode()).decode()
        self.err(500, {"message": f"bad credentials {self.API_KEY} / Basic {b64} / {self.API_KEY[:8]}"})
        with self.assertRaises(OPNetworkError) as cm:
            self.client.me()
        text = str(cm.exception) + repr(cm.exception) + repr(cm.exception.__dict__)
        self.assertNotIn(self.API_KEY, text)
        self.assertNotIn(b64, text)
        self.assertIn("***", text)

    def test_422_details_single_and_multiple_errors(self):
        self.err(422, {"errorIdentifier": ERR + "PropertyConstraintViolation", "message": "Work package is invalid.",
                       "_embedded": {"details": {"attribute": "entity"}}})
        with self.assertRaises(OPValidationError) as cm:
            self.client.me()
        self.assertEqual(cm.exception.details, [{"attribute": "entity", "code": "PropertyConstraintViolation",
                                                 "message": "Work package is invalid."}])
        multi = {"errorIdentifier": ERR + "MultipleErrors", "message": "Multiple field constraints have been violated.",
                 "_embedded": {"errors": [
                     {"errorIdentifier": ERR + "PropertyIsReadOnly", "message": "Hours cannot be set.",
                      "_embedded": {"details": {"attribute": "hours"}}},
                     {"errorIdentifier": ERR + "PropertyMissingError", "message": "User can't be blank.",
                      "_embedded": {"details": {"attribute": "user"}}}, "junk"]}}
        self.err(422, multi)
        with self.assertRaises(OPValidationError) as cm:
            self.client.me()
        self.assertEqual([(d["attribute"], d["code"]) for d in cm.exception.details],
                         [("hours", "PropertyIsReadOnly"), ("user", "PropertyMissingError")])

    def test_wrong_key_is_an_auth_error_and_never_echoed(self):
        c = self.make(api_key="wrong-key-0123456789")
        with self.assertRaises(OPAuthError) as cm:
            c.me()
        self.assertNotIn("wrong-key", str(cm.exception))
        self.assertEqual(c.test_connection(), {"ok": False, "code": "auth", "message": "OpenProject rejected the API key"})

    def test_inactive_user_is_refused(self):
        self.fake.user_status = "locked"
        with self.assertRaises(OPAuthError):
            self.client.me()
        self.fake.user_status = "active"
        self.fake.inject("status", code=200, body={"_type": "Group", "id": 5}, path="/users/me")
        with self.assertRaises(OPNetworkError):
            self.client.me()


ERR = "urn:openproject-org:api:v3:errors:"


class RetryTest(Base):
    def test_get_retries_transient_failures_with_backoff(self):
        c = self.make(retries=2)
        self.fake.inject("status", code=503, path="/users/me", times=2)
        self.assertEqual(c.me()["id"], 42)
        self.assertEqual(self.count("GET", "/users/me"), 3)
        self.assertEqual(self.sleeps, [1.0, 2.0])

    def test_retry_after_is_honoured_and_capped(self):
        c = self.make(retries=2)
        self.fake.inject("status", code=429, path="/users/me", times=2, headers={"Retry-After": "2"})
        c.me()
        self.assertEqual(self.sleeps, [2.0, 2.0])
        self.sleeps.clear()
        c = self.make(retries=1)
        self.fake.inject("status", code=503, path="/users/me", times=1, headers={"Retry-After": "9999"})
        c.me()
        self.assertEqual(self.sleeps, [5.0])

    def test_retries_are_bounded_and_the_error_surfaces(self):
        c = self.make(retries=2)
        self.fake.inject("status", code=502, path="/users/me", times=None)
        with self.assertRaises(OPNetworkError) as cm:
            c.me()
        self.assertEqual(cm.exception.status, 502)
        self.assertEqual(self.count("GET", "/users/me"), 3)

    def test_dropped_connection_is_retried_but_other_errors_are_not(self):
        c = self.make(retries=2)
        self.fake.inject("drop", path="/users/me", times=1)
        self.assertEqual(c.me()["id"], 42)
        self.assertEqual(self.count("GET", "/users/me"), 2)
        for code in (500, 400, 401, 403, 404, 422):
            self.fake.clear_injections()
            n = self.count("GET", "/users/me")
            self.fake.inject("status", code=code, path="/users/me", times=None)
            with self.assertRaises(OPError):
                c.me(refresh=True)
            self.assertEqual(self.count("GET", "/users/me"), n + 1, msg=str(code))

    def test_the_post_is_never_retried(self):
        c = self.make(retries=3)
        for mode in ("status503", "drop", "malformed"):
            self.fake.clear_injections()
            before = self.count("POST", "/time_entries")
            if mode == "status503":
                self.fake.inject("status", code=503, method="POST", times=None)
            elif mode == "drop":
                self.fake.inject("drop", method="POST", times=None)
            else:
                self.fake.inject("malformed", method="POST", times=None)
            with self.assertRaises(OPAmbiguousError):
                self.post_entry(c)
            self.assertEqual(self.count("POST", "/time_entries"), before + 1, msg=mode)
        self.assertEqual(self.sleeps, [])


class HrefAndLoggingTest(Base):
    def test_hrefs_are_used_by_path_only_and_only_for_our_own_host(self):
        c = self.client
        host = self.fake.base_url
        self.assertEqual(c._href_path("/api/v3/work_packages/1"), "/api/v3/work_packages/1")
        self.assertEqual(c._href_path(host + "/api/v3/work_packages/1?x=1"), "/api/v3/work_packages/1")
        self.assertIsNone(c._href_path("http://evil.example/api/v3/work_packages/1"))
        self.assertIsNone(c._href_path("https://127.0.0.1:%d/api/v3/work_packages/1" % self.fake.port))  # scheme differs
        self.assertIsNone(c._href_path("http://127.0.0.1:%d@evil.example/api/v3/x/1" % self.fake.port))
        self.assertIsNone(c._href_path("http://evil.example:80/api/v3/x"))
        self.assertIsNone(c._href_path("/other/path/1"))
        self.assertIsNone(c._href_path(None))
        self.assertIsNone(c._href_path(""))
        self.assertIsNone(c._href_path(123))
        self.assertEqual(c._href_id({"href": "/api/v3/projects/320"}), 320)
        self.assertIsNone(c._href_id({"href": None}))
        self.assertIsNone(c._href_id({"href": "http://evil.example/api/v3/projects/320"}))
        self.assertIsNone(c._href_id({"href": "/api/v3/projects/abc"}))
        self.assertIsNone(c._href_id("nope"))

    def test_base_path_prefix_is_handled(self):
        c = self.make(base_url=self.fake.base_url + "/op")
        self.assertEqual(c._href_path("/op/api/v3/projects/5"), "/api/v3/projects/5")
        self.assertEqual(c._href_path("/api/v3/projects/5"), "/api/v3/projects/5")

    def test_work_package_with_a_foreign_project_href_is_out_of_scope(self):
        raw = {"id": 5, "displayId": "APEX-5", "subject": "s",
               "_links": {"project": {"href": "http://evil.example/api/v3/projects/320", "title": "x"},
                          "status": {"href": "/api/v3/statuses/7", "title": "In progress"}}}
        wp = self.client._wp_dict(raw, scope={320}, loggable={320}, statuses={})
        self.assertIsNone(wp["project"]["id"])
        self.assertFalse(wp["in_scope"])
        self.assertIsNone(wp["can_log_time"])

    def test_the_key_and_urls_never_reach_the_logs(self):
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("kiply.openproject")
        handler = Capture(level=logging.DEBUG)
        old_level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, handler)
        self.addCleanup(logger.setLevel, old_level)
        c = self.make(retries=1)
        self.fake.add_time_entry("2026-12-01", 60, 4217, activity=116, comment="SECRET-COMMENT")
        c.me(); c.get_work_package("APEX-17"); c.logged_minutes_by_day("2026-12-01", "2026-12-01")
        self.fake.inject("status", code=500, path="/work_packages/4218", body={"message": f"oops {self.API_KEY}"})
        with self.assertRaises(OPError):
            c.get_work_package(4218)
        self.fake.inject("drop", method="POST", phase="after")
        with self.assertRaises(OPAmbiguousError):
            self.post_entry(c)
        text = "\n".join(records)
        self.assertTrue(records)
        for needle in (self.API_KEY, "SECRET-COMMENT", "127.0.0.1", "http", "filters", "Basic", "apikey", "APEX-17",
                       "jane", "Jane", "4217", "42"):
            self.assertNotIn(needle, text, msg=needle)
        self.assertIn("GET /api/v3/work_packages/KEY 200", text)
        self.assertIn("GET /api/v3/work_packages/# 500", text)


class NoSecretAnywhereTest(Base):
    API_KEY = "Zq9-Secret.Key_ABCDEF0123456789"

    def test_key_absent_from_every_failure_text_repr_and_traceback(self):
        import traceback
        key = self.API_KEY
        b64 = base64.b64encode(("apikey:" + key).encode()).decode()
        faults = [("status", dict(code=500, body={"message": f"{key} {b64}"})),
                  ("status", dict(code=401, body={"message": key})),
                  ("status", dict(code=422, body={"message": b64, "_embedded": {"details": {"attribute": key}},
                                                  "errorIdentifier": ERR + key})),
                  ("drop", {}), ("malformed", {}), ("oversize", {}), ("redirect", dict(location=f"http://x/{key}"))]
        collected = []
        for action, params in faults:
            self.fake.clear_injections()
            self.fake.inject("sleep", seconds=0, path="/zzz")  # keep rules list non-empty / ordering irrelevant
            self.fake.inject(action, path="/users/me", **params)
            try:
                self.client.me(refresh=True)
            except OPError as exc:
                collected.append("".join(traceback.format_exception(exc)))
                collected.append(repr(exc) + str(exc) + repr(exc.__dict__))
        for action, params in faults:
            self.fake.clear_injections()
            self.fake.inject(action, method="POST", **params)
            try:
                self.post_entry()
            except OPError as exc:
                collected.append("".join(traceback.format_exception(exc)))
                collected.append(repr(exc) + str(exc) + repr(exc.__dict__))
        self.assertGreater(len(collected), 10)
        for text in collected:
            self.assertNotIn(key, text)
            self.assertNotIn(b64, text)


# ====================================================================== identity and scope


class IdentityAndScopeTest(Base):
    def test_me_is_cached_and_shaped(self):
        me = self.client.me()
        self.assertEqual(me, {"id": 42, "name": "Jane Doe", "login": "jane.doe@example.com"})
        self.client.me(); self.client.me()
        self.assertEqual(self.count("GET", "/users/me"), 1)
        self.client.me(refresh=True)
        self.assertEqual(self.count("GET", "/users/me"), 2)
        me["id"] = 1  # a copy: callers cannot corrupt the cache
        self.assertEqual(self.client.me()["id"], 42)

    def test_test_connection_ok_never_echoes_url_or_key(self):
        result = self.client.test_connection()
        self.assertEqual(result["ok"], True)
        self.assertEqual(result["user"]["id"], 42)
        text = json.dumps(result)
        self.assertNotIn(self.API_KEY, text)
        self.assertNotIn("127.0.0.1", text)

    def test_scope_is_roots_plus_descendants(self):
        self.assertEqual(self.client.scope_project_ids(), {100, 200, 300, 110, 120, 210, 220, 310, 320, 330})

    def test_scope_is_cached_for_10_minutes_and_returns_copies(self):
        c = self.client
        first = c.scope_project_ids()
        n = self.count("GET", "/projects")
        first.add(999)
        self.assertNotIn(999, c.scope_project_ids())
        self.clock.advance(599)
        c.scope_project_ids()
        self.assertEqual(self.count("GET", "/projects"), n)
        self.clock.advance(2)
        c.scope_project_ids()
        self.assertEqual(self.count("GET", "/projects"), n + 3)
        c.scope_project_ids(refresh=True)
        self.assertEqual(self.count("GET", "/projects"), n + 6)

    def test_scope_pages_through_large_trees(self):
        for pid in range(1000, 1250):
            self.fake.projects[pid] = {"identifier": f"P{pid}", "name": f"sub {pid}", "parent": 100, "active": True}
        scope = self.client.scope_project_ids()
        self.assertTrue(set(range(1000, 1250)) <= scope)
        pages = [r["query"].get("offset") for r in self.fake.requests_to("GET", "/projects$")]
        self.assertEqual(pages.count("3"), 1)  # 252 descendants of 100 at pageSize 100
        self.assertTrue(all(r["query"]["pageSize"] == "100" for r in self.fake.requests_to("GET", "/projects$")))

    def test_any_scope_error_raises_and_is_not_cached(self):
        c = self.client
        for fault in (dict(code=500, body={}), dict(code=403, body={}), dict(code=200, body=b"[]")):
            self.fake.clear_injections()
            self.fake.inject("status", path="/projects$", times=1, **fault)
            with self.assertRaises(OPError):
                c.scope_project_ids()
        self.assertEqual(len(c.scope_project_ids()), 10)  # the failures were not remembered as an empty scope

    def test_incomplete_pages_raise(self):
        self.fake.inject("status", path="/projects$", code=200, times=None,
                         body={"total": 5, "count": 0, "_embedded": {"elements": []}})
        with self.assertRaises(OPNetworkError) as cm:
            self.client.scope_project_ids()
        self.assertIn("ended before total", str(cm.exception))

    def test_a_collection_that_changes_while_paging_is_restarted_then_gives_up(self):
        def page(total):
            return {"total": total, "count": 1, "_embedded": {"elements": [{"id": 110}]}}

        self.fake.inject("status", path="/projects$", code=200, times=1, body=page(3))
        self.fake.inject("status", path="/projects$", code=200, times=1, body=page(4))
        self.assertEqual(len(self.client.scope_project_ids()), 10)  # restarted and then read consistently
        c = self.make()
        for total in (3, 4, 3, 4, 3, 4):
            self.fake.inject("status", path="/projects$", code=200, times=1, body=page(total))
        with self.assertRaises(OPNetworkError) as cm:
            c.scope_project_ids()
        self.assertIn("kept changing", str(cm.exception))

    def test_duplicate_ids_in_a_collection_are_not_accepted(self):
        body = {"total": 2, "count": 2, "_embedded": {"elements": [{"id": 110}, {"id": 110}]}}
        self.fake.inject("status", path="/projects$", code=200, times=None, body=body)
        with self.assertRaises(OPNetworkError):
            self.client.scope_project_ids()

    def test_available_projects_and_identifiers(self):
        self.assertEqual(self.client.available_project_ids(), {110, 120, 210, 220, 310, 320, 330, 700})
        self.assertIn("APEX", self.client.project_identifiers())
        self.assertTrue(all(i == i.upper() for i in self.client.project_identifiers()))

    def test_empty_roots_allow_nothing(self):
        c = self.make(allowed_project_ids=())
        self.assertEqual(c.scope_project_ids(), set())
        self.assertEqual(c.search_work_packages("x", scope="all"), [])
        self.assertFalse(c.get_work_package(4217)["in_scope"])


# ====================================================================== work packages


class WorkPackageTest(Base):
    def test_get_by_id_and_key_with_scope_and_permission(self):
        wp = self.client.get_work_package(4217)
        self.assertEqual(wp, {"id": 4217, "key": "APEX-17", "subject": "Add CSV export to reports",
                              "status": "In progress", "status_closed": False, "type": "Task",
                              "project": {"id": 320, "name": "Apex Platform", "identifier": "APEX"},
                              "assignee": "Jane Doe", "due_date": None, "can_log_time": True, "in_scope": True})
        self.assertEqual(self.client.get_work_package("4217")["id"], 4217)
        self.assertEqual(self.client.get_work_package("APEX-17")["id"], 4217)
        done = self.client.get_work_package(4219)
        self.assertTrue(done["status_closed"])
        self.assertEqual(done["status"], "Done")
        out = self.client.get_work_package(2001)
        self.assertEqual((out["in_scope"], out["can_log_time"]), (False, True))
        viewer = self.client.get_work_package(2002)
        self.assertEqual((viewer["in_scope"], viewer["can_log_time"]), (False, False))
        self.fake.work_packages[1900]["assignee"] = None
        self.assertIsNone(self.client.get_work_package(1900)["assignee"])

    def test_keys_are_upper_cased_before_the_request(self):
        self.assertEqual(self.client.get_work_package("apex-17")["id"], 4217)
        self.assertEqual(self.client.get_work_package("  Apex-18 ")["id"], 4218)
        paths = [r["path"] for r in self.fake.requests_to("GET", "/work_packages/")]
        self.assertEqual(paths, ["/api/v3/work_packages/APEX-17", "/api/v3/work_packages/APEX-18"])

    def test_unknown_and_malformed_references_return_none_without_dangerous_requests(self):
        self.assertIsNone(self.client.get_work_package(999999))
        self.assertIsNone(self.client.get_work_package("APEX-999"))
        before = len(self.fake.requests)
        for bad in ("", "APEX17", "APEX-", "-17", "17-APEX", "APEX-17/../../users/me", "APEX-17?x=1", "APEX 17",
                    "apex-17\nX", None, True, 0, -5, 1.5, "0", "²", "OP#4217", "APEX-1234567890", ["APEX-17"]):
            self.assertIsNone(self.client.get_work_package(bad), msg=repr(bad))
        self.assertEqual(len(self.fake.requests), before)

    def test_resolve_key_caches_hits_24h_and_misses_1h(self):
        c = self.client
        self.assertEqual(c.resolve_key("apex-17")["id"], 4217)
        n = self.count("GET", "/work_packages/")
        self.assertEqual(c.resolve_key("APEX-17")["id"], 4217)
        self.assertEqual(self.count("GET", "/work_packages/"), n)
        self.clock.advance(24 * 3600 - 10)
        c.resolve_key("APEX-17")
        self.assertEqual(self.count("GET", "/work_packages/"), n)
        self.clock.advance(20)
        c.resolve_key("APEX-17")
        self.assertEqual(self.count("GET", "/work_packages/"), n + 1)
        # a miss is cached for one hour
        self.assertIsNone(c.resolve_key("APEX-999"))
        m = self.count("GET", "/work_packages/")
        self.assertIsNone(c.resolve_key("APEX-999"))
        self.assertEqual(self.count("GET", "/work_packages/"), m)
        self.clock.advance(3601)
        self.assertIsNone(c.resolve_key("APEX-999"))
        self.assertEqual(self.count("GET", "/work_packages/"), m + 1)

    def test_resolve_key_filters_unknown_project_prefixes_without_a_request(self):
        c = self.client
        for text in ("UTF-8", "CVE-2024", "ISO-9001", "SHA-256"):
            self.assertIsNone(c.resolve_key(text))
        self.assertEqual(self.count("GET", "/work_packages/"), 0)
        self.assertIsNone(c.resolve_key("not a key"))
        self.assertIsNone(c.resolve_key(None))

    def test_resolve_key_still_works_when_the_identifier_list_is_unavailable(self):
        self.fake.inject("status", path="/projects$", code=500, times=None)
        self.assertEqual(self.client.resolve_key("APEX-17")["id"], 4217)

    def test_work_packages_by_ids_is_one_batched_get_with_fresh_data(self):
        out = self.client.work_packages_by_ids([4217, 2001, 2002, 4219])
        self.assertEqual(set(out), {4217, 2001, 2002, 4219})
        self.assertEqual(self.count("GET", "/work_packages$"), 1)
        f = json.loads(self.fake.requests_to("GET", "/work_packages$")[0]["query"]["filters"])
        self.assertEqual(f[0]["id"]["values"], ["4217", "2001", "2002", "4219"])
        self.assertEqual(f[1]["status"]["operator"], "*")  # explicit status filter: closed ones are returned too
        self.assertEqual((out[4217]["in_scope"], out[4217]["can_log_time"]), (True, True))
        self.assertEqual((out[2001]["in_scope"], out[2001]["can_log_time"]), (False, True))
        self.assertEqual((out[2002]["in_scope"], out[2002]["can_log_time"]), (False, False))
        self.assertTrue(out[4219]["status_closed"])

    def test_current_project_is_read_fresh_every_time(self):
        self.assertTrue(self.client.work_packages_by_ids([4217])[4217]["in_scope"])
        self.fake.work_packages[4217]["project"] = 700  # moved to another department
        wp = self.client.work_packages_by_ids([4217])[4217]
        self.assertEqual(wp["project"]["id"], 700)
        self.assertFalse(wp["in_scope"])
        self.assertEqual(self.client.work_packages_by_ids([4217])[4217]["project"]["id"], 700)

    def test_missing_ids_do_not_poison_the_batch(self):
        out = self.client.work_packages_by_ids([4217, 999999, 4218])
        self.assertEqual(set(out), {4217, 4218})
        self.assertEqual(self.count("GET", "/work_packages$"), 1)  # the batch that failed with 400
        self.assertEqual(self.count("GET", r"/work_packages/\d+$"), 3)  # then one GET per id

    def test_ids_are_validated_deduplicated_and_chunked(self):
        for bad in ([True], ["4217"], [0], [-1], [1.5], [None]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.client.work_packages_by_ids(bad)
        self.assertEqual(self.client.work_packages_by_ids([]), {})
        self.assertEqual(len(self.client.work_packages_by_ids([4217, 4217, 4217])), 1)
        n = self.count("GET", "/work_packages$")
        for wid in range(5000, 5150):
            self.fake.add_work_package(wid, f"APEX-{wid}", "bulk", 320)
        out = self.client.work_packages_by_ids(range(5000, 5150))
        self.assertEqual(len(out), 150)
        self.assertEqual(self.count("GET", "/work_packages$") - n, 2)  # chunked at 100 ids

    def test_scope_outage_makes_everything_out_of_scope(self):
        self.fake.inject("status", path="/projects$", code=500, times=None)
        wp = self.client.work_packages_by_ids([4217])[4217]
        self.assertFalse(wp["in_scope"])
        self.assertTrue(wp["can_log_time"])  # the permission map is a different call and still works
        self.fake.inject("status", path="/projects$", code=500, times=None)
        self.assertFalse(self.client.get_work_package(4217)["in_scope"])

    def test_can_log_time_derivation_rules(self):
        c = self.client
        base = {"id": 7, "displayId": "APEX-7", "subject": "s",
                "_links": {"project": {"href": "/api/v3/projects/320", "title": "p"}}}

        def derive(links_extra, loggable):
            raw = copy.deepcopy(base)
            raw["_links"].update(links_extra)
            return c._wp_dict(raw, scope={320}, loggable=loggable, statuses={})["can_log_time"]

        self.assertTrue(derive({"logTime": {"href": "/api/v3/time_entries"}}, set()))
        self.assertTrue(derive({}, {320}))
        self.assertFalse(derive({}, {1}))
        self.assertIsNone(derive({}, None))  # unknown: blocking for the push

    def test_closed_status_comes_from_the_status_resource_not_the_name(self):
        self.fake.statuses[17] = ("Completed ", False)  # trailing space, not closed (verified quirk)
        self.fake.work_packages[4218]["status"] = 17
        wp = self.client.get_work_package(4218)
        self.assertEqual((wp["status"], wp["status_closed"]), ("Completed", False))

    def test_text_fields_are_sanitised(self):
        self.fake.work_packages[4217]["subject"] = "Fix\r\nthe\x00 thing now"
        self.assertEqual(self.client.get_work_package(4217)["subject"], "Fix the thing now")


class SearchTest(Base):
    def test_mine_lists_open_assigned_packages_and_flags_out_of_scope(self):
        out = {w["id"]: w for w in self.client.search_work_packages("", scope="mine")}
        self.assertEqual(set(out), {4217, 4218, 2001, 2003})  # open + assigned to me; 4219 is Done
        self.assertFalse(out[2001]["in_scope"])
        self.assertTrue(out[4217]["in_scope"])
        self.fake.add_work_package(2100, "VIEW-2", "viewer-only mine", 701, assignee=42)
        out = {w["id"]: w for w in self.client.search_work_packages("", scope="mine")}
        self.assertEqual((out[2100]["can_log_time"], out[2100]["in_scope"]), (False, False))
        req = self.fake.requests_to("GET", "/work_packages$")[0]["query"]
        self.assertIn("select", req)  # compact projection
        self.assertEqual(json.loads(req["filters"])[0]["assignee"]["values"], ["me"])

    def test_all_is_restricted_to_the_allowed_roots_and_typeahead_is_used(self):
        out = self.client.search_work_packages("export", scope="all")
        self.assertEqual([w["id"] for w in out], [4217])
        q = self.fake.requests_to("GET", "/work_packages$")[-1]["query"]
        f = json.loads(q["filters"])
        self.assertEqual(f[0]["project"]["values"], ["100", "200", "300"])
        self.assertEqual(f[-1]["typeahead"]["values"], ["export"])
        ids = {w["id"] for w in self.client.search_work_packages("", scope="all", limit=100)}
        self.assertEqual(ids, {4217, 4218, 4219, 1652, 1900, 2003})  # no OTH-1, no VIEW-1
        self.assertTrue(all("typeahead" not in str(json.loads(r["query"]["filters"])) or "export" in str(r["query"]["filters"])
                            for r in self.fake.requests_to("GET", "/work_packages$")))

    def test_blank_query_sends_no_typeahead_filter(self):
        self.client.search_work_packages("   ", scope="all")
        q = self.fake.requests_to("GET", "/work_packages$")[-1]["query"]
        self.assertNotIn("typeahead", q["filters"])

    def test_query_text_is_json_encoded_not_interpolated(self):
        nasty = '"}]&pageSize=-1&x=\\'
        self.client.search_work_packages(nasty, scope="all")
        q = self.fake.requests_to("GET", "/work_packages$")[-1]["query"]
        self.assertEqual(json.loads(q["filters"])[-1]["typeahead"]["values"], [nasty])
        self.assertEqual(q["pageSize"], "25")

    def test_limit_scope_and_type_validation(self):
        self.client.search_work_packages("", scope="all", limit=1000)
        self.assertEqual(self.fake.requests_to("GET", "/work_packages$")[-1]["query"]["pageSize"], "100")
        self.client.search_work_packages("", scope="all", limit=-4)
        self.assertEqual(self.fake.requests_to("GET", "/work_packages$")[-1]["query"]["pageSize"], "1")
        for bad_scope in ("everything", "", None):
            with self.assertRaises(ValueError):
                self.client.search_work_packages("x", scope=bad_scope)
        for bad_limit in (True, 2.5, "5", None):
            with self.assertRaises(ValueError):
                self.client.search_work_packages("x", limit=bad_limit)

    def test_recent_uses_my_latest_time_entries(self):
        today = time.strftime("%Y-%m-%d")
        yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
        self.fake.add_time_entry(yesterday, 30, 4217)
        self.fake.add_time_entry(today, 30, 4218)
        self.fake.add_time_entry(today, 30, 1652, user=90)  # somebody else's: never a "recent" item of mine
        out = self.client.search_work_packages("", scope="recent")
        self.assertEqual([w["id"] for w in out], [4218, 4217])
        out = self.client.search_work_packages("EXPORT", scope="recent")
        self.assertEqual([w["id"] for w in out], [4217])
        out = self.client.search_work_packages("apex-18", scope="recent")
        self.assertEqual([w["id"] for w in out], [4218])
        self.assertEqual(len(self.client.search_work_packages("", scope="recent", limit=1)), 1)


# ====================================================================== durations (randomized)


class DurationTest(unittest.TestCase):
    def test_parse_known_forms(self):
        p = opmod.parse_iso_duration_seconds
        self.assertEqual(p("PT3H"), 10800)
        self.assertEqual(p("PT1H30M"), 5400)
        self.assertEqual(p("PT45M"), 2700)
        self.assertEqual(p("PT0S"), 0)
        self.assertEqual(p("PT2H4M"), 7440)
        self.assertEqual(p("PT5H1M"), 18060)
        self.assertEqual(p("P8DT3H30M"), Fraction(195.5 * 3600))  # D is 24 h, not hoursPerDay
        self.assertEqual(p("PT1.5H"), 5400)
        self.assertEqual(p("PT0.5M"), 30)
        self.assertEqual(p("P1D"), 86400)

    def test_parse_rejects_garbage(self):
        for bad in ("", "P", "PT", "PT1H\n", "pt1h", "1:30", "PT-1H", "PT1,5H", "P1W", "P1Y", "PT1H1H", "PT١H", None, 5,
                    "PT1S2M", "T1H", " PT1H"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                opmod.parse_iso_duration_seconds(bad)

    def test_format_and_round_trip_randomized(self):
        rng = random.Random(20261203)
        for minutes in [1, 15, 59, 60, 61, 75, 120, 1439, 1440] + [rng.randint(1, 1440) for _ in range(2000)]:
            text = opmod.format_iso_duration(minutes)
            self.assertRegex(text, r"^PT(\d+H)?(\d+M)?$")
            self.assertEqual(opmod.parse_iso_duration_seconds(text), minutes * 60)
            self.assertEqual(text, fmt_hours(minutes))  # same convention as the fake server
        self.assertEqual(opmod.format_iso_duration(75), "PT1H15M")
        self.assertEqual(opmod.format_iso_duration(120), "PT2H")
        self.assertEqual(opmod.format_iso_duration(45), "PT45M")

    def test_format_rejects_out_of_range_and_non_int(self):
        for bad in (0, -1, 1441, True, 1.5, "15", None, float("nan")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                opmod.format_iso_duration(bad)

    def test_datetime_parser(self):
        p = opmod.parse_iso_datetime
        self.assertEqual(p("2026-12-01T08:03:21.043Z"), 1796112201.043)
        self.assertEqual(p("2026-12-01T08:03:21Z"), 1796112201.0)
        self.assertEqual(p("2026-12-01T09:03:21+01:00"), 1796112201.0)
        self.assertEqual(p("2026-12-01T09:03:21+0100"), 1796112201.0)
        self.assertEqual(p("2026-12-01 08:03:21"), 1796112201.0)
        for bad in (None, 5, "", "2026-12-01", "yesterday", "2026-13-01T00:00:00Z", "2026-12-01T25:00:00Z"):
            self.assertIsNone(p(bad), msg=repr(bad))


# ====================================================================== time entries


class TimeEntriesTest(Base):
    def test_request_shape_user_filter_sort_page_size_and_operator(self):
        self.client.time_entries("2026-12-01", "2026-12-03")
        q = self.fake.requests_to("GET", "/time_entries$")[0]["query"]
        f = json.loads(q["filters"])
        self.assertEqual(f[0], {"user_id": {"operator": "=", "values": ["42"]}})
        self.assertEqual(f[1], {"spent_on": {"operator": "<>d", "values": ["2026-12-01", "2026-12-03"]}})
        self.assertEqual(json.loads(q["sortBy"]), [["spent_on", "asc"]])
        self.assertEqual((q["pageSize"], q["offset"]), ("500", "1"))

    def test_other_users_entries_are_excluded_by_filter_and_by_check(self):
        self.fake.add_time_entry("2026-12-01", 60, 4217)
        self.fake.add_time_entry("2026-12-01", 600, 1652, user=90)
        self.assertEqual([e["minutes"] for e in self.client.time_entries("2026-12-01", "2026-12-01")], [60])
        # even if a server ignored the filter, foreign entries are never counted (and the total does not add up)
        leaked = {"total": 2, "count": 2, "_embedded": {"elements": [
            self.fake._entry_json(self.fake.entries[3000]), self.fake._entry_json(self.fake.entries[3001])]}}
        self.fake.inject("status", path="/time_entries$", code=200, body=leaked)
        self.assertEqual([e["id"] for e in self.client.time_entries("2026-12-01", "2026-12-01")], [3000])

    def test_pagination_loops_page_numbers_until_total(self):
        for _ in range(1200):
            self.fake.add_time_entry("2026-12-01", 1, 4217)
        out = self.client.time_entries("2026-12-01", "2026-12-01")
        self.assertEqual(len(out), 1200)
        self.assertEqual(len({e["id"] for e in out}), 1200)
        offsets = [r["query"]["offset"] for r in self.fake.requests_to("GET", "/time_entries$")]
        self.assertEqual(offsets, ["1", "2", "3"])  # page numbers, not item offsets

    def test_parsed_fields_durations_ongoing_and_start_end(self):
        f = self.fake
        f.add_time_entry("2026-12-01", None, 4217, hours="PT3H", activity=116, comment="Reviewed things")
        f.add_time_entry("2026-12-01", None, 4217, hours="PT1H30M")
        f.add_time_entry("2026-12-01", None, 4217, hours="PT0S")
        f.add_time_entry("2026-12-01", None, 4217, hours="PT2H4M", start=1_780_000_000, end=1_780_007_440)
        f.add_time_entry("2026-12-01", None, 4217, hours="P1DT1H")
        f.add_time_entry("2026-12-01", None, 4217, hours="PT30S")
        f.add_time_entry("2026-12-01", None, 4217, hours="PT5M", ongoing=True)
        entries = self.client.time_entries("2026-12-01", "2026-12-01")
        self.assertEqual([e["minutes"] for e in entries], [180, 90, 0, 124, 1500, 1])  # ongoing skipped; 30 s -> 1 min up
        first = entries[0]
        self.assertEqual((first["wp_id"], first["wp_key"], first["project_id"], first["user_id"], first["activity_id"],
                          first["activity_name"], first["comment"], first["spent_on"]),
                         (4217, "APEX-17", 320, 42, 116, "Engineering", "Reviewed things", "2026-12-01"))
        self.assertIsNone(entries[1]["activity_id"])
        timed = entries[3]
        self.assertAlmostEqual(timed["end_ts"] - timed["start_ts"], 7440, places=2)
        self.assertIsNotNone(timed["created_ts"])
        with_ongoing = self.client.time_entries("2026-12-01", "2026-12-01", include_ongoing=True)
        self.assertEqual(len(with_ongoing), 7)
        self.assertTrue(any(e["ongoing"] for e in with_ongoing))

    def test_unreadable_entries_fail_closed(self):
        self.fake.add_time_entry("2026-12-01", None, 4217, hours="1.5 hours")
        with self.assertRaises(OPNetworkError):
            self.client.time_entries("2026-12-01", "2026-12-01")
        with self.assertRaises(OPNetworkError):
            self.client.logged_minutes_by_day("2026-12-01", "2026-12-01")

    def test_a_running_timer_with_null_hours_is_skipped_not_fatal(self):
        f = self.fake
        f.add_time_entry("2026-12-01", 60, 4217)
        timer = f.add_time_entry("2026-12-02", None, 4218, ongoing=True, null_hours=True)
        f.add_time_entry("2026-12-02", 30, 4217)
        self.assertIsNone(f._entry_json(f.entries[timer])["hours"])  # the API allows null while the timer runs
        entries = self.client.time_entries("2026-12-01", "2026-12-03")
        self.assertEqual([(e["id"], e["minutes"]) for e in entries], [(3000, 60), (3002, 30)])
        with_timer = self.client.time_entries("2026-12-01", "2026-12-03", include_ongoing=True)
        self.assertEqual([e["id"] for e in with_timer], [3000, 3001, 3002])
        t = with_timer[1]
        self.assertEqual((t["ongoing"], t["seconds"], t["minutes"], t["hours_iso"], t["wp_id"]), (True, 0, 0, None, 4218))

    def test_null_or_garbage_hours_on_a_finished_entry_still_fail_closed(self):
        for bad in (dict(null_hours=True), dict(hours="soon"), dict(hours="")):
            with self.subTest(bad):
                self.fake.entries.clear()
                self.fake.add_time_entry("2026-12-01", None, 4217, **bad)
                with self.assertRaises(OPNetworkError):
                    self.client.time_entries("2026-12-01", "2026-12-01")
                with self.assertRaises(OPNetworkError):
                    self.client.logged_minutes_by_day("2026-12-01", "2026-12-01")

    def test_a_running_timer_is_never_counted_whatever_its_hours_say(self):
        self.fake.add_time_entry("2026-12-01", 45, 4217)
        self.fake.add_time_entry("2026-12-01", None, 4218, ongoing=True, hours="PT3H")
        self.fake.add_time_entry("2026-12-01", None, 4218, ongoing=True, hours="running")
        self.fake.add_time_entry("2026-12-01", None, 4218, ongoing=True, null_hours=True)
        self.assertEqual(self.client.logged_minutes_by_day("2026-12-01", "2026-12-01"), {"2026-12-01": 45})
        timers = [e for e in self.client.time_entries("2026-12-01", "2026-12-01", include_ongoing=True) if e["ongoing"]]
        self.assertEqual(len(timers), 3)
        self.assertEqual(timers[0]["minutes"], 180)  # a readable value is kept for display only
        self.assertEqual([t["minutes"] for t in timers[1:]], [0, 0])
        self.assertEqual([t["hours_iso"] for t in timers[1:]], ["running", None])

    def test_range_is_validated_before_any_request(self):
        for a, b in [("2026-12-02", "2026-12-01"), ("x", "2026-12-01"), ("2026-12-01", "2026-13-01"),
                     ("2026-12-01\n", "2026-12-01"), ("2026-12-1", "2026-12-01"), (None, "2026-12-01"),
                     ("2026-12-01", 5), ("2025-01-01", "2026-12-01"), ("2026-02-30", "2026-03-01"),
                     ("٢٠٢٦-١٢-٠١", "2026-12-01")]:
            with self.assertRaises(ValueError, msg=f"{a!r} {b!r}"):
                self.client.time_entries(a, b)
            with self.assertRaises(ValueError):
                self.client.logged_minutes_by_day(a, b)
        self.assertEqual(self.fake.requests, [])

    def test_auth_failure_propagates(self):
        c = self.make(api_key="wrong-key-123456")
        with self.assertRaises(OPAuthError):
            c.time_entries("2026-12-01", "2026-12-01")


class LoggedMinutesTest(Base):
    def test_zero_filled_summed_per_day_across_all_projects(self):
        f = self.fake
        f.add_time_entry("2026-12-01", 90, 4217)
        f.add_time_entry("2026-12-01", 30, 2001)  # out-of-scope project still counts for the cap
        f.add_time_entry("2026-12-03", 45, 1652)
        f.add_time_entry("2026-12-01", 600, 4217, user=90)  # not mine
        f.add_time_entry("2026-11-30", 600, 4217)  # outside the range
        f.add_time_entry("2026-12-02", 20, 4217, ongoing=True)  # running timer: not booked time
        self.assertEqual(self.client.logged_minutes_by_day("2026-12-01", "2026-12-04"),
                         {"2026-12-01": 120, "2026-12-02": 0, "2026-12-03": 45, "2026-12-04": 0})
        self.assertEqual(self.client.logged_minutes_by_day("2026-12-05", "2026-12-05"), {"2026-12-05": 0})

    def test_randomized_against_a_plain_sum(self):
        rng = random.Random(7)
        expected = {}
        days = [f"2026-11-{d:02d}" for d in range(1, 31)]
        for _ in range(300):
            day, minutes = rng.choice(days), rng.randint(1, 600)
            self.fake.add_time_entry(day, minutes, rng.choice([4217, 4218, 1652, 2001]))
            expected[day] = expected.get(day, 0) + minutes
        got = self.client.logged_minutes_by_day("2026-11-01", "2026-11-30")
        self.assertEqual(got, {d: expected.get(d, 0) for d in days})
        self.assertEqual(sum(got.values()), sum(expected.values()))

    def test_odd_durations_round_up_never_down(self):
        self.fake.add_time_entry("2026-12-01", None, 4217, hours="PT10M20S")
        self.fake.add_time_entry("2026-12-01", None, 4217, hours="PT1S")
        self.assertEqual(self.client.logged_minutes_by_day("2026-12-01", "2026-12-01"), {"2026-12-01": 12})

    def test_every_failure_mode_raises_never_returns_partial_data(self):
        self.fake.add_time_entry("2026-12-01", 60, 4217)
        modes = [("status", dict(code=500, body={})), ("status", dict(code=503, body={})), ("status", dict(code=401, body={})),
                 ("status", dict(code=403, body={})), ("status", dict(code=400, body={})), ("malformed", {}),
                 ("truncate", {}), ("drop", {}), ("sleep", dict(seconds=0.5)),
                 ("redirect", dict(location="/x")), ("oversize", {}), ("badgzip", {})]
        c = self.make(timeout=0.15)
        c.me()
        for action, params in modes:
            self.fake.clear_injections()
            self.fake.inject(action, path="/time_entries$", times=None, **params)
            with self.assertRaises(OPError, msg=action):
                c.logged_minutes_by_day("2026-12-01", "2026-12-01")

    def test_incomplete_pages_raise(self):
        for i in range(3):
            self.fake.add_time_entry("2026-12-01", 60, 4217)
        e = [self.fake._entry_json(x) for x in list(self.fake.entries.values())[:2]]
        # the server claims 3 entries but delivers 2, then an empty page
        self.fake.inject("status", path="/time_entries$", code=200, times=1, body={"total": 3, "count": 2,
                                                                                      "_embedded": {"elements": e}})
        self.fake.inject("status", path="/time_entries$", code=200, times=None,
                         body={"total": 3, "count": 0, "_embedded": {"elements": []}})
        with self.assertRaises(OPNetworkError):
            self.client.logged_minutes_by_day("2026-12-01", "2026-12-01")
        self.fake.clear_injections()
        self.fake.inject("status", path="/time_entries$", code=200, times=None,
                         body={"count": 0, "_embedded": {"elements": []}})  # no total at all
        with self.assertRaises(OPNetworkError):
            self.client.logged_minutes_by_day("2026-12-01", "2026-12-01")
        self.fake.clear_injections()
        self.fake.inject("status", path="/time_entries$", code=200, times=None,
                         body={"total": "3", "count": 0, "_embedded": {"elements": []}})
        with self.assertRaises(OPNetworkError):
            self.client.logged_minutes_by_day("2026-12-01", "2026-12-01")

    def test_a_running_timer_with_null_hours_does_not_make_the_range_unreadable(self):
        f = self.fake
        f.add_time_entry("2026-12-01", 90, 4217)
        f.add_time_entry("2026-12-03", None, 4218, ongoing=True, null_hours=True)
        f.add_time_entry("2026-12-04", 45, 1652)
        self.assertEqual(self.client.logged_minutes_by_day("2026-12-01", "2026-12-04"),
                         {"2026-12-01": 90, "2026-12-02": 0, "2026-12-03": 0, "2026-12-04": 45})

    def test_never_served_from_a_cache(self):
        self.assertEqual(self.client.logged_minutes_by_day("2026-12-01", "2026-12-01")["2026-12-01"], 0)
        self.fake.add_time_entry("2026-12-01", 60, 4217)
        self.assertEqual(self.client.logged_minutes_by_day("2026-12-01", "2026-12-01")["2026-12-01"], 60)


class TimeEntryExistsTest(Base):
    def test_true_false_none(self):
        eid = self.fake.add_time_entry("2026-12-01", 60, 4217)
        self.assertIs(self.client.time_entry_exists(eid), True)
        self.fake.delete_time_entry(eid)
        self.assertIs(self.client.time_entry_exists(eid), False)
        eid = self.fake.add_time_entry("2026-12-01", 60, 4217)
        for fault in (dict(code=500, body={}), dict(code=401, body={}), dict(code=403, body={}),
                      dict(code=200, body=b"nope"), dict(code=200, body={"_type": "TimeEntry", "id": eid + 1}),
                      dict(code=200, body={"_type": "WorkPackage", "id": eid})):
            self.fake.clear_injections()
            self.fake.inject("status", path=f"/time_entries/{eid}$", times=None, **fault)
            self.assertIsNone(self.client.time_entry_exists(eid), msg=str(fault))
        self.fake.clear_injections()
        self.fake.inject("drop", path=f"/time_entries/{eid}$", times=None)
        self.assertIsNone(self.client.time_entry_exists(eid))

    def test_invalid_ids_do_not_reach_the_server(self):
        for bad in (True, 0, -3, "5", 1.5, None):
            self.assertIsNone(self.client.time_entry_exists(bad))
        self.assertEqual(self.fake.requests, [])


class GetTimeEntryTest(Base):
    """``get_time_entry``: one entry by id, normalised like ``time_entries`` (used to check a manual "confirm")."""

    def test_returns_the_normalised_entry_or_none_for_404(self):
        eid = self.fake.add_time_entry("2026-12-01", 75, 4217, activity=116, comment="Reviewed")
        entry = self.client.get_time_entry(eid)
        self.assertEqual((entry["id"], entry["spent_on"], entry["wp_id"], entry["minutes"], entry["user_id"],
                          entry["activity_id"], entry["ongoing"]), (eid, "2026-12-01", 4217, 75, 42, 116, False))
        other = self.fake.add_time_entry("2026-12-02", 30, 1652, user=90)
        self.assertEqual(self.client.get_time_entry(other)["user_id"], 90)  # reported, so the caller can refuse it
        self.fake.delete_time_entry(eid)
        self.assertIsNone(self.client.get_time_entry(eid))

    def test_everything_else_raises_and_bad_ids_never_reach_the_server(self):
        eid = self.fake.add_time_entry("2026-12-01", 60, 4217)
        for fault in (dict(code=500, body={}), dict(code=401, body={}), dict(code=403, body={}),
                      dict(code=200, body=b"nope"), dict(code=200, body={"_type": "TimeEntry", "id": eid + 1}),
                      dict(code=200, body={"_type": "WorkPackage", "id": eid})):
            self.fake.clear_injections()
            self.fake.inject("status", path=f"/time_entries/{eid}$", times=None, **fault)
            with self.assertRaises(OPError, msg=str(fault)):
                self.client.get_time_entry(eid)
        self.fake.clear_injections()
        self.fake.requests.clear()
        for bad in (True, 0, -3, "5", 1.5, None):
            with self.assertRaises(ValueError):
                self.client.get_time_entry(bad)
        self.assertEqual(self.fake.requests, [])

    def test_a_running_timer_with_null_hours_can_be_read(self):
        eid = self.fake.add_time_entry("2026-12-01", None, 4217, ongoing=True, null_hours=True)
        entry = self.client.get_time_entry(eid)
        self.assertEqual((entry["ongoing"], entry["minutes"]), (True, 0))


# ====================================================================== activities


class ActivitiesTest(Base):
    def ids(self, wp_id=4217, **kw):
        return [a["id"] for a in self.client.activities_for(wp_id, **kw)]

    def seed(self):
        self.fake.add_time_entry("2026-11-20", 60, 4217, activity=116)
        self.fake.add_time_entry("2026-11-21", 60, 4218, activity=118)

    def probed(self):
        return sorted(int(r["path"].rsplit("/", 1)[1]) for r in self.fake.requests_to("GET", "/time_entries/activities/"))

    def seed_today(self, *activity_ids):
        today = time.strftime("%Y-%m-%d")
        for aid in activity_ids:
            self.fake.add_time_entry(today, 30, 4217, activity=aid)

    def test_discovery_seeds_from_own_entries_and_probes_the_neighbourhood(self):
        today = time.strftime("%Y-%m-%d")
        self.fake.add_time_entry(today, 60, 4217, activity=116)
        self.fake.add_time_entry(today, 60, 4218, activity=118)
        self.assertEqual(self.ids(), [116, 117, 118, 119, 120, 121, 122, 123, 124, 125])
        # the seeds' span, then outwards from both ends until a whole window of 4 ids holds no activity (OPE-09)
        self.assertEqual(self.probed(), list(range(112, 130)))  # once each
        n = self.count("GET", "/time_entries/activities/")
        self.ids(4218)
        self.assertEqual(self.count("GET", "/time_entries/activities/"), n)  # cached 24 h
        self.clock.advance(24 * 3600 + 1)
        self.ids()
        self.assertEqual(self.count("GET", "/time_entries/activities/"), 2 * n)

    def test_realistic_history_costs_a_few_probes_not_fifty(self):
        self.seed_today(116, 117, 118, 119, 121, 122, 123, 125)  # what the real instance's own entries look like
        self.assertEqual(self.ids(), [116, 117, 118, 119, 120, 121, 122, 123, 124, 125])
        self.assertLessEqual(len(self.probed()), 20)  # was 50 (min-20 .. max+20)
        self.assertEqual(len(self.probed()), len(set(self.probed())))

    def test_a_holiday_seed_does_not_widen_the_probe_range(self):
        self.seed_today(24, 116, 125)  # a Holiday entry in the last 90 days used to cost 140 probes
        self.assertEqual(self.ids(), [116, 117, 118, 119, 120, 121, 122, 123, 124, 125])
        self.assertLessEqual(len(self.probed()), 20)
        self.assertTrue(all(i > 100 for i in self.probed()))
        self.assertNotIn(24, self.ids())

    def test_far_apart_seeds_are_probed_as_separate_clusters(self):
        self.fake.activities[40] = {"name": "Archive", "position": 50, "projects": {320}}
        self.seed_today(40, 116)
        ids = self.ids()
        self.assertIn(40, ids)
        self.assertIn(125, ids)
        self.assertLessEqual(len(self.probed()), 40)  # not the 90 ids in between

    def test_a_single_seed_still_discovers_the_whole_contiguous_block_and_survives_a_gap(self):
        del self.fake.activities[120]  # a deleted activity leaves a hole in the id sequence
        self.seed_today(116)
        self.assertEqual(self.ids(), [116, 117, 118, 119, 121, 122, 123, 124, 125])
        self.assertLessEqual(len(self.probed()), 20)

    def test_probes_run_in_parallel_but_never_more_than_four_at_once(self):
        self.fake.inject("sleep", method="GET", path=r"/time_entries/activities/\d+$", times=None, seconds=0.03)
        self.assertEqual(len(self.ids()), 10)  # no seed: the wide fallback range, 200 probes
        self.assertEqual(self.count("GET", "/time_entries/activities/"), 200)
        self.assertGreaterEqual(self.fake.max_in_flight, 2)  # not one by one ...
        self.assertLessEqual(self.fake.max_in_flight, 4)  # ... and bounded (at most 4 at once)

    def test_the_pacer_spaces_request_starts(self):
        slept = []
        t = [100.0]
        pacer = opmod._Pacer(0.03, lambda: t[0], slept.append)
        for _ in range(4):
            pacer.wait()  # four callers at the same instant
        self.assertEqual([round(x, 3) for x in slept], [0.03, 0.06, 0.09])
        t[0] += 10  # a long pause: nobody has to wait
        slept.clear()
        pacer.wait()
        self.assertEqual(slept, [])

    def test_every_network_probe_goes_through_the_pacer_and_cached_ones_do_not(self):
        waits = []
        real = self.client._pacer.wait
        self.client._pacer.wait = lambda: (waits.append(1), real())[1]
        self.seed_today(116)
        self.ids()
        n = self.count("GET", "/time_entries/activities/")
        self.assertEqual(len(waits), n)
        self.ids()
        self.assertEqual((len(waits), self.count("GET", "/time_entries/activities/")), (n, n))

    def test_two_simultaneous_builds_probe_each_id_once(self):
        self.seed_today(116, 118)
        self.fake.inject("sleep", method="GET", path=r"/time_entries/activities/\d+$", times=None, seconds=0.01)
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.ids()), daemon=True) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
            self.assertFalse(t.is_alive())
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], results[2])
        self.assertEqual(len(self.probed()), len(set(self.probed())))  # single flight: nobody probed twice

    def test_a_failing_probe_raises_and_stops_the_remaining_ones(self):
        self.fake.inject("status", method="GET", path=r"/time_entries/activities/1$", times=None, code=500)
        with self.assertRaises(OPNetworkError):
            self.ids()
        self.assertLess(self.count("GET", "/time_entries/activities/"), 60)  # of 200: the rest was cancelled
        self.fake.clear_injections()
        self.assertEqual(len(self.ids()), 10)  # nothing half-built stays behind

    def test_without_any_seed_a_wide_range_is_probed_once(self):
        self.assertEqual(self.ids(), [116, 117, 118, 119, 120, 121, 122, 123, 124, 125])
        self.assertEqual(self.count("GET", "/time_entries/activities/"), 200)

    def test_a_running_timer_with_null_hours_does_not_break_discovery_or_the_recent_picker(self):
        today = time.strftime("%Y-%m-%d")
        self.fake.add_time_entry(today, 60, 4217, activity=116)
        self.fake.add_time_entry(today, None, 4218, ongoing=True, null_hours=True, activity=118)
        self.assertEqual(self.ids(), [116, 117, 118, 119, 120, 121, 122, 123, 124, 125])
        self.assertEqual([w["id"] for w in self.client.search_work_packages("", scope="recent")], [4217])

    def test_projects_named_by_identifier_in_the_links_are_read_from_the_embedded_objects(self):
        # the real instance answers "/projects/APEX" in _links.projects: the numeric ids only come with _embedded
        raw = self.client._get(opmod.TIME_ENTRIES_PATH + "/activities/116")
        self.assertFalse(any(link["href"].rsplit("/", 1)[1].isdigit() for link in raw["_links"]["projects"]))
        self.assertIn(320, self.client._activity_resource(116)["project_ids"])
        self.assertEqual(self.ids(4217), self.ids(4217))
        self.assertTrue(self.ids(4217), "an activity list that is empty although the activities are enabled")

    def test_links_that_name_no_readable_project_do_not_hide_the_activity(self):
        original = self.fake._activity_json
        self.fake._activity_json = lambda aid: {k: v for k, v in original(aid).items() if k != "_embedded"}
        self.client.clear_caches()
        with self.assertLogs("kiply.openproject", level="WARNING"):
            self.assertIsNone(self.client._activity_resource(116)["project_ids"])
            self.assertIn(116, self.ids(4217))  # unknown project list: offered (OpenProject checks it when pushing)
        self.assertNotIn(24, self.ids(4217))  # Holiday has no links at all: enabled nowhere, still hidden

    def test_holiday_is_never_offered_even_when_enabled_somewhere(self):
        self.fake.activities[24]["projects"] = {320}
        self.assertNotIn(24, self.ids())
        self.assertNotIn("Holiday", [a["name"] for a in self.client.activities_for(4217)])

    def test_validated_against_the_project_of_the_work_package(self):
        self.fake.activities[116]["projects"] = {120}  # Engineering only in Data Platform
        self.assertNotIn(116, self.ids(4217))
        self.assertIn(116, self.ids(1652))
        self.assertEqual(self.ids(2002), [])  # the viewer-only project has no activities
        self.fake.activities[117]["projects"] = set()
        self.client.clear_caches()
        self.assertNotIn(117, self.ids(4217))  # enabled nowhere: dropped
        self.fake.work_packages[4217]["project"] = 120  # moved: the NEW project decides
        self.client.clear_caches()
        self.assertIn(116, self.ids(4217))

    def test_explicit_project_avoids_the_work_package_lookup(self):
        self.seed()
        self.client.activities_for(4217, project_id=320)
        self.assertEqual(self.count("GET", r"/work_packages/\d+$"), 0)

    def test_unknown_work_package_raises(self):
        with self.assertRaises(OPNotFound):
            self.client.activities_for(999999)
        for bad in (0, -1, True, "4217", None):
            with self.assertRaises(ValueError):
                self.client.activities_for(bad)

    def test_extra_ids_are_probed_even_without_seeds_in_range(self):
        self.fake.activities[900] = {"name": "Custom", "position": 99, "projects": {320}}
        self.seed()
        self.assertNotIn(900, self.ids())
        self.client.clear_caches()
        self.assertIn(900, self.ids(extra_ids=[900, -4, True, "x"]))

    def test_default_is_the_latest_activity_on_the_same_work_package(self):
        self.fake.add_time_entry("2026-11-10", 60, 4217, activity=116)
        self.fake.add_time_entry("2026-11-12", 60, 4217, activity=121)
        for _ in range(5):
            self.fake.add_time_entry("2026-11-13", 60, 4218, activity=118)  # project majority must not win
        acts = self.client.activities_for(4217)
        self.assertEqual([a["id"] for a in acts if a["is_default"]], [121])

    def test_default_falls_back_to_the_most_frequent_activity_in_the_project(self):
        today = time.strftime("%Y-%m-%d")
        for _ in range(2):
            self.fake.add_time_entry(today, 60, 4218, activity=123)
        self.fake.add_time_entry(today, 60, 4218, activity=118)
        acts = self.client.activities_for(4217)  # no entries on 4217 itself
        self.assertEqual([a["id"] for a in acts if a["is_default"]], [123])

    def test_default_falls_back_to_the_engineering_name_hint_then_to_none(self):
        today = time.strftime("%Y-%m-%d")
        self.fake.add_time_entry(today, 60, 1652, activity=117)  # seed in another project
        acts = self.client.activities_for(4217)
        self.assertEqual([a["name"] for a in acts if a["is_default"]], ["Engineering"])
        for aid in self.fake.activities:
            if self.fake.activities[aid]["name"] in ("Engineering", "Software Development"):
                self.fake.activities[aid]["name"] = "Renamed" + str(aid)
        self.client.clear_caches()
        acts = self.client.activities_for(4217)
        self.assertEqual([a for a in acts if a["is_default"]], [])
        self.assertTrue(acts)

    def test_default_is_never_an_activity_outside_the_project(self):
        self.fake.add_time_entry("2026-11-12", 60, 4217, activity=121)
        self.fake.activities[121]["projects"] = {120}  # no longer enabled for 4217's project
        acts = self.client.activities_for(4217)
        self.assertNotIn(121, [a["id"] for a in acts])
        self.assertLessEqual(len([a for a in acts if a["is_default"]]), 1)

    def test_at_most_one_default_and_shape(self):
        self.seed()
        acts = self.client.activities_for(4217)
        self.assertEqual(set(acts[0]), {"id", "name", "is_default"})
        self.assertLessEqual(sum(a["is_default"] for a in acts), 1)
        self.assertEqual([a["id"] for a in acts], sorted(a["id"] for a in acts))  # by position == id order here

    def test_default_derivation_failure_degrades_to_hint_but_catalogue_failure_raises(self):
        self.seed()
        self.fake.inject("status", path="/time_entries$", code=500, times=None)
        with self.assertRaises(OPError):  # the seed read fails: the catalogue cannot be built
            self.client.activities_for(4217)
        self.fake.clear_injections()
        self.client.clear_caches()
        self.client.activities_for(4217)  # warm the catalogue and the 90 day cache
        self.fake.inject("status", path="/time_entries$", code=500, times=None)
        acts = self.client.activities_for(4217)  # only the per-work-package lookup fails now
        self.assertTrue(acts)


# ====================================================================== calendar


class CalendarTest(Base):
    def setUp(self):
        super().setUp()
        self.fake.holidays["2026-12-08"] = "Immaculate Conception"
        self.fake.leave.append(("2026-12-21", "2026-12-23", ""))

    def test_holiday_leave_weekend_and_schedule(self):
        cal = self.client.calendar("2026-12-04", "2026-12-23")
        self.assertEqual(cal["2026-12-08"], {"working": False, "holiday_name": "Immaculate Conception",
                                              "leave": False, "scheduled_hours": 8.5})
        self.assertEqual(cal["2026-12-04"]["scheduled_hours"], 6.0)  # Friday
        self.assertEqual(cal["2026-12-05"], {"working": False, "holiday_name": None, "leave": False,
                                              "scheduled_hours": 0.0})
        self.assertTrue(cal["2026-12-21"]["leave"] and cal["2026-12-23"]["leave"])
        self.assertFalse(cal["2026-12-20"]["leave"] or cal["2026-12-24"] if "2026-12-24" in cal else False)
        self.assertEqual(len(cal), 20)
        self.assertTrue(cal["2026-12-09"]["working"])

    def test_schedule_before_the_first_record_is_unknown(self):
        cal = self.client.calendar("2026-10-15", "2026-10-16")
        self.assertIsNone(cal["2026-10-15"]["scheduled_hours"])

    def test_cached_for_24_hours(self):
        self.client.calendar("2026-12-07", "2026-12-09")
        n = len(self.fake.requests)
        self.client.calendar("2026-12-07", "2026-12-09")
        self.assertEqual(len(self.fake.requests), n)
        self.clock.advance(24 * 3600 + 1)
        self.client.calendar("2026-12-07", "2026-12-09")
        self.assertGreater(len(self.fake.requests), n)

    def test_holiday_and_leave_failures_raise_but_the_schedule_is_only_a_hint(self):
        for path in ("/days$", "/days/non_working$", "/non_working_times$"):
            self.fake.clear_injections()
            self.client.clear_caches()
            self.fake.inject("status", path=path, code=500, times=None)
            with self.assertRaises(OPError, msg=path):
                self.client.calendar("2026-12-07", "2026-12-09")
        self.fake.clear_injections()
        self.client.clear_caches()
        self.fake.inject("status", path="/working_hours$", code=500, times=None)
        cal = self.client.calendar("2026-12-07", "2026-12-09")
        self.assertIsNone(cal["2026-12-07"]["scheduled_hours"])
        self.assertTrue(cal["2026-12-07"]["working"])

    def test_missing_day_information_is_none_not_working(self):
        self.fake.inject("status", path="/days$", code=200, times=None,
                         body={"total": 0, "count": 0, "_embedded": {"elements": []}})
        cal = self.client.calendar("2026-12-07", "2026-12-07")
        self.assertIsNone(cal["2026-12-07"]["working"])  # unknown is not "working"

    def test_range_validation(self):
        with self.assertRaises(ValueError):
            self.client.calendar("2026-12-09", "2026-12-07")


# ====================================================================== the one write


class PushApprovalTest(Base):
    def test_direct_calls_without_an_approval_raise_and_send_nothing(self):
        for fake_approval in (None, object(), "approved", {"wp_id": 4217}, 1):
            with self.assertRaises(OPApprovalError, msg=repr(fake_approval)):
                self.client.create_time_entry(fake_approval, 4217, "2026-12-01", 75, "x", 116)
        with self.assertRaises(TypeError):
            self.client.create_time_entry()
        self.assertEqual(self.fake.requests, [])

    def test_an_approval_cannot_be_constructed_outside_pushplan(self):
        kwargs = dict(plan_id="p", entry_id="e1", push_id=1, wp_id=4217, project_id=320, user_id=42,
                      spent_on="2026-12-01", minutes=75, activity_id=116)
        with self.assertRaises(TypeError):
            opmod.PushApproval(**kwargs)  # no mint token
        with self.assertRaises(OPApprovalError):
            opmod.PushApproval(_mint=object(), **kwargs)
        with self.assertRaises(OPApprovalError):
            opmod.PushApproval(_mint=None, **kwargs)
        a = opmod.mint_approval(**kwargs)
        self.assertIsInstance(a, opmod.PushApproval)

    def test_values_must_match_exactly_what_was_approved(self):
        a = self.approval()
        c = self.client
        wrong = [dict(wp_id=4218), dict(spent_on="2026-12-02"), dict(minutes=76), dict(activity_id=117),
                 dict(activity_id=None), dict(minutes=True), dict(wp_id=True)]
        base = dict(wp_id=4217, spent_on="2026-12-01", minutes=75, activity_id=116)
        for over in wrong:
            args = dict(base, **over)
            with self.assertRaises(OPApprovalError, msg=str(over)):
                c.create_time_entry(a, args["wp_id"], args["spent_on"], args["minutes"], "x", args["activity_id"])
        self.assertEqual(self.fake.posts, [])
        # mismatches do not burn the approval; the right call still works, exactly once
        c.create_time_entry(a, 4217, "2026-12-01", 75, "x", 116)
        with self.assertRaises(OPApprovalError):
            c.create_time_entry(a, 4217, "2026-12-01", 75, "x", 116)
        self.assertEqual(len(self.fake.posts), 1)

    def test_an_approval_expires(self):
        a = self.approval()
        a._expires = time.monotonic() - 1
        with self.assertRaises(OPApprovalError):
            self.client.create_time_entry(a, 4217, "2026-12-01", 75, "x", 116)
        self.assertEqual(self.fake.posts, [])

    def test_a_spent_approval_is_refused_even_when_two_threads_race(self):
        import threading
        a = self.approval()
        results = []

        def go():
            try:
                self.client.create_time_entry(a, 4217, "2026-12-01", 75, "x", 116)
                results.append("sent")
            except OPApprovalError:
                results.append("refused")

        threads = [threading.Thread(target=go) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("sent"), 1)
        self.assertEqual(len(self.fake.posts), 1)

    def test_bad_comment_type_is_refused_before_sending(self):
        a = self.approval()
        with self.assertRaises(OPApprovalError):
            self.client.create_time_entry(a, 4217, "2026-12-01", 75, None, 116)
        self.assertEqual(self.fake.requests, [])


class CreateTimeEntryTest(Base):
    def test_payload_is_exactly_the_documented_shape(self):
        result = self.post_entry(comment="Implement the CSV export in reports")
        self.assertEqual(self.fake.posts, [{
            "spentOn": "2026-12-01", "hours": "PT1H15M",
            "comment": {"format": "plain", "raw": "Implement the CSV export in reports"},
            "_links": {"entity": {"href": "/api/v3/work_packages/4217"}, "project": {"href": "/api/v3/projects/320"},
                       "user": {"href": "/api/v3/users/42"},
                       "activity": {"href": "/api/v3/time_entries/activities/116"}}}])
        self.assertEqual(result["id"], 3000)
        self.assertEqual((result["wp_id"], result["minutes"], result["mismatch"]), (4217, 75, []))
        rec = self.fake.requests_to("POST", "/time_entries$")[0]
        self.assertEqual(rec["content_type"], "application/json")
        self.assertEqual(rec["auth"], "Basic " + base64.b64encode(("apikey:" + self.API_KEY).encode()).decode())
        self.assertEqual(self.fake.entries[3000]["activity"], 116)

    def test_no_forbidden_properties_are_ever_sent(self):
        self.post_entry()
        payload = self.fake.posts[0]
        for forbidden in ("startTime", "endTime", "ongoing", "workPackage", "project", "user", "activity"):
            self.assertNotIn(forbidden, payload)
        self.assertNotIn("workPackage", payload["_links"])

    def test_activity_none_omits_the_link(self):
        self.post_entry(activity_id=None)
        self.assertNotIn("activity", self.fake.posts[0]["_links"])

    def test_the_user_link_is_always_the_key_owner(self):
        self.post_entry()
        self.assertEqual(self.fake.posts[0]["_links"]["user"]["href"], "/api/v3/users/42")

    def test_comment_is_sent_as_json_text_whatever_it_contains(self):
        text = 'Quote " backslash \\ unicode ñ emoji \U0001f600 tab\t'
        self.post_entry(comment=text)
        self.assertEqual(self.fake.posts[0]["comment"]["raw"], text)
        body = self.fake.requests_to("POST", "/time_entries$")[0]["body"]
        body.decode("ascii")  # ensure_ascii: nothing but ASCII on the wire

    def test_whole_minute_hours_for_every_quantity(self):
        for minutes in (1, 15, 45, 60, 61, 90, 480, 510, 1440):
            self.fake.posts.clear()
            self.post_entry(minutes=minutes)
            self.assertEqual(self.fake.posts[0]["hours"], fmt_hours(minutes))

    def test_two_identical_posts_create_two_entries_the_api_has_no_idempotency(self):
        self.post_entry()
        self.post_entry()
        self.assertEqual(len(self.fake.entries), 2)

    def test_response_mismatch_is_reported_not_hidden(self):
        wrong = {"_type": "TimeEntry", "id": 777, "spentOn": "2026-12-02", "hours": "PT2H",
                 "_links": {"entity": {"href": "/api/v3/work_packages/4218"}}}
        self.fake.inject("status", method="POST", code=201, body=wrong)
        result = self.post_entry()
        self.assertEqual(result["id"], 777)
        self.assertEqual(sorted(result["mismatch"]), ["entity", "hours", "spentOn"])

    def test_definitive_failures(self):
        cases = [(dict(code=400, body={"message": "bad"}), OPQueryError),
                 (dict(code=401, body={"message": "no"}), OPAuthError),
                 (dict(code=403, body={"message": "no"}), OPPermissionError),
                 (dict(code=404, body={"message": "gone"}), OPNotFound),
                 (dict(code=409, body={"message": "conflict"}), OPConflictError),
                 (dict(code=422, body={"message": "x", "_embedded": {"details": {"attribute": "hours"}}}), OPValidationError)]
        for fault, cls in cases:
            self.fake.clear_injections()
            self.fake.inject("status", method="POST", **fault)
            with self.assertRaises(cls, msg=str(fault["code"])) as cm:
                self.post_entry()
            self.assertIsInstance(cm.exception, opmod.DEFINITIVE_POST_FAILURES)
            self.assertNotIsInstance(cm.exception, OPAmbiguousError)
        self.assertEqual(self.fake.posts, [])  # injected before processing: nothing was created

    def test_real_server_refusals_are_definitive_too(self):
        # the work package lives in a project where the key owner cannot log time: 403 from the (fake) server
        with self.assertRaises(OPPermissionError):
            self.post_entry(wp_id=2002, project_id=701, activity_id=None)
        # project and work package disagree: 422 with details
        with self.assertRaises(OPValidationError) as cm:
            self.post_entry(project_id=120)
        self.assertEqual(cm.exception.details[0]["attribute"], "project")
        # an activity that is not enabled for the project
        with self.assertRaises(OPValidationError):
            self.post_entry(activity_id=24)
        # a comment above the limit
        with self.assertRaises(OPValidationError):
            self.post_entry(comment="x" * 300)
        self.assertEqual(self.fake.posts, [])

    def test_a_wrong_key_is_a_definitive_401(self):
        c = self.make(api_key="wrong-key-0123456789")
        with self.assertRaises(OPAuthError):
            self.post_entry(client=c)

    def test_every_unprovable_outcome_is_ambiguous(self):
        faults = [("status", dict(code=500, body={})), ("status", dict(code=502, body={})),
                  ("status", dict(code=503, body={})), ("status", dict(code=504, body={})),
                  ("status", dict(code=429, body={})), ("status", dict(code=408, body={})),
                  ("status", dict(code=405, body={})), ("status", dict(code=415, body={})),
                  ("status", dict(code=418, body={})), ("status", dict(code=200, body=b"not json")),
                  ("status", dict(code=201, body=b"")), ("status", dict(code=201, body=b"[1]")),
                  ("status", dict(code=201, body={"_type": "TimeEntry"})),
                  ("status", dict(code=201, body={"_type": "TimeEntry", "id": "17"})),
                  ("status", dict(code=201, body={"_type": "TimeEntry", "id": True})),
                  ("status", dict(code=201, body={"_type": "TimeEntry", "id": 0})),
                  ("status", dict(code=201, body=b'{"id": NaN}')),
                  ("malformed", dict(code=201)), ("drop", {}), ("truncate", {}), ("oversize", {}),
                  ("redirect", dict(location="/api/v3/time_entries")), ("badgzip", {})]
        for action, params in faults:
            self.fake.clear_injections()
            self.fake.inject(action, method="POST", **params)
            with self.assertRaises(OPAmbiguousError, msg=f"{action} {params}"):
                self.post_entry()

    def test_timeout_and_crash_after_accept_leave_the_entry_in_openproject_and_are_ambiguous(self):
        c = self.make(timeout=0.15)
        self.fake.inject("sleep", method="POST", phase="after", seconds=0.6)
        with self.assertRaises(OPAmbiguousError) as cm:
            self.post_entry(client=c)
        self.assertIn("timed out", str(cm.exception))
        self.assertEqual(len(self.fake.entries), 1)  # created although the client saw a timeout
        self.fake.inject("drop", method="POST", phase="after")
        with self.assertRaises(OPAmbiguousError):
            self.post_entry(client=c)
        self.assertEqual(len(self.fake.entries), 2)
        self.fake.inject("status", method="POST", phase="after", code=503, body={"message": "db down"})
        with self.assertRaises(OPAmbiguousError):
            self.post_entry(client=c)
        self.assertEqual(len(self.fake.entries), 3)

    def test_connection_refused_on_the_post_is_ambiguous_by_the_strict_reading_of_spec_8_9(self):
        c = self.make()
        self.fake.stop()
        with self.assertRaises(OPAmbiguousError):
            self.post_entry(client=c)

    def test_ambiguous_error_text_carries_status_only(self):
        self.fake.inject("status", method="POST", code=503, body={"message": "upstream " + self.API_KEY})
        with self.assertRaises(OPAmbiguousError) as cm:
            self.post_entry()
        self.assertEqual(cm.exception.status, 503)
        self.assertNotIn(self.API_KEY, str(cm.exception))


class FactoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._saved = {k: os.environ.get(k) for k in ("KIPLY_CONFIG_DIR", "KIPLY_DATA_DIR",
                                                     "KIPLY_OP_API_KEY", "KIPLY_ALLOW_INSECURE_OP")}
        self.addCleanup(self._restore)
        os.environ["KIPLY_CONFIG_DIR"] = str(Path(self.tmp.name) / "cfg")
        os.environ["KIPLY_DATA_DIR"] = str(Path(self.tmp.name) / "data")
        os.environ.pop("KIPLY_OP_API_KEY", None)
        os.environ.pop("KIPLY_ALLOW_INSECURE_OP", None)
        config._tokens.clear()
        config._cache.update(key=None, cfg=None, warned=None)

    def _restore(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def configure(self) -> None:
        """What ``kiply config trust-host`` and the Settings view leave behind: a trusted host and its URL."""
        config.save_raw({"openproject": {"trusted_hosts": [OP_HOST], "base_url": f"https://{OP_HOST}"}})

    def test_no_key_configured(self):
        self.configure()
        with self.assertRaises(OPAuthError) as cm:
            opmod.make_client()
        self.assertEqual(cm.exception.code, "not_configured")
        self.assertIn("API key", str(cm.exception))

    def test_no_url_configured_is_not_configured_even_with_a_key(self):
        config.set_api_key("factory-key-0123456789")
        for cfg in (None, config.load(), {"openproject": {"base_url": "   "}}):
            with self.assertRaises(OPAuthError) as cm:
                opmod.make_client(cfg)
            self.assertEqual(cm.exception.code, "not_configured")
            self.assertIn("trust-host", str(cm.exception))
            self.assertNotIn("factory-key", str(cm.exception))

    def test_factory_reads_the_key_from_secrets_and_uses_config_values(self):
        self.configure()
        config.apply_settings_patch({"openproject": {"api_key": "factory-key-0123456789",
                                                     "request_timeout_s": 7, "allowed_project_ids": [100]},
                                     "confirm_safety_change": True})
        client = opmod.make_client()
        self.assertEqual(client.timeout, 7.0)
        self.assertEqual(client._roots, (100,))
        self.assertEqual(client.base_url, "https://openproject.acme.example")
        self.assertNotIn("factory-key", repr(client))
        self.assertNotIn("factory-key", json.dumps(config.load()))

    def test_untrusted_base_url_in_config_is_refused_by_the_factory(self):
        self.configure()
        config.set_api_key("factory-key-0123456789")
        cfg = config.load()
        for bad in ("https://evil.example", "http://openproject.acme.example", "http://127.0.0.1:1"):
            tampered = copy.deepcopy(cfg)
            tampered["openproject"]["base_url"] = bad  # e.g. a corrupted in-memory config
            with self.assertRaises(config.ConfigError, msg=bad):
                opmod.make_client(tampered)

    def test_no_network_at_import_time(self):
        import subprocess
        code = ("import socket, sys\n"
                "def boom(*a, **k):\n    raise SystemExit('network access at import time')\n"
                "socket.socket.connect = boom\nsocket.create_connection = boom\nsocket.getaddrinfo = boom\n"
                "sys.path.insert(0, %r)\nimport kiply.openproject\nprint('ok')\n" % str(Path(__file__).resolve().parents[1]))
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=30)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "ok"), msg=out.stderr)


if __name__ == "__main__":
    unittest.main()
