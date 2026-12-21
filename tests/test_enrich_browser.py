"""URL parsing / masking (SPEC 5.1) and PWA helpers of ``enrich.browser``."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply.enrich import browser as B  # noqa: E402

from test_enrich_common import TEAMS_ID, EnrichCase, load_fixture  # noqa: E402


class UrlMaskingTests(unittest.TestCase):
    def test_fixture_corpus(self):
        for case in load_fixture("browser_urls.json")["cases"]:
            parsed = B.parse_url(case["url"])
            if case["masked"] is None:
                self.assertIsNone(parsed, case["url"])
                continue
            self.assertIsNotNone(parsed, case["url"])
            self.assertEqual(parsed.masked_url(), case["masked"], case["url"])
            self.assertEqual(parsed.domain, case["domain"], case["url"])
            self.assertEqual(parsed.host, case["host"], case["url"])

    def test_never_query_or_fragment(self):
        url = B.parse_url("https://example.com/a/b?token=abc&x=1#section").masked_url()
        self.assertNotIn("?", url)
        self.assertNotIn("#", url)
        self.assertNotIn("token", url)

    def test_at_most_four_segments(self):
        self.assertEqual(B.parse_url("https://e.com/1/2/3/4/5/6").masked_url(), "https://e.com/1/2/3/4")

    def test_segment_masking_boundaries(self):
        m = B.mask_segment
        self.assertEqual(m("g" * 19), "g" * 19)
        self.assertEqual(m("g" * 20), "*")
        self.assertEqual(m("a" * 19), "*")  # 19 hex digits: the 16+ hex rule
        self.assertEqual(m("A1_-" * 5), "*")  # exactly 20 chars of the allowed class
        self.assertEqual(m("0123456789abcdef"), "*")  # 16 lower-case hex
        self.assertEqual(m("0123456789abcde"), "0123456789abcde")
        self.assertEqual(m("0123456789ABCDEF"), "0123456789ABCDEF")  # upper-case hex under 20 chars is not hex-masked
        self.assertEqual(m("pull"), "pull")
        self.assertEqual(m("482"), "482")
        self.assertEqual(m("x" * 65), "*")
        self.assertEqual(m("name@host.com"), "*")
        self.assertEqual(m("a%40b.com"), "*")
        self.assertEqual(m("eyJhbGciOiJIUzI1NiJ9.e30.sig"), "*")

    def test_secret_shaped_segments_beyond_the_two_spec_regexes_are_masked(self):
        """PRV-007: the SPEC floor (20+ of [A-Za-z0-9_-], 16+ hex) is a floor, not the whole rule."""
        m = B.mask_segment
        for seg in (
            "v2.local.AbCdEfGhIjKlMnOpQrStUv",              # PASETO style: dotted, mixed case
            "ya29.a0AfH6SMBxQ2wErTyUiOpAsDfGh",             # Google access token style
            "c2VudHNlY3JldHRva2VuMDEyMw==",                 # base64 with padding
            "c2VudHNlY3Jl=",                                # short padding
            "aGVsbG8+d29ybGQ+MTIzNDU2Nzg5MA",              # base64 with '+'
            "AbCdEfGhIjKlMnOpQrStUv123.pdf",                # a long token with an extension escaped the floor
            "0123456789abcdef0123.json",                    # hex with an extension
            "https%3A%2F%2Fx.example%2Fcb%3Fcode%3DSECRETCODE123",  # encoded redirect carrying a query
            "a%2Fb", "x%3Fy", "x%23y", "k%3Dv", "u%3Ap", "a%26b",    # an encoded delimiter, whatever the length
            "id=7f3a9c", "token=abc",                       # query-like parameter smuggled into the path
            ";jsessionid=0123456789ABCDEF0123456789ABCDEF",  # nothing but a matrix parameter
        ):
            self.assertEqual(m(seg), "*", seg)
        # matrix parameters are stripped, the path part is kept
        self.assertEqual(m("home;jsessionid=0123456789ABCDEF0123456789ABCDEF"), "home")
        self.assertEqual(m("view;a=1;b=2"), "view")

    def test_ordinary_segments_stay_readable(self):
        m = B.mask_segment
        for seg in ("pull", "482", "README.md", "C++", "v2.1", "aspnetcore.docs", "repo.name", "release-notes-2.4.1", "acmelabs.github.io",
                    "ubuntu-22.04.3-desktop-amd64.iso", "my-project.github.io", "index.html", "My%20Report", "caf%C3%A9", "Special:Search".replace(":", "-"),
                    "how-to-configure.html", "a.b.c", "x" * 19 + ".md", "1.2.3", "api.v1", "node_modules", "e.g.", "2026-12-03", "12:30".replace(":", "-")):
            self.assertEqual(m(seg), seg, seg)

    def test_masked_urls_of_the_prv007_shapes_carry_no_secret(self):
        for url, secret in (
            ("https://app.example.com/invite/v2.local.AbCdEfGhIjKlMnOpQrStUv", "AbCdEfGh"),
            ("https://app.example.com/s/c2VudHNlY3JldHRva2VuMDEyMw==", "c2VudHNl"),
            ("https://app.example.com/home;jsessionid=0123456789ABCDEF0123456789ABCDEF", "0123456789ABCDEF"),
            ("https://app.example.com/oauth/redirect/https%3A%2F%2Fx.example%2Fcb%3Fcode%3DSECRETCODE123", "SECRETCODE"),
        ):
            masked = B.parse_url(url).masked_url()
            self.assertNotIn(secret, masked, url)
        self.assertEqual(B.parse_url("https://app.example.com/home;jsessionid=0123456789ABCDEF0123456789ABCDEF").masked_url(),
                         "https://app.example.com/home")

    def test_pull_request_urls_survive_the_wider_masking(self):
        for url in ("https://github.com/owner/repo.name/pull/5", "https://github.com/owner/aspnetcore.docs/pull/12/files",
                    "https://github.com/AcmeLabs/atlas/pull/482"):
            from kiply import github
            self.assertIsNotNone(github.normalise_pr_url(B.parse_url(url).masked_url()), url)

    def test_www_stripped_only_for_domain(self):
        p = B.parse_url("https://www.example.com/x")
        self.assertEqual((p.domain, p.hostname, p.host), ("example.com", "www.example.com", "www.example.com"))
        self.assertEqual(B.parse_url("https://www./x").domain, "www")
        self.assertEqual(B.parse_url("https://www.com/x").domain, "www.com")

    def test_only_http_and_https(self):
        for url in ("ftp://example.com/", "ws://example.com/", "chrome://flags", "view-source:https://example.com", "blob:https://example.com/x"):
            self.assertIsNone(B.parse_url(url), url)

    def test_hostile_urls_never_raise(self):
        for url in ("https://" + "a" * 5000, "https://[", "https://a b/", "http://\x00/", "https://example.com:99999/", "https://example.com:abc/",
                    "https://‮example.com/", "https://exa​mple.com/", "\ud800", "https://example.com/" + "/" * 5000, "https://@/",
                    "https://:@:/", 3.5, [], {}):
            try:
                parsed = B.parse_url(url)
            except Exception as exc:  # pragma: no cover
                self.fail(f"{url!r} raised {exc!r}")
            if parsed is not None:
                self.assertNotIn("‮", parsed.masked_url())
                parsed.masked_url().encode("utf-8")

    def test_kiply_url_detection(self):
        self.assertTrue(B.is_kiply_url(B.parse_url("http://127.0.0.1:8731/"), 8731))
        self.assertTrue(B.is_kiply_url(B.parse_url("http://localhost:8731/x"), 8731))
        self.assertFalse(B.is_kiply_url(B.parse_url("http://localhost:8732/"), 8731))
        self.assertFalse(B.is_kiply_url(B.parse_url("http://127.0.0.2:8731/"), 8731))
        self.assertFalse(B.is_kiply_url(B.parse_url("https://example.com:8731/"), 8731))
        self.assertTrue(B.is_kiply_url(B.parse_url("http://localhost/"), 80))
        self.assertFalse(B.is_kiply_url(None, 8731))

    def test_pwa_ids(self):
        self.assertEqual(B.pwa_id_from(f"crx_{TEAMS_ID}"), TEAMS_ID)
        self.assertEqual(B.pwa_id_from(f"chrome-{TEAMS_ID}-Default"), TEAMS_ID)
        self.assertEqual(B.pwa_id_from(f"chrome-{TEAMS_ID}-Profile 1"), TEAMS_ID)
        self.assertIsNone(B.pwa_id_from("crx_short"))
        self.assertIsNone(B.pwa_id_from("google-chrome"))
        self.assertIsNone(B.pwa_id_from(None))
        self.assertEqual(B.app_window_host("chrome-github.com__-Default"), "github.com")
        self.assertIsNone(B.app_window_host("google-chrome"))

    def test_strip_browser_suffix(self):
        self.assertEqual(B.strip_browser_suffix("Page - Google Chrome"), "Page")
        self.assertEqual(B.strip_browser_suffix("Page - Google Chrome - Work"), "Page")
        self.assertEqual(B.strip_browser_suffix("Page — Mozilla Firefox"), "Page")
        self.assertEqual(B.strip_browser_suffix("A - B - Google Chrome"), "A - B")
        self.assertEqual(B.strip_browser_suffix("Plain"), "Plain")
        self.assertEqual(B.strip_browser_suffix(None), "")


class OwaTitleTests(unittest.TestCase):
    def test_owa_shaped_titles(self):
        for title in ("SENT - Mail - alice@corp.example - Outlook", "Mail - Jane Doe - Outlook - Google Chrome",
                      "Calendar - Jane \u2013 Outlook", "x \u2014 Outlook \u2014 Mozilla Firefox", "Correo - Jane - OUTLOOK"):
            self.assertTrue(B.looks_like_owa_title(title), title)
        for title in ("Outlook", "Outlook - Google Chrome", "Outlook rules - Wikipedia", "How to fix Outlook", "Outlook - Wikipedia", "", None):
            self.assertFalse(B.looks_like_owa_title(title), title)


class PwaDiscoveryTests(EnrichCase):
    def test_discovers_names_from_desktop_files(self):
        self.write_desktop(TEAMS_ID, "Microsoft Teams")
        (self.apps_dir / "chrome-broken-Default.desktop").write_text("garbage")
        (self.apps_dir / "other.desktop").write_text("[Desktop Entry]\nName=Other\n")
        B.reset_caches()
        self.assertEqual(B.discover_pwas(), {TEAMS_ID: "Microsoft Teams"})

    def test_missing_directory_is_empty(self):
        self.apps_dir.rmdir()
        B.reset_caches()
        self.assertEqual(B.discover_pwas(), {})


if __name__ == "__main__":
    unittest.main()
