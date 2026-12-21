"""Property tests over a corpus of realistic and hostile inputs: every Activity is safe to store, its context clause
matches its own facets (SPEC 3), detail clauses extend the context clause, nothing raises, and classify is fast."""

import json
import random
import statistics
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply import enrich  # noqa: E402
from kiply.enrich import _common as C  # noqa: E402
from kiply.model import Activity  # noqa: E402

from test_enrich_common import (  # noqa: E402
    LOCAL_HOST, TEAMS_ID, EnrichCase, load_fixture, local_match, make_cfg,
)

# facet names a rule may use (SPEC 3 table); a clause built by enrich must stay inside this set
RULE_FACETS = {"app", "track", "project", "domain", "chat", "channel", "cwd", "wm_class", "pwa", "section", "meeting_app",
               "branch", "team", "repo_path", "host", "browser_label", "url", "file", "page_title", "title", "meeting", "command", "subject", "to"}
BAD_CHARS = set(chr(c) for c in list(range(0, 32)) + list(range(0x7F, 0xA0))) | set("‮‭‏‎⁦⁩​﻿")


def walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk_strings(k)
            yield from walk_strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from walk_strings(v)


class Invariants:
    """Mixin with the checks every Activity must pass."""

    def check_activity(self, a, label=""):
        self.assertIsInstance(a, Activity, label)
        self.assertIsInstance(a.app, str)
        self.assertIsInstance(a.label, str)
        self.assertTrue(a.label, label)
        self.assertLessEqual(len(a.label), 200)
        self.assertIsInstance(a.ctx_key, str)
        self.assertTrue(a.ctx_key)
        f = a.facets
        self.assertIsInstance(f, dict)
        self.assertEqual(f["track"] in ("foreground", "meeting"), True, label)
        self.assertIsInstance(f.get("app"), str)
        self.assertIsInstance(f.get("wp_hints"), list)
        for h in f["wp_hints"]:
            self.assertEqual(set(h), {"kind", "value", "source"})
            self.assertIn(h["kind"], ("key", "id"))
        for k, v in f.items():
            if k != "wp_hints":
                self.assertIsInstance(v, (str, int), (label, k))
                self.assertNotIsInstance(v, bool)
        encoded = json.dumps(f).encode("utf-8")  # sqlite / utf-8 safe: no lone surrogates
        self.assertLess(len(encoded), 8000)
        for text in walk_strings([f, a.label, a.ctx_key]):
            self.assertFalse(BAD_CHARS & set(text), (label, text[:60]))
        for key in ("title", "page_title"):
            if key in f:
                self.assertLessEqual(len(f[key]), C.MAX_TITLE)
        clause = enrich.context_clause(f)
        self.assertTrue(clause, label)
        self.assertTrue(local_match(clause, f), (label, clause, f))
        self.assertLessEqual(len(clause), 8)
        self.check_clause_valid(clause, label)
        seen = set()
        for node in enrich.detail_nodes(f):
            self.assertEqual(set(node) - {"only_with_siblings"}, {"id", "label", "clause"})
            self.assertIn(node.get("only_with_siblings", True), (True,))  # only ever present as True
            self.assertNotIn(node["id"], seen)
            seen.add(node["id"])
            self.assertTrue(node["label"])
            extra = node["clause"]
            for k, v in clause.items():
                self.assertEqual(extra.get(k), v, (label, "detail clause must extend the context clause", k))
            self.assertGreater(len(extra), len(clause))
            self.assertTrue(local_match(extra, f), (label, extra, f))
            self.check_clause_valid(extra, label)
        if a.app in ("private", "kiply"):
            self.assertEqual(set(f), {"app", "track", "wp_hints"})
            self.assertTrue(a.redacted)

    def check_clause_valid(self, clause, label=""):
        self.assertLessEqual(len(clause), 8)
        for name, matcher in clause.items():
            self.assertIn(name, RULE_FACETS, label)
            if isinstance(matcher, str):
                self.assertTrue(0 < len(matcher) <= 200, (label, name, len(matcher)))
            else:
                self.assertIn(matcher["op"], ("equals", "prefix", "contains", "glob"))
                self.assertTrue(0 < len(matcher["value"]) <= 200, (label, name))
                if matcher["op"] in ("contains", "glob"):
                    self.assertGreaterEqual(len(matcher["value"]), 2)


def corpus_cases():
    cases = load_fixture("windows.json")
    for case in cases:
        window = dict(case["window"])
        if isinstance(window.get("title"), str):
            window["title"] = window["title"].replace("{host}", LOCAL_HOST)
        yield case["name"], window, case["tab"]


class CorpusPropertyTests(EnrichCase, Invariants):
    def test_every_corpus_activity_satisfies_the_invariants(self):
        count = 0
        for name, window, tab in corpus_cases():
            a = enrich.classify(window, tab, self.cfg)
            self.check_activity(a, name)
            self.assertEqual(enrich.classify(window, tab, self.cfg), a, name)  # deterministic
            count += 1
            if tab is not None:
                for active in (True, False):
                    self.check_activity(enrich.classify_tab({**tab, "active": active}, None, self.cfg), f"{name} tab active={active}")
        self.assertGreaterEqual(count, 50)

    def test_corpus_spans_every_app_of_the_table(self):
        apps = {enrich.classify(w, t, self.cfg).app for _n, w, t in corpus_cases()}
        for expected in ("vscode", "chrome", "firefox", "teams", "outlook", "terminal", "files", "other", "private", "kiply",
                         "ide", "thunderbird", "evolution", "geary", "gmail"):
            self.assertIn(expected, apps)

    def test_special_activities_and_meetings(self):
        for a in (enrich.idle_activity(), enrich.locked_activity(), enrich.no_focus_activity(), enrich.private_activity(),
                  enrich.kiply_activity(), enrich.meeting_activity("teams", "Weekly 2026-12-03", self.cfg),
                  enrich.meeting_activity("zoom", None, self.cfg), enrich.meeting_activity("manual", "x" * 500, self.cfg)):
            self.check_activity(a, a.ctx_key)

    def test_detail_clause_selects_subsets_of_the_context(self):
        # a detail clause of one slice must not match a different leaf of the same context
        a = self.classify("google-chrome", "", tab=self.tab("https://github.com/o/r/pull/1", "PR 1"))
        b = self.classify("google-chrome", "", tab=self.tab("https://github.com/o/r/pull/2", "PR 2"))
        node_a = enrich.detail_nodes(a.facets)[0]
        self.assertTrue(local_match(node_a["clause"], a.facets))
        self.assertFalse(local_match(node_a["clause"], b.facets))
        self.assertTrue(local_match(enrich.context_clause(a.facets), b.facets))

    def test_pending_private_text_never_appears_anywhere(self):
        secret = "TOPSECRET-4711"
        cfg = make_cfg(redact_title_globs=[f"*{secret}*"], ignore_apps=["vault"], ignore_domains=["secret.example"])
        cases = [
            (self.win("code", f"{secret}.py - atlas - Visual Studio Code"), None),
            (self.win("Slack", f"chat {secret}"), None),
            (self.win("vault", f"{secret}"), None),
            (self.win("google-chrome", "x"), self.tab("https://secret.example/a", secret)),
            (self.win("google-chrome", "x"), self.tab("https://ok.example/a", secret)),
            (self.win("google-chrome", "x", _browser_connected=True), self.tab("https://ok.example/a", "t", incognito=True, label=secret)),
            (self.win(f"crx_{TEAMS_ID}", f"Chat | {secret} | Microsoft Teams"), None),
            (self.win("org.gnome.Ptyxis", f"{secret}@{LOCAL_HOST}:/tmp"), None),
        ]
        for window, tab in cases:
            a = enrich.classify(window, tab, cfg)
            blob = json.dumps([a.facets, a.label, a.ctx_key, [n for n in enrich.detail_nodes(a.facets)]])
            self.assertNotIn(secret, blob, window)
            self.assertNotIn(secret, json.dumps(enrich.unclassified_titles()) if a.app != "teams" else "")


class HostileInputTests(EnrichCase, Invariants):
    def test_hostile_titles_everywhere(self):
        titles = load_fixture("hostile.json")["titles"] + ["A" * 1_000_000, "\u0000" * 1000, "‮" * 5000 + "x", "é" * 300_000]
        wm_classes = ["code", "google-chrome", f"crx_{TEAMS_ID}", "org.gnome.Ptyxis", "firefox", "Slack", "org.gnome.Nautilus", "teams-for-linux",
                      "outlook-for-linux", "zoom", None, "", "\u0000", "x" * 1000]
        for title in titles:
            for wm in wm_classes:
                window = {"id": 1, "wm_class": wm, "title": title, "pid": 9}
                a = enrich.classify(window, None, self.cfg)
                self.check_activity(a, f"{wm!r} {title[:20]!r}")
                for tab_title in (title, None):
                    tab = {"url": "https://example.com/" + title[:50], "title": tab_title, "active": True, "label": title}
                    self.check_activity(enrich.classify(window, tab, self.cfg), f"tab {wm!r} {title[:20]!r}")
                hint = enrich.meeting_hint(window, None, self.cfg)
                self.assertTrue(hint is None or set(hint) == {"app", "title", "strength"})

    def test_hostile_wm_class_and_app_id_values(self):
        values = [None, 0, -1, True, 1.5, float("nan"), "", " ", "\x00", [], {}, b"bytes", ("t",), "x" * 100000, "\ud800", "‮"]
        for wm in values:
            for app_id in values:
                for pid in (None, True, -1, 0, 2 ** 40, "12", 1.5, 4242):
                    window = {"id": wm, "wm_class": wm, "app_id": app_id, "title": wm, "pid": pid}
                    self.check_activity(enrich.classify(window, None, self.cfg), repr((wm, app_id, pid))[:60])

    def test_hostile_tab_dicts(self):
        junk = [None, 5, "x", [], {}, {"url": 5}, {"url": [], "title": {}}, {"url": "https://a.com/", "title": 5, "incognito": "yes", "active": 1},
                {"url": "https://" + "a" * 3000 + ".com/", "title": "t", "active": True}, {"url": "https://a.com/" + "x/" * 5000, "active": True}]
        for tab in junk:
            self.check_activity(enrich.classify({"wm_class": "google-chrome", "title": "t"}, tab, self.cfg), repr(tab)[:50])
            self.check_activity(enrich.classify_tab(tab, {"incognito": "x"}, self.cfg), repr(tab)[:50])
            enrich.meeting_hint({"wm_class": "google-chrome", "title": "t"}, tab, self.cfg)

    def test_hostile_recent_repo_and_flags(self):
        for recent in (None, 5, "x", [], {}, {"cwd": 5}, {"cwd": "/tmp", "age_s": float("nan")}, {"cwd": "/tmp", "age_s": float("inf")},
                       {"cwd": "/tmp", "age_s": 1, "branch": {"x": 1}}, {"cwd": "\x00", "age_s": 1}, {"repo_path": "/x" * 5000, "age_s": 1}):
            window = {"id": 1, "wm_class": "kitty", "title": "x", "_recent_repo": recent, "_browser_connected": recent}
            self.check_activity(enrich.classify(window, None, self.cfg), repr(recent)[:50])

    def test_garbage_config_never_breaks_classification(self):
        cfgs = [None, {}, {"tracking": None}, {"tracking": {"ignore_apps": [None, 5, "x" * 5000], "redact_title_globs": ["[", "*" * 600, 5, None],
                                                             "pwa_apps": {"short": "x", 5: 6}, "no_title_domains": [None]}},
                {"meetings": {"teams_title_patterns": "nope"}}, {"meetings": {"teams_title_patterns": [{"kind": "chat", "pattern": "("}, 5]}},
                {"server": {"port": "abc"}}, {"server": None}]
        with self.assertLogs("kiply.enrich", "WARNING"):  # the invalid pattern is reported (without its text)
            for cfg in cfgs:
                for _n, window, tab in corpus_cases():
                    self.check_activity(enrich.classify(window, tab, cfg), repr(cfg)[:40])

    def test_random_junk_never_raises(self):
        rng = random.Random(20261203)
        atoms = [None, 0, 1, -1, True, False, 3.14, "", "x", "Chat | A | Microsoft Teams", "code", "google-chrome", "https://a.com/b/c",
                 "\x00", "‮", "a" * 700, [], {}, [1], {"a": 1}, b"b", "me@h:~", "- Visual Studio Code", "(3) x 10:00"]
        keys = ["id", "wm_class", "app_id", "title", "pid", "workspace", "minimized", "_recent_repo", "_browser_connected", "url", "incognito", "active", "label"]
        for _ in range(500):
            window = {k: rng.choice(atoms) for k in rng.sample(keys, rng.randint(0, len(keys)))}
            tab = {k: rng.choice(atoms) for k in rng.sample(keys, rng.randint(0, len(keys)))}
            self.check_activity(enrich.classify(window, rng.choice([None, tab, 5, window]), self.cfg), repr(window)[:60])
            self.check_activity(enrich.classify_tab(tab, rng.choice([None, window]), self.cfg), repr(tab)[:60])
            enrich.meeting_hint(window, tab, self.cfg)
            self.check_activity(enrich.meeting_activity(rng.choice(atoms), rng.choice(atoms), self.cfg), "meeting")
            enrich.context_clause(rng.choice(atoms + [window, tab]))
            enrich.detail_nodes(rng.choice(atoms + [window, tab]))
            enrich.title_key(rng.choice(atoms))
            enrich.extract_hints(rng.choice(atoms), rng.choice(atoms), source=rng.choice(["title", "branch", "x", None]))

    def test_classifier_exception_degrades_to_a_safe_activity(self):
        from unittest import mock

        with mock.patch.object(enrich.apps, "_vscode", side_effect=RuntimeError("boom with a title: secret")):
            with self.assertLogs("kiply.enrich", level="WARNING") as logs:
                a = enrich.classify({"wm_class": "code", "title": "secret - x - Visual Studio Code"}, None, self.cfg)
        self.check_activity(a)
        self.assertEqual(a.ctx_key, "other|wm=unknown")
        self.assertNotIn("secret", "\n".join(logs.output))  # only the exception class is logged
        self.assertNotIn("secret", json.dumps(a.facets))

    def test_title_key_and_hints_on_one_megabyte(self):
        big = "x" * 1_000_000
        self.assertLessEqual(len(enrich.title_key(big)), C.MAX_TITLE)
        self.assertEqual(enrich.extract_hints(big, source="branch"), [])


class ConcurrencyTests(EnrichCase, Invariants):
    def test_threads_share_caches_safely(self):
        errors = []
        windows = list(corpus_cases())

        def worker(seed):
            rng = random.Random(seed)
            try:
                for _ in range(150):
                    _n, w, t = rng.choice(windows)
                    a = enrich.classify(w, t, self.cfg)
                    assert isinstance(a, Activity)
                    enrich.unclassified_titles()
            except Exception as exc:  # pragma: no cover
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])


class PerformanceTests(EnrichCase):
    def test_classify_is_fast_when_warm(self):
        repo = self.make_repo("projects/atlas", "ref: refs/heads/task/apex-17-x\n")
        ws = self.vscode_dir / "User" / "workspaceStorage" / "h"
        ws.mkdir(parents=True)
        (ws / "workspace.json").write_text(json.dumps({"folder": "file://" + str(repo)}))
        enrich.reset_caches()
        samples = [
            (self.win("code", "main.c - atlas - Visual Studio Code"), None),
            (self.win("google-chrome", "x - Google Chrome"), self.tab("https://github.com/AcmeLabs/atlas/pull/482", "PR title")),
            (self.win("org.gnome.Ptyxis", f"me@{LOCAL_HOST}:{repo}"), None),
            (self.win(f"crx_{TEAMS_ID}", "Chat | Jane Doe | Microsoft Teams"), None),
            (self.win("Slack", "general - Slack"), None),
        ]
        for w, t in samples:  # warm every cache
            enrich.classify(w, t, self.cfg)
        timings = []
        for _ in range(300):
            for w, t in samples:
                started = time.perf_counter()
                enrich.classify(w, t, self.cfg)
                timings.append(time.perf_counter() - started)
        median = statistics.median(timings)
        p95 = sorted(timings)[int(len(timings) * 0.95)]
        # SPEC: < 2 ms typical. The bounds are deliberately generous because the machine is shared with other builds.
        self.assertLess(median, 0.005, f"median {median * 1000:.3f} ms")
        self.assertLess(p95, 0.05, f"p95 {p95 * 1000:.3f} ms")

    def test_hostile_one_megabyte_title_is_cheap(self):
        started = time.perf_counter()
        for wm in ("code", "google-chrome", f"crx_{TEAMS_ID}", "org.gnome.Ptyxis", "Slack"):
            enrich.classify({"wm_class": wm, "title": "x" * 1_000_000}, None, self.cfg)
        self.assertLess(time.perf_counter() - started, 0.5)


if __name__ == "__main__":
    unittest.main()
