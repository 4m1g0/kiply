"""Shared fixtures for the ``test_enrich_*`` files, plus tests of ``enrich._common`` (text hygiene, title_key, caches).

``EnrichCase`` isolates every test from the real machine: VS Code user dir, Chrome ``.desktop`` launchers and the
/proc reader point at temp dirs / fakes, caches and the in-memory ring are reset, and no test touches the real config.
"""

import fnmatch
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply import config, enrich  # noqa: E402
from kiply.enrich import _common as C  # noqa: E402
from kiply.enrich import hints, teams, terminal  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "titles"
TEAMS_ID = "ompifgpmddkgmclendfeacglnodjjndh"
OUTLOOK_ID = "faolnafnngnfdaknnbpnkhgohbobgegn"
UNKNOWN_ID = "abcdefghijklmnopabcdefghijklmnop"
LOCAL_HOST = os.uname().nodename.split(".")[0]


def load_fixture(name):
    with open(FIXTURES / name, encoding="utf-8") as fh:
        return json.load(fh)


def make_cfg(**tracking):
    cfg = config.deep_merge(config.DEFAULTS, {})
    cfg["tracking"].update(tracking)
    return cfg


def _strip_scheme(text):
    return re.sub(r"^[a-z][a-z0-9+.-]*://", "", text, flags=re.I)


def local_match(clause, facets):
    """A tiny local implementation of the SPEC 3 matching rules (rules.py is another engineer's module)."""
    if not isinstance(clause, dict) or not clause:
        return False
    for name, matcher in clause.items():
        if name == "wp_hints":
            return False
        subject = facets.get(name)
        if subject is None or isinstance(subject, (list, dict)):
            return False
        if isinstance(matcher, str):
            op, value = "equals", matcher
        elif isinstance(matcher, dict) and matcher.get("op") in ("equals", "prefix", "contains", "glob"):
            op, value = matcher["op"], matcher.get("value")
        else:
            return False
        if not isinstance(value, str) or not value:
            return False
        s, v = str(subject)[:300].lower(), value.lower()
        if name == "url" and op in ("equals", "prefix"):
            s, v = _strip_scheme(s), _strip_scheme(v)
            ok = (s == v or s == v + "/") if op == "equals" else (s == v or s.startswith(v + "/"))
        elif op == "equals":
            ok = s == v
        elif op == "prefix":
            ok = s.startswith(v)
        elif op == "contains":
            ok = v in s
        else:
            ok = fnmatch.fnmatchcase(s, v)
        if not ok:
            return False
    return True


class EnrichCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vscode_dir = self.root / "vscode"
        (self.vscode_dir / "User").mkdir(parents=True)
        self.apps_dir = self.root / "applications"
        self.apps_dir.mkdir()
        patcher = mock.patch.dict(os.environ, {
            "KIPLY_VSCODE_DIR": str(self.vscode_dir),
            "KIPLY_APPLICATIONS_DIR": str(self.apps_dir),
            "KIPLY_CONFIG_DIR": str(self.root / "cfg"),
            "KIPLY_DATA_DIR": str(self.root / "data"),
            "XDG_CONFIG_HOME": str(self.root / "xdg"),  # the JetBrains recent projects (enrich.titles) are read from here
            "XDG_DATA_HOME": str(self.root / "xdg-data"),  # the Podman container names (enrich.terminal) are read from here
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.reset()
        self.addCleanup(self.reset)
        self.addCleanup(C.set_clocks)
        self.cfg = make_cfg()

    def reset(self):
        enrich.reset_caches()
        enrich.clear_unclassified()
        enrich.set_known_project_identifiers([])
        terminal.set_proc_reader(lambda pid, title_path: None)

    # ---- helpers
    def win(self, wm_class, title="", **extra):
        window = {"id": 1, "wm_class": wm_class, "app_id": None, "title": title, "pid": 4242}
        window.update(extra)
        return window

    def classify(self, wm_class, title="", tab=None, cfg=None, **extra):
        return enrich.classify(self.win(wm_class, title, **extra), tab, cfg or self.cfg)

    def tab(self, url, title="Page", **kw):
        t = {"url": url, "title": title, "window_type": "normal", "incognito": False, "audible": False,
             "instance": "i-1", "label": None, "active": True}
        t.update(kw)
        return t

    def make_repo(self, rel, head="ref: refs/heads/main\n"):
        path = self.root / rel
        (path / ".git").mkdir(parents=True)
        (path / ".git" / "HEAD").write_text(head)
        return path

    def write_desktop(self, pwa_id, name):
        (self.apps_dir / f"chrome-{pwa_id}-Default.desktop").write_text(
            f"[Desktop Entry]\nName={name} (PWA)\nStartupWMClass=crx_{pwa_id}\n")


class CommonTests(unittest.TestCase):
    def test_clean_removes_controls_bidi_and_collapses(self):
        self.assertEqual(C.clean("a\u0000b\tc\n d‮"), "ab c d")
        self.assertEqual(C.clean("‏‎RTL‏"), "RTL")
        self.assertEqual(C.clean("﻿BOM"), "BOM")
        self.assertEqual(C.clean("x\ud800y"), "xy")  # lone surrogates break sqlite / utf-8
        self.assertEqual(C.clean(" sep "), "sep")
        self.assertEqual(C.clean(None), "")
        self.assertEqual(C.clean(12), "")
        self.assertEqual(C.clean(b"bytes"), "")

    def test_clean_bounds_huge_input_cheaply(self):
        out = C.clean("x" * 2_000_000, 512)
        self.assertEqual(len(out), 512)
        out.encode("utf-8")

    def test_safe_text_and_path(self):
        self.assertIsNone(C.safe_text("a\x00b"))
        self.assertIsNone(C.safe_text(5))
        self.assertEqual(C.safe_text("a  b"), "a  b")
        self.assertEqual(C.safe_path("/tmp/a  b"), "/tmp/a  b")
        self.assertIsNone(C.safe_path("relative"))
        self.assertIsNone(C.safe_path("/tmp/x\n"))

    def test_title_key_rules(self):
        k = C.title_key
        self.assertEqual(k("⠋ Building project"), "building project")
        self.assertEqual(k("✳ Fix the build — claude"), "fix the build — claude")
        self.assertEqual(k("(3) Inbox - Gmail"), "inbox - gmail")
        self.assertEqual(k("(12+) Inbox"), "inbox")
        self.assertEqual(k("Meeting notes 12:30"), "meeting notes")
        self.assertEqual(k("Clock 09:05:33"), "clock")
        self.assertEqual(k("  Many   spaces\there  "), "many spaces here")
        self.assertEqual(k("● main.c - atlas"), "main.c - atlas")
        self.assertEqual(k("Task ○ ● x"), "task x")
        self.assertEqual(k("(1) (2) nested"), "nested")
        self.assertEqual(k("12:30"), "12:30")  # a title that is only a clock keeps its identity
        self.assertEqual(k(None), "")
        self.assertEqual(k(42), "")
        # a spinner frame change must not change the identity of the screen
        self.assertEqual(k("⠁ Working"), k("⠂ Working"))
        self.assertEqual(k("⠋ (4) Working 10:01"), k("(5) Working 10:02"))

    def test_title_key_is_idempotent_and_bounded(self):
        samples = ["(1) (2) x 10:00 11:00", "⠀⠁ a", "A  B", "(3)", "10:00 10:01 10:02", "x" * 5000]
        for s in samples:
            once = C.title_key(s)
            self.assertEqual(C.title_key(once), once, s)
            self.assertLessEqual(len(once), C.MAX_TITLE)

    def test_stable_fragment_is_a_substring(self):
        for title in ["⠋ Building 12:30", "(3) Inbox", "plain title", "✳ x ✳"]:
            frag = C.stable_fragment(title)
            self.assertIn(frag.lower(), C.clean(title, 512).lower())
        self.assertEqual(C.stable_fragment("⠋ Building 12:30"), "Building")

    def test_ttl_cache_expiry_and_bound(self):
        now = [100.0]
        C.set_clocks(mono_fn=lambda: now[0])
        self.addCleanup(C.set_clocks)
        cache = C.TTLCache(ttl=10, maxsize=3)
        cache.set("a", 1)
        self.assertEqual(cache.get("a"), 1)
        now[0] += 11
        self.assertIsNone(cache.get("a"))
        for i in range(5):
            cache.set(i, i)
        self.assertEqual(len(cache), 3)
        cache.set("none", None)
        self.assertTrue(cache.has("none"))  # a cached negative result is a hit

    def test_realpath_resolves_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            real = Path(d) / "real"
            real.mkdir()
            link = Path(d) / "home@corp"
            link.symlink_to(real)
            C.reset_caches()
            self.assertEqual(C.realpath(str(link / "x")), str(real.resolve() / "x"))

    def test_local_matcher_sanity(self):
        f = {"app": "chrome", "url": "https://github.com/o/r/pull/482/files", "title": "Hello"}
        self.assertTrue(local_match({"app": "CHROME"}, f))
        self.assertTrue(local_match({"url": {"op": "prefix", "value": "github.com/o/r/pull/482"}}, f))
        self.assertFalse(local_match({"url": {"op": "prefix", "value": "github.com/o/r/pull/48"}}, f))
        self.assertTrue(local_match({"title": {"op": "contains", "value": "ell"}}, f))
        self.assertFalse(local_match({}, f))
        self.assertFalse(local_match({"wp_hints": "x"}, {"wp_hints": []}))


if __name__ == "__main__":
    unittest.main()
