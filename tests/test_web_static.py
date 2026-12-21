"""The web UI that needs no browser: static safety rules for ``kiply/web``, the module graph, drift against the
Python side, the mock daemon (``tests/web_mock_server.py``) and a round trip of the Push view's request against the
REAL ``pushplan``.

* Rendering safety is checked by grepping the sources (comments included), as SPEC section 9 demands.
* Everything that talks HTTP talks to the mock daemon on an ephemeral loopback port; nothing leaves the machine and
  the real OpenProject is never contacted.
* Tests that need ``node`` are skipped when it is missing.

Run: ``python3 -I -W error::ResourceWarning -m unittest tests.test_web_static`` (or the whole suite via run_all.sh).
"""

import copy
import csv
import datetime as dt
import glob
import http.client
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import web_mock_server as mock  # noqa: E402
from kiply import config, pushplan, rules as rules_mod  # noqa: E402
from serverkit import Harness  # noqa: E402

WEB = ROOT / "kiply" / "web"
NODE = shutil.which("node")
JS_FILES = sorted(p for p in WEB.rglob("*.js"))
ALL_FILES = sorted(p for p in WEB.rglob("*") if p.is_file())
SVG_NS = "http://www.w3.org/2000/svg"
EXTERNAL_URL = re.compile(r"""(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}|https?://|wss?://""")
# RFC 2606 reserves the .example TLD: a host under it (the placeholder https://openproject.acme.example) can never be a
# real external resource. Only an http(s) or scheme-less URL whose host ENDS in .example is exempt: a.example.evil.org
# and wss:// are still caught.
RESERVED_EXAMPLE_URL = re.compile(r"""(?:\bhttps?:|(?<![\w:]))//[A-Za-z0-9.-]*\.example(?![A-Za-z0-9.-])""")


def has_external_url(line: str) -> bool:
    """True when the line holds something that looks like an absolute URL other than the SVG namespace and hosts
    under the reserved .example TLD."""
    return bool(EXTERNAL_URL.search(RESERVED_EXAMPLE_URL.sub("", line.replace(SVG_NS, ""))))


def rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def today() -> str:
    return dt.date.today().isoformat()


def days_ago(n: int) -> str:
    return (dt.date.today() - dt.timedelta(days=n)).isoformat()


# ---------------------------------------------------------------------------------------------------- static rules


class ForbiddenTokensTest(unittest.TestCase):
    """SPEC section 9: no way for text to become markup or script, anywhere in kiply/web (comments included)."""

    BANNED = [
        (r"innerHTML", "innerHTML"),
        (r"outerHTML", "outerHTML"),
        (r"insertAdjacentHTML", "insertAdjacentHTML"),
        (r"document\s*\.\s*write", "document.write"),
        (r"\beval\b", "eval"),
        (r"\bnew\s+Function\b", "new Function"),
        (r"(?<![\w.])Function\s*\(", "Function("),
        (r"\bset(?:Timeout|Interval)\s*\(\s*[\"'`]", "a string passed to a timer"),
        (r"\bjavascript\s*:", "a javascript: URL"),
        (r"\bsrcdoc\b", "srcdoc"),
        (r"\bDOMParser\b", "DOMParser"),
        (r"\bcreateContextualFragment\b", "createContextualFragment"),
        (r"\bimportScripts\b", "importScripts"),
        (r"\bWebSocket\b|\bXMLHttpRequest\b|\bEventSource\b|\bsendBeacon\b", "a network API other than fetch"),
    ]
    INLINE_HANDLER = re.compile(r"""[\s"'`<]on[a-z]{3,}\s*=\s*["'`{]""", re.I)

    def lines(self):
        for path in ALL_FILES:
            if path.suffix in (".js", ".html", ".css", ".mjs", ".svg"):
                for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    yield path, n, line

    def test_banned_tokens(self):
        hits = []
        for path, n, line in self.lines():
            for pattern, label in self.BANNED:
                if re.search(pattern, line):
                    hits.append(f"{rel(path)}:{n}: {label}")
        self.assertEqual(hits, [], "forbidden in kiply/web, comments included")

    def test_no_inline_event_handler_attributes(self):
        hits = []
        for path, n, line in self.lines():
            if path.suffix == ".css":
                continue
            # `onclick: fn` in a JS object is the safe form and has no `=`; HTML attributes and string handlers do
            if self.INLINE_HANDLER.search(line) and not re.search(r"\bon[a-z]+\s*=>", line):
                hits.append(f"{rel(path)}:{n}")
        self.assertEqual(hits, [])

    def test_no_external_urls(self):
        hits = []
        for path, n, line in self.lines():
            if has_external_url(line):  # comments are checked too
                hits.append(f"{rel(path)}:{n}")
        self.assertEqual(hits, [], "only the SVG namespace and .example hosts may look like an absolute URL")

    def test_the_external_url_check_exempts_only_hosts_under_the_example_tld(self):
        for line in ("placeholder: 'https://openproject.acme.example'", "'https://openproject.acme.example/x'",
                     "// see https://op.example:8443/api", "ns: '" + SVG_NS + "'", "a // comment", "const half = 1 / 2;"):
            self.assertFalse(has_external_url(line), line)
        for line in ("'https://openproject.org/x'", "'https://openproject.acme.example.evil.org/x'", "'https://x.example.com'",
                     "src: '//cdn.example.org/lib.js'", "'wss://socket.example'", "'http://'", "'https://user@op.example'",
                     "'https://openproject.org/' + 'https://openproject.acme.example'"):
            self.assertTrue(has_external_url(line), line)

    def test_css_has_no_remote_resources(self):
        css = (WEB / "styles.css").read_text(encoding="utf-8")
        self.assertNotRegex(css, r"@import")
        for m in re.finditer(r"url\(\s*([^)]*)\)", css):
            self.assertRegex(m.group(1).strip("'\" "), r"^(data:|#)", f"url({m.group(1)})")

    def test_dom_is_built_with_text_nodes_only(self):
        # the builder must not parse strings as markup in any way; this pins the three places it could happen
        ui = (WEB / "ui.js").read_text(encoding="utf-8")
        self.assertIn("createTextNode", ui)
        self.assertNotRegex(ui, r"\.(?:innerText|outerText)\b", "text goes in through text nodes only")

    def test_files_are_ascii_safe_text(self):
        for path in ALL_FILES:
            if path.suffix == ".png":  # the tab icons are the only binary files; the next test pins their names
                continue
            data = path.read_bytes()
            self.assertNotIn(b"\x00", data, rel(path))
            data.decode("utf-8")
            self.assertNotIn(b"\r\n", data, f"{rel(path)} uses LF line endings")

    def test_the_only_binary_files_are_the_tab_icons(self):
        text = {".js", ".html", ".css", ".mjs", ".svg"}
        binary = sorted(rel(p) for p in ALL_FILES if p.suffix not in text)
        self.assertEqual(binary, [f"kiply/web/icon{n}.png" for n in (16, 32, 48)])


class IndexHtmlTest(unittest.TestCase):
    class Scan(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.scripts, self.links, self.metas, self.inline_scripts, self.attrs = [], [], [], 0, []

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            self.attrs += [(tag, k) for k in a]
            if tag == "script":
                if "src" in a:
                    self.scripts.append(a)
                else:
                    self.inline_scripts += 1
            elif tag == "link":
                self.links.append(a)
            elif tag == "meta":
                self.metas.append(a)

    def setUp(self):
        self.html = (WEB / "index.html").read_text(encoding="utf-8")
        self.scan = self.Scan()
        self.scan.feed(self.html)
        self.scan.close()

    def test_only_same_origin_assets(self):
        self.assertEqual(self.scan.inline_scripts, 0, "no inline script")
        self.assertEqual([s["src"] for s in self.scan.scripts], ["app.js"])
        self.assertEqual(self.scan.scripts[0].get("type"), "module")
        for link in self.scan.links:
            # every link is a same-origin relative file that exists: no data: favicon, no scheme, no host
            self.assertNotRegex(link.get("href", ""), r"^(?:[a-z]+:)?//|^[a-z][a-z0-9+.-]*:", link)
            if link.get("rel") in ("stylesheet", "icon"):
                self.assertTrue((WEB / link["href"]).is_file(), link["href"])
        self.assertTrue((WEB / "app.js").is_file())

    def test_the_page_title_and_the_header_brand_read_kiply(self):
        self.assertRegex(self.html, r"<title>Kiply</title>")
        brand = re.search(r'<a class="brand"[^>]*><span class="brand-mark"[^>]*>([^<]*)</span>([^<]*)</a>', self.html)
        self.assertIsNotNone(brand, "the header brand is a mark followed by the product name")
        self.assertEqual(brand.group(1), "K", "the mark is the initial of the product, as in the icon")
        self.assertEqual(brand.group(2), "Kiply")

    def test_the_tab_icon_is_the_kiply_k(self):
        """The tab shows the same white K on the blue rounded square as the Chrome extension, as same-origin PNG files."""
        icons = [link for link in self.scan.links if link.get("rel") == "icon"]
        self.assertTrue(icons, "index.html declares a favicon")
        sizes = set()
        for link in icons:
            self.assertEqual(link.get("type"), "image/png", link)
            self.assertRegex(link.get("href", ""), r"^[A-Za-z0-9_-]+\.png$", "a plain file next to index.html")
            match = re.fullmatch(r"(\d+)x\1", link.get("sizes", ""))
            self.assertIsNotNone(match, f"a square size is declared: {link}")
            side = int(match.group(1))
            sizes.add(side)
            data = (WEB / link["href"]).read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n", link["href"])
            self.assertEqual(struct.unpack(">II", data[16:24]), (side, side), f"{link['href']} is {side}x{side}")
            source = ROOT / "chrome-extension" / "icons" / f"icon{side}.png"
            self.assertEqual(data, source.read_bytes(),
                             f"{link['href']} drifted from {rel(source)}: copy the extension icon again")
        self.assertIn(16, sizes, "the size of a tab at 100% scale")
        self.assertIn(32, sizes, "the size of a tab on a high-density screen")

    def test_no_inline_handlers_or_styles_in_the_skeleton(self):
        for tag, attr in self.scan.attrs:
            self.assertFalse(attr.lower().startswith("on"), f"<{tag} {attr}>")
        self.assertNotRegex(self.html, r"<style\b")

    def test_page_basics(self):
        self.assertRegex(self.html, r'<html lang="en"')
        self.assertTrue(any(m.get("name") == "viewport" for m in self.scan.metas))
        self.assertTrue(any(m.get("name") == "referrer" and m.get("content") == "no-referrer" for m in self.scan.metas))
        for needle in ("skip", 'id="nav"', 'id="main"', 'id="view"', 'id="chip-slot"', 'id="tools"', 'id="setup-slot"'):
            self.assertIn(needle, self.html)


class IconServingTest(unittest.TestCase):
    """The tab icons reach the browser through the daemon's own static handling and its unchanged Content-Security-Policy."""

    @staticmethod
    def declared_icons() -> list[str]:
        scan = IndexHtmlTest.Scan()
        scan.feed((WEB / "index.html").read_text(encoding="utf-8"))
        return [link["href"] for link in scan.links if link.get("rel") == "icon"]

    def test_the_real_daemon_serves_every_declared_icon_as_a_png_under_the_strict_csp(self):
        h = Harness(self)
        page = h.get("/", token=None)
        self.assertEqual(page.status, 200)
        hrefs = self.declared_icons()
        self.assertTrue(hrefs, "index.html declares a favicon")
        for href in hrefs:
            r = h.get("/" + href, token=None)  # a browser fetches the tab icon with no Authorization header
            self.assertEqual(r.status, 200, href)
            self.assertEqual(r.headers["content-type"], "image/png", href)
            self.assertEqual(r.body, (WEB / href).read_bytes(), href)
            self.assertEqual(r.headers["x-content-type-options"], "nosniff", href)
            self.assertEqual(r.headers["cache-control"], "no-store", href)
            csp = {d.split()[0]: d.split()[1:] for d in r.headers["content-security-policy"].split("; ")}
            # blob: is for the screenshots, which the page fetches with its token and shows from an object URL it creates
            self.assertEqual(csp["img-src"], ["'self'", "data:", "blob:"], "same-origin images only: the icons did not loosen it")
            self.assertEqual(csp["default-src"], ["'self'"])


class JsTestHygieneTest(unittest.TestCase):
    """The unit tests of the UI must not lean on files that only exist on one developer's machine."""

    JS_TESTS = sorted((ROOT / "tests" / "js").glob("*.mjs"))

    def test_no_js_test_reads_a_path_under_tmp(self):
        """A /tmp path is a scratch copy somebody once made: on any other machine (or after a reboot) the check that
        depends on it is skipped without anyone noticing, and a rename of the project made such a path look deliberate."""
        hits = [f"{rel(p)}:{n}" for p in self.JS_TESTS for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
                if re.search(r"""['"`]/tmp\b""", line)]
        self.assertEqual(hits, [])

    @unittest.skipUnless(NODE, "node is not installed")
    def test_the_palette_validator_runs_when_the_guide_directory_is_given_and_the_skip_names_the_variable(self):
        """The validator belongs to the dataviz guide, which is not in this repository: KIPLY_DATAVIZ_DIR points at it. A stub
        stands in for the guide here, so the wiring (not the guide's colour maths) is what is tested."""
        chart_test = str(ROOT / "tests" / "js" / "view-charts.test.mjs")

        def run(guide: str | None) -> "subprocess.CompletedProcess[str]":
            env = {k: v for k, v in os.environ.items() if k != "KIPLY_DATAVIZ_DIR"}
            if guide is not None:
                env["KIPLY_DATAVIZ_DIR"] = guide
            return subprocess.run([NODE, "--test", "--test-name-pattern=palette passes the dataviz validator", chart_test],
                                  capture_output=True, text=True, timeout=120, cwd=str(ROOT), env=env)

        with tempfile.TemporaryDirectory() as tmp:
            scripts = Path(tmp) / "scripts"
            scripts.mkdir()
            (scripts / "validate_palette.js").write_text("console.log('ALL CHECKS PASS');\n", encoding="utf-8")
            given = run(tmp)
            absent = run(None)
            wrong = run(str(Path(tmp) / "nowhere"))
        self.assertEqual(given.returncode, 0, given.stdout[-600:])
        self.assertRegex(given.stdout, r"# pass 1\b")
        self.assertRegex(given.stdout, r"# skipped 0\b", "with the guide given the validator really runs")
        for res in (absent, wrong):
            self.assertEqual(res.returncode, 0, res.stdout[-600:])
            self.assertRegex(res.stdout, r"# SKIP set KIPLY_DATAVIZ_DIR to the dataviz guide directory", "the skip says what to do")


class ModuleGraphTest(unittest.TestCase):
    IMPORT = re.compile(r"""(?:^|\s)import\s+(?:[^'"()]*?\s+from\s+)?["']([^"']+)["']|\bimport\(\s*["']([^"']+)["']\s*\)""")

    def test_every_import_resolves_inside_the_web_directory(self):
        problems = []
        for path in JS_FILES:
            src = path.read_text(encoding="utf-8")
            for m in self.IMPORT.finditer(src):
                spec = m.group(1) or m.group(2)
                if not spec.startswith("."):
                    problems.append(f"{rel(path)}: bare or absolute import {spec!r}")
                    continue
                target = (path.parent / spec).resolve()
                if WEB.resolve() not in target.parents:
                    problems.append(f"{rel(path)}: {spec!r} leaves kiply/web")
                elif not target.is_file():
                    problems.append(f"{rel(path)}: {spec!r} does not exist")
        self.assertEqual(problems, [])

    @staticmethod
    def exports(path: Path):
        src = path.read_text(encoding="utf-8")
        names = set(re.findall(r"^export\s+(?:async\s+)?(?:function\*?|class|const|let|var)\s+([A-Za-z_$][\w$]*)", src, re.M))
        for group in re.findall(r"^export\s*\{([^}]*)\}", src, re.M):
            names |= {part.split(" as ")[-1].strip() for part in group.split(",") if part.strip()}
        return names, bool(re.search(r"^export\s+default\b", src, re.M))

    def test_the_helper_contract_with_the_other_views(self):
        api_names, _ = self.exports(WEB / "api.js")
        self.assertLessEqual({"ApiError", "api", "get", "post", "put", "del"}, api_names)
        ui_names, _ = self.exports(WEB / "ui.js")
        self.assertLessEqual({"el", "clear", "fmtDuration", "fmtClock", "fmtDay", "fmtHours", "toast", "openDialog", "confirmDialog", "openAssignDialog",
                              "openBlockDialog", "state", "onStatus", "navigate", "refreshStatus"}, ui_names)

    def test_every_view_exports_a_default_view_object(self):
        for name in ("timeline", "assign", "rules", "push", "settings", "setup"):
            path = WEB / "views" / f"{name}.js"
            self.assertTrue(path.is_file(), name)
            _, has_default = self.exports(path)
            self.assertTrue(has_default, f"{name} has a default export")
            src = path.read_text(encoding="utf-8")
            self.assertRegex(src, r"export default \{\s*\n\s*id: '%s'" % name, name)
            self.assertRegex(src, r"async render\(", name)
            self.assertRegex(src, r"destroy\(", name)

    def test_app_routes_point_at_existing_views(self):
        app = (WEB / "app.js").read_text(encoding="utf-8")
        routes = re.findall(r"load: \(\) => import\('\./views/(\w+)\.js'\)", app)
        self.assertEqual(routes, ["timeline", "assign", "rules", "push", "settings"])
        for name in routes:
            self.assertTrue((WEB / "views" / f"{name}.js").is_file())


@unittest.skipUnless(NODE, "node is not installed")
class NodeSyntaxTest(unittest.TestCase):
    def test_every_script_parses_as_an_es_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in JS_FILES:
                copy_ = Path(tmp) / (rel(path).replace("/", "__") + ".mjs")
                copy_.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
                res = subprocess.run([NODE, "--check", str(copy_)], capture_output=True, text=True, timeout=30, cwd=tmp)
                self.assertEqual(res.returncode, 0, f"{rel(path)}: {res.stderr.strip()[:400]}")


# ---------------------------------------------------------------------------------------------------- drift


@unittest.skipUnless(NODE, "node is not installed")
class DriftAgainstPythonTest(unittest.TestCase):
    """The UI mirrors a few daemon constants so that mistakes show up before a request; they must not drift."""

    @classmethod
    def setUpClass(cls):
        script = f"""
        import {{ DEFAULT_LISTS }} from {json.dumps((WEB / 'views' / 'settings.js').as_uri())};
        import {{ FACETS, OPS, LIMITS }} from {json.dumps((WEB / 'clauses.js').as_uri())};
        import {{ SPANISH_STOPWORDS }} from {json.dumps((WEB / 'assign_dialog.js').as_uri())};
        console.log(JSON.stringify({{ DEFAULT_LISTS, FACETS, OPS, LIMITS, STOP: [...SPANISH_STOPWORDS] }}));
        """
        res = subprocess.run([NODE, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30, cwd=tempfile.gettempdir())
        if res.returncode != 0:
            raise RuntimeError(res.stderr[:500])
        cls.js = json.loads(res.stdout)

    def test_default_lists_match_config_defaults(self):
        for key, value in self.js["DEFAULT_LISTS"].items():
            self.assertEqual(config.get(config.DEFAULTS, key), value, key)

    def test_clause_facets_ops_and_limits_match_rules(self):
        self.assertEqual(set(self.js["FACETS"]), set(rules_mod.FACET_NAMES))
        self.assertEqual(set(self.js["OPS"]), set(rules_mod.OP_WEIGHTS))
        limits = self.js["LIMITS"]
        self.assertEqual(limits["clauses"], rules_mod.MAX_CLAUSES)
        self.assertEqual(limits["conditions"], rules_mod.MAX_CONDITIONS)
        self.assertEqual(limits["value"], rules_mod.MAX_VALUE_LEN)
        self.assertEqual(limits["minPattern"], rules_mod.MIN_PATTERN_LEN)

    def test_non_english_stopwords_match_pushplan(self):
        self.assertEqual(set(self.js["STOP"]), set(pushplan._SPANISH_STOPWORDS))

    def test_pairing_nonce_format_matches_the_daemon(self):
        """config.create_open_nonce() is secrets.token_urlsafe(16); the page must recognise every such nonce."""
        import secrets
        self.assertIn("secrets.token_urlsafe(16)", (ROOT / "kiply" / "config.py").read_text(encoding="utf-8"))
        tokens = [secrets.token_urlsafe(16) for _ in range(300)]
        script = f"""
        import {{ nonceFromHash }} from {json.dumps((WEB / 'shell_logic.js').as_uri())};
        const chunks = []; for await (const c of process.stdin) chunks.push(c);
        const tokens = JSON.parse(Buffer.concat(chunks).toString());
        console.log(JSON.stringify(tokens.map((t) => nonceFromHash('#nonce=' + t))));
        """
        res = subprocess.run([NODE, "--input-type=module", "-e", script], input=json.dumps(tokens), capture_output=True, text=True, timeout=30, cwd=tempfile.gettempdir())
        self.assertEqual(res.returncode, 0, res.stderr[:400])
        self.assertEqual(json.loads(res.stdout), tokens)

    def test_scalar_limits_in_the_sources(self):
        settings = (WEB / "views" / "settings.js").read_text(encoding="utf-8")
        self.assertEqual(float(re.search(r"const SAFE_MAX_HOURS = ([\d.]+);", settings).group(1)), config.SAFE_MAX_HOURS)
        push = (WEB / "views" / "push.js").read_text(encoding="utf-8")
        self.assertEqual(int(re.search(r"const MAX_RANGE_DAYS = (\d+);", push).group(1)), pushplan.MAX_RANGE_DAYS)
        assign = (WEB / "assign_dialog.js").read_text(encoding="utf-8")
        self.assertEqual(int(re.search(r"const COMMENT_MAX = (\d+);", assign).group(1)), pushplan.COMMENT_LIMIT)
        names = {n for p in (WEB / "views" / "rules.js", WEB / "assign_dialog.js") for n in re.findall(r"maxlength: (\d+)", p.read_text(encoding="utf-8"))}
        self.assertLessEqual({int(n) for n in names}, {120, 255}, "name and comment limits stay below the daemon's")
        self.assertGreaterEqual(rules_mod.MAX_NAME_LEN, 120)
        self.assertGreaterEqual(rules_mod.MAX_COMMENT_LEN, 255)

    def test_push_error_codes_exist_in_the_daemon(self):
        push = (WEB / "views" / "push.js").read_text(encoding="utf-8")
        table = re.search(r"const CODE_OVERRIDE = \{(.*?)\};", push, re.S).group(1)
        codes = set(re.findall(r"(\w+):", table))
        daemon = set(re.findall(r'_Issue\("([a-z_]+)"', (ROOT / "kiply" / "pushplan.py").read_text(encoding="utf-8")))
        self.assertLessEqual(codes - {"scope", "cap"}, daemon, "every code the UI maps to an override is a real issue code")
        issues = (ROOT / "kiply" / "pushplan.py").read_text(encoding="utf-8")
        overridable = {m.group(1): m.group(2) for m in re.finditer(r'_Issue\("([a-z_]+)",[^\n]*?"(scope|weekend|cap)"\)', issues)}
        overridable.update({m.group(1): m.group(2) for m in re.finditer(r'_Issue\("([a-z_]+)",[^\n]*\n[^\n]*?"(scope|weekend|cap)"\)', issues)})
        for code, override in overridable.items():
            self.assertIn(f"{code}: '{override}'", table, f"the UI offers the {override} override for {code}")
        # the error codes the execute handler of the view treats specially really are raised by the daemon
        src = (ROOT / "kiply" / "pushplan.py").read_text(encoding="utf-8")
        for code in ("plan_expired", "plan_stale", "plan_consumed", "plan_in_progress", "validation_failed", "first_push_single_entry", "override_not_allowed"):
            self.assertIn(f'"{code}"', src, code)
            self.assertIn(f"'{code}'", push, f"push.js handles {code}")


# ---------------------------------------------------------------------------------------------------- the mock daemon


class Http:
    """Tiny client: one connection per request, always closed (ResourceWarning is an error in this suite)."""

    def __init__(self, server, token=mock.UI_TOKEN):
        self.server = server
        self.token = token

    def request(self, method, path, body=None, headers=None, raw=None, auth=True, content_type="application/json", host=None):
        h = dict(headers or {})
        if auth and self.token:
            h.setdefault("Authorization", f"Bearer {self.token}")
        data = raw
        if data is None and (body is not None or method not in ("GET", "HEAD", "DELETE")):
            data = json.dumps(body if body is not None else {}).encode()
        if data is not None and content_type:
            h.setdefault("Content-Type", content_type)
        if host:
            h["Host"] = host
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=15)
        try:
            conn.request(method, path, body=data, headers=h)
            res = conn.getresponse()
            payload = res.read()
            return res.status, dict((k.lower(), v) for k, v in res.getheaders()), payload
        finally:
            conn.close()

    def json(self, method, path, body=None, expect=200, **kw):
        status, headers, payload = self.request(method, path, body, **kw)
        data = json.loads(payload) if payload and headers.get("content-type", "").startswith("application/json") else payload
        self.assertion(status, expect, path, data)
        return data

    @staticmethod
    def assertion(status, expect, path, data):
        if status != expect:
            raise AssertionError(f"{path}: expected HTTP {expect}, got {status}: {str(data)[:300]}")

    def error(self, method, path, body=None, status=400, **kw):
        st, headers, payload = self.request(method, path, body, **kw)
        if st != status:
            raise AssertionError(f"{method} {path}: expected HTTP {status}, got {st}: {payload[:300]!r}")
        data = json.loads(payload)
        err = data["error"]
        if set(err) != {"code", "message", "details"}:
            raise AssertionError(f"error body has the wrong shape: {err}")
        return err


class MockCase(unittest.TestCase):
    scenario = "normal"

    @classmethod
    def setUpClass(cls):
        cls.server = mock.MockServer(cls.scenario).start()
        cls.addClassCleanup(cls.server.stop)
        cls.http = Http(cls.server)

    def setUp(self):
        self.server.mock.reset(self.scenario)

    def get(self, path, **kw):
        return self.http.json("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.http.json("POST", path, body, **kw)

    def err(self, method, path, body=None, status=400, **kw):
        return self.http.error(method, path, body, status=status, **kw)


class MockSecurityTest(MockCase):
    """The mock enforces what SPEC section 6 says the daemon enforces, so a UI bug cannot hide behind a lenient mock."""

    def test_every_response_carries_the_security_headers(self):
        for path, auth in (("/api/health", False), ("/api/status", True), ("/", False), ("/api/nope", True)):
            status, headers, _ = self.http.request("GET", path, auth=auth)
            for name, value in mock.SECURITY_HEADERS.items():
                self.assertEqual(headers.get(name.lower()), value, f"{path}: {name}")
        csp = mock.CSP
        for needle in ("default-src 'self'", "frame-ancestors 'none'", "object-src 'none'", "base-uri 'none'", "form-action 'none'"):
            self.assertIn(needle, csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertNotRegex(csp, r"script-src[^;]*unsafe-inline")
        self.assertNotIn("Access-Control-Allow-Origin".lower(), self.http.request("GET", "/api/health", auth=False)[1])

    def test_static_files_are_served_without_a_token_and_nothing_else_is(self):
        status, headers, body = self.http.request("GET", "/", auth=False)
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/html"))
        self.assertIn(b'src="app.js"', body)
        for name, ctype in (("app.js", "javascript"), ("styles.css", "text/css"), ("ui.js", "javascript"), ("views/push.js", "javascript")):
            status, headers, _ = self.http.request("GET", f"/{name}", auth=False)
            self.assertEqual(status, 200, name)
            self.assertIn(ctype, headers["content-type"], name)
        for bad in ("/../../etc/passwd", "/%2e%2e/%2e%2e/etc/passwd", "/views/../../tests/web_mock_server.py", "/app.js/../../../README", "//etc/passwd"):
            status, _, body = self.http.request("GET", bad, auth=False)
            self.assertIn(status, (400, 403, 404), bad)
            self.assertNotIn(b"root:", body)
            self.assertNotIn(b"MockServer", body)

    def test_the_tab_icons_are_served_as_png_files(self):
        hrefs = IconServingTest.declared_icons()
        self.assertTrue(hrefs, "index.html declares a favicon")
        for href in hrefs:
            status, headers, body = self.http.request("GET", "/" + href, auth=False)
            self.assertEqual(status, 200, href)
            self.assertEqual(headers["content-type"], "image/png", href)
            self.assertEqual(body, (WEB / href).read_bytes(), href)

    def test_authentication(self):
        self.assertEqual(self.err("GET", "/api/status", status=401, auth=False)["code"], "unauthorized")
        self.assertEqual(self.err("GET", "/api/status", status=401, headers={"Authorization": "Bearer wrong"})["code"], "unauthorized")
        self.assertEqual(self.err("GET", "/api/status", status=401, headers={"Authorization": f"Basic {mock.UI_TOKEN}"})["code"], "unauthorized")
        self.assertEqual(self.err("GET", f"/api/status?token={mock.UI_TOKEN}", status=401, auth=False)["code"], "unauthorized", "never a query-string token")
        self.assertEqual(self.get("/api/health", auth=False)["ok"], True)

    def test_host_and_origin_checks(self):
        self.err("GET", "/api/status", status=400, host="evil.example")
        self.err("GET", "/api/status", status=400, host=f"127.0.0.1.evil.example:{self.server.port}")
        self.assertEqual(self.get("/api/status", host=f"localhost:{self.server.port}")["version"], self.get("/api/status")["version"])
        origin = f"http://127.0.0.1:{self.server.port}"
        self.assertEqual(self.get("/api/status", headers={"Origin": origin})["tracker"]["idle"], False)
        self.assertEqual(self.err("GET", "/api/status", status=403, headers={"Origin": "http://evil.example"})["code"], "bad_origin")
        self.assertEqual(self.err("POST", "/api/pause", {"minutes": 5}, status=403, headers={"Origin": "http://evil.example"})["code"], "bad_origin")
        self.assertIsNone(self.server.mock.paused_until, "a refused cross-origin write changed nothing")

    def test_json_content_type_and_body_rules(self):
        self.assertEqual(self.err("POST", "/api/pause", status=415, raw=b'{"minutes": 5}', content_type="text/plain")["code"], "unsupported_media_type")
        self.assertEqual(self.err("POST", "/api/pause", status=415, raw=b'{"minutes": 5}', content_type=None)["code"], "unsupported_media_type")
        self.assertEqual(self.err("POST", "/api/pause", status=400, raw=b"{not json")["code"], "bad_json")
        self.assertEqual(self.err("POST", "/api/pause", status=400, raw=b"[1, 2]")["code"], "bad_json")
        self.assertEqual(self.err("POST", "/api/pause", status=400, raw=b'{"minutes": NaN}')["code"], "bad_json")
        self.assertEqual(self.err("POST", "/api/pause", status=413, raw=b"{" + b" " * (300 * 1024) + b"}")["code"], "too_large")

    def test_routing_errors(self):
        self.assertEqual(self.err("GET", "/api/nope", status=404)["code"], "not_found")
        self.assertEqual(self.err("DELETE", "/api/status", status=405)["code"], "method_not_allowed")
        self.assertEqual(self.err("GET", "/api/push/execute", status=405)["code"], "method_not_allowed")
        status, headers, _ = self.http.request("OPTIONS", "/api/status", auth=False)
        self.assertEqual(status, 405, "no CORS preflight")
        self.assertNotIn("access-control-allow-origin", headers)

    def test_pairing_nonce_is_single_use(self):
        m = self.server.mock
        nonce = m.current_nonce
        self.assertEqual(self.err("POST", "/api/session", {"nonce": "wrong"}, status=401, auth=False)["code"], "bad_nonce")
        self.assertEqual(self.err("POST", "/api/session", {}, status=401, auth=False)["code"], "bad_nonce")
        ok = self.post("/api/session", {"nonce": nonce}, auth=False)
        self.assertEqual(ok.get("token"), mock.UI_TOKEN)
        self.assertEqual(self.err("POST", "/api/session", {"nonce": nonce}, status=401, auth=False)["code"], "bad_nonce", "the second use fails")
        fresh = self.get("/__mock/nonce", auth=False)["nonce"]
        self.assertNotEqual(fresh, nonce)
        self.assertEqual(self.post("/api/session", {"nonce": fresh}, auth=False)["token"], mock.UI_TOKEN)

    def test_scenario_switches(self):
        self.assertEqual(self.get("/__mock/scenario?name=errors", auth=False)["scenario"], "errors")
        self.err("GET", "/api/status", status=500)
        self.assertEqual(self.get("/__mock/scenario?name=expired_session", auth=False)["scenario"], "expired_session")
        self.assertEqual(self.err("GET", "/api/status", status=401)["code"], "unauthorized")
        self.assertEqual(self.http.json("GET", "/__mock/scenario?name=nope", expect=400, auth=False)["error"]["code"], "bad_scenario")
        self.assertEqual(self.get("/__mock/scenario?name=normal", auth=False)["scenario"], "normal")
        self.assertIn("version", self.get("/api/status"))
        self.assertIsInstance(self.get("/__mock/log", auth=False)["requests"], list)


class MockEndpointShapesTest(MockCase):
    """Every endpoint of SPEC section 7 answers with the documented shape (the views are written against these)."""

    def test_status(self):
        s = self.get("/api/status")
        self.assertLessEqual({"version", "now", "uptime_s", "paused_until", "tracker", "openproject", "setup", "paths", "warnings"}, set(s))
        t = s["tracker"]
        self.assertLessEqual({"window_source", "browser_source", "mic", "camera", "idle", "locked", "current", "meeting"}, set(t))
        self.assertLessEqual({"connected", "last_sample_age_s"}, set(t["window_source"]))
        self.assertLessEqual({"label", "app", "ctx_key", "clause", "since", "assignment"}, set(t["current"]))
        self.assertLessEqual({"configured", "base_url", "api_key_source"}, set(s["openproject"]))
        ids = [r["id"] for r in s["setup"]]
        self.assertEqual(ids, ["daemon", "window_source", "browser_source", "openproject", "git_roots", "calendar", "vscode"])
        for row in s["setup"]:
            self.assertIn(row["state"], ("ok", "todo", "error", "optional"))
            self.assertLessEqual({"id", "state", "detail"}, set(row))

    def test_day(self):
        d = self.get(f"/api/day?date={today()}")
        self.assertLessEqual({"date", "timezone", "first_ts", "last_ts", "dismissed", "slices", "meetings", "open_windows", "open_tabs", "evidence", "quality", "totals", "by_wp", "by_app"}, set(d))
        self.assertTrue(d["slices"])
        for s in d["slices"]:
            self.assertLessEqual({"start", "end", "seconds", "track", "kind", "app", "label", "ctx_key", "title", "facets", "assignment", "pushed", "billable"}, set(s))
            self.assertIn(s["kind"], ("active", "idle", "locked"))
            self.assertLess(s["start"], s["end"])
        starts = [s["start"] for s in d["slices"] if s["track"] == "foreground"]
        self.assertEqual(starts, sorted(starts))
        self.assertLessEqual({"tracked_s", "active_s", "billable_s", "assigned_s", "unassigned_s", "ignored_s", "idle_s", "locked_s", "meeting_s", "pushed_s", "pushable_s"}, set(d["totals"]))
        self.assertLessEqual({"gaps", "chrome_without_site_s"}, set(d["quality"]))
        for m in d["meetings"]:
            self.assertLessEqual({"id", "start", "end", "seconds", "title", "app", "evidence", "weak", "assignment", "pushed_s"}, set(m))
        t = d["totals"]  # the partition of SPEC section 4: one definition for every endpoint
        self.assertAlmostEqual(t["active_s"], t["tracked_s"] - t["idle_s"] - t["locked_s"], delta=1)
        self.assertAlmostEqual(t["billable_s"], t["active_s"] - t["ignored_s"], delta=1)
        self.assertAlmostEqual(t["unassigned_s"], t["billable_s"] - t["assigned_s"], delta=1)
        self.assertAlmostEqual(t["pushable_s"], t["assigned_s"] - t["pushed_s"], delta=1)

    def test_day_validation(self):
        self.assertEqual(self.err("GET", "/api/day?date=garbage")["code"], "bad_range")
        self.assertEqual(self.err("GET", "/api/day?date=2026-02-31")["code"], "bad_range")
        self.assertEqual(self.err("GET", "/api/day")["code"], "bad_range")
        empty = self.get(f"/api/day?date={days_ago(400)}")
        self.assertEqual(empty["slices"], [])

    def test_days_are_zero_filled(self):
        a, b = days_ago(9), today()
        days = self.get(f"/api/days?from={a}&to={b}")["days"]
        self.assertEqual([d["date"] for d in days], [(dt.date.fromisoformat(a) + dt.timedelta(n)).isoformat() for n in range(10)])
        for d in days:
            self.assertLessEqual({"date", "tracked_s", "assigned_s", "unassigned_s", "ignored_s", "idle_s", "meeting_s", "pushed_s", "pushable_s", "is_weekend", "dismissed"}, set(d))
        self.assertEqual(self.err("GET", f"/api/days?from={b}&to={a}")["code"], "bad_range")

    def test_activities_hierarchy(self):
        a = self.get(f"/api/activities?from={today()}&to={today()}")
        self.assertLessEqual({"from", "to", "groups"}, set(a))
        self.assertTrue(a["groups"])
        for g in a["groups"]:
            self.assertLessEqual({"app", "label", "seconds", "assigned_s", "unassigned_s", "ignored_s", "pushed_s", "nodes"}, set(g))
            for n in g["nodes"]:
                self.assertLessEqual({"id", "level", "label", "ctx_key", "track", "seconds", "clause", "assignment", "children"}, set(n))
                self.assertEqual(n["level"], "context")
                self.assertTrue(n["clause"])
                for c in n["children"]:
                    self.assertEqual(c["level"], "detail")
                    for k, v in n["clause"].items():
                        self.assertIn(k, c["clause"], "a detail clause extends its context clause")

    def test_suggestions_open_and_titles(self):
        s = self.get(f"/api/suggestions?from={today()}&to={today()}")
        self.assertIn("suggestions", s)
        o = self.get("/api/open")
        self.assertLessEqual({"ts", "groups"}, set(o))
        for g in o["groups"]:
            self.assertLessEqual({"app", "items"}, set(g))
            for item in g["items"]:
                self.assertIn("clause", item)
        t = self.get("/api/diagnostics/titles")["titles"]
        for row in t:
            self.assertLessEqual({"app", "title", "match_text", "count", "last_ts", "classified_as"}, set(row))
        self.assertLessEqual(len(t), 200)

    def test_suggestion_candidates_are_what_the_daemon_can_produce(self):
        """After G8 the daemon makes no candidate whose only reason is "assigned to me" (suggest.py): the mock must not serve one,
        and it keeps a context without any candidate so the UI's empty state is exercised against it."""
        contexts = [x for x in self.get(f"/api/suggestions?from={days_ago(29)}&to={today()}")["suggestions"] if x.get("kind") != "block"]
        self.assertTrue(contexts)
        for x in contexts:
            for c in x["candidates"]:
                self.assertTrue(any(not r.startswith("assigned to me") for r in c["reasons"]), (x["ctx_key"], c["wp_id"], c["reasons"]))
        self.assertTrue(any(not x["candidates"] and not x["strong"] for x in contexts), "one context has no candidate")
        self.assertTrue(any(x["candidates"] for x in contexts), "and another one has")

    def test_rules_list(self):
        rules = self.get("/api/rules")["rules"]
        self.assertTrue(rules)
        for r in rules:
            self.assertLessEqual({"id", "name", "enabled", "action", "wp", "clauses", "priority", "activity_id", "comment", "applies_from", "applies_until", "origin", "stats", "warnings"}, set(r), r["id"])
            self.assertIn(r["action"], ("assign", "ignore"))
            self.assertLessEqual({"seconds_30d", "last_matched_ts"}, set(r["stats"]))
        self.assertTrue(any(r["warnings"] for r in rules), "the fixtures include a rule with a warning")
        self.assertTrue(any(not r["enabled"] for r in rules))
        p = self.get(f"/api/rules/{rules[0]['id']}/preview?from={days_ago(9)}&to={today()}")
        self.assertLessEqual({"seconds", "days", "unpushed_days"}, set(p))

    def test_openproject_helpers(self):
        wps = self.get("/api/op/work-packages?q=&scope=mine&limit=25")["work_packages"]
        self.assertTrue(wps)
        for w in wps:
            self.assertLessEqual({"id", "key", "subject", "status", "status_closed", "type", "project", "assignee", "in_scope", "can_log_time"}, set(w))
        found = self.get("/api/op/work-packages?q=sync&scope=all")["work_packages"]
        self.assertTrue(found and all("sync" in (w["subject"] + w["key"]).lower() for w in found))
        one = self.get("/api/op/work-packages/1234")
        self.assertEqual(one["work_package"]["id"], 1234)
        self.assertEqual(self.get("/api/op/work-packages/APEX-17")["work_package"]["id"], 1234, "keys work like ids")
        self.assertEqual(self.err("GET", "/api/op/work-packages/9999999", status=404)["code"], "wp_not_found")
        acts = self.get("/api/op/activities?wp_id=1234")["activities"]
        self.assertTrue(acts)
        for a in acts:
            self.assertLessEqual({"id", "name", "is_default"}, set(a))
        self.assertEqual(self.err("GET", "/api/op/activities?wp_id=abc")["code"], "bad_request")
        t = self.post("/api/op/test", {})
        self.assertIs(t["ok"], True)
        self.assertEqual(self.post("/api/op/test", {"api_key": "bad"})["ok"], False)
        self.assertEqual(self.err("POST", "/api/op/test", {"base_url": "https://openproject.acme.example"})["code"], "bad_request", "a base_url needs an api_key")

    def test_settings_and_friends(self):
        s = self.get("/api/settings")
        self.assertNotIn("api_key", s["openproject"], "the key is write-only")
        self.assertIs(s["openproject"]["api_key_set"], True)
        self.assertLessEqual({"push", "tracking", "meetings", "git", "integrations", "ui", "openproject"}, set(s))
        self.assertNotIn("http", json.dumps(s["meetings"]["calendar_ics"]), "calendar feed URLs are never echoed back")
        c = self.get("/api/settings/connection-info")
        self.assertEqual(set(c), {"url", "token"})
        self.assertEqual(c["token"], mock.INGEST_TOKEN)
        self.assertNotEqual(c["token"], mock.UI_TOKEN, "the UI token never leaves through another endpoint")
        v = self.get("/api/integrations/vscode")
        self.assertLessEqual({"configured", "settings_path", "has_window_title", "proposed", "diff_preview"}, set(v))
        self.assertNotIn(mock.UI_TOKEN, json.dumps([s, v]))

    def test_export(self):
        a, b = days_ago(9), today()
        j = self.get(f"/api/export?from={a}&to={b}&format=json")
        self.assertIn("rows", j)
        status, headers, payload = self.http.request("GET", f"/api/export?from={a}&to={b}&format=csv")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers["content-type"])
        self.assertRegex(headers.get("content-disposition", ""), r'filename="?kiply-[0-9-]+[\w.-]*\.csv"?')
        rows = list(csv.reader(io.StringIO(payload.decode())))
        self.assertGreater(len(rows), 1)
        for row in rows[1:]:
            for cell in row:
                self.assertNotRegex(cell, r"^[=+\-@\t\r]", "CSV cells that start with a formula character are prefixed")
        self.assertEqual(self.err("GET", f"/api/export?from={a}&to={b}&format=xml")["code"], "bad_request")

    def test_errors_always_have_the_documented_shape(self):
        cases = [("GET", "/api/day?date=x", None), ("GET", "/api/nope", None), ("PUT", "/api/rules/999", {"name": "x"}), ("DELETE", "/api/rules/999", None), ("POST", "/api/push/execute", {}),
                 ("POST", "/api/assign", {}), ("POST", "/api/blocks", {}), ("POST", "/api/pushes/999/resolve", {"action": "release", "confirm": True}), ("POST", "/api/maintenance/purge", {"before": "x"})]
        for method, path, body in cases:
            st, _, payload = self.http.request(method, path, body)
            self.assertGreaterEqual(st, 400, f"{method} {path}")
            err = json.loads(payload)["error"]
            self.assertEqual(set(err), {"code", "message", "details"}, f"{method} {path}")
            self.assertRegex(err["code"], r"^[a-z][a-z0-9_]*$")
            self.assertTrue(err["message"])
            self.assertNotRegex(err["message"], r"Traceback|File \"", "no stack traces over the wire")


class MockStateTest(MockCase):
    """The mock is stateful on purpose: what a view writes is what the next read returns."""

    def test_rule_lifecycle(self):
        before = self.get("/api/rules")["rules"]
        body = {"name": "Docs", "action": "assign", "wp": {"id": 1301}, "clauses": [{"app": "chrome", "domain": "wiki.example.org"}], "comment": "Docs", "enabled": True}
        created = self.post("/api/rules", body, expect=201)
        rule = created["rule"] if "rule" in created else created
        rid = rule["id"]
        self.assertEqual(len(self.get("/api/rules")["rules"]), len(before) + 1)
        self.assertEqual(rule["wp"]["id"], 1301)
        # switching it off is an in-place edit; moving it to another work package is a semantic change that closes it
        off = self.http.json("PUT", f"/api/rules/{rid}", {"enabled": False})
        self.assertFalse((off.get("rule") or off)["enabled"])
        moved = self.http.json("PUT", f"/api/rules/{rid}", {"wp": {"id": 1522}, "from_day": days_ago(2)})
        listed = {r["id"]: r for r in self.get("/api/rules")["rules"]}
        self.assertEqual(listed[rid]["applies_until"], days_ago(3), "the old rule ends the day before from_day")
        newer = [r for r in listed.values() if r["wp"] and r["wp"]["id"] == 1522 and r["clauses"] == body["clauses"]]
        self.assertTrue(newer, "a new rule starts at from_day")
        self.assertEqual(newer[0]["applies_from"], days_ago(2))
        self.assertTrue(moved)
        self.http.json("DELETE", f"/api/rules/{rid}")
        self.assertNotIn(rid, {r["id"] for r in self.get("/api/rules")["rules"]})
        self.assertEqual(self.err("DELETE", f"/api/rules/{rid}", status=404)["code"], "not_found")

    def test_rule_validation_mirrors_the_spec_limits(self):
        base = {"action": "assign", "wp": {"id": 1301}}
        for clauses in ([], [{}], [{"nonsense": "x"}], [{"title": {"op": "regex", "value": "a.*"}}], [{"title": {"op": "contains", "value": "a"}}],
                        [{"app": "x"}] * 21, [{f: "v1" for f in list(rules_mod.FACET_NAMES)[:9]}]):
            self.assertEqual(self.err("POST", "/api/rules", dict(base, clauses=clauses))["code"], "bad_rule", clauses if len(str(clauses)) < 80 else "long")
        self.assertEqual(self.err("POST", "/api/rules", dict(base, clauses=[{"app": "x"}], action="explode"))["code"], "bad_rule")
        for field, value in (("name", 5), ("enabled", "yes"), ("priority", 5000), ("priority", True)):
            self.assertEqual(self.err("POST", "/api/rules", dict(base, clauses=[{"app": "x"}], **{field: value}))["code"], "bad_rule", field)

    def test_assign_undo_and_unassign(self):
        d = self.get(f"/api/day?date={today()}")
        un_before = d["totals"]["unassigned_s"]
        self.assertGreater(un_before, 0)
        slice_ = next(s for s in d["slices"] if s["kind"] == "active" and not s["assignment"])
        clause = {k: slice_["facets"][k] for k in ("app", "track") if k in slice_["facets"]}
        clause.update({k: v for k, v in slice_["facets"].items() if k not in clause and k in ("chat", "domain", "project")})
        resp = self.post("/api/assign", {"action": "assign", "wp": {"id": 1301}, "clauses": [clause], "persist": True, "applies_from": today(), "scope": {"from": today(), "to": today()}})
        self.assertTrue(resp.get("created_rule_ids") or resp.get("created_manual_ids"), resp)
        after = self.get(f"/api/day?date={today()}")["totals"]["unassigned_s"]
        self.assertLess(after, un_before)
        self.post("/api/assign/undo", {"created_rule_ids": resp.get("created_rule_ids", []), "created_manual_ids": resp.get("created_manual_ids", []), "replaced": resp.get("replaced", [])})
        self.assertAlmostEqual(self.get(f"/api/day?date={today()}")["totals"]["unassigned_s"], un_before, delta=1)

    def test_block_over_locked_time_answers_like_the_daemon(self):
        """D1: POST /api/blocks reports the locked seconds under the block (api.h_block_create: warnings + locked_s)."""
        day = self.server.mock.long_day()
        slices = self.get(f"/api/day?date={day}")["slices"]
        locked = next(s for s in slices if s["kind"] == "locked")
        over = self.post("/api/blocks", {"start": locked["start"] - 600, "end": locked["end"] + 600, "title": "Away"}, expect=201)
        self.assertEqual(over["warnings"], ["block_overlaps_locked"])
        self.assertAlmostEqual(over["locked_s"], locked["seconds"], delta=1)
        self.assertEqual(over["meetings"], [over["meeting"]])
        free = next(s for s in slices if s["kind"] == "idle")
        clear = self.post("/api/blocks", {"start": free["start"], "end": free["end"], "title": "Away"}, expect=201)
        self.assertEqual((clear["warnings"], clear["locked_s"]), ([], 0))

    def test_pause_and_resume(self):
        r = self.post("/api/pause", {"minutes": 30})
        self.assertGreater(r["paused_until"], self.get("/api/status")["now"])
        self.assertEqual(self.get("/api/status")["paused_until"], r["paused_until"])
        self.assertIsNone(self.post("/api/pause", {"resume": True})["paused_until"])
        self.assertEqual(self.err("POST", "/api/pause", {})["code"], "bad_request")

    def test_dismiss_day_is_reversible(self):
        d = days_ago(2)
        self.post(f"/api/days/{d}/dismiss", {"dismissed": True})
        self.assertTrue(next(x for x in self.get(f"/api/days?from={d}&to={d}")["days"])["dismissed"])
        self.post(f"/api/days/{d}/dismiss", {"dismissed": False})
        self.assertFalse(next(x for x in self.get(f"/api/days?from={d}&to={d}")["days"])["dismissed"])

    def test_settings_round_trip_and_the_api_key_stays_write_only(self):
        self.http.json("PUT", "/api/settings", {"tracking": {"idle_threshold_s": 420}})
        self.assertEqual(self.get("/api/settings")["tracking"]["idle_threshold_s"], 420)
        self.assertEqual(self.err("PUT", "/api/settings", {"tracking": {"idle_threshold_s": "soon"}})["code"], "bad_settings")
        self.assertEqual(self.err("PUT", "/api/settings", {"tracking": {"no_such_key": 1}})["code"], "bad_settings")
        self.http.json("PUT", "/api/settings", {"openproject": {"api_key": "a-very-long-secret-token-value"}})
        self.assertNotIn("a-very-long-secret-token-value", json.dumps(self.get("/api/settings")))
        self.assertEqual(self.err("PUT", "/api/settings", {"openproject": {"api_key": 5}})["code"], "bad_settings")

    def test_purge_is_a_dry_run_without_confirm(self):
        before = days_ago(1)
        dry = self.post("/api/maintenance/purge", {"before": before, "confirm": False})
        self.assertIn("unpushed_assigned_s", json.dumps(dry))
        self.assertEqual(self.err("POST", "/api/maintenance/purge", {"before": today(), "confirm": False})["code"], "bad_range", "before must be yesterday or earlier")
        self.assertEqual(self.err("POST", "/api/maintenance/scrub", {"match": "ab", "confirm": True})["code"], "bad_request")
        self.assertEqual(self.err("POST", "/api/maintenance/scrub", {"match": "secret", "confirm": False})["code"], "confirm_required")

    def test_scrub_answers_a_dry_run_without_confirm_with_the_daemons_shape(self):
        keys = {"dry_run", "mode", "counts", "deleted", "neutralised", "neutralised_s", "wal_truncated", "matched_not_removed"}  # retention.scrub
        dry = self.post("/api/maintenance/scrub", {"match": "github.com", "mode": "text", "dry_run": True})
        self.assertEqual(set(dry), keys)
        self.assertEqual((dry["dry_run"], dry["mode"], dry["wal_truncated"]), (True, "text", None))
        self.assertEqual(set(dry["matched_not_removed"]), {"rules", "manual_assignments", "pushes"})
        real = self.post("/api/maintenance/scrub", {"match": "github.com", "mode": "text", "confirm": True})
        self.assertEqual((set(real), real["dry_run"], real["wal_truncated"]), (keys, False, True))
        self.assertEqual(real["counts"], dry["counts"], "the dry run reports what the real one then does")
        self.assertEqual(self.err("POST", "/api/maintenance/scrub", {"match": "github.com", "dry_run": False})["code"], "confirm_required")
        self.assertEqual(self.err("POST", "/api/maintenance/scrub", {"match": "github.com", "mode": "everything", "dry_run": True})["code"], "bad_request")


class PushFlowTest(MockCase):
    """The push endpoints against the daemon's contract: pushplan._public_plan for shapes, pushplan.PushError for codes."""

    def preview(self, **extra):
        body = {"from": days_ago(9), "to": days_ago(1)}
        body.update(extra)
        return self.post("/api/push/preview", body)

    @staticmethod
    def request_for(plan, **edits):
        entries = []
        for e in plan["entries"]:
            item = {"id": e["id"], "include": e["include"], "minutes": e["minutes"], "comment": e["comment"], "activity_id": e["activity"]["id"] if e["activity"] else 1,
                    "overrides": [], "ack_language": False}
            item.update(edits.get(e["id"], {}))
            entries.append(item)
        return {"plan_id": plan["plan_id"], "confirm": True, "entries": entries, "confirm_days": [], **edits.get("_top", {})}

    @staticmethod
    def clean(request, plan):
        """Make the unedited plan sendable: tick what the daemon offers, confirm flagged days, skip what cannot be cleared."""
        for item, e in zip(request["entries"], plan["entries"]):
            codes = e.get("error_codes", [])
            if any(c not in ("over_cap", "activity_required", "out_of_scope", "weekend") for c in codes):
                item["include"] = False
            elif "out_of_scope" in codes or "weekend" in codes:
                item["include"] = False
        request["confirm_days"] = [d["date"] for d in plan["days"] if d["flagged"]]
        return request

    def test_preview_shape_is_the_public_plan_of_pushplan(self):
        plan = self.preview()
        self.assertLessEqual({"plan_id", "created", "from", "to", "entries", "days", "unassigned", "unplanned", "matrix", "totals", "blocking_errors", "blocking_error_codes", "notices", "first_push", "settings"}, set(plan))
        entry_keys = {"id", "date", "include", "wp", "seconds", "minutes", "hours", "comment", "comment_origin", "activity", "activity_required", "sources", "already_on_wp_hours", "warnings", "errors", "error_codes", "allowed_overrides"}
        for e in plan["entries"]:
            self.assertLessEqual(entry_keys, set(e))
            self.assertEqual(len(e["errors"]), len(e["error_codes"]), "errors and error_codes are parallel lists")
            self.assertLessEqual({"id", "key", "subject", "project", "status", "status_closed", "in_scope", "can_log_time"}, set(e["wp"]))
            self.assertTrue(set(e["allowed_overrides"]) <= {"cap", "scope", "weekend"})
            self.assertGreaterEqual(e["minutes"], 1)
            for c in e["error_codes"]:
                self.assertRegex(c, r"^[a-z_]+$")
        for d in plan["days"]:
            self.assertLessEqual({"date", "tracked_minutes", "planned_minutes", "already_logged_minutes", "pending_ledger_minutes", "cap_minutes", "remaining_minutes", "over_cap_by_minutes", "is_weekend", "is_today", "flagged", "flag_reason", "dismissed", "ledger_fetch_failed", "warnings"}, set(d))
        self.assertLessEqual({"small_s", "weekend_s", "blocked_s", "excluded_s", "dismissed_s", "today_s", "small_items"}, set(plan["unplanned"]))
        self.assertLessEqual({"days", "rows"}, set(plan["matrix"]))
        self.assertEqual(plan["totals"]["entries"], sum(1 for e in plan["entries"] if e["include"]))
        self.assertEqual(plan["totals"]["minutes"], sum(e["minutes"] for e in plan["entries"] if e["include"]))
        self.assertLessEqual({"round_minutes", "round_mode", "cap_hours", "allow_weekends", "comment_detail"}, set(plan["settings"]))
        self.assertEqual(len(plan["blocking_errors"]), len(plan["blocking_error_codes"]))

    def test_the_fixtures_cover_every_case_the_view_handles(self):
        plan = self.preview()
        codes = {c for e in plan["entries"] for c in e["error_codes"]}
        self.assertLessEqual({"over_cap", "out_of_scope", "activity_required", "weekend"}, codes)
        self.assertTrue(any(d["flagged"] for d in plan["days"]), "a flagged day")
        self.assertTrue(any(not e["include"] for e in plan["entries"]), "a ticked-off weekend entry")
        self.assertTrue(any(e["comment_origin"] == "rule" for e in plan["entries"]))

    def test_validation_of_the_preview_request(self):
        self.assertEqual(self.err("POST", "/api/push/preview", {"from": "x", "to": today()})["code"], "bad_range")
        self.assertEqual(self.err("POST", "/api/push/preview", {"from": days_ago(40), "to": days_ago(1)})["code"], "bad_range")
        self.assertEqual(self.err("POST", "/api/push/preview", {"from": days_ago(3), "to": days_ago(1), "comment_detail": "everything"})["code"], "bad_request")

    def test_execute_requires_confirm_and_every_entry(self):
        plan = self.preview()
        req = self.clean(self.request_for(plan), plan)
        self.assertEqual(self.err("POST", "/api/push/execute", dict(req, confirm=False))["code"], "confirm_required")
        short = dict(req, entries=req["entries"][1:])
        self.assertEqual(self.err("POST", "/api/push/execute", short)["code"], "bad_request")
        dup = dict(req, entries=req["entries"] + req["entries"][:1])
        self.assertEqual(self.err("POST", "/api/push/execute", dup)["code"], "bad_request")
        bad = copy.deepcopy(req)
        bad["entries"][0]["minutes"] = 0
        self.assertEqual(self.err("POST", "/api/push/execute", bad)["code"], "bad_request")
        self.assertEqual(self.get("/api/pushes")["pushes"].__len__(), len(self.server.mock._seed_pushes()), "refused requests wrote nothing")

    def test_execute_refuses_with_validation_failed_and_lists_what_is_wrong(self):
        plan = self.preview()
        req = self.request_for(plan)  # every entry as proposed: over cap, out of scope, activity missing, flagged day unconfirmed
        err = self.err("POST", "/api/push/execute", req)
        self.assertEqual(err["code"], "validation_failed")
        problems = err["details"]["errors"]
        self.assertTrue(problems)
        for p in problems:
            self.assertLessEqual({"code", "message"}, set(p))
        self.assertLessEqual({"over_cap", "day_unconfirmed"}, {p["code"] for p in problems})

    def test_overrides_must_be_offered_by_the_daemon(self):
        plan = self.preview()
        plain = next(e for e in plan["entries"] if not e["allowed_overrides"])
        req = self.clean(self.request_for(plan), plan)
        next(i for i in req["entries"] if i["id"] == plain["id"])["overrides"] = ["weekend"]
        err = self.err("POST", "/api/push/execute", req)
        self.assertEqual(err["code"], "override_not_allowed")
        self.assertEqual(err["details"]["entry_id"], plain["id"])

    def test_send_replay_and_ledger(self):
        plan = self.preview()
        req = self.clean(self.request_for(plan), plan)
        # the cap is the one thing the user clears with a tick; fit by ticking it on the entries of the day that is over
        for d in plan["days"]:
            if d["over_cap_by_minutes"]:
                for item, e in zip(req["entries"], plan["entries"]):
                    if e["date"] == d["date"] and item["include"]:
                        item["overrides"] = ["cap"]
        res = self.post("/api/push/execute", req)
        self.assertLessEqual({"batch_id", "results", "created", "failed", "unknown"}, set(res))
        self.assertEqual(len(res["results"]), len(plan["entries"]))
        for r in res["results"]:
            self.assertLessEqual({"id", "status", "op_time_entry_id", "minutes", "error"}, set(r))
            self.assertIn(r["status"], ("created", "failed", "unknown", "skipped"))
        self.assertEqual(res["created"], sum(1 for r in res["results"] if r["status"] == "created"))
        self.assertGreater(res["created"], 0)
        again = self.post("/api/push/execute", req)
        self.assertEqual(again, res, "executing the same plan again replays the result and creates nothing")
        pushes = self.get("/api/pushes")["pushes"]
        self.assertEqual(sum(1 for p in pushes if p["batch_id"] == res["batch_id"]), res["created"])
        for p in pushes:
            self.assertLessEqual({"id", "batch_id", "created_at", "spent_on", "wp_id", "wp_key", "hours", "minutes", "activity_id", "op_time_entry_id", "status", "error", "released_at", "wp_link", "entry_link"}, set(p))
            self.assertRegex(p["wp_link"], r"^https://openproject\.acme\.example/work_packages/\d+$")
        self.assertEqual(self.preview()["first_push"], False)

    def test_plan_expired_and_stale(self):
        plan = self.preview()
        req = self.clean(self.request_for(plan), plan)
        self.get("/__mock/stale", auth=False)
        err = self.err("POST", "/api/push/execute", req, status=409)
        self.assertEqual(err["code"], "plan_stale")
        self.assertTrue(err["details"]["stale_reasons"])
        self.assertEqual(self.err("POST", "/api/push/execute", dict(req, plan_id="p_unknown"), status=409)["code"], "plan_expired")

    def test_resolving_a_ledger_row_follows_the_daemon_rules(self):
        pushes = self.get("/api/pushes")["pushes"]
        unknown = next(p for p in pushes if p["status"] == "unknown")
        created = next(p for p in pushes if p["status"] == "created" and p["id"] not in self.server.mock.missing_ids)
        missing = next(p for p in pushes if p["id"] in self.server.mock.missing_ids)
        self.assertEqual(self.err("POST", f"/api/pushes/{unknown['id']}/resolve", {"action": "confirm", "confirm": True})["code"], "bad_request", "an entry id is required")
        self.assertEqual(self.err("POST", f"/api/pushes/{unknown['id']}/resolve", {"action": "confirm", "op_time_entry_id": 0, "confirm": True})["code"], "bad_request")
        self.assertEqual(self.err("POST", f"/api/pushes/{unknown['id']}/resolve", {"action": "confirm", "op_time_entry_id": 77})["code"], "confirm_required")
        self.assertEqual(self.err("POST", f"/api/pushes/{unknown['id']}/resolve", {"action": "confirm", "op_time_entry_id": created["op_time_entry_id"], "confirm": True}, status=409)["code"], "entry_already_linked")
        self.assertEqual(self.err("POST", f"/api/pushes/{created['id']}/resolve", {"action": "release", "confirm": True}, status=409)["code"], "entry_still_exists")
        self.assertEqual(self.err("POST", f"/api/pushes/{created['id']}/resolve", {"action": "confirm", "op_time_entry_id": 5, "confirm": True}, status=409)["code"], "invalid_state")
        ok = self.post(f"/api/pushes/{unknown['id']}/resolve", {"action": "confirm", "op_time_entry_id": 4321, "confirm": True})
        self.assertEqual((ok["status"], ok["op_time_entry_id"]), ("created", 4321))
        released = self.post(f"/api/pushes/{missing['id']}/resolve", {"action": "release", "confirm": True})
        self.assertEqual(released["status"], "released")
        self.assertEqual(self.err("POST", f"/api/pushes/{missing['id']}/resolve", {"action": "release", "confirm": True}, status=409)["code"], "invalid_state")
        self.assertEqual(self.err("POST", "/api/pushes/999999/resolve", {"action": "release", "confirm": True}, status=404)["code"], "not_found")
        verify = self.post("/api/pushes/verify", {"from": days_ago(20), "to": today()})
        self.assertLessEqual({"checked", "pushes", "missing_in_op", "unverified", "needs_resolution"}, set(verify))
        self.assertNotIn(missing["id"], verify["missing_in_op"], "a released row is no longer verified")


class PushFirstPushTest(MockCase):
    scenario = "first_push"

    def test_the_first_push_carries_a_notice_and_is_limited_to_one_entry(self):
        plan = self.post("/api/push/preview", {"from": days_ago(9), "to": days_ago(1)})
        self.assertIs(plan["first_push"], True)
        self.assertTrue(plan["notices"])
        req = PushFlowTest.clean(PushFlowTest.request_for(plan), plan)
        for item, e in zip(req["entries"], plan["entries"]):
            if any(d["over_cap_by_minutes"] for d in plan["days"] if d["date"] == e["date"]):
                item["overrides"] = ["cap"]
        included = [i for i in req["entries"] if i["include"]]
        self.assertGreater(len(included), 1)
        err = self.err("POST", "/api/push/execute", req)
        self.assertEqual(err["code"], "first_push_single_entry")
        self.assertTrue(err["details"]["errors"])
        for item in included[1:]:
            item["include"] = False
        res = self.post("/api/push/execute", req)
        self.assertEqual(res["created"], 1)
        self.assertIs(self.post("/api/push/preview", {"from": days_ago(9), "to": days_ago(1)})["first_push"], False)


class ScenarioTest(unittest.TestCase):
    def run_scenario(self, name):
        server = mock.MockServer(name).start()
        self.addCleanup(server.stop)
        return Http(server)

    def test_fresh_install(self):
        h = self.run_scenario("fresh")
        status = h.json("GET", "/api/status")
        states = {r["id"]: r["state"] for r in status["setup"]}
        self.assertEqual(states["openproject"], "todo")
        self.assertEqual(states["window_source"], "todo")
        self.assertIs(status["openproject"]["configured"], False)
        self.assertEqual(h.json("GET", f"/api/day?date={today()}")["slices"], [])
        self.assertEqual(h.json("GET", "/api/pushes")["pushes"], [])
        self.assertEqual(h.error("GET", "/api/op/work-packages?q=&scope=mine", status=400)["code"], "op_not_configured")

    def test_openproject_down(self):
        h = self.run_scenario("op_down")
        self.assertEqual(h.error("GET", "/api/op/work-packages?q=x", status=502)["code"], "op_unreachable")
        self.assertEqual(h.error("POST", "/api/pushes/verify", {"from": days_ago(3), "to": today()}, status=502)["code"], "op_unreachable")
        self.assertEqual(h.json("POST", "/api/op/test", {})["ok"], False)
        self.assertIn("tracker", h.json("GET", "/api/status"), "status never calls OpenProject")

    def test_plan_expired_once(self):
        h = self.run_scenario("plan_expired")
        plan = h.json("POST", "/api/push/preview", {"from": days_ago(9), "to": days_ago(1)})
        req = PushFlowTest.clean(PushFlowTest.request_for(plan), plan)
        self.assertEqual(h.error("POST", "/api/push/execute", req, status=409)["code"], "plan_expired")
        plan2 = h.json("POST", "/api/push/preview", {"from": days_ago(9), "to": days_ago(1)})
        self.assertNotEqual(plan2["plan_id"], plan["plan_id"])

    def test_push_problems_fail_one_entry_and_leave_one_unknown(self):
        h = self.run_scenario("push_problems")
        plan = h.json("POST", "/api/push/preview", {"from": days_ago(9), "to": days_ago(1)})
        req = PushFlowTest.clean(PushFlowTest.request_for(plan), plan)
        for item, e in zip(req["entries"], plan["entries"]):
            if any(d["over_cap_by_minutes"] for d in plan["days"] if d["date"] == e["date"]):
                item["overrides"] = ["cap"]
        res = h.json("POST", "/api/push/execute", req)
        statuses = [r["status"] for r in res["results"] if r["status"] != "skipped"]
        self.assertEqual(statuses[:2], ["failed", "unknown"])
        self.assertEqual((res["failed"], res["unknown"]), (1, 1))
        self.assertTrue(next(r for r in res["results"] if r["status"] == "failed")["error"])


class CalendarRobustnessTest(unittest.TestCase):
    """The fixtures must not depend on the weekday or the hour the suite runs at (it once failed at 00:01 and on Sundays).

    The mock is built for a pretend date and driven with a pretend clock; every weekday and weekend day twice, at hours
    before the working day, at midday, and just before midnight.
    """

    FIRST = dt.date(2026, 12, 7)  # a Monday
    HOURS = ("00:01", "08:30", "13:00", "23:45")

    def check(self, http_, today_, now_):
        day = http_.json("GET", f"/api/day?date={today_}")
        self.assertTrue(day["slices"], "today has data")
        self.assertTrue(http_.json("GET", f"/api/activities?from={today_}&to={today_}")["groups"], "and a tree")
        frm, to = days_ago_from(today_, 9), days_ago_from(today_, 1)
        plan = http_.json("POST", "/api/push/preview", {"from": frm, "to": to})
        codes = {c for e in plan["entries"] for c in e["error_codes"]}
        self.assertLessEqual({"over_cap", "out_of_scope", "activity_required", "weekend"}, codes)
        self.assertTrue(any(d["flagged"] for d in plan["days"]), "a flagged day")
        self.assertTrue(any(d["over_cap_by_minutes"] for d in plan["days"]), "a day over the cap")
        self.assertTrue(all(d["date"] <= to for d in plan["days"]))
        self.assertEqual(http_.json("GET", f"/api/days?from={frm}&to={today_}")["days"][-1]["date"], today_)
        self.assertTrue(any(s["kind"] == "active" and not s["assignment"] for s in day["slices"]), "something left to assign today")
        # and the whole send works, whatever day it is
        req = PushFlowTest.clean(PushFlowTest.request_for(plan), plan)
        over = {d["date"] for d in plan["days"] if d["over_cap_by_minutes"]}
        for item, e in zip(req["entries"], plan["entries"]):
            if e["date"] in over:
                item["overrides"] = ["cap"]
        self.assertGreater(http_.json("POST", "/api/push/execute", req)["created"], 0)

    def test_every_weekday_at_every_hour(self):
        from unittest import mock as umock
        for n in range(14):
            date = (self.FIRST + dt.timedelta(n)).isoformat()
            start, _ = mock.timeutil.day_bounds(date)
            for hhmm in self.HOURS:
                h, mm = hhmm.split(":")
                now = start + int(h) * 3600 + int(mm) * 60
                with self.subTest(date=date, weekday=dt.date.fromisoformat(date).strftime("%a"), at=hhmm):
                    with umock.patch.object(mock.timeutil, "today", lambda d=date: d), umock.patch.object(mock.Mock, "now", lambda self, t=now: t):
                        server = mock.MockServer("normal").start()
                        try:
                            self.check(Http(server), date, now)
                        finally:
                            server.stop()


def days_ago_from(day: str, n: int) -> str:
    return (dt.date.fromisoformat(day) - dt.timedelta(days=n)).isoformat()


# ---------------------------------------------------------------------------------------------------- real collaborators

try:
    from pushplan_support import ACT_ENG, MON, SAT, TUE, WED, WP_A, WP_B, WP_OTHER_SCOPE, WP_VIEW, Env  # noqa: E402
except Exception:  # pragma: no cover - the support module belongs to another agent; skip when it is not there
    Env = None


@unittest.skipUnless(NODE and Env is not None, "node or tests/pushplan_support.py is not available")
class RealPushplanRoundTrip(Env if Env is not None else unittest.TestCase):
    """What the Push view builds from a REAL plan is accepted by the REAL pushplan.execute_plan.

    Node runs the view's own evaluatePlan / buildExecuteBody on the plan JSON; Python executes the body it produced
    against the fake OpenProject (loopback; the real OpenProject is never contacted).
    """

    PUSH_JS = (WEB / "views" / "push.js").as_uri()
    SCRIPT = """
    import { evaluatePlan, buildExecuteBody, initialEdit } from %s;
    const chunks = [];
    for await (const c of process.stdin) chunks.push(c);
    const { plan, ticks, confirm, untick } = JSON.parse(Buffer.concat(chunks).toString());
    const edits = new Map(plan.entries.map((e) => [e.id, initialEdit(e)]));
    for (const id of untick || []) edits.get(id).include = false;
    const confirmDays = new Set(confirm ? plan.days.filter((d) => d.flagged).map((d) => d.date) : []);
    let ev = evaluatePlan(plan, edits, confirmDays, { minEntryMinutes: 15 });
    if (ticks) {
      for (const [id, ed] of edits) for (const o of ev.entries[id].offered) ed.overrides.add(o);
      ev = evaluatePlan(plan, edits, confirmDays, { minEntryMinutes: 15 });
    }
    console.log(JSON.stringify({ blockers: ev.blockers, body: buildExecuteBody(plan, edits, confirmDays), included: ev.includedCount }));
    """ % json.dumps(PUSH_JS)

    CFG_PUSH = {"first_push_single_entry": False}

    def ui(self, plan, ticks=False, confirm=True, untick=()):
        res = subprocess.run([NODE, "--input-type=module", "-e", self.SCRIPT], input=json.dumps({"plan": plan, "ticks": ticks, "confirm": confirm, "untick": list(untick)}), capture_output=True, text=True, timeout=60, cwd=tempfile.gettempdir())
        self.assertEqual(res.returncode, 0, res.stderr[:600])
        return json.loads(res.stdout)

    def test_a_clean_plan_has_no_blockers_and_the_daemon_accepts_the_request(self):
        self.work(MON, WP_A, 120)
        self.work(TUE, WP_B, 60)
        plan = self.preview(MON, TUE)
        out = self.ui(plan)
        self.assertEqual(out["blockers"], [], "the view finds nothing wrong with a clean real plan")
        self.assertEqual(out["included"], len(plan["entries"]))
        results = self.execute(plan, request=out["body"])
        self.assertEqual(results["created"], len(plan["entries"]))
        self.assertEqual(results["failed"] + results["unknown"], 0)

    def test_the_mock_plan_has_every_key_of_the_real_plan(self):
        self.work(MON, WP_A, 120)
        self.work(SAT, WP_A, 45)
        self.work(TUE, WP_OTHER_SCOPE, 60)
        real = self.preview(SAT, TUE)
        server = mock.MockServer("normal").start()
        self.addCleanup(server.stop)
        fake = Http(server).json("POST", "/api/push/preview", {"from": days_ago(9), "to": days_ago(1)})
        self.assertLessEqual(set(real), set(fake), "top-level keys")
        self.assertLessEqual(set().union(*[set(e) for e in real["entries"]]), set().union(*[set(e) for e in fake["entries"]]), "entry keys")
        self.assertLessEqual(set().union(*[set(d) for d in real["days"]]), set().union(*[set(d) for d in fake["days"]]), "day keys")
        self.assertLessEqual(set(real["unplanned"]), set(fake["unplanned"]))
        self.assertLessEqual(set(real["matrix"]), set(fake["matrix"]))
        self.assertLessEqual(set(real["settings"]), set(fake["settings"]))
        self.assertLessEqual(set(real["entries"][0]["wp"]), set(fake["entries"][0]["wp"]))
        real_codes = {c for e in real["entries"] for c in e["error_codes"]}
        self.assertTrue(real_codes, "the real plan has entry errors in this scenario")

    def test_scope_and_weekend_errors_are_blockers_until_the_ticked_override_clears_them(self):
        self.work(MON, WP_A, 60)
        self.work(SAT, WP_A, 45)
        self.work(TUE, WP_OTHER_SCOPE, 60)
        plan = self.preview(SAT, TUE)
        codes = {c for e in plan["entries"] for c in e["error_codes"]}
        self.assertLessEqual({"out_of_scope", "weekend"}, codes)
        blocked = self.ui(plan)
        self.assertTrue(any("outside the allowed project scope" in b for b in blocked["blockers"]), blocked["blockers"])
        with self.assertRaises(pushplan.PushError) as ctx:
            self.execute(plan, request=blocked["body"])
        self.assertEqual(ctx.exception.code, "validation_failed", "what the view calls blocked, the daemon refuses too")
        ticked = self.ui(plan, ticks=True)
        self.assertEqual([b for b in ticked["blockers"] if "scope" in b], [], "ticking the offered override clears the scope blocker")
        offered = {o for e in ticked["body"]["entries"] for o in e["overrides"]}
        self.assertTrue(offered <= {"scope", "weekend", "cap"})
        results = self.execute(plan, request=ticked["body"])
        self.assertGreater(results["created"], 0)

    def test_unticking_the_entry_that_cannot_be_logged_lets_the_rest_be_sent(self):
        """OPS-03: the daemon's plan-level blockers belong to entries that were ticked at preview; unticking one clears it."""
        self.work(MON, WP_VIEW, 60, start=(11, 0))  # a work package the user may not log time on
        self.work(MON, WP_A, 120, start=(13, 0))
        self.work(TUE, WP_B, 120)
        plan = self.preview(MON, TUE)
        bad = self.entry(plan, wp=WP_VIEW)
        self.assertIn("cannot_log_time", bad["error_codes"])
        self.assertTrue(plan["blocking_errors"], "the daemon reports the entry as a plan-level blocker")
        blocked = self.ui(plan)
        self.assertTrue(any(f"#{WP_VIEW}" in b for b in blocked["blockers"]), blocked["blockers"])
        with self.assertRaises(pushplan.PushError):
            self.execute(plan, request=blocked["body"])
        cleared = self.ui(plan, untick=[bad["id"]])
        self.assertEqual([b for b in cleared["blockers"] if f"#{WP_VIEW}" in b], [], "no blocker of the unticked entry is left")
        self.assertEqual(cleared["included"], len(plan["entries"]) - 1)
        self.assertFalse(next(x for x in cleared["body"]["entries"] if x["id"] == bad["id"])["include"])
        results = self.execute(plan, request=cleared["body"])
        self.assertEqual(results["created"], len(plan["entries"]) - 1, "the daemon accepts what the view now allows")
        self.assertEqual(results["failed"] + results["unknown"], 0)

    def test_the_first_push_guard_matches_between_view_and_daemon(self):
        self.cfg["push"]["first_push_single_entry"] = True
        self.work(MON, WP_A, 120)
        self.work(TUE, WP_B, 60)
        plan = self.preview(MON, TUE)
        self.assertIs(plan["first_push"], True)
        self.assertTrue(plan["notices"])
        out = self.ui(plan)
        self.assertTrue(any("first push is limited to one entry" in b for b in out["blockers"]), out["blockers"])
        with self.assertRaises(pushplan.PushError) as ctx:
            self.execute(plan, request=out["body"])
        self.assertEqual(ctx.exception.code, "first_push_single_entry")
        out["body"]["entries"][1]["include"] = False
        self.assertEqual(self.execute(plan, request=out["body"])["created"], 1)

    def test_an_unconfirmed_flagged_day_is_refused_by_both(self):
        self.work(MON, WP_A, 20)  # a very short day: flagged
        plan = self.preview(MON, MON)
        flagged = [d for d in plan["days"] if d["flagged"]]
        self.assertTrue(flagged, "a 20 minute day is flagged by the daemon")
        out = self.ui(plan, confirm=False)
        self.assertTrue(any("normal working day" in b for b in out["blockers"]))
        self.assertEqual(out["body"]["confirm_days"], [])
        with self.assertRaises(pushplan.PushError) as ctx:
            self.execute(plan, request=out["body"])
        self.assertEqual(ctx.exception.code, "validation_failed")
        done = self.ui(plan, confirm=True)
        self.assertEqual(done["blockers"], [])
        self.assertEqual(done["body"]["confirm_days"], [d["date"] for d in flagged])
        self.assertEqual(self.execute(plan, request=done["body"])["created"], len(plan["entries"]))


# ---------------------------------------------------------------------------------------------------- the JS unit tests


@unittest.skipUnless(NODE, "node is not installed")
class JsUnitTests(unittest.TestCase):
    """tests/js/ui-*.test.mjs. Node 22 needs explicit files (a directory argument is treated as a file)."""

    def test_ui_unit_tests_pass(self):
        files = sorted(glob.glob(str(ROOT / "tests" / "js" / "ui-*.test.mjs")))
        self.assertTrue(files, "tests/js/ui-*.test.mjs exist")
        env = dict(os.environ, TZ="Europe/Madrid")
        res = subprocess.run([NODE, "--test", *files], capture_output=True, text=True, timeout=180, cwd=str(ROOT), env=env)
        tail = "\n".join(res.stdout.splitlines()[-25:])
        self.assertEqual(res.returncode, 0, f"{tail}\n{res.stderr[-600:]}")
        self.assertRegex(res.stdout, r"# fail 0")


@unittest.skipUnless(NODE, "node is not installed")
class TitlePatternEditorTest(unittest.TestCase):
    """G6: what the Settings editor assumes about Teams / Outlook title patterns is what the daemon enforces, and the
    patterns it builds from a window title pass the daemon's own checks and recognise exactly that window."""

    # (app, kind, title, options for the part that changes, facets the daemon must read back from the title)
    CASES = [
        ("teams", "chat", "Conversación con Ana Torres | Microsoft Teams", {}, {"chat": "Conversación con Ana Torres"}),
        ("teams", "chat", "Chat | Ana (Torres) [x] | Microsoft Teams", {"part": 1}, {"chat": "Ana (Torres) [x]"}),
        ("teams", "meeting", "Weekly sync ^$.*+?{}\\ | Microsoft Teams", {}, {"meeting": "Weekly sync ^$.*+?{}\\"}),
        ("teams", "channel", "General | Lab team | Microsoft Teams", {}, {"channel": "General", "team": "Lab team"}),
        ("teams", "channel", "General | Lab team | Microsoft Teams", {"part": 1, "teamPart": 0}, {"channel": "Lab team", "team": "General"}),
        ("teams", "channel", "Reunión | Equipo ñandú", {}, {"channel": "Reunión", "team": "Equipo ñandú"}),
        ("teams", "section", "Calendario | Microsoft Teams", {}, {"section": "Calendario"}),
        ("teams", "chat", "Ana Torres", {}, {"chat": "Ana Torres"}),
        ("teams", "meeting", "Ünïcode ✓ 😀 | Microsoft Teams", {}, {"meeting": "Ünïcode ✓ 😀"}),
        ("teams", "app", "Microsoft Teams (preview)", {}, {}),
        ("teams", "other", "Unusual <b>x</b> | Teams (new) #1 & co.", {}, {}),
        ("outlook", "section", "Calendar - Robin Lee - Outlook", {}, {"section": "Calendar"}),
        ("outlook", "section", "Calendar - Correo - Outlook", {"part": 1}, {"section": "Correo"}),
        ("outlook", "app", "Outlook (new)", {}, {}),
        ("outlook", "other", "Fwd: [x] (1) - Outlook", {}, {}),
    ]

    @classmethod
    def setUpClass(cls):
        import random
        rng = random.Random(7)
        alphabet = list("ab é😀.^$*+?{}[]|()\\-#& ")
        cls.strings = ["".join(rng.choice(alphabet) for _ in range(rng.randint(1, 30))) for _ in range(300)]
        script = f"""
        import * as S from {json.dumps((WEB / 'views' / 'settings.js').as_uri())};
        const chunks = []; for await (const c of process.stdin) chunks.push(c);
        const job = JSON.parse(Buffer.concat(chunks).toString());
        console.log(JSON.stringify({{
          limits: S.PATTERN_LIMITS, kinds: S.PATTERN_KINDS, groups: S.KIND_GROUPS,
          built: job.cases.map(([app, kind, text, opts]) => S.patternFromTitle(app, kind, text, opts)),
          escaped: job.strings.map((t) => S.escapePatternText(t)),
        }}));
        """
        job = json.dumps({"cases": [list(c[:4]) for c in cls.CASES], "strings": cls.strings})
        res = subprocess.run([NODE, "--input-type=module", "-e", script], input=job, capture_output=True, text=True, timeout=30, cwd=tempfile.gettempdir())
        if res.returncode != 0:
            raise RuntimeError(res.stderr[:500])
        cls.js = json.loads(res.stdout)

    def test_limits_kinds_and_groups_are_the_daemons(self):
        from kiply.enrich import teams
        self.assertEqual(self.js["limits"], {"entries": config.MAX_TITLE_PATTERNS, "length": config.MAX_TITLE_PATTERN_LEN})
        self.assertEqual(set(self.js["groups"]), set(teams._KINDS))
        for app, kinds in self.js["kinds"].items():
            allowed = config._TITLE_GROUPS[f"{app}_title_patterns"]
            for kind in kinds:
                self.assertIn(kind, teams._KINDS, f"{app}: {kind}")
                self.assertLessEqual(set(self.js["groups"][kind]), allowed, f"{app}/{kind}: the daemon refuses a group the editor asks for")

    def test_every_pattern_built_from_a_title_passes_the_daemon_checks(self):
        by_app: dict[str, list] = {"teams": [], "outlook": []}
        for (app, kind, title, _opts, _facets), built in zip(self.CASES, self.js["built"]):
            self.assertIsNone(built["problem"], title)
            entry = {"kind": kind, "pattern": built["pattern"], "strength": ""}
            path = f"meetings.{app}_title_patterns"
            self.assertEqual(config.check_title_patterns(path, [entry]), [entry], f"{app}/{kind}: {built['pattern']}")
            by_app[app].append(built["pattern"])
        # the timing probe too: the same child process the daemon runs when the patterns are saved
        for app, patterns in by_app.items():
            config.probe_title_patterns([(f"meetings.{app}_title_patterns", i, p) for i, p in enumerate(patterns)])

    def test_a_built_pattern_reads_back_exactly_the_window_it_came_from(self):
        import re
        from kiply.enrich import teams
        for (app, kind, title, _opts, facets), built in zip(self.CASES, self.js["built"]):
            user = ((kind, built["pattern"], ""),)
            # never a catch-all, whatever the app or kind: text without the fixed part of the title does not match
            self.assertIsNone(re.compile(built["pattern"], re.IGNORECASE).match("zzz unrelated window title"), built["pattern"])
            if app == "teams":
                info = teams.parse_teams_title(title, user)
                self.assertIsNotNone(info, f"{kind}: {built['pattern']}")
                self.assertEqual(info["kind"], kind, built["pattern"])
                self.assertEqual({k: v for k, v in info.items() if k not in ("kind", "strength")}, facets, built["pattern"])
                # not a catch-all: text that lacks the fixed part is left to the built-in patterns
                self.assertIsNone(teams.parse_teams_title("zzz unrelated window title", user), built["pattern"])
            else:
                got = teams.outlook_facets(title, None, user, record=False)
                if kind == "section":
                    self.assertEqual(got, {"section": teams._OUTLOOK_CANON[facets["section"].lower()]}, built["pattern"])
                self.assertEqual(teams.outlook_facets("zzz unrelated window title", None, user, record=False), {"section": "other"}, built["pattern"])

    def test_escaping_makes_any_text_a_literal_the_daemon_accepts(self):
        import re
        for original, escaped in zip(self.strings, self.js["escaped"]):
            self.assertIsNotNone(re.fullmatch(escaped, original, re.IGNORECASE), f"{original!r} -> {escaped!r}")
            config._scan_title_regex(escaped, config._TITLE_GROUPS["teams_title_patterns"])  # raises when the grammar refuses it
        # control and bidi characters are refused by the daemon inside a pattern: the editor never writes one
        self.assertFalse(any(config._TITLE_CTRL_RE.search(e) for e in self.js["escaped"]))


if __name__ == "__main__":
    unittest.main()
