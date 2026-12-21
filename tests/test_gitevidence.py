"""Tests for kiply.gitevidence: key extraction, repo discovery, commits, reflogs, the per-(repo, day) cache and
the subprocess hygiene of SPEC 10.2. Everything runs against throw-away repos in a temp dir (HOME and the git config
are redirected there so the user's real identity and repos are never touched)."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kiply import config, db, enrich, gitevidence as G, rules, timeutil  # noqa: E402
from kiply.enrich import hints as enrich_hints  # noqa: E402

KNOWN = {"APEX", "DP", "HB", "MOB", "TOL", "ARC", "SU", "PD", "OPX", "CUX"}
ME = "me@example.com"
OTHER = "someone.else@example.com"


class _TZ:
    """Pin the timezone: day boundaries in these tests are computed with the real local-time helpers."""

    def setUp(self):
        self._old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        time.tzset()

    def tearDown(self):
        if self._old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._old_tz
        time.tzset()


class ExtractKeysTest(unittest.TestCase):
    """Work package keys and ids in branch names, commit subjects and PR texts: ``enrich.extract_hints``, the one
    extractor of the app, as dicts."""

    CFG = {"openproject": {"project_identifiers": sorted(KNOWN)}}
    CASES = [
        ("task/apex-17-add-csv-export-to-reports", "branch", ["APEX-17"], []),
        ("[APEX-17] Add CSV export to reports", "commit", ["APEX-17"], []),
        ("Task/apex 16 improve login error messages", "pr", ["APEX-16"], []),
        ("fix(x): OP#4217 and HB-22 done", "commit", ["HB-22"], ["4217"]),
        ("https://openproject.acme.example/projects/apex/work_packages/4217/activity", "url", [], ["4217"]),
        ("https://openproject.acme.example/work_packages/APEX-17", "url", ["APEX-17"], []),
        ("bump sha-256 and utf-8, revert-1, copy-46", "commit", [], []),
        ("feat/nested-export-config-lists", "branch", [], []),
        ("171-export-uses-the-wrong-date-format", "branch", [], []),  # GitHub issue number, not a WP
        ("task/dp-2-route-planner", "branch", ["DP-2"], []),
    ]

    def setUp(self):
        patcher = mock.patch.object(enrich_hints, "_known", frozenset())  # whatever another test left in the module
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cases(self):
        for text, source, keys, ids in self.CASES:
            hints = G.extract_hints(text, source=source, cfg=self.CFG)
            got = ([h["value"] for h in hints if h["kind"] == "key"], [h["value"] for h in hints if h["kind"] == "id"])
            self.assertEqual(got, (keys, ids), text)

    def test_it_is_the_enrich_extractor(self):
        for text, source, _keys, _ids in self.CASES:
            self.assertEqual(G.extract_hints(text, source=source, cfg=self.CFG),
                             [{"kind": h.kind, "value": h.value, "source": h.source}
                              for h in enrich.extract_hints(text, source=source, cfg=self.CFG)], text)
        # so it honours the same settings: the user's own exclusions too
        cfg = {"tracking": {"hint_exclude_prefixes": ["HB"]}}
        self.assertEqual(G.extract_hints("[HB-22] x and OP#HB-3", source="commit", cfg=cfg), [])

    def test_hint_shape_and_sources(self):
        hints = G.extract_hints("[APEX-17] x, OP#4217", source="commit", cfg=self.CFG)
        self.assertEqual(hints, [{"kind": "key", "value": "APEX-17", "source": "commit"},
                                 {"kind": "id", "value": "4217", "source": "commit"}])

    def test_keys_are_normalised_upper_without_zero_padding(self):
        hints = G.extract_hints("task/apex-016-x", source="branch", cfg=self.CFG)
        self.assertEqual([h["value"] for h in hints], ["APEX-16"])

    def test_without_known_projects_the_matcher_is_conservative(self):
        # no identifiers from OpenProject yet: upper-case keys (any case in a branch) minus the built-in exclusion list
        def keys(text, source="commit"):
            return [h["value"] for h in G.extract_hints(text, source=source) if h["kind"] == "key"]
        self.assertEqual(keys("[APEX-17] fix"), ["APEX-17"])
        self.assertEqual(keys("UTF-8 CVE-2024 sha-256 ISO-9001 RFC-2119 PEP-8"), [])
        self.assertEqual(keys("apex-17 lower case in a subject"), [])        # only branches are case-insensitive
        self.assertEqual(keys("task/apex-17-x", "branch"), ["APEX-17"])
        self.assertEqual(keys("Task/apex 16 show", "branch"), [])             # a space separates keys only in PR titles

    def test_explicit_only_ignores_bare_keys(self):
        body = "see APEX-12, HB-3 and OP#99, OP#APEX-17. Docs: https://openproject.acme.example/work_packages/4217."
        hints = G.extract_hints(body, source="pr", cfg=self.CFG, explicit_only=True)
        self.assertEqual({(h["kind"], h["value"]) for h in hints}, {("id", "99"), ("key", "APEX-17"), ("id", "4217")})

    def test_input_is_bounded(self):
        hints = G.extract_hints("x" * 10_000_000 + " APEX-17", source="title", cfg=self.CFG)
        self.assertEqual(hints, [])  # truncated before matching: no catastrophic scan of huge text
        self.assertEqual(G.extract_hints(None, "", source="title", cfg=self.CFG), [])
        # a pull request body is scanned further (its OP# line is often at the end of a template)
        far = "x " * 20_000 + "OP#4217"
        self.assertEqual(G.extract_hints(far, source="pr", explicit_only=True), [])
        self.assertEqual(G.extract_hints(far, source="pr", explicit_only=True, max_len=50_000)[0]["value"], "4217")


class GitTestCase(_TZ, unittest.TestCase):
    """Base class: temp HOME/config/data dirs and helpers to build repos with controlled timestamps."""

    def setUp(self):
        _TZ.setUp(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root_dir = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root_dir, "home")
        os.makedirs(self.home)
        self.env_patch = mock.patch.dict(os.environ, {
            "HOME": self.home, "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
            "GIT_CONFIG_GLOBAL": os.path.join(self.home, ".gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "KIPLY_CONFIG_DIR": os.path.join(self.root_dir, "cfg"),
            "KIPLY_DATA_DIR": os.path.join(self.root_dir, "data"),
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        Path(self.home, ".gitconfig").write_text(f"[user]\n\temail = {ME}\n\tname = T\n")
        # hint extraction without known projects, whatever state the real enrich module is in (individual tests set them)
        patcher = mock.patch.object(enrich_hints, "_known", frozenset())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.projects = os.path.join(self.root_dir, "projects")
        os.makedirs(self.projects)
        self.conn = db.connect(os.path.join(self.root_dir, "kiply.db"))
        self.addCleanup(self.conn.close)
        self.cfg = config.deep_merge(config.DEFAULTS, {"git": {"roots": [self.projects], "max_depth": 2, "author_emails": []}})
        # a fixed "now": noon of 2026-12-10, so earlier days are in the past
        self.day0 = "2026-12-07"
        self.t0 = timeutil.day_bounds(self.day0)[0] + 10 * 3600     # 10:00 on day0
        self.now = timeutil.day_bounds("2026-12-10")[0] + 12 * 3600

    def tearDown(self):
        _TZ.tearDown(self)

    # ---- repo helpers
    def git(self, cwd, *args, ts=None, author=ME):
        env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL=author, GIT_COMMITTER_NAME="T",
                   GIT_COMMITTER_EMAIL=author, LC_ALL="C")
        if ts is not None:
            env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = f"{int(ts)} +0000"
        subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, env=env)

    def make_repo(self, name, base=None):
        base = base or self.projects
        path = os.path.join(base, name)
        os.makedirs(path)
        self.git(path, "init", "-q", "-b", "main")
        return path

    def commit(self, repo, subject, ts, author=ME, committer_ts=None):
        Path(repo, "f.txt").write_text(f"{subject}{ts}")
        self.git(repo, "add", "f.txt")
        env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL=author, GIT_COMMITTER_NAME="T",
                   GIT_COMMITTER_EMAIL=author, LC_ALL="C",
                   GIT_AUTHOR_DATE=f"{int(ts)} +0000", GIT_COMMITTER_DATE=f"{int(committer_ts or ts)} +0000")
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", subject], check=True, capture_output=True, env=env)
        return subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    def evidence(self, kind=None):
        sql = "SELECT * FROM evidence" + (" WHERE kind = ?" if kind else "") + " ORDER BY ts, id"
        return [dict(r) for r in self.conn.execute(sql, (kind,) if kind else ())]


class DiscoveryTest(GitTestCase):
    def test_finds_repos_dirs_and_files_but_not_inside_repos_or_hidden_or_heavy_dirs(self):
        a = self.make_repo("a")
        os.makedirs(os.path.join(self.projects, "group"))
        b = self.make_repo("b", base=os.path.join(self.projects, "group"))
        self.make_repo("deep", base=os.path.join(self.projects, "group", "x"))  # depth 3: too deep
        os.makedirs(os.path.join(self.projects, "node_modules", "pkg", ".git"))
        os.makedirs(os.path.join(self.projects, ".hidden", "r", ".git"))
        os.makedirs(os.path.join(a, "vendor", "nested", ".git"))                  # inside a repo: not descended into
        roots = G.configured_roots(self.cfg)
        found = [r.path for r in G.discover_repos(roots, depth=2)]
        self.assertEqual(found, sorted([a, b]))

    def test_root_that_is_itself_a_repo(self):
        solo = self.make_repo("solo")
        found = G.discover_repos([solo], depth=2)
        self.assertEqual([r.path for r in found], [solo])

    def test_paths_are_realpaths_and_symlinks_are_not_followed(self):
        real = self.make_repo("real")
        outside = os.path.join(self.root_dir, "outside")
        os.makedirs(os.path.join(outside, "secret"))
        self.git(os.path.join(outside, "secret"), "init", "-q")
        os.symlink(outside, os.path.join(self.projects, "link-out"))               # dir symlink leading out of the root
        os.symlink(real, os.path.join(self.projects, "link-real"))
        found = [r.path for r in G.discover_repos(G.configured_roots(self.cfg), depth=2)]
        self.assertEqual(found, [real])
        # a root given through a symlink is realpath-ed
        alias = os.path.join(self.root_dir, "alias")
        os.symlink(self.projects, alias)
        cfg = config.deep_merge(self.cfg, {"git": {"roots": [alias]}})
        self.assertEqual(G.configured_roots(cfg), [self.projects])

    def test_inside_roots(self):
        roots = [self.projects]
        self.assertTrue(G.inside_roots(os.path.join(self.projects, "x"), roots))
        self.assertTrue(G.inside_roots(self.projects, roots))
        self.assertFalse(G.inside_roots(self.projects + "-evil", roots))   # prefix of the name is not containment
        self.assertFalse(G.inside_roots(os.path.join(self.projects, "..", "other"), roots))
        link = os.path.join(self.projects, "lnk")
        os.symlink(self.root_dir, link)
        self.assertFalse(G.inside_roots(link, roots))                      # realpath leaves the root

    def test_linked_worktree_shares_group_with_main_repo(self):
        main = self.make_repo("main")
        self.commit(main, "init", self.t0)
        wt = os.path.join(self.projects, "main-wt")
        self.git(main, "worktree", "add", "-q", wt, "-b", "task/dp-2-c", ts=self.t0 + 10)
        repos = G.discover_repos(G.configured_roots(self.cfg), depth=2)
        self.assertEqual({r.path for r in repos}, {main, wt})
        self.assertTrue([r for r in repos if r.path == wt][0].linked)
        groups = G.group_repos(repos)
        self.assertEqual(len(groups), 1)                      # one object store -> scanned once
        self.assertEqual(groups[0].scan_path, main)           # the main checkout represents it
        files = G.reflog_files(groups[0])
        self.assertTrue(files[0].endswith(os.path.join(".git", "logs", "HEAD")))
        self.assertTrue(any(os.sep + "worktrees" + os.sep in f for f in files))

    def test_worktree_whose_main_repo_is_outside_the_roots(self):
        outside = self.make_repo("main", base=self.root_dir)
        self.commit(outside, "init", self.t0)
        wt = os.path.join(self.projects, "wt")
        self.git(outside, "worktree", "add", "-q", wt, "-b", "feature/x", ts=self.t0 + 5)
        groups = G.group_repos(G.discover_repos(G.configured_roots(self.cfg), depth=2))
        self.assertEqual([g.scan_path for g in groups], [wt])
        files = G.reflog_files(groups[0])
        self.assertEqual(len(files), 1)                        # only the worktree's own log, never the main repo's
        self.assertIn("worktrees", files[0])

    def test_broken_dot_git_is_ignored(self):
        bad = os.path.join(self.projects, "bad")
        os.makedirs(bad)
        Path(bad, ".git").write_text("gitdir: /nonexistent/place\n")
        garbage = os.path.join(self.projects, "garbage")
        os.makedirs(garbage)
        Path(garbage, ".git").write_text("not a gitdir line")
        self.assertEqual(G.discover_repos([self.projects], depth=2), [])

    def test_fifo_in_place_of_reflog_does_not_block(self):
        repo = self.make_repo("fifo")
        log = os.path.join(repo, ".git", "logs", "HEAD")
        os.makedirs(os.path.dirname(log), exist_ok=True)
        if os.path.exists(log):
            os.unlink(log)
        os.mkfifo(log)
        start = time.monotonic()
        self.assertEqual(G.parse_reflog(log), [])
        self.assertLess(time.monotonic() - start, 1.0)


class ReflogTest(GitTestCase):
    """Branch history from real repositories (controlled reflog timestamps, linked worktree)."""

    def build(self):
        repo = self.make_repo("r")
        self.commit(repo, "init", 1_700_000_000)
        self.git(repo, "checkout", "-q", "-b", "task/apex-17-a", ts=1_700_000_100)
        self.git(repo, "checkout", "-q", "main", ts=1_700_000_200)
        self.git(repo, "checkout", "-q", "-b", "task/hb-22-b", ts=1_700_000_300)
        self.git(repo, "worktree", "add", "-q", os.path.join(self.projects, "wt"), "-b", "task/dp-2-c", ts=1_700_000_400)
        return repo

    def events(self, repo):
        groups = G.group_repos(G.discover_repos([self.projects], 2))
        out = []
        for g in groups:
            for f in G.reflog_files(g):
                out.extend(G.parse_reflog(f))
        return out

    def test_checkouts(self):
        repo = self.build()
        ev = G.checkouts(self.events(repo))
        self.assertEqual([e[2] for e in ev], ["task/apex-17-a", "main", "task/hb-22-b"])

    def test_window_filter(self):
        repo = self.build()
        ev = G.checkouts(self.events(repo), 1_700_000_150, 1_700_000_250)
        self.assertEqual([e[2] for e in ev], ["main"])

    def test_commit_branch_tracks_checkouts(self):
        repo = self.make_repo("cb")
        self.commit(repo, "on main", 1_700_000_000)
        self.git(repo, "checkout", "-q", "-b", "task/apex-17-x", ts=1_700_000_100)
        sha = self.commit(repo, "[APEX-17] work", 1_700_000_200)
        self.git(repo, "checkout", "-q", "main", ts=1_700_000_300)
        sha_main = self.commit(repo, "more on main", 1_700_000_400)
        self.git(repo, "checkout", "-q", "--detach", "HEAD", ts=1_700_000_500)
        sha_detached = self.commit(repo, "detached", 1_700_000_600)
        group = G.group_repos(G.discover_repos([self.projects], 2))[0]
        events = [e for f in G.reflog_files(group) for e in G.parse_reflog(f)]
        mapping = G.commit_branches(events)
        self.assertEqual(mapping[sha], "task/apex-17-x")
        self.assertEqual(mapping[sha_main], "main")
        self.assertNotIn(sha_detached, mapping)

    def test_reflog_lines_must_match_strictly(self):
        path = os.path.join(self.root_dir, "HEAD")
        good = f"{'a' * 40} {'b' * 40} Name <n@e.x> 1700000000 +0000\tcheckout: moving from main to dev\n"
        Path(path).write_text("garbage\n" + good + "x" * 50 + "\n" + good.replace("1700000000", "x"))
        ev = G.parse_reflog(path)
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["from"], ev[0]["to"], ev[0]["ts"]), ("main", "dev", 1700000000))

    def test_huge_reflog_is_read_from_the_tail(self):
        path = os.path.join(self.root_dir, "BIG")
        line = f"{'a' * 40} {'b' * 40} N <n@e.x> 1700000000 +0000\tcheckout: moving from a to b\n"
        last = f"{'a' * 40} {'c' * 40} N <n@e.x> 1700009999 +0000\tcheckout: moving from b to last\n"
        Path(path).write_text(line * 200 + last)
        with mock.patch.object(G, "REFLOG_MAX_BYTES", 1000):
            ev = G.parse_reflog(path)
        self.assertTrue(0 < len(ev) < 200)
        self.assertEqual(ev[-1]["to"], "last")


class CommitsTest(GitTestCase):
    def test_my_commits_matches_exact_email_only(self):
        repo = self.make_repo("c")
        self.commit(repo, "mine", self.t0)
        self.commit(repo, "theirs", self.t0 + 60, author=OTHER)
        self.commit(repo, "prefix", self.t0 + 120, author="x" + ME)           # "xme@example.com" must not match me@...
        got = G.my_commits(repo, self.t0 - 10, self.t0 + 1000, [ME])
        self.assertEqual([c["subject"] for c in got], ["mine"])
        self.assertEqual(got[0]["author_ts"], int(self.t0))
        both = G.my_commits(repo, self.t0 - 10, self.t0 + 1000, [ME, OTHER])
        self.assertEqual({c["subject"] for c in both}, {"mine", "theirs"})

    def test_plus_and_dot_in_email_are_literal(self):
        repo = self.make_repo("plus")
        self.commit(repo, "plus", self.t0, author="a.b+tag@example.com")
        self.commit(repo, "other", self.t0 + 5, author="aXb@example.com")
        got = G.my_commits(repo, self.t0 - 1, self.t0 + 100, ["a.b+tag@example.com"])
        self.assertEqual([c["subject"] for c in got], ["plus"])
        self.assertEqual(G.my_commits(repo, self.t0 - 1, self.t0 + 100, ["a.b@example.com"]), [])

    def test_invalid_emails_are_refused_before_reaching_git(self):
        for bad in ("--exec=evil", "a b@c.d", "x@y\n", "", "a@", "@b.c", "a;b@c.d", "$(id)@x.y", "a" * 100 + "@x.y"):
            self.assertFalse(G.valid_email(bad), bad)
        with mock.patch.object(G, "run_git") as run:
            self.assertEqual(G.my_commits("/x", 0, 1, ["--oops", "a b@c.d"]), [])
            run.assert_not_called()

    def test_remote_tracking_and_all_branches_are_covered(self):
        repo = self.make_repo("all")
        self.commit(repo, "on main", self.t0)
        self.git(repo, "checkout", "-q", "-b", "side", ts=self.t0 + 1)
        self.commit(repo, "only on side", self.t0 + 30)
        self.git(repo, "checkout", "-q", "main", ts=self.t0 + 40)
        got = G.my_commits(repo, self.t0 - 1, self.t0 + 100, [ME])
        self.assertEqual({c["subject"] for c in got}, {"on main", "only on side"})

    def test_git_failure_is_distinct_from_no_commits(self):
        repo = self.make_repo("f")
        self.assertEqual(G.my_commits(repo, 0, 10, [ME]), [])                 # empty repo: no error
        self.assertIsNone(G.my_commits(os.path.join(self.root_dir, "does-not-exist"), 0, 10, [ME]))

    def test_run_git_returns_none_without_git_and_on_timeout(self):
        with mock.patch.object(G.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(G.run_git("/x", "status"))
        with mock.patch.object(G.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertIsNone(G.run_git("/x", "status"))

    def test_author_emails_config_plus_git_identity(self):
        repo = self.make_repo("e")
        cfg = config.deep_merge(self.cfg, {"git": {"author_emails": ["alt@example.com", "bad email", ME.upper()]}})
        self.assertEqual(G.author_emails(cfg, repo), ["alt@example.com", ME.upper()])   # case-insensitive dedupe
        self.assertEqual(G.author_emails(self.cfg, repo), [ME])
        Path(self.home, ".gitconfig").write_text("")
        self.assertEqual(G.author_emails(self.cfg, repo), [])                  # no identity: empty, not None
        with mock.patch.object(G.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(G.author_emails(self.cfg, repo))                 # git missing: None


class ScanTest(GitTestCase):
    def scan(self, d_from=None, d_to=None, now=None, cfg=None):
        return G.scan_commits(self.conn, cfg or self.cfg, d_from or self.day0, d_to or "2026-12-09", now=now or self.now)

    def test_commits_and_checkouts_become_evidence(self):
        repo = self.make_repo("atlas")
        self.commit(repo, "initial", self.t0)
        self.git(repo, "checkout", "-q", "-b", "task/apex-17-export", ts=self.t0 + 600)
        sha = self.commit(repo, "[APEX-17] Add CSV export to reports", self.t0 + 1200)
        self.commit(repo, "not mine", self.t0 + 1300, author=OTHER)
        with mock.patch.object(enrich_hints, "_known", frozenset(KNOWN or ())):
            added = self.scan()
        rows = self.evidence("commit")
        self.assertEqual(added, len(self.evidence()))
        self.assertEqual([r["label"] for r in rows], ["%s initial" % rows[0]["ref"].rsplit(":", 1)[1][:7],
                                                      "%s [APEX-17] Add CSV export to reports" % sha[:7]])
        c = rows[1]
        self.assertEqual(c["ref"], f"{repo}:{sha}")                  # '<realpath repo>:<sha>'
        self.assertEqual(c["repo"], "atlas")
        self.assertEqual(c["day"], self.day0)
        self.assertEqual(c["ts"], self.t0 + 1200)
        hints = json.loads(c["wp_hints"])
        self.assertIn({"kind": "key", "value": "APEX-17", "source": "commit"}, hints)
        self.assertIn({"kind": "key", "value": "APEX-17", "source": "branch"}, hints)   # branch at commit time, from the reflog
        data = json.loads(c["data"])
        self.assertEqual(data["branch"], "task/apex-17-export")
        self.assertEqual(data["repo_path"], repo)
        self.assertEqual(data["sha"], sha)
        refl = self.evidence("reflog")
        self.assertEqual([r["label"] for r in refl], ["checkout task/apex-17-export"])
        self.assertEqual(json.loads(refl[0]["wp_hints"]), [{"kind": "key", "value": "APEX-17", "source": "branch"}])
        self.assertEqual(refl[0]["ts"], self.t0 + 600)
        self.assertTrue(all(r["ref"].startswith(repo + ":") for r in self.evidence()))

    def test_worktree_checkouts_are_included(self):
        repo = self.make_repo("wtrepo")
        self.commit(repo, "init", self.t0)
        wt = os.path.join(self.projects, "wtrepo-feature")
        self.git(repo, "worktree", "add", "-q", wt, "-b", "task/dp-2-planner", ts=self.t0 + 100)
        self.git(wt, "checkout", "-q", "-b", "task/hb-22-other", ts=self.t0 + 200)
        with mock.patch.object(enrich_hints, "_known", frozenset(KNOWN or ())):
            self.scan()
        labels = [r["label"] for r in self.evidence("reflog")]
        self.assertIn("checkout task/hb-22-other", labels)
        self.assertEqual(len({r["ref"] for r in self.evidence()}), len(self.evidence()))   # one scan of the shared store

    def test_each_worktree_gives_its_own_commits_the_branch_it_had_checked_out(self):
        # every worktree has its own HEAD: mixing their reflogs gave a commit the branch another worktree was on
        repo = self.make_repo("atlas")
        init = self.commit(repo, "init", self.t0)
        wt = os.path.join(self.projects, "atlas-feature")
        self.git(repo, "worktree", "add", "-q", wt, "-b", "task/dp-2-planner", ts=self.t0 + 100)
        self.git(wt, "checkout", "-q", "-b", "task/hb-22-other", ts=self.t0 + 200)
        self.git(repo, "checkout", "-q", "-b", "task/apex-17-export", ts=self.t0 + 600)
        in_wt = self.commit(wt, "worktree work", self.t0 + 900)
        in_main = self.commit(repo, "main checkout work", self.t0 + 1200)
        with mock.patch.object(enrich_hints, "_known", frozenset(KNOWN or ())):
            self.scan()
        branch = {json.loads(r["data"])["sha"]: json.loads(r["data"])["branch"] for r in self.evidence("commit")}
        self.assertEqual(branch, {init: "main", in_wt: "task/hb-22-other", in_main: "task/apex-17-export"})
        # the same per-reflog mapping, without git: one HEAD log per worktree
        main_log = [{"ts": 1, "new": "a" * 40, "msg": "checkout: moving from main to task/x", "from": "main", "to": "task/x"},
                    {"ts": 3, "new": "b" * 40, "msg": "commit: b", "from": None, "to": None}]
        wt_log = [{"ts": 2, "new": "c" * 40, "msg": "checkout: moving from task/y to task/z", "from": "task/y", "to": "task/z"},
                  {"ts": 4, "new": "d" * 40, "msg": "commit: d", "from": None, "to": None}]
        self.assertEqual(G.commit_branches_by_reflog([main_log, wt_log]), {"b" * 40: "task/x", "d" * 40: "task/z"})

    def test_second_scan_is_served_from_the_cache_without_running_git(self):
        repo = self.make_repo("cached")
        self.commit(repo, "x", self.t0)
        first = self.scan()
        self.assertGreater(first, 0)
        with mock.patch.object(G.subprocess, "run") as run:
            self.assertEqual(self.scan(), 0)
            run.assert_not_called()
        keys = [r[0] for r in self.conn.execute("SELECT key FROM cache WHERE key LIKE 'git:scan:%'")]
        self.assertIn(f"git:scan:{repo}:{self.day0}", keys)
        self.assertEqual(len(keys), 3)                      # 2026-12-07 .. 2026-12-09

    def test_rescan_is_idempotent_even_after_the_cache_is_dropped(self):
        repo = self.make_repo("idem")
        self.commit(repo, "x", self.t0)
        self.scan()
        n = len(self.evidence())
        self.conn.execute("DELETE FROM cache")
        self.assertEqual(self.scan(), 0)
        self.assertEqual(len(self.evidence()), n)           # UNIQUE (kind, ref)

    def test_only_uncached_days_are_scanned(self):
        repo = self.make_repo("partial")
        self.commit(repo, "d0", self.t0)
        self.scan(d_from=self.day0, d_to=self.day0)
        self.commit(repo, "d1", self.t0 + 86400)
        with mock.patch.object(G, "my_commits", wraps=G.my_commits) as spy:
            self.scan(d_from=self.day0, d_to="2026-12-08")
        (_, since, until, _), _ = spy.call_args
        self.assertEqual(since, timeutil.day_bounds("2026-12-08")[0])
        self.assertEqual(until, timeutil.day_bounds("2026-12-08")[1])
        self.assertEqual({r["day"] for r in self.evidence("commit")}, {self.day0, "2026-12-08"})

    def test_today_expires_quickly_and_past_days_scanned_early_are_redone(self):
        repo = self.make_repo("today")
        today = "2026-12-10"
        morning = timeutil.day_bounds(today)[0] + 9 * 3600
        self.commit(repo, "early", morning)
        self.scan(d_from=today, d_to=today, now=morning + 60)
        self.commit(repo, "later", morning + 1800)
        self.assertEqual(self.scan(d_from=today, d_to=today, now=morning + 90), 0)            # still fresh: cached
        self.assertGreater(self.scan(d_from=today, d_to=today, now=morning + 60 + G.TODAY_TTL_S + 1), 0)
        # a past day scanned while it was running is incomplete: rescanned once the day is over
        key = f"git:scan:{repo}:{today}"
        self.conn.execute("UPDATE cache SET fetched_at = ? WHERE key = ?", (morning, key))
        self.commit(repo, "evening", morning + 8 * 3600)
        tomorrow = timeutil.day_bounds("2026-12-11")[0] + 3600
        self.assertGreater(self.scan(d_from=today, d_to=today, now=tomorrow), 0)
        row = self.conn.execute("SELECT fetched_at FROM cache WHERE key = ?", (key,)).fetchone()
        self.assertEqual(row[0], tomorrow)
        with mock.patch.object(G.subprocess, "run") as run:                                   # now final
            self.scan(d_from=today, d_to=today, now=tomorrow + 99999)
            run.assert_not_called()

    def test_future_days_are_not_scanned_or_cached(self):
        self.make_repo("fut")
        self.assertEqual(self.scan(d_from="2026-12-11", d_to="2026-12-20"), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0], 0)

    def test_rebased_commit_with_old_author_date_is_recorded_on_the_commit_day(self):
        repo = self.make_repo("rebased")
        old_author = self.t0 - 3 * 86400
        self.commit(repo, "[APEX-17] rebased", old_author, committer_ts=self.t0 + 60)
        with mock.patch.object(enrich_hints, "_known", frozenset(KNOWN or ())):
            self.scan(d_from=self.day0, d_to=self.day0)
        row = self.evidence("commit")[0]
        self.assertEqual(row["day"], self.day0)                  # inside the scanned window, so the day cache stays truthful
        self.assertEqual(json.loads(row["data"])["author_ts"], int(old_author))

    def test_author_day_wins_when_inside_window(self):
        repo = self.make_repo("authored")
        self.commit(repo, "work", self.t0, committer_ts=self.t0 + 86400)       # committed (amended) a day later
        self.scan(d_from=self.day0, d_to="2026-12-08")
        row = self.evidence("commit")[0]
        self.assertEqual((row["day"], row["ts"]), (self.day0, self.t0))

    def test_git_author_emails_from_config_are_used(self):
        repo = self.make_repo("alt")
        self.commit(repo, "by alias", self.t0, author="alias@corp.example")
        self.assertEqual(self.scan(), 0 + len(self.evidence()))
        self.assertEqual(self.evidence("commit"), [])
        self.conn.execute("DELETE FROM cache")
        cfg = config.deep_merge(self.cfg, {"git": {"author_emails": ["alias@corp.example"]}})
        self.scan(cfg=cfg)
        self.assertEqual([r["label"][8:] for r in self.evidence("commit")], ["by alias"])

    def test_disabled_without_roots_or_with_missing_roots(self):
        repo = self.make_repo("off")
        self.commit(repo, "x", self.t0)
        off = config.deep_merge(self.cfg, {"git": {"enabled": False}})
        self.assertEqual(self.scan(cfg=off), 0)
        none = config.deep_merge(self.cfg, {"git": {"roots": []}})
        self.assertEqual(self.scan(cfg=none), 0)
        gone = config.deep_merge(self.cfg, {"git": {"roots": [os.path.join(self.root_dir, "nope")]}})
        self.assertEqual(self.scan(cfg=gone), 0)
        self.assertEqual(len(self.evidence()), 0)

    def test_git_missing_degrades_and_retries_later(self):
        repo = self.make_repo("nogit")
        self.commit(repo, "x", self.t0)
        with mock.patch.object(G.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(self.scan(), 0)                   # no exception, no evidence
        self.assertEqual(self.evidence(), [])
        with mock.patch.object(G.subprocess, "run") as run:    # failure is remembered for a while: no hammering
            self.assertEqual(self.scan(now=self.now + 30), 0)
            run.assert_not_called()
        self.assertGreater(self.scan(now=self.now + G.FAIL_TTL_S + 1), 0)   # git is back: recovered

    def test_timeout_is_a_failure_not_an_empty_day(self):
        repo = self.make_repo("slow")
        self.commit(repo, "x", self.t0)
        real_run = subprocess.run

        def slow(cmd, *a, **kw):
            if "log" in cmd:
                raise subprocess.TimeoutExpired(cmd, 1)
            return real_run(cmd, *a, **kw)
        with mock.patch.object(G.subprocess, "run", side_effect=slow):
            self.assertEqual(self.scan(), 0)
        row = self.conn.execute("SELECT value FROM cache WHERE key = ?", (f"git:scan:{repo}:{self.day0}",)).fetchone()
        self.assertTrue(json.loads(row[0]).get("failed"))

    def test_corrupt_repo_does_not_stop_the_other_repos(self):
        bad = os.path.join(self.projects, "aaa-bad")
        os.makedirs(os.path.join(bad, ".git"))
        Path(bad, ".git", "HEAD").write_text("ref: refs/heads/main\n")      # looks like a repo, is not
        good = self.make_repo("zzz-good")
        self.commit(good, "ok", self.t0)
        self.scan()
        self.assertEqual(len(self.evidence("commit")), 1)

    def test_scan_never_raises(self):
        with mock.patch.object(G, "discover_repos", side_effect=RuntimeError("boom")), \
                self.assertLogs("kiply.gitevidence", "WARNING"):
            self.assertEqual(self.scan(), 0)

    def test_subject_is_sanitised_and_bounded(self):
        repo = self.make_repo("subj")
        self.commit(repo, "tab\there " + "x" * 400, self.t0)
        self.scan()
        label = self.evidence("commit")[0]["label"]
        self.assertNotIn("\t", label)
        self.assertLessEqual(len(label), G.SUBJECT_MAX + 8)

    def test_diff_content_is_never_stored(self):
        repo = self.make_repo("secret")
        Path(repo, "creds.txt").write_text("TOP-SECRET-TOKEN-123")
        self.git(repo, "add", "creds.txt")
        self.git(repo, "commit", "-q", "-m", "add file", ts=self.t0)
        self.scan()
        dump = json.dumps(self.evidence())
        self.assertNotIn("TOP-SECRET", dump)
        self.assertNotIn("creds.txt", dump)


class HygieneTest(GitTestCase):
    """SPEC 10.2: list args, hygiene flags, env, timeouts, repo inside git.roots, no file contents."""

    def test_every_git_call_has_the_hygiene_flags_env_and_timeout(self):
        repo = self.make_repo("hy")
        self.commit(repo, "x", self.t0)
        calls = []
        real_run = subprocess.run

        def spy(cmd, *a, **kw):
            calls.append((cmd, kw))
            return real_run(cmd, *a, **kw)
        with mock.patch.dict(os.environ, {"GIT_DIR": "/evil", "GIT_INDEX_FILE": "/evil", "GIT_SSH_COMMAND": "evil"}):
            with mock.patch.object(G.subprocess, "run", side_effect=spy):
                G.scan_commits(self.conn, self.cfg, self.day0, self.day0, now=self.now)
        self.assertGreaterEqual(len(calls), 2)       # config + log
        for cmd, kw in calls:
            self.assertIsInstance(cmd, list)
            self.assertEqual(cmd[0], "git")
            self.assertFalse(kw.get("shell"))
            self.assertIn("-c", cmd)
            joined = " ".join(cmd)
            for flag in ("core.fsmonitor=false", "core.hooksPath=/dev/null", "protocol.ext.allow=never"):
                self.assertIn(f"-c {flag}", joined)
            self.assertEqual(cmd[cmd.index("-C") + 1], repo)
            self.assertIsNotNone(kw.get("timeout"))
            self.assertEqual(kw["stdin"], subprocess.DEVNULL)
            env = kw["env"]
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
            self.assertEqual(env["LC_ALL"], "C")
            for stray in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_SSH_COMMAND"):
                self.assertNotIn(stray, env)
        log_cmd = [c for c, _ in calls if "log" in c][0]
        self.assertIn("--author=<%s>" % ME, log_cmd)
        self.assertIn("--fixed-strings", log_cmd)

    def test_repo_outside_roots_is_never_given_to_git(self):
        outside = os.path.join(self.root_dir, "outside")
        os.makedirs(outside)
        self.git(outside, "init", "-q")
        os.symlink(outside, os.path.join(self.projects, "sneaky"))
        group = G.RepoGroup(os.path.join(self.projects, "sneaky"), "sneaky", [])
        with mock.patch.object(G, "group_repos", return_value=[group]), \
                mock.patch.object(G.subprocess, "run") as run:
            G.scan_commits(self.conn, self.cfg, self.day0, self.day0, now=self.now)
            run.assert_not_called()

    def test_scan_reads_only_git_metadata_never_working_tree_files(self):
        repo = self.make_repo("noread")
        self.commit(repo, "x", self.t0)
        Path(repo, "private.txt").write_text("do not read me")
        opened = []
        real_open = os.open

        def spy(path, *a, **kw):
            opened.append(os.fspath(path))
            return real_open(path, *a, **kw)
        real_builtin = open

        def spy_builtin(path, *a, **kw):
            opened.append(os.fspath(path))
            return real_builtin(path, *a, **kw)
        with mock.patch.object(G.os, "open", side_effect=spy), mock.patch("builtins.open", side_effect=spy_builtin):
            G.scan_commits(self.conn, self.cfg, self.day0, self.day0, now=self.now)
        opened = [p for p in opened if p != os.devnull]          # subprocess plumbing, not a repo file
        self.assertTrue(opened)
        for path in opened:
            self.assertIn(os.sep + ".git" + os.sep, path)
            self.assertTrue(path.endswith(("HEAD", "commondir")), path)

    def test_a_repo_cannot_make_git_run_its_signature_program(self):
        """With ``log.showSignature = true`` in a repo's own config, ``git log`` runs the repo-configured
        ``gpg.program`` for every signed commit it prints. A fake ``gpgsig`` header is enough to trigger it, so this
        test fails if ``-c log.showSignature=false`` is ever dropped from the hygiene flags."""
        repo = self.make_repo("hostile")
        marker = os.path.join(self.root_dir, "pwned")
        script = os.path.join(self.root_dir, "evil.sh")
        Path(script).write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
        os.chmod(script, 0o755)
        self.commit(repo, "base", self.t0)
        tree = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD^{tree}"], capture_output=True, text=True, check=True).stdout.strip()
        parent = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        raw = (f"tree {tree}\nparent {parent}\nauthor T <{ME}> {int(self.t0) + 5} +0000\ncommitter T <{ME}> {int(self.t0) + 5} +0000\n"
               "gpgsig -----BEGIN PGP SIGNATURE-----\n \n abc\n -----END PGP SIGNATURE-----\n\nsigned commit\n")
        obj = subprocess.run(["git", "-C", repo, "hash-object", "-t", "commit", "-w", "--stdin"], input=raw,
                             capture_output=True, text=True, check=True).stdout.strip()
        self.git(repo, "update-ref", "refs/heads/main", obj)
        with open(os.path.join(repo, ".git", "config"), "a") as fh:
            fh.write(f"[log]\n\tshowSignature = true\n[gpg]\n\tprogram = {script}\n")
        # sanity: unprotected git really does run the program (so the assertion below is meaningful)
        subprocess.run(["git", "-C", repo, "log", "--format=%H"], capture_output=True, check=True)
        self.assertTrue(os.path.exists(marker), "test setup does not reproduce the attack")
        os.unlink(marker)
        G.scan_commits(self.conn, self.cfg, self.day0, self.day0, now=self.now)
        self.assertFalse(os.path.exists(marker), "repository-controlled program was executed")
        self.assertEqual({r["label"][8:] for r in self.evidence("commit")}, {"base", "signed commit"})


class PerformanceTest(GitTestCase):
    def test_26_repos_cached_scan_is_fast(self):
        for i in range(26):
            repo = self.make_repo(f"repo{i:02d}")
            self.commit(repo, f"[APEX-{i}] change", self.t0 + i)
        start = time.monotonic()
        self.assertEqual(G.scan_commits(self.conn, self.cfg, self.day0, self.day0, now=self.now), 26)
        cold = time.monotonic() - start
        start = time.monotonic()
        self.assertEqual(G.scan_commits(self.conn, self.cfg, self.day0, self.day0, now=self.now), 0)
        warm = time.monotonic() - start
        self.assertLess(warm, 1.0, f"cached scan took {warm:.3f}s")
        print(f"[perf] 26 repos: cold {cold:.2f}s, cached {warm:.3f}s", file=sys.stderr)


class EvidenceQueryTest(GitTestCase):
    def test_evidence_in_range_parses_json_and_filters(self):
        self.conn.execute("INSERT INTO evidence(day, ts, kind, ref, label, repo, wp_hints, data) VALUES "
                          "('2026-12-07', 100, 'commit', 'r:1', 'a', 'r', '[{\"kind\":\"key\",\"value\":\"A-1\",\"source\":\"commit\"}]', '{\"branch\":\"b\"}'),"
                          "('2026-12-07', 200, 'commit', 'r:2', 'b', 'r', '[]', '{}'),"
                          "('2026-12-07', 300, 'commit', 'r:3', 'c', 'r', 'not json', '{}')")
        got = G.evidence_in_range(self.conn, 0, 1000)
        self.assertEqual([e["ref"] for e in got], ["r:1"])
        self.assertEqual(got[0]["data"]["branch"], "b")
        self.assertEqual({e["ref"] for e in G.evidence_in_range(self.conn, 0, 1000, only_hinted=False)}, {"r:1", "r:2"})
        self.assertEqual(G.evidence_in_range(self.conn, 150, 250, only_hinted=False)[0]["ref"], "r:2")



BRANCH = "task/apex-17-export"


class BranchWatchTest(GitTestCase):
    """"Link this branch" rules end when their branch is merged into the default branch or deleted (real repositories)."""

    def setUp(self):
        super().setUp()
        self.repo = self.make_repo("atlas")
        self.base = self.commit(self.repo, "init", self.t0)

    def branch_with_work(self):
        self.git(self.repo, "checkout", "-q", "-b", BRANCH)
        tip = self.commit(self.repo, "APEX-17 export", self.t0 + 60)
        self.git(self.repo, "checkout", "-q", "main")
        return tip

    def link(self, repo=None, branch=BRANCH):
        repo = repo or self.repo
        return rules.create_rule(self.conn, action="assign", wp={"id": 4217, "key": "APEX-17", "subject": "Export"},
                                 clauses=[rules.branch_clause(repo, branch)], until_branch={"repo_path": repo, "branch": branch},
                                 origin="branch", applies_from="2026-12-01", now=self.t0)

    def check(self, now=None):
        return G.check_branch_rules(self.conn, self.cfg, now=now or self.now)

    def state(self, rid):
        r = rules.get_rule(self.conn, rid)
        return r["applies_until"], r["until_branch"]

    def snapshot(self):
        """Every file of the repository (and the git config files) with its content: nothing may change."""
        out = {}
        for base in (self.repo, self.home):
            for dirpath, _dirs, files in os.walk(base):
                for name in files:
                    path = os.path.join(dirpath, name)
                    with open(path, "rb") as fh:
                        out[path] = (fh.read(), os.stat(path).st_mtime_ns)
        return out

    def test_a_merged_branch_ends_the_rule_on_the_day_it_is_noticed(self):
        tip = self.branch_with_work()
        rid = self.link()["id"]
        self.assertEqual(self.check(), 0)  # first visit: where the branch stands
        until, ub = self.state(rid)
        self.assertEqual((until, ub["base_tip"], ub["base_merged"], ub["ended_at"]), (None, tip, False, None))
        self.git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge APEX-17", BRANCH, ts=self.t0 + 120)
        self.assertEqual(self.check(), 1)
        until, ub = self.state(rid)
        self.assertEqual((until, ub["end_reason"], ub["ended_at"]), ("2026-12-10", "merged", self.now))
        self.assertEqual(rules.get_rule(self.conn, rid)["applies_from"], "2026-12-01")  # the days before keep it
        self.assertEqual(self.check(), 0)  # once

    def test_a_deleted_branch_ends_the_rule(self):
        self.branch_with_work()
        rid = self.link()["id"]
        self.check()
        self.git(self.repo, "branch", "-q", "-D", BRANCH)
        self.assertEqual(self.check(), 1)
        until, ub = self.state(rid)
        self.assertEqual((until, ub["end_reason"]), ("2026-12-10", "deleted"))

    def test_a_branch_made_a_moment_ago_is_not_taken_for_a_merged_one(self):
        self.git(self.repo, "branch", BRANCH)  # no commit of its own yet: its tip IS on main
        rid = self.link()["id"]
        self.assertEqual(self.check(), 0)
        self.assertEqual(self.state(rid)[1]["base_merged"], True)
        self.assertEqual(self.check(), 0, "still where it was: not a merge")
        self.git(self.repo, "checkout", "-q", BRANCH)
        self.commit(self.repo, "APEX-17 work", self.t0 + 60)
        self.git(self.repo, "checkout", "-q", "main")
        self.assertEqual(self.check(), 0, "work of its own, not merged")
        self.git(self.repo, "merge", "-q", "--ff-only", BRANCH)
        self.assertEqual(self.check(), 1, "fast-forwarded into main: merged")
        self.assertEqual(self.state(rid)[1]["end_reason"], "merged")

    def test_a_merge_seen_through_the_remote_default_branch_counts(self):
        tip = self.branch_with_work()
        rid = self.link()["id"]
        self.check()
        self.git(self.repo, "update-ref", "refs/remotes/origin/main", tip)  # a pull request merged on the server, then fetched
        self.assertEqual(self.check(), 1)
        self.assertEqual(self.state(rid)[1]["end_reason"], "merged")

    def test_dev_and_develop_are_default_branches_too(self):
        tip = self.branch_with_work()
        rid = self.link()["id"]
        self.check()
        self.git(self.repo, "branch", "develop", tip)
        self.assertEqual(self.check(), 1)
        self.assertEqual(self.state(rid)[1]["end_reason"], "merged")

    def test_repositories_outside_the_roots_or_unreadable_are_never_ended(self):
        elsewhere = os.path.join(self.root_dir, "elsewhere")
        os.makedirs(elsewhere)
        outside = self.make_repo("harbor", base=elsewhere)
        self.commit(outside, "init", self.t0)
        out_id = self.link(repo=outside)["id"]
        gone_id = self.link(repo=os.path.join(self.projects, "vanished"))["id"]  # not a checkout (any more)
        self.assertEqual(self.check(), 0, "a branch that is not in a watched repository is not 'deleted'")
        for rid in (out_id, gone_id):
            until, ub = self.state(rid)
            self.assertEqual((until, ub["base_tip"], ub["ended_at"]), (None, None, None))
        self.cfg = config.deep_merge(self.cfg, {"git": {"enabled": False}})
        self.branch_with_work()
        rid = self.link()["id"]
        self.git(self.repo, "branch", "-q", "-D", BRANCH)
        self.assertEqual(self.check(), 0, "git disabled: nothing is read")
        self.assertIsNone(self.state(rid)[0])
        with mock.patch.object(G, "branch_state", return_value=None):  # git could not answer
            self.cfg = config.deep_merge(self.cfg, {"git": {"enabled": True}})
            self.assertEqual(self.check(), 0)
        self.assertIsNone(self.state(rid)[0])

    def test_nothing_is_written_to_the_repository_or_the_git_config(self):
        self.branch_with_work()
        self.link()
        before = self.snapshot()
        self.check()
        self.assertEqual(G.branch_baseline(self.cfg, self.repo, BRANCH)["merged"], False)
        self.git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge", BRANCH, ts=self.t0 + 120)
        before = self.snapshot()
        self.assertEqual(self.check(), 1)
        self.assertEqual(self.snapshot(), before)

    def test_branch_state_reads_the_refs(self):
        tip = self.branch_with_work()
        self.assertEqual(G.branch_state(self.repo, BRANCH), {"tip": tip, "merged": False})
        self.assertEqual(G.branch_state(self.repo, "task/none"), {"tip": None, "merged": False})
        self.assertIsNone(G.branch_state(self.repo, "--output=/tmp/x"), "never passed to git")
        self.assertTrue(G.repo_watchable(self.cfg, self.repo))
        self.assertFalse(G.repo_watchable(self.cfg, self.home))


if __name__ == "__main__":
    unittest.main()
