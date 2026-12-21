"""Tests for kiply.github: URL validation, gh invocation hygiene, caching (success 24 h, failure 10 min) and the
graceful-degradation paths. ``gh`` is never run for real: either ``subprocess.run`` is faked or a fake ``gh`` script
is placed first on PATH."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kiply import config, db, github as GH, gitevidence  # noqa: E402
from kiply.enrich import hints as enrich_hints  # noqa: E402

URL = "https://github.com/AcmeLabs/atlas/pull/482"
KNOWN = {"APEX", "HB", "DP"}


def pr_json(branch="task/apex-16-improve-login-error-messages", title="Task/apex 16 improve login error messages",
            body="Adds the pass view.\n\nOP#4217\n", url=URL):
    return {"headRefName": branch, "title": title, "body": body, "url": url}


class UrlTest(unittest.TestCase):
    def test_exact_pr_urls_only(self):
        good = [URL, "https://github.com/a/b/pull/1", "https://github.com/a-b/c.d_e/pull/99999",
                "https://github.com/AcmeLabs/payment-gateway-server/pull/7"]
        for u in good:
            self.assertTrue(GH.is_pr_url(u), u)
        bad = [URL + "/files", URL + "?x=1", URL + "#c", URL + "\n", URL + " ", " " + URL, "http://github.com/a/b/pull/1",
               "https://github.com/a/b/pulls/1", "https://github.com/a/b/issues/1", "https://github.com/a/b/pull/",
               "https://github.com/a/b/pull/x", "https://github.com/a/b/pull/١٢",   # Arabic-Indic digits
               "https://github.com/é/b/pull/1", "https://GITHUB.com/a/b/pull/1", "https://github.com.evil.com/a/b/pull/1",
               "https://user@github.com/a/b/pull/1", "https://github.com/../b/pull/1", "https://github.com/a/../pull/1",
               "https://github.com/a/b/pull/1/../../x", "-https://github.com/a/b/pull/1", "", None, 5, "x" * 400,
               "https://github.com/a/b c/pull/1", "https://github.com/a/b;rm -rf/pull/1"]
        for u in bad:
            self.assertFalse(GH.is_pr_url(u), repr(u))

    def test_normalise(self):
        for u in (URL, URL + "/files", URL + "/commits/abc?x=1#y", "github.com/AcmeLabs/atlas/pull/482/files",
                  "  " + URL + "  "):
            self.assertEqual(GH.normalise_pr_url(u), URL, u)
        for u in ("http://github.com/a/b/pull/1", "https://github.com/a/b/issues/1", "https://github.com/a/b",
                  "https://gitlab.com/a/b/pull/1", "https://github.com/a/b/pull/x", None, "", "github.com/a/*/pull/12"):
            self.assertIsNone(GH.normalise_pr_url(u), repr(u))


class _DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(os.path.join(self.tmp.name, "t.db"))
        self.addCleanup(self.conn.close)
        self.cfg = config.deep_merge(config.DEFAULTS, {})
        patcher = mock.patch.object(enrich_hints, "_known", frozenset(KNOWN))  # the known projects
        patcher.start()
        self.addCleanup(patcher.stop)


class PrInfoTest(_DbCase):
    def runner(self, data=None, calls=None):
        def run(url):
            if calls is not None:
                calls.append(url)
            return data
        return run

    def test_parses_branch_title_and_body_reference(self):
        info = GH.pr_info(URL, self.cfg, self.conn, now=1000, runner=self.runner(pr_json()))
        self.assertEqual((info["owner"], info["repo"], info["number"]), ("AcmeLabs", "atlas", 482))
        self.assertEqual(info["branch"], "task/apex-16-improve-login-error-messages")
        self.assertEqual(info["op_ids"], [4217])
        hints = {(h["kind"], h["value"], h["source"]) for h in info["wp_hints"]}
        self.assertIn(("id", "4217", "pr"), hints)               # OP#<id> in the body
        self.assertIn(("key", "APEX-16", "branch"), hints)       # branch key
        self.assertIn(("key", "APEX-16", "pr"), hints)           # GitHub's auto title 'Task/apex 16 ...'

    def test_body_mentioning_another_ticket_in_prose_is_not_a_hint(self):
        data = pr_json(branch="feat/x", title="Fix", body="Follow-up of APEX-12, see also HB-3. OP#99")
        info = GH.pr_info(URL, self.cfg, self.conn, now=1, runner=self.runner(data))
        self.assertEqual([h["value"] for h in info["wp_hints"]], ["99"])

    def test_op_reference_at_the_end_of_a_long_body(self):
        body = "lorem ipsum " * 1000 + "\nOP#4242"
        info = GH.pr_info(URL, self.cfg, self.conn, now=1, runner=self.runner(pr_json(body=body, branch="x", title="y")))
        self.assertEqual(info["op_ids"], [4242])

    def test_op_key_and_work_package_url_in_body(self):
        body = "OP#APEX-17 and https://openproject.acme.example/work_packages/4217"
        info = GH.pr_info(URL, self.cfg, self.conn, now=1, runner=self.runner(pr_json(body=body, branch="x", title="y")))
        self.assertEqual({(h["kind"], h["value"]) for h in info["wp_hints"]}, {("key", "APEX-17"), ("id", "4217")})

    def test_body_text_is_never_cached(self):
        secret = "internal customer name ACME-CONFIDENTIAL"
        GH.pr_info(URL, self.cfg, self.conn, now=1, runner=self.runner(pr_json(body=secret + " OP#5")))
        row = self.conn.execute("SELECT value FROM cache WHERE key = ?", (f"gh:pr:{URL}",)).fetchone()
        self.assertNotIn("ACME", row[0])
        self.assertNotIn("confidential", row[0].lower())
        self.assertNotIn('"body"', row[0])

    def test_success_is_cached_for_24_hours(self):
        calls = []
        run = self.runner(pr_json(), calls)
        first = GH.pr_info(URL, self.cfg, self.conn, now=1000, runner=run)
        again = GH.pr_info(URL, self.cfg, self.conn, now=1000 + GH.OK_TTL_S - 1, runner=run)
        self.assertEqual(len(calls), 1)
        self.assertEqual(first["op_ids"], again["op_ids"])
        GH.pr_info(URL, self.cfg, self.conn, now=1000 + GH.OK_TTL_S + 1, runner=run)
        self.assertEqual(len(calls), 2)

    def test_failure_is_cached_for_10_minutes(self):
        calls = []
        run = self.runner(None, calls)
        self.assertIsNone(GH.pr_info(URL, self.cfg, self.conn, now=1000, runner=run))
        self.assertIsNone(GH.pr_info(URL, self.cfg, self.conn, now=1000 + 599, runner=run))
        self.assertEqual(len(calls), 1)
        self.assertEqual(GH.FAIL_TTL_S, 600)
        self.assertIsNone(GH.pr_info(URL, self.cfg, self.conn, now=1000 + 601, runner=run))
        self.assertEqual(len(calls), 2)
        ok = GH.pr_info(URL, self.cfg, self.conn, now=1000 + 1300, runner=self.runner(pr_json(), calls))   # recovered
        self.assertIsNotNone(ok)

    def test_expired_failure_after_success_window_is_a_miss(self):
        GH.pr_info(URL, self.cfg, self.conn, now=1000, runner=self.runner(None))
        self.assertEqual(GH.cached_pr_info(URL, self.conn, now=1100), ("failed", None))
        self.assertEqual(GH.cached_pr_info(URL, self.conn, now=2000), ("miss", None))

    def test_disabled_by_config(self):
        calls = []
        cfg = config.deep_merge(self.cfg, {"github": {"enabled": False}})
        self.assertIsNone(GH.pr_info(URL, cfg, self.conn, runner=self.runner(pr_json(), calls)))
        self.assertEqual(calls, [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0], 0)

    def test_non_matching_urls_never_reach_gh(self):
        calls = []
        for u in (URL + "/files", "https://gitlab.com/a/b/pull/1", "http://github.com/a/b/pull/1", "; rm -rf /", "", None):
            self.assertIsNone(GH.pr_info(u, self.cfg, self.conn, runner=self.runner(pr_json(), calls)))
        self.assertEqual(calls, [])

    def test_offline_mode_uses_only_the_cache(self):
        calls = []
        self.assertIsNone(GH.pr_info(URL, self.cfg, self.conn, now=1, offline=True, runner=self.runner(pr_json(), calls)))
        self.assertEqual(calls, [])
        GH.pr_info(URL, self.cfg, self.conn, now=1, runner=self.runner(pr_json(), calls))
        self.assertIsNotNone(GH.pr_info(URL, self.cfg, self.conn, now=2, offline=True, runner=self.runner(None, calls)))
        self.assertEqual(len(calls), 1)

    def test_runner_exception_and_bad_payloads_give_none(self):
        def boom(url):
            raise RuntimeError("boom")
        with self.assertLogs("kiply.github", "WARNING") as logs:
            self.assertIsNone(GH.pr_info(URL, self.cfg, self.conn, now=1, runner=boom))
        self.assertNotIn(URL, " ".join(logs.output))
        for bad in ({"headRefName": 5, "title": "x"}, {"title": "x"}, {"headRefName": "b"}, {}):
            self.conn.execute("DELETE FROM cache")
            self.assertIsNone(GH.pr_info(URL, self.cfg, self.conn, now=1, runner=self.runner(bad)), bad)

    def test_null_body_is_fine(self):
        info = GH.pr_info(URL, self.cfg, self.conn, now=1, runner=self.runner(pr_json(body=None, branch="task/apex-1-x", title="t")))
        self.assertEqual([h["value"] for h in info["wp_hints"]], ["APEX-1"])

    def test_unusable_cache_degrades_to_a_plain_lookup(self):
        broken = mock.Mock()
        broken.execute.side_effect = RuntimeError("db gone")
        with self.assertLogs("kiply.github", "WARNING") as logs:
            info = GH.pr_info(URL, self.cfg, broken, now=1, runner=self.runner(pr_json()))
        self.assertIsNotNone(info)                                  # still answers, just without caching
        self.assertNotIn(URL, " ".join(logs.output))                # the log carries the exception class only


class RunGhTest(_DbCase):
    def completed(self, out="", code=0):
        return subprocess.CompletedProcess(["gh"], code, stdout=out, stderr="")

    def test_command_and_environment(self):
        with mock.patch.object(GH.subprocess, "run", return_value=self.completed(json.dumps(pr_json()))) as run:
            data = GH.run_gh(URL)
        self.assertEqual(data["headRefName"], pr_json()["headRefName"])
        (cmd,), kw = run.call_args
        self.assertEqual(cmd, ["gh", "pr", "view", URL, "--json", "headRefName,title,body,url"])
        self.assertIsInstance(cmd, list)
        self.assertFalse(kw.get("shell"))
        self.assertEqual(kw["timeout"], 10)
        self.assertEqual(kw["env"]["GH_PROMPT_DISABLED"], "1")
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)

    def test_failure_modes_return_none(self):
        for effect in (FileNotFoundError("gh"), PermissionError("x"), subprocess.TimeoutExpired("gh", 10)):
            with mock.patch.object(GH.subprocess, "run", side_effect=effect):
                self.assertIsNone(GH.run_gh(URL))
        for result in (self.completed("", 1), self.completed("not json"), self.completed("[1,2]"), self.completed("null")):
            with mock.patch.object(GH.subprocess, "run", return_value=result):
                self.assertIsNone(GH.run_gh(URL))

    def test_real_subprocess_with_a_fake_gh_on_path(self):
        bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bindir)
        argfile = os.path.join(self.tmp.name, "args.txt")
        script = os.path.join(bindir, "gh")
        Path(script).write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$@\" > '{argfile}'\n"
            f"printf '%s\\n' \"$GH_PROMPT_DISABLED\" >> '{argfile}'\n"
            f"printf '%s' '{json.dumps(pr_json())}'\n")
        os.chmod(script, os.stat(script).st_mode | stat.S_IXUSR)
        with mock.patch.dict(os.environ, {"PATH": bindir}):
            info = GH.pr_info(URL, self.cfg, self.conn, now=5)
        self.assertEqual(info["op_ids"], [4217])
        lines = Path(argfile).read_text().splitlines()
        self.assertEqual(lines, ["pr", "view", URL, "--json", "headRefName,title,body,url", "1"])

    def test_gh_not_installed(self):
        empty = os.path.join(self.tmp.name, "empty")
        os.makedirs(empty)
        with mock.patch.dict(os.environ, {"PATH": empty}):
            self.assertIsNone(GH.pr_info(URL, self.cfg, self.conn, now=5))
        self.assertEqual(GH.cached_pr_info(URL, self.conn, now=6), ("failed", None))   # remembered, not retried at once


class PrInfoRedactionTest(unittest.TestCase):
    """PRV-005, GitHub half: a PR title / branch matching a redaction glob is not cached as text (the hints stay)."""

    URL = "https://github.com/o/r/pull/12"

    def run_pr(self, globs, title, branch):
        cfg = config.deep_merge(config.DEFAULTS, {"tracking": {"redact_title_globs": globs}})
        data = {"headRefName": branch, "title": title, "body": "OP#4242", "url": self.URL}
        return GH.parse_pr(self.URL, data, cfg)

    def test_matching_title_and_branch_are_replaced_but_hints_survive(self):
        info = self.run_pr(["*therapy*"], "Add therapy export", "task/apex-17-therapy")
        self.assertEqual((info["title"], info["branch"]), ("Private", "Private"))
        self.assertIn(4242, info["op_ids"])
        self.assertNotIn("therapy", json.dumps(info).lower())

    def test_other_titles_are_kept_and_no_globs_means_no_change(self):
        info = self.run_pr(["*therapy*"], "Add export", "task/apex-17-export")
        self.assertEqual((info["title"], info["branch"]), ("Add export", "task/apex-17-export"))
        self.assertEqual(self.run_pr([], "Add therapy export", "b")["title"], "Add therapy export")

    def test_the_cached_row_holds_no_matching_text(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = db.connect(os.path.join(tmp.name, "t.db"))
        self.addCleanup(conn.close)
        cfg = config.deep_merge(config.DEFAULTS, {"tracking": {"redact_title_globs": ["*therapy*"]}})
        runner = lambda url: {"headRefName": "b", "title": "Add therapy export", "body": "OP#7", "url": url}
        info = GH.pr_info(self.URL, cfg, conn, now=1000.0, runner=runner)
        self.assertEqual(info["title"], "Private")
        raw = conn.execute("SELECT value FROM cache WHERE key LIKE 'gh:pr:%'").fetchone()[0]
        self.assertNotIn("therapy", raw.lower())


if __name__ == "__main__":
    unittest.main()
