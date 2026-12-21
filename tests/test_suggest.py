"""Tests for kiply.suggest: unassigned contexts -> candidate work packages with scores and reasons (SPEC 7.7 / 10),
the rule conflict warnings (SPEC 10.1 item 3) and the graceful-degradation paths.

Everything is deterministic: the timeline, OpenProject, ``gh`` and the calendar are fakes, the clock is injected and the
database lives in a temp dir. The last class uses the real ``resolver`` / ``enrich`` / ``rules`` when they exist."""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kiply import calendar_ics, config, db, gitevidence, rules, suggest as S, timeutil  # noqa: E402
from kiply.enrich import hints as enrich_hints  # noqa: E402

DAY = "2026-12-03"
DAY0 = timeutil.day_bounds(DAY)[0]
T = DAY0 + 9 * 3600          # 09:00 local
NOW = DAY0 + 20 * 3600       # 20:00 local, the day is over
OP_HOST = "openproject.acme.example"
# nothing is preconfigured any more: the tests configure the OpenProject the URL evidence must point at
OP_CFG = {"openproject": {"base_url": f"https://{OP_HOST}", "trusted_hosts": [OP_HOST], "allowed_project_ids": [100, 200, 300]}}
KNOWN = {"APEX", "HB", "DP"}
BRANCH17 = "task/apex-17-add-csv-export-to-reports"


def wp(wp_id, key, subject="Some task", status="New", closed=False, in_scope=True, project="Apex"):
    return {"id": wp_id, "key": key, "subject": subject, "status": status, "status_closed": closed, "type": "Task",
            "project": {"id": 7, "name": project, "identifier": key.split("-")[0] if key else None},
            "assignee": None, "due_date": None, "can_log_time": True, "in_scope": in_scope}


WP17 = wp(4217, "APEX-17", "Add CSV export to reports", status="In progress")
WP18 = wp(4218, "APEX-18", "Improve the login errors", status="New")
WP19 = wp(4219, "HB-3", "Hardware prototype", status="New", project="Hb")


class FakeOp:
    """The read-only part of ``OpenProjectClient`` that suggest may call. No write methods exist at all."""

    def __init__(self, *wps, mine=(), recent=(), identifiers=KNOWN, prs=None, fail=None, pr_index=None):
        self.by_id = {w["id"]: w for w in wps}
        self.by_key = {w["key"]: w for w in wps if w["key"]}
        self.mine, self.recent, self.identifiers = list(mine), list(recent), identifiers
        self.prs = prs or {}                      # wp id -> [pr url]
        self.pr_index = pr_index                  # pr url -> wp (for work_package_for_pr)
        self.fail = fail
        self.calls = []

    def _boom(self, name):
        self.calls.append((name,))
        if self.fail:
            raise self.fail

    def project_identifiers(self):
        self._boom("project_identifiers")
        return set(self.identifiers)

    def resolve_key(self, key):
        self.calls.append(("resolve_key", key))
        if self.fail:
            raise self.fail
        return self.by_key.get(key.upper())

    def get_work_package(self, ident):
        self.calls.append(("get_work_package", ident))
        if self.fail:
            raise self.fail
        return self.by_id.get(ident) if isinstance(ident, int) else self.by_key.get(ident)

    def search_work_packages(self, query, *, scope="mine", limit=25):
        self.calls.append(("search_work_packages", scope))
        if self.fail:
            raise self.fail
        return list({"mine": self.mine, "recent": self.recent}.get(scope, []))

    def names(self):
        return [c[0] for c in self.calls]


class FakeOpWithPrIndex(FakeOp):
    def github_pull_requests(self, wp_id):
        self.calls.append(("github_pull_requests", wp_id))
        return [{"html_url": u} for u in self.prs.get(wp_id, [])]


class FakeOpWithDirectPr(FakeOp):
    def work_package_for_pr(self, url):
        self.calls.append(("work_package_for_pr", url))
        return self.pr_index.get(url)


def assignment(wp_dict, source="rule", rule_id=1, action="assign"):
    return {"source": source, "rule_id": rule_id, "rule_name": "r", "manual_id": None, "push_id": None, "action": action,
            "wp_id": wp_dict["id"] if wp_dict else None, "wp_key": wp_dict["key"] if wp_dict else None,
            "wp_label": None, "project": "Apex", "wp_subject": wp_dict["subject"] if wp_dict else None,
            "project_id": 7, "activity_id": None, "comment": None}


def sl(start_min, dur_min, app="vscode", *, day_off=0, ctx=None, asg=None, kind="active", pushed=False, billable=True,
       track="foreground", **facets):
    """A resolver slice (the public shape of ``resolver._pub``) starting ``start_min`` minutes after 09:00."""
    f = {"app": app, "track": track}
    if app == "vscode":
        f.setdefault("project", "atlas")
    f.update(facets)
    key = ctx or {"vscode": f"vscode|{f.get('project')}", "chrome": f"chrome|domain={f.get('domain')}",
                  "terminal": f"terminal|cwd={f.get('cwd')}", "meeting": f"meeting|{f.get('meeting')}"}.get(app, f"{app}|x")
    start = T + start_min * 60 - day_off * 86400
    return {"start": start, "end": start + dur_min * 60, "seconds": dur_min * 60, "track": track, "kind": kind, "app": app,
            "label": {"vscode": f"VS Code · {f.get('project')}", "chrome": f"Chrome · {f.get('domain')}",
                      "meeting": f"Meeting · {f.get('meeting')}"}.get(app, app), "ctx_key": key,
            "title": f.get("title"), "facets": f, "assignment": asg, "pushed": pushed, "billable": billable}


def branch_slice(start_min=0, dur_min=20, branch=BRANCH17, **kw):
    return sl(start_min, dur_min, branch=branch, repo_path="/home/u/projects/atlas", **kw)


class SuggestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(os.path.join(self.tmp.name, "t.db"))
        self.addCleanup(self.conn.close)
        self.cfg = config.deep_merge(config.DEFAULTS, OP_CFG)
        patcher = mock.patch.object(enrich_hints, "_known", frozenset(KNOWN))  # the known projects
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(calendar_ics, "calendar_events", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pr_calls = []
        self.pr_data = {}
        logger = logging.getLogger("kiply.suggest")  # expected degradation warnings stay off the test output
        old_level = logger.level
        logger.setLevel(logging.ERROR)
        self.addCleanup(logger.setLevel, old_level)

    # -- helpers
    def pr_lookup(self, url, cfg, conn, *, now=None, offline=False, runner=None):
        self.pr_calls.append((url, offline))
        return None if offline else self.pr_data.get(url)

    def run_s(self, slices, op=None, *, now=NOW, **kw):
        kw.setdefault("pr_lookup", self.pr_lookup)
        return S.suggestions(self.conn, self.cfg, DAY, DAY, op, now=now, timeline=lambda *a: list(slices), **kw)

    def one(self, slices, op=None, **kw):
        out = [s for s in self.run_s(slices, op, **kw) if s["kind"] == "context"]
        self.assertEqual(len(out), 1, out)
        return out[0]

    def evidence(self, ts, kind="commit", hints=(), repo="atlas", repo_path="/home/u/projects/atlas", branch=BRANCH17,
                 sha="a1b2c3d4e5f6", ref=None):
        data = {"sha": sha, "branch": branch, "repo_path": repo_path}
        ref = ref or f"{repo_path}:{sha}:{kind}:{ts}"
        self.conn.execute("INSERT INTO evidence(day, ts, kind, ref, label, repo, wp_hints, data) VALUES (?,?,?,?,?,?,?,?)",
                          (DAY, ts, kind, ref, f"{sha[:7]} subject", repo, json.dumps(list(hints)), json.dumps(data)))

    def tab(self, start, end, url, domain=OP_HOST):
        self.conn.execute("INSERT INTO tab_spans(day, instance, start_ts, end_ts, url, domain) VALUES (?,?,?,?,?,?)",
                          (DAY, "i", start, end, url, domain))

    def cand(self, suggestion, wp_id):
        for c in suggestion["candidates"]:
            if c["wp_id"] == wp_id:
                return c
        self.fail(f"no candidate {wp_id} in {suggestion['candidates']}")

    def counts(self):
        return {t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("rules", "manual_assignments", "pushes", "pushed_intervals", "evidence", "segments")}


# --------------------------------------------------------------------------- which time gets a suggestion


class GroupingTest(SuggestCase):
    def test_short_contexts_are_left_out_and_slices_of_one_context_add_up(self):
        self.assertEqual(self.run_s([sl(0, 4)]), [])                                    # 4 min < 5 min
        out = self.one([sl(0, 2), sl(10, 2), sl(30, 2)])                                # 3 x 2 min = 6 min
        self.assertEqual(out["seconds"], 360)
        self.assertEqual(self.one([sl(0, 5)])["seconds"], 300)                          # exactly 5 min is enough

    def test_only_unassigned_billable_active_time_counts(self):
        slices = [sl(0, 30, asg=assignment(WP17)), sl(0, 30, asg=assignment(None, action="ignore")),
                  sl(30, 30, kind="idle", app="idle"), sl(60, 30, kind="locked", app="locked"),
                  sl(90, 30, pushed=True), sl(120, 30, billable=False), sl(150, 30, app="kiply"),
                  sl(180, 30, app="private")]
        self.assertEqual(self.run_s(slices), [])

    def test_branch_with_a_key_splits_the_context_and_goes_into_the_clause(self):
        out = self.run_s([branch_slice(0, 20), branch_slice(30, 20, branch="task/apex-18-other"),
                          sl(60, 20)])
        self.assertEqual(len(out), 3)
        clauses = sorted(json.dumps(s["clause"], sort_keys=True) for s in out)
        self.assertEqual(sum('"branch"' in c for c in clauses), 2)
        by_branch = {s["clause"].get("branch"): s for s in out}
        self.assertEqual(by_branch[BRANCH17]["clause"], {"app": "vscode", "project": "atlas", "branch": BRANCH17})
        self.assertEqual(by_branch[None]["clause"], {"app": "vscode", "project": "atlas"})
        self.assertIn(BRANCH17[:30], by_branch[BRANCH17]["label"])

    def test_branch_without_a_key_does_not_split_the_context(self):
        out = self.one([sl(0, 10, branch="main"), sl(20, 10, branch="feature/refactor")])
        self.assertEqual(out["clause"], {"app": "vscode", "project": "atlas"})
        self.assertEqual(out["seconds"], 1200)

    def test_suggestion_shape(self):
        out = self.one([branch_slice()], FakeOp(WP17))
        self.assertEqual(set(out), {"kind", "id", "ctx_key", "label", "clause", "track", "seconds", "permanent", "strong",
                                    "candidates", "branch_link"})
        # one branch of one repository: "Link this branch" can be offered from the suggestion
        self.assertEqual(out["branch_link"], {"repo_path": "/home/u/projects/atlas", "branch": BRANCH17, "wp_hint": None})
        self.assertNotIn("branch_link", self.one([sl(0, 20)]))
        self.assertEqual((out["kind"], out["track"], out["seconds"], out["permanent"]), ("context", "foreground", 1200, True))
        c = out["candidates"][0]
        self.assertEqual(set(c), {"wp_id", "wp_key", "subject", "score", "reasons", "status", "status_closed", "in_scope",
                                  "can_log_time", "project"})
        self.assertEqual((c["wp_id"], c["wp_key"], c["subject"]), (4217, "APEX-17", "Add CSV export to reports"))
        self.assertEqual((c["in_scope"], c["can_log_time"]), (True, True))
        self.assertIsInstance(c["score"], float)
        json.dumps(out)                                                                 # serialisable as is

    def test_ids_are_stable_and_distinct(self):
        a = self.run_s([branch_slice(), sl(60, 20, project="other")])
        b = self.run_s([branch_slice(), sl(60, 20, project="other")])
        self.assertEqual([s["id"] for s in a], [s["id"] for s in b])
        self.assertEqual(len({s["id"] for s in a}), 2)

    def test_strong_suggestions_come_first_then_by_seconds(self):
        slices = [sl(0, 90, project="big"), sl(100, 20, project="small"), branch_slice(130, 10)]
        out = self.run_s(slices, FakeOp(WP17))
        self.assertEqual([s["strong"] for s in out], [True, False, False])
        self.assertEqual([s["seconds"] for s in out], [600, 5400, 1200])

    def test_other_days_in_the_timeline_are_history_not_targets(self):
        old = sl(0, 60, day_off=3, branch=BRANCH17)
        self.assertEqual(self.run_s([old]), [])

    def test_meeting_track_is_grouped_separately_from_the_foreground(self):
        out = self.run_s([sl(0, 30, "meeting", meeting="Daily", meeting_app="teams", track="meeting"),
                          sl(0, 30)])
        self.assertEqual(sorted(s["track"] for s in out), ["foreground", "meeting"])


# --------------------------------------------------------------------------- the signals


class SignalTest(SuggestCase):
    def test_branch_key_is_a_strong_suggestion(self):
        op = FakeOp(WP17, WP18)
        out = self.one([branch_slice()], op)
        c = self.cand(out, 4217)
        self.assertGreaterEqual(c["score"], 0.8)
        self.assertTrue(out["strong"])
        self.assertTrue(any(r.startswith("branch ") and "APEX-17" in r for r in c["reasons"]), c["reasons"])
        self.assertEqual([x["wp_id"] for x in out["candidates"]], [4217])
        self.assertIn(("resolve_key", "APEX-17"), op.calls)

    def test_untouched_unknown_prefix_is_never_sent_to_openproject(self):
        op = FakeOp(WP17)
        self.run_s([branch_slice(branch="task/zzz-9-thing"), sl(30, 20, branch="task/apex-17-x")], op)
        self.assertEqual([c for c in op.calls if c[0] in ("resolve_key", "get_work_package")], [("resolve_key", "APEX-17")])

    def test_openproject_url_in_a_browser_is_strong_and_uses_the_id(self):
        op = FakeOp(WP17)
        url = f"https://{OP_HOST}/work_packages/4217/activity"
        out = self.one([sl(0, 20, "chrome", domain=OP_HOST, host=OP_HOST, url=url)], op)
        c = self.cand(out, 4217)
        self.assertGreaterEqual(c["score"], 0.9)
        self.assertTrue(out["strong"])
        self.assertIn(("get_work_package", 4217), op.calls)
        self.assertTrue(any("URL" in r for r in c["reasons"]))

    def test_work_package_url_of_another_host_is_ignored(self):
        op = FakeOp(WP17)
        url = "https://evil.example.test/work_packages/4217"
        out = self.one([sl(0, 20, "chrome", domain="evil.example.test", host="evil.example.test", url=url)], op)
        self.assertEqual(out["candidates"], [])
        self.assertEqual([c for c in op.calls if c[0] == "get_work_package"], [])

    def test_host_facet_with_a_port_still_matches_a_port_less_base_url(self):
        self.assertTrue(S._is_op_host("openproject.acme.example:443", OP_HOST))
        self.assertTrue(S._is_op_host("wiki.openproject.acme.example", OP_HOST))
        self.assertFalse(S._is_op_host("openproject.acme.example.evil.test", OP_HOST))
        self.assertFalse(S._is_op_host("evil.test", OP_HOST))

    def test_title_mention_is_not_strong_and_capped(self):
        out = self.one([sl(0, 20, "other", wm_class="gedit", title="notes APEX-17 draft")], FakeOp(WP17))
        c = self.cand(out, 4217)
        self.assertTrue(0.6 <= c["score"] < 0.8, c)
        self.assertFalse(out["strong"])

    def test_teams_chat_and_channel_names_never_feed_suggestions(self):
        op = FakeOp(WP17)
        out = self.run_s([sl(0, 20, "teams", section="chat", chat="APEX-17 war room"),
                          sl(30, 20, "teams", section="channel", team="APEX-17", channel="APEX-17 general")], op)
        self.assertTrue(out and all(s["candidates"] == [] for s in out))
        self.assertEqual([c for c in op.calls if c[0] in ("resolve_key", "get_work_package")], [])

    def test_weak_sources_never_reach_the_accept_threshold(self):
        # title + an open tab + history + bonuses add up above 0.8 arithmetically, but none is a strong source
        op = FakeOp(WP17, mine=[WP17], recent=[WP17])
        self.tab(T - 600, T + 600, f"https://{OP_HOST}/work_packages/4217")
        hist = sl(0, 120, "other", day_off=2, asg=assignment(WP17), wm_class="gedit", ctx="other|gedit")
        out = self.one([sl(0, 20, "other", wm_class="gedit", title="APEX-17 notes", ctx="other|gedit"), hist], op)
        c = self.cand(out, 4217)
        self.assertLessEqual(c["score"], 0.79)
        self.assertFalse(out["strong"])

    def test_two_strong_sources_add_up_but_stay_below_one(self):
        self.evidence(T + 5 * 60, hints=[{"kind": "key", "value": "APEX-17", "source": "commit"}])
        out = self.one([branch_slice()], FakeOp(WP17, mine=[WP17], recent=[WP17]))
        c = self.cand(out, 4217)
        self.assertGreater(c["score"], 0.95)
        self.assertLessEqual(c["score"], 0.99)

    def test_best_candidate_first_and_at_most_five(self):
        wps = [wp(2000 + i, f"APEX-{i}", f"S{i}") for i in range(1, 9)]
        titles = " ".join(f"APEX-{i}" for i in range(1, 9))
        out = self.one([sl(0, 20, "other", wm_class="x", title=titles)], FakeOp(*wps))
        self.assertEqual(len(out["candidates"]), 5)
        scores = [c["score"] for c in out["candidates"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_closed_and_out_of_scope_work_packages_are_demoted(self):
        closed = wp(1900, "APEX-30", "Done thing", status="Closed", closed=True)
        outside = wp(1901, "APEX-31", "Elsewhere", in_scope=False)
        op = FakeOp(closed, outside, WP17)
        slices = [branch_slice(0, 20, branch="task/apex-30-x"), branch_slice(30, 20, branch="task/apex-31-y"),
                  branch_slice(60, 20)]
        got = {s["clause"]["branch"].split("-")[1]: s for s in self.run_s(slices, op)}
        c30, c31, c17 = (got["30"]["candidates"][0], got["31"]["candidates"][0], got["17"]["candidates"][0])
        self.assertLess(c30["score"], 0.6)
        self.assertIn("closed", " ".join(c30["reasons"]))
        self.assertLessEqual(c31["score"], 0.5)
        self.assertFalse(got["31"]["strong"])
        self.assertIn("outside", " ".join(c31["reasons"]))
        self.assertIn("allowed", " ".join(c31["reasons"]))
        self.assertGreaterEqual(c17["score"], 0.8)

    def test_openproject_state_adds_reasons_and_a_small_bonus(self):
        plain = self.one([branch_slice()], FakeOp(WP17))
        self.conn.execute("DELETE FROM cache")                                           # the state lookups are cached
        mine = self.one([branch_slice()], FakeOp(WP17, mine=[WP17]))
        self.conn.execute("DELETE FROM cache")
        both = self.one([branch_slice()], FakeOp(WP17, mine=[WP17], recent=[WP17]))
        s_plain, s_mine, s_both = (self.cand(x, 4217)["score"] for x in (plain, mine, both))
        self.assertLess(s_plain, s_mine)
        self.assertLessEqual(s_mine, s_both)
        self.assertIn("assigned to me · In progress", self.cand(mine, 4217)["reasons"])
        self.assertTrue(any("logged time" in r for r in self.cand(both, 4217)["reasons"]))

    def test_nothing_points_anywhere_offers_nothing_not_my_in_progress_tasks(self):
        # G8: "assigned to me, In progress" alone says nothing about THIS context, so it is no candidate at all
        other = wp(1810, "APEX-40", "Another", status="In progress")
        new = wp(1811, "APEX-41", "Not started", status="New")
        op = FakeOp(WP17, other, new, mine=[WP17, other, new], recent=[WP17])
        out = self.one([sl(0, 20, project="misc")], op)
        self.assertEqual(out["candidates"], [])
        self.assertFalse(out["strong"])
        self.assertIn(("search_work_packages", "mine"), op.calls)                         # the signal was available

    def test_no_signal_and_no_openproject_means_no_candidates(self):
        self.assertEqual(self.one([sl(0, 20, project="misc")])["candidates"], [])


class EvidenceTest(SuggestCase):
    HINT = [{"kind": "key", "value": "APEX-17", "source": "commit"}]

    def test_commit_near_the_context_suggests_its_key(self):
        self.evidence(T + 10 * 60, hints=[{"kind": "key", "value": "APEX-17", "source": "commit"}], branch="main")
        out = self.one([sl(0, 20, repo_path="/home/u/projects/atlas")], FakeOp(WP17))
        c = self.cand(out, 4217)
        self.assertGreaterEqual(c["score"], 0.8)
        self.assertTrue(out["strong"])
        self.assertTrue(any(r.startswith("commit a1b2c3d at ") and "mentions APEX-17" in r for r in c["reasons"]), c["reasons"])

    def test_commit_on_a_branch_with_a_key_says_so(self):
        self.evidence(T + 10 * 60, hints=[{"kind": "key", "value": "APEX-17", "source": "branch"}])
        out = self.one([sl(0, 20, repo_path="/home/u/projects/atlas")], FakeOp(WP17))
        self.assertTrue(any("on branch" in r for r in self.cand(out, 4217)["reasons"]))

    def test_checkout_evidence(self):
        self.evidence(T + 2 * 60, kind="reflog", hints=[{"kind": "key", "value": "APEX-17", "source": "branch"}])
        out = self.one([sl(0, 20, repo_path="/home/u/projects/atlas")], FakeOp(WP17))
        self.assertTrue(any(r.startswith("checked out ") for r in self.cand(out, 4217)["reasons"]))
        self.assertTrue(out["strong"])

    def test_evidence_window_is_thirty_minutes_each_way(self):
        self.evidence(T + 100 * 60, hints=self.HINT)                                   # 100 min after the slice starts
        self.assertEqual(self.one([sl(0, 20, repo_path="/home/u/projects/atlas")], FakeOp(WP17))["candidates"], [])
        out = self.one([sl(0, 20, repo_path="/home/u/projects/atlas"), sl(60, 20, repo_path="/home/u/projects/atlas")],
                       FakeOp(WP17))
        self.assertEqual(len(out["candidates"]), 1)                                    # second slice is within 30 min

    def test_partial_coverage_lowers_the_score(self):
        self.evidence(T + 5 * 60, hints=self.HINT)
        full = self.one([sl(0, 20, repo_path="/home/u/projects/atlas")], FakeOp(WP17))
        part = self.one([sl(0, 20, repo_path="/home/u/projects/atlas"), sl(300, 20, repo_path="/home/u/projects/atlas")],
                        FakeOp(WP17))
        self.assertLess(self.cand(part, 4217)["score"], self.cand(full, 4217)["score"])
        self.assertLess(self.cand(part, 4217)["score"], 0.8)

    def test_other_repositories_are_not_matched(self):
        self.evidence(T + 5 * 60, hints=self.HINT, repo="other", repo_path="/home/u/projects/other")
        out = self.one([sl(0, 20, repo_path="/home/u/projects/atlas")], FakeOp(WP17))
        self.assertEqual(out["candidates"], [])

    def test_repo_matched_by_project_name_when_the_context_has_no_repo_path(self):
        self.evidence(T + 5 * 60, hints=self.HINT)
        self.assertEqual(len(self.one([sl(0, 20)], FakeOp(WP17))["candidates"]), 1)           # project 'atlas' == repo 'atlas'
        self.assertEqual(self.one([sl(0, 20, project="elsewhere")], FakeOp(WP17))["candidates"], [])

    def test_numeric_hint_goes_through_the_id_lookup(self):
        self.evidence(T + 5 * 60, hints=[{"kind": "id", "value": "4217", "source": "commit"}])
        op = FakeOp(WP17)
        out = self.one([sl(0, 20, repo_path="/home/u/projects/atlas")], op)
        self.assertEqual(self.cand(out, 4217)["wp_key"], "APEX-17")
        self.assertIn(("get_work_package", 4217), op.calls)

    def test_malformed_hints_are_ignored(self):
        self.evidence(T + 5 * 60, hints=[{"kind": "weird", "value": "x"}, {"kind": "key"}, "str", {"kind": "id", "value": ""}])
        self.assertEqual(self.one([sl(0, 20, repo_path="/home/u/projects/atlas")], FakeOp(WP17))["candidates"], [])


class TabTest(SuggestCase):
    def test_work_package_page_open_shortly_before_is_a_weak_signal(self):
        self.tab(T - 25 * 60, T - 20 * 60, f"https://{OP_HOST}/work_packages/APEX-17/activity")
        out = self.one([sl(0, 20)], FakeOp(WP17))
        c = self.cand(out, 4217)
        self.assertTrue(0.3 <= c["score"] <= 0.7, c)
        self.assertFalse(out["strong"])
        self.assertTrue(any("Chrome" in r for r in c["reasons"]))

    def test_tab_closed_long_before_or_on_another_host_does_not_count(self):
        self.tab(T - 120 * 60, T - 100 * 60, f"https://{OP_HOST}/work_packages/4217")
        self.tab(T - 5 * 60, T + 5 * 60, "https://evil.example.test/work_packages/4217", domain="evil.example.test")
        self.assertEqual(self.one([sl(0, 20)], FakeOp(WP17))["candidates"], [])

    def test_missing_tab_table_content_is_harmless(self):
        self.conn.execute("DELETE FROM tab_spans")
        self.assertEqual(self.one([sl(0, 20)], FakeOp(WP17))["candidates"], [])


class PullRequestTest(SuggestCase):
    PR = "https://github.com/AcmeLabs/atlas/pull/482"

    def chrome_pr(self, start=0, dur=20, url=PR):
        return sl(start, dur, "chrome", domain="github.com", host="github.com", url=url)

    def info(self, hints, branch="x", url=PR):
        return {"url": url, "owner": "AcmeLabs", "repo": "atlas", "number": int(url.rsplit("/", 1)[1]), "branch": branch,
                "title": "t", "op_ids": [], "wp_hints": hints, "fetched_at": NOW}

    def test_op_reference_in_the_pr_description(self):
        self.pr_data[self.PR] = self.info([{"kind": "id", "value": "4217", "source": "pr"}])
        out = self.one([self.chrome_pr()], FakeOp(WP17))
        c = self.cand(out, 4217)
        self.assertGreaterEqual(c["score"], 0.85)
        self.assertTrue(out["strong"])
        self.assertTrue(any("PR #482" in r and "OP#4217" in r for r in c["reasons"]), c["reasons"])
        self.assertEqual(self.pr_calls, [(self.PR, False)])

    def test_pr_branch_and_title_hints(self):
        self.pr_data[self.PR] = self.info([{"kind": "key", "value": "APEX-17", "source": "branch"},
                                           {"kind": "key", "value": "APEX-18", "source": "pr"}], branch=BRANCH17)
        out = self.one([self.chrome_pr()], FakeOp(WP17, WP18))
        self.assertGreater(self.cand(out, 4217)["score"], self.cand(out, 4218)["score"])
        self.assertTrue(out["strong"])

    def test_masked_pr_urls_with_a_trailing_page_are_found(self):
        self.pr_data[self.PR] = self.info([{"kind": "id", "value": "4217", "source": "pr"}])
        out = self.one([self.chrome_pr(url=self.PR + "/files")], FakeOp(WP17))
        self.assertEqual(self.pr_calls[0][0], self.PR)
        self.assertEqual(len(out["candidates"]), 1)

    def test_gh_is_called_at_most_three_times_per_request_the_rest_is_cache_only(self):
        slices = [self.chrome_pr(i * 10, 10, url=f"https://github.com/o/r/pull/{i + 1}") for i in range(6)]
        self.run_s(slices, FakeOp(WP17))
        self.assertEqual(len(self.pr_calls), 6)
        self.assertEqual(sum(1 for _, offline in self.pr_calls if not offline), S.MAX_PR_LOOKUPS)

    def test_cached_pr_does_not_spend_the_gh_budget(self):
        cached = self.info([{"kind": "id", "value": "4217", "source": "pr"}])
        self.conn.execute("INSERT INTO cache(key, value, fetched_at) VALUES (?,?,?)",
                          (f"gh:pr:{self.PR}", json.dumps({"ok": True, "info": cached}), NOW - 60))
        slices = [self.chrome_pr(0, 10)] + [self.chrome_pr(i * 10 + 20, 10, url=f"https://github.com/o/r/pull/{i + 1}") for i in range(4)]
        self.run_s(slices, FakeOp(WP17))
        self.assertEqual([offline for _, offline in self.pr_calls], [False, False, False, False, True])   # 3 misses fit

    def test_unavailable_gh_means_no_candidates_not_an_error(self):
        out = self.one([self.chrome_pr()], FakeOp(WP17))
        self.assertEqual(out["candidates"], [])

    def test_a_failing_pr_lookup_does_not_hide_the_suggestion(self):
        def boom(*a, **k):
            raise RuntimeError("gh exploded")
        with self.assertLogs("kiply.suggest", "WARNING"):
            out = self.run_s([self.chrome_pr(), sl(30, 20, project="misc")], FakeOp(WP17), pr_lookup=boom)
        self.assertEqual(len(out), 2)
        self.assertTrue(all(s["candidates"] == [] for s in out))

    def test_pr_page_of_a_non_github_host_is_never_looked_up(self):
        self.run_s([self.chrome_pr(url="https://github.com.evil.test/o/r/pull/1")], FakeOp(WP17))
        self.assertEqual(self.pr_calls, [])

    def test_openproject_pr_index_through_a_direct_method(self):
        op = FakeOpWithDirectPr(WP17, pr_index={self.PR: WP17})
        out = self.one([self.chrome_pr()], op)
        c = self.cand(out, 4217)
        self.assertGreaterEqual(c["score"], 0.9)
        self.assertTrue(any("linked to this work package" in r for r in c["reasons"]))
        self.assertIn(("work_package_for_pr", self.PR), op.calls)

    def test_openproject_pr_index_through_per_work_package_lists_of_my_tasks(self):
        op = FakeOpWithPrIndex(WP17, WP18, mine=[WP18, WP17], prs={4217: [self.PR], 4218: ["https://github.com/o/r/pull/9"]})
        out = self.one([self.chrome_pr()], op)
        self.assertEqual([c["wp_id"] for c in out["candidates"]][0], 4217)
        self.assertTrue(out["strong"])
        n = [c for c in op.calls if c[0] == "github_pull_requests"]
        self.assertEqual(len(n), 2)
        self.run_s([self.chrome_pr()], op)                                              # second call: served from the cache
        self.assertEqual(len([c for c in op.calls if c[0] == "github_pull_requests"]), 2)

    def test_client_without_a_pr_index_is_fine(self):
        # nothing links the PR to a work package and "assigned to me" alone is no suggestion (G8): no candidates, no error
        self.assertEqual(self.one([self.chrome_pr()], FakeOp(WP17, mine=[WP17]))["candidates"], [])


# --------------------------------------------------------------------------- history


class HistoryTest(SuggestCase):
    def test_same_context_assigned_before(self):
        past = sl(0, 120, day_off=2, asg=assignment(WP17), branch="main")
        out = self.one([sl(0, 20, branch="main"), past])
        c = out["candidates"][0]
        self.assertEqual((c["wp_id"], c["wp_key"]), (4217, "APEX-17"))
        self.assertTrue(0.25 <= c["score"] <= 0.55, c)
        self.assertFalse(out["strong"])
        self.assertIn("before", c["reasons"][0])
        self.assertIn("2h00", c["reasons"][0])

    def test_share_decides_between_two_past_assignments(self):
        slices = [sl(0, 20), sl(0, 180, day_off=2, asg=assignment(WP17)), sl(300, 30, day_off=3, asg=assignment(WP18, rule_id=2))]
        out = self.one(slices)
        self.assertEqual([c["wp_id"] for c in out["candidates"]], [4217, 4218])
        self.assertGreater(out["candidates"][0]["score"], out["candidates"][1]["score"])

    def test_same_repository_in_another_context_is_a_weaker_family_hint(self):
        past = sl(0, 120, "terminal", day_off=2, asg=assignment(WP17), cwd="/home/u/projects/atlas",
                  repo_path="/home/u/projects/atlas")
        out = self.one([sl(0, 20, repo_path="/home/u/projects/atlas"), past])
        c = out["candidates"][0]
        self.assertLessEqual(c["score"], 0.4)
        self.assertIn("repository", c["reasons"][0])

    def test_same_site_family_in_the_browser(self):
        past = sl(0, 120, "chrome", day_off=2, asg=assignment(WP17), domain="grafana.example.test", ctx="chrome|domain=a")
        out = self.one([sl(0, 20, "chrome", domain="www2.grafana.example.test", ctx="chrome|domain=b"), past])
        self.assertEqual(out["candidates"][0]["wp_id"], 4217)
        self.assertIn("site", out["candidates"][0]["reasons"][0])

    def test_ignore_assignments_and_other_contexts_are_not_history(self):
        slices = [sl(0, 20), sl(0, 120, day_off=2, asg=assignment(WP17, action="ignore")),
                  sl(0, 120, day_off=3, asg=assignment(None, action="ignore")),
                  sl(0, 120, "chrome", day_off=2, asg=assignment(WP17), domain="x.example.test")]
        self.assertEqual(self.one(slices)["candidates"], [])

    def test_history_beyond_the_window_is_not_requested(self):
        seen = []

        def timeline(conn, cfg, a, b):
            seen.append((a, b))
            return []
        S.suggestions(self.conn, self.cfg, DAY, DAY, None, now=NOW, timeline=timeline)
        self.assertEqual(seen, [(timeutil.add_days(DAY, -S.HISTORY_DAYS), DAY)])

    def test_meeting_title_history_names_the_same_recurring_meeting(self):
        past = sl(0, 60, "meeting", day_off=7, asg=assignment(WP17), meeting="Weekly sync 2026-11-26", meeting_app="teams",
                  track="meeting")
        today = sl(0, 30, "meeting", meeting="Weekly sync 2026-12-03", meeting_app="teams", track="meeting")
        out = self.one([today, past])
        self.assertEqual(out["candidates"][0]["wp_id"], 4217)
        self.assertIn("meeting title", out["candidates"][0]["reasons"][0])
        self.assertTrue(out["permanent"])
        self.assertEqual(out["clause"], {"app": "meeting", "meeting": {"op": "glob", "value": "Weekly sync *"}})


class MeetingClauseTest(SuggestCase):
    def test_generic_titles_get_the_exact_clause_flagged_as_not_permanent(self):
        out = self.one([sl(0, 30, "meeting", meeting="Call", meeting_app="teams", track="meeting")])
        self.assertFalse(out["permanent"])
        self.assertEqual(out["clause"], {"app": "meeting", "meeting_app": "teams", "meeting": "Call"})

    def test_fallback_clauses_without_enrich(self):
        with mock.patch.dict(sys.modules, {"kiply.enrich": None}):
            out = self.run_s([sl(0, 30), sl(40, 30, "chrome", domain="a.example.test"),
                              sl(80, 30, "terminal", cwd="/x"), sl(120, 30, "meeting", meeting="Call", meeting_app="zoom",
                                                                   track="meeting"),
                              sl(160, 30, "teams", section="chat", chat="Alice"), sl(200, 30, "other", wm_class="gedit")])
        clauses = {s["clause"]["app"]: s["clause"] for s in out}
        self.assertEqual(clauses["vscode"], {"app": "vscode", "project": "atlas"})
        self.assertEqual(clauses["chrome"], {"app": "chrome", "domain": "a.example.test"})
        self.assertEqual(clauses["terminal"], {"app": "terminal", "cwd": "/x"})
        self.assertEqual(clauses["meeting"], {"app": "meeting", "meeting_app": "zoom", "meeting": "Call"})
        self.assertEqual(clauses["teams"], {"app": "teams", "chat": "Alice"})
        self.assertEqual(clauses["other"], {"app": "other", "wm_class": "gedit"})
        meeting = [s for s in out if s["clause"]["app"] == "meeting"][0]
        self.assertFalse(meeting["permanent"])


# --------------------------------------------------------------------------- calendar blocks


class BlockTest(SuggestCase):
    def event(self, uid="u1", title="Design review", start_h=14, end_h=15):
        return {"uid": uid, "title": title, "start": DAY0 + start_h * 3600, "end": DAY0 + end_h * 3600, "seconds": 3600,
                "all_day": False, "online": "teams", "busy": "BUSY", "transparent": False, "source": 0}

    def test_block_suggestions_are_appended_and_get_title_history(self):
        past = sl(0, 60, "meeting", day_off=7, asg=assignment(WP17), meeting="Design review", meeting_app="teams",
                  track="meeting")
        with mock.patch.object(calendar_ics, "calendar_events", return_value=[self.event()]):
            out = self.run_s([sl(0, 20), past])
        kinds = [s["kind"] for s in out]
        self.assertEqual(kinds, ["context", "block"])
        block = out[1]
        self.assertEqual((block["clause"], block["strong"], block["label"]), (None, False, "Design review (calendar)"))
        self.assertEqual((block["title"], block["online"]), ("Design review", "teams"))
        self.assertEqual((block["start"], block["end"]), (DAY0 + 14 * 3600, DAY0 + 15 * 3600))     # flat, as the UI reads them
        self.assertEqual(block["candidates"][0]["wp_id"], 4217)
        self.assertLessEqual(block["candidates"][0]["score"], 0.79)
        self.assertEqual(set(block["candidates"][0]), {"wp_id", "wp_key", "subject", "score", "reasons", "status",
                                                       "status_closed", "in_scope", "can_log_time", "project"})

    def test_event_covered_by_active_time_is_not_suggested(self):
        with mock.patch.object(calendar_ics, "calendar_events", return_value=[self.event()]):
            out = self.run_s([sl(5 * 60, 60)])                                           # 14:00-15:00 is active
        self.assertEqual([s for s in out if s["kind"] == "block"], [])

    def test_calendar_failure_leaves_the_context_suggestions(self):
        with mock.patch.object(calendar_ics, "calendar_block_suggestions", side_effect=RuntimeError("ics")), \
                self.assertLogs("kiply.suggest", "WARNING"):
            out = self.run_s([sl(0, 20)])
        self.assertEqual([s["kind"] for s in out], ["context"])

    def test_block_without_history_has_no_candidates(self):
        with mock.patch.object(calendar_ics, "calendar_events", return_value=[self.event(title="1:1")]):
            out = self.run_s([])
        self.assertEqual(out[0]["candidates"], [])


# --------------------------------------------------------------------------- resolution, caching and budgets


class ResolutionTest(SuggestCase):
    def test_hits_and_misses_are_cached_and_served_without_the_client(self):
        op = FakeOp(WP17)
        slices = [branch_slice(0, 20), branch_slice(30, 20, branch="task/apex-99-gone")]
        self.run_s(slices, op)
        n = len([c for c in op.calls if c[0] == "resolve_key"])
        self.assertEqual(n, 2)
        self.run_s(slices, op)
        self.assertEqual(len([c for c in op.calls if c[0] == "resolve_key"]), 2)           # all from the cache
        row = self.conn.execute("SELECT id, wp_key, subject FROM wp_cache WHERE id = 4217").fetchone()
        self.assertEqual(tuple(row), (4217, "APEX-17", "Add CSV export to reports"))

    def test_a_miss_is_retried_after_an_hour_a_hit_after_a_day(self):
        op = FakeOp(WP17)
        slices = [branch_slice(0, 20, branch="task/apex-99-gone"), branch_slice(30, 20)]
        self.run_s(slices, op, now=NOW)
        calls = lambda: [c[1] for c in op.calls if c[0] == "resolve_key"]
        self.assertEqual(sorted(calls()), ["APEX-17", "APEX-99"])
        self.run_s(slices, op, now=NOW + 1800)
        self.assertEqual(len(calls()), 2)
        self.run_s(slices, op, now=NOW + 3700)                                            # miss expired, hit still fresh
        self.assertEqual(sorted(calls()), ["APEX-17", "APEX-99", "APEX-99"])
        self.run_s(slices, op, now=NOW + 25 * 3600)
        self.assertEqual(sorted(calls()), ["APEX-17", "APEX-17", "APEX-99", "APEX-99", "APEX-99"])

    def test_resolution_budget_caps_the_number_of_lookups(self):
        wps = [wp(3000 + i, f"APEX-{100 + i}") for i in range(20)]
        op = FakeOp(*wps)
        slices = [branch_slice(i * 10, 10, branch=f"task/apex-{100 + i}-x") for i in range(20)]
        out = self.run_s(slices, op)
        self.assertEqual(len(out), 20)
        self.assertEqual(len([c for c in op.calls if c[0] == "resolve_key"]), S.MAX_RESOLVE_CALLS)
        unresolved = [s for s in out if s["candidates"] == []]
        self.assertEqual(len(unresolved), 20 - S.MAX_RESOLVE_CALLS)
        self.assertTrue(all(s["unresolved_keys"] for s in unresolved))

    def test_unresolved_keys_are_reported_when_openproject_is_down_but_not_offered_as_candidates(self):
        op = FakeOp(WP17, fail=RuntimeError("offline"))
        out = self.one([branch_slice()], op)
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["unresolved_keys"], ["APEX-17"])
        self.assertEqual(len([c for c in op.calls if c[0] == "resolve_key"]), 1)           # stops asking after the first failure

    def test_work_package_cache_serves_offline_candidates(self):
        self.run_s([branch_slice()], FakeOp(WP17))
        self.conn.execute("DELETE FROM cache WHERE key LIKE 'opkey:%'")                     # force a re-resolve
        out = self.one([branch_slice()], FakeOp(WP17, fail=RuntimeError("offline")))
        self.assertEqual(out["candidates"][0]["wp_id"], 4217)
        self.assertNotIn("unresolved_keys", out)

    def test_without_a_client_keys_in_the_cache_are_still_used(self):
        self.run_s([branch_slice()], FakeOp(WP17))
        out = self.one([branch_slice()], None)
        self.assertEqual(out["candidates"][0]["wp_id"], 4217)

    def test_without_known_identifiers_nothing_is_sent(self):
        op = FakeOp(WP17, identifiers=())
        with mock.patch.object(enrich_hints, "_known", frozenset()):
            out = self.run_s([sl(0, 20, "other", wm_class="x", title="see APEX-17 now")], op)
        self.assertEqual([c for c in op.calls if c[0] == "resolve_key"], [])
        self.assertEqual(out[0]["candidates"], [])

    def test_known_identifiers_come_from_the_client_when_enrich_has_none(self):
        op = FakeOp(WP17, identifiers={"APEX"})
        with mock.patch.object(enrich_hints, "_known", frozenset()):
            self.assertEqual(S.known_project_identifiers(self.conn, op), {"APEX"})
        with mock.patch.object(enrich_hints, "_known", frozenset()):
            self.conn.execute("INSERT INTO wp_cache(id, wp_key, project_identifier, fetched_at) VALUES (1, 'DP-1', 'DP', 1)")
            self.assertEqual(S.known_project_identifiers(self.conn, None), {"DP"})

    def test_state_lookups_are_cached_for_five_minutes(self):
        op = FakeOp(WP17, mine=[WP17], recent=[WP17])
        self.run_s([branch_slice()], op, now=NOW)
        self.run_s([branch_slice()], op, now=NOW + 120)
        self.assertEqual(op.names().count("search_work_packages"), 2)                       # mine + recent, once
        self.run_s([branch_slice()], op, now=NOW + 400)
        self.assertEqual(op.names().count("search_work_packages"), 4)

    def test_client_receives_only_read_calls(self):
        op = FakeOp(WP17, mine=[WP17], recent=[WP17])
        self.run_s([branch_slice(), sl(30, 20, "chrome", domain="github.com", url="https://github.com/o/r/pull/3")], op)
        self.assertLessEqual(set(op.names()), {"project_identifiers", "resolve_key", "get_work_package", "search_work_packages",
                                               "work_package_for_pr", "github_pull_requests"})


# --------------------------------------------------------------------------- never applies, never raises


class SafetyTest(SuggestCase):
    def test_nothing_is_ever_applied_or_written_to_user_data(self):
        before = self.counts()
        self.evidence(T, hints=[{"kind": "key", "value": "APEX-17", "source": "commit"}])
        before["evidence"] += 1
        op = FakeOp(WP17, mine=[WP17], recent=[WP17])
        out = self.run_s([branch_slice(), sl(40, 20, project="misc")], op)
        self.assertTrue(out[0]["strong"])
        self.assertEqual(self.counts(), before)
        self.assertFalse(self.conn.in_transaction)

    def test_timeline_failure_gives_an_empty_list(self):
        def boom(*a):
            raise RuntimeError("resolver down")
        with self.assertLogs("kiply.suggest", "WARNING") as logs:
            self.assertEqual(S.suggestions(self.conn, self.cfg, DAY, DAY, None, timeline=boom), [])
        self.assertEqual(len(logs.records), 1)

    def test_bad_day_gives_an_empty_list(self):
        with self.assertLogs("kiply.suggest", "WARNING"):
            self.assertEqual(S.suggestions(self.conn, self.cfg, "garbage", DAY, None, timeline=lambda *a: []), [])

    def test_one_failing_group_does_not_hide_the_others(self):
        real = S._facet_refs

        def flaky(group, *a, **k):
            if group.facets.get("project") == "bad":
                raise RuntimeError("boom")
            return real(group, *a, **k)
        with mock.patch.object(S, "_facet_refs", flaky), self.assertLogs("kiply.suggest", "WARNING"):
            out = self.run_s([sl(0, 20, project="bad"), branch_slice(30, 20)], FakeOp(WP17))
        self.assertEqual(len(out), 2)
        self.assertEqual({s["clause"].get("project"): bool(s["candidates"]) for s in out}, {"bad": False, "atlas": True})

    def test_missing_optional_collaborators_degrade(self):
        with mock.patch.dict(sys.modules, {"kiply.enrich": None, "kiply.rules": None}):
            out = self.one([branch_slice()], FakeOp(WP17))
        self.assertEqual(out["candidates"][0]["wp_id"], 4217)

    def test_broken_cache_rows_are_misses(self):
        self.conn.execute("INSERT INTO cache(key, value, fetched_at) VALUES ('opkey:APEX-17', 'not json', ?)", (NOW,))
        self.conn.execute("INSERT INTO cache(key, value, fetched_at) VALUES ('sugg:op:mine', '{\"x\":1}', ?)", (NOW,))
        out = self.one([branch_slice()], FakeOp(WP17, mine=[WP17]))
        self.assertEqual(out["candidates"][0]["wp_id"], 4217)

    def test_no_titles_urls_branches_or_keys_in_the_logs(self):
        secret = "task/apex-17-very-secret-customer-name"
        url = "https://github.com/secretorg/secretrepo/pull/5"
        logging.getLogger("kiply.suggest").setLevel(logging.DEBUG)  # restored by setUp's cleanup
        with self.assertLogs("kiply", "DEBUG") as logs:
            logging.getLogger("kiply.suggest").debug("start")  # keeps assertLogs from failing
            self.run_s([sl(0, 20, "chrome", domain="github.com", url=url, title="secret title"),
                        branch_slice(30, 20, branch=secret)], FakeOp(WP17, fail=RuntimeError(f"offline {secret}")))
        text = "\n".join(r.getMessage() for r in logs.records)
        for needle in (secret, "secretorg", "secret title", "APEX-17"):
            self.assertNotIn(needle, text)

    def test_default_timeline_is_the_resolvers(self):
        fake = mock.Mock(timeline_slices_range=mock.Mock(return_value=[sl(0, 20)]))
        with mock.patch.dict(sys.modules, {"kiply.resolver": fake}):
            out = S.suggestions(self.conn, self.cfg, DAY, DAY, None, now=NOW, pr_lookup=self.pr_lookup)
        self.assertEqual(len(out), 1)
        fake.timeline_slices_range.assert_called_once()


class PerformanceTest(SuggestCase):
    def test_a_full_week_of_slices_is_fast(self):
        slices = []
        for i in range(2000):
            slices.append(sl(i % 600, 6, project=f"p{i % 40}", branch=f"task/apex-{i % 25}-x", repo_path=f"/r/p{i % 40}"))
        wps = [wp(4000 + i, f"APEX-{i}") for i in range(25)]
        t0 = time.monotonic()
        out = self.run_s(slices, FakeOp(*wps))
        self.assertLess(time.monotonic() - t0, 5.0)
        self.assertGreater(len(out), 10)


# --------------------------------------------------------------------------- rule conflict warnings


def rule(rule_id, wp_dict, clauses=None, **kw):
    r = {"id": rule_id, "name": f"r{rule_id}", "enabled": True, "action": "assign",
         "wp": {"id": wp_dict["id"], "key": wp_dict["key"], "subject": wp_dict["subject"]} if wp_dict else None,
         "clauses": clauses if clauses is not None else [{"app": "vscode", "project": "atlas"}]}
    r.update(kw)
    return r


class RuleConflictTest(SuggestCase):
    def warn(self, rules, slices, **kw):
        kw.setdefault("now", NOW)
        return S.rule_conflict_warnings(self.conn, self.cfg, rules, timeline=lambda *a: list(slices), **kw)

    def test_branch_pointing_at_another_work_package_is_flagged(self):
        slices = [sl(0, 30, asg=assignment(WP17, rule_id=1), branch="task/apex-18-other", day_off=1)]
        out = self.warn([rule(1, WP17)], slices)
        self.assertEqual(list(out), [1])
        self.assertEqual(len(out[1]), 1)
        self.assertIn("APEX-18", out[1][0])
        self.assertIn("APEX-17", out[1][0])
        self.assertIn("30m", out[1][0])

    def test_agreeing_branch_short_time_and_other_rules_slices_are_not_flagged(self):
        agree = [sl(0, 30, asg=assignment(WP17, rule_id=1), branch=BRANCH17)]
        self.assertEqual(self.warn([rule(1, WP17)], agree), {})
        short = [sl(0, 4, asg=assignment(WP17, rule_id=1), branch="task/apex-18-other")]
        self.assertEqual(self.warn([rule(1, WP17)], short), {})
        other = [sl(0, 30, asg=assignment(WP18, rule_id=2), branch="task/apex-17-x")]
        out = self.warn([rule(1, WP17), rule(2, WP18)], other)
        self.assertEqual(list(out), [2])                                                 # rule 1 has no slices of its own
        self.assertIn("APEX-17", out[2][0])

    def test_manual_assignments_are_not_a_rule_conflict(self):
        slices = [sl(0, 30, asg=assignment(WP17, source="manual", rule_id=None), branch="task/apex-18-other")]
        self.assertEqual(self.warn([rule(1, WP17)], slices), {})

    def test_time_adds_up_across_slices(self):
        slices = [sl(i * 10, 2, asg=assignment(WP17, rule_id=1), branch="task/apex-18-other") for i in range(3)]
        self.assertEqual(len(self.warn([rule(1, WP17)], slices)[1]), 1)                  # 6 min in total is >= 5 min
        slices = [sl(i * 10, 2, asg=assignment(WP17, rule_id=1), branch="task/apex-18-other") for i in range(2)]
        self.assertEqual(self.warn([rule(1, WP17)], slices), {})                         # 4 min is not

    def test_openproject_url_pointing_elsewhere(self):
        url = f"https://{OP_HOST}/work_packages/4218"
        slices = [sl(0, 30, "chrome", asg=assignment(WP17, rule_id=3), domain=OP_HOST, host=OP_HOST, url=url)]
        out = self.warn([rule(3, WP17, clauses=[{"app": "chrome", "domain": OP_HOST}])], slices)
        self.assertIn("#4218", out[3][0])
        self.assertIn("page URL", out[3][0])

    def test_url_of_another_host_is_not_a_hint(self):
        url = "https://evil.example.test/work_packages/4218"
        slices = [sl(0, 30, "chrome", asg=assignment(WP17, rule_id=3), domain="evil.example.test", url=url)]
        self.assertEqual(self.warn([rule(3, WP17, clauses=[{"app": "chrome", "domain": "evil.example.test"}])], slices), {})

    def test_numeric_hint_equal_to_the_rules_work_package_is_fine(self):
        url = f"https://{OP_HOST}/work_packages/4217"
        slices = [sl(0, 30, "chrome", asg=assignment(WP17, rule_id=3), domain=OP_HOST, host=OP_HOST, url=url)]
        self.assertEqual(self.warn([rule(3, WP17, clauses=[{"app": "chrome", "domain": OP_HOST}])], slices), {})

    def test_key_hint_for_a_rule_without_a_key_uses_the_cached_resolution(self):
        r = rule(4, WP17)
        r["wp"] = {"id": 4217, "key": None, "subject": "x"}
        slices = [sl(0, 30, asg=assignment(WP17, rule_id=4), branch="task/apex-18-other")]
        self.assertEqual(self.warn([r], slices), {})                                       # APEX-18 is unknown: no claim
        S._cache_put(self.conn, "opkey:APEX-18", {"wp": S._slim_wp(WP18)}, NOW)
        out = self.warn([r], slices)
        self.assertIn("APEX-18", out[4][0])
        S._cache_put(self.conn, "opkey:APEX-17", {"wp": S._slim_wp(WP17)}, NOW)
        agree = [sl(0, 30, asg=assignment(WP17, rule_id=4), branch=BRANCH17)]
        self.assertEqual(self.warn([r], agree), {})

    def test_disabled_and_ignore_rules_are_skipped(self):
        slices = [sl(0, 30, asg=assignment(WP17, rule_id=1), branch="task/apex-18-other"),
                  sl(40, 30, asg=assignment(None, rule_id=2, action="ignore"), branch="task/apex-18-other")]
        self.assertEqual(self.warn([rule(1, WP17, enabled=False), rule(2, None, action="ignore", wp=None)], slices), {})

    def test_generic_call_warning_matches_the_rules_module_text(self):
        from kiply import rules as R
        generic = rule(5, WP17, clauses=[{"app": "meeting", "meeting_app": "teams", "meeting": {"op": "contains", "value": "Call"}}])
        out = self.warn([generic, rule(6, WP17)], [])
        self.assertEqual(out, {5: R.rule_warnings(generic)})
        self.assertEqual(out[5], ["matches generic 'Call' meetings"])

    def test_timeline_failure_keeps_the_call_warnings_and_never_raises(self):
        generic = rule(5, WP17, clauses=[{"app": "meeting", "meeting": {"op": "contains", "value": "Call"}}])

        def boom(*a):
            raise RuntimeError("down")
        with self.assertLogs("kiply.suggest", "WARNING"):
            out = S.rule_conflict_warnings(self.conn, self.cfg, [generic, rule(1, WP17)], timeline=boom, now=NOW)
        self.assertEqual(out, {5: ["matches generic 'Call' meetings"]})

    def test_garbage_rules_are_ignored(self):
        self.assertEqual(self.warn([None, 5, {"x": 1}, {"id": 1}], []), {})
        self.assertEqual(self.warn([], []), {})

    def test_default_range_is_the_last_thirty_days(self):
        seen = []

        def timeline(conn, cfg, a, b):
            seen.append((a, b))
            return []
        S.rule_conflict_warnings(self.conn, self.cfg, [rule(1, WP17)], now=NOW, timeline=timeline)
        self.assertEqual(seen, [(timeutil.add_days(DAY, -30), DAY)])
        seen.clear()
        S.rule_conflict_warnings(self.conn, self.cfg, [rule(1, WP17)], day_from="2026-11-01", day_to="2026-11-10",
                                 timeline=timeline)
        self.assertEqual(seen, [("2026-11-01", "2026-11-10")])


# --------------------------------------------------------------------------- git evidence end to end


@unittest.skipIf(shutil.which("git") is None, "git is not installed")
class GitEvidenceIntegrationTest(SuggestCase):
    """A real temp repository -> ``gitevidence.scan_commits`` -> ``suggest.suggestions``: the evidence rows written by
    one module are read by the other."""

    ME = "me@example.test"

    def setUp(self):
        super().setUp()
        self.root = os.path.realpath(self.tmp.name)
        home = os.path.join(self.root, "home")
        os.makedirs(home)
        patcher = mock.patch.dict(os.environ, {"HOME": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"),
                                               "GIT_CONFIG_GLOBAL": os.path.join(home, ".gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        Path(home, ".gitconfig").write_text(f"[user]\n\temail = {self.ME}\n\tname = T\n")
        self.projects = os.path.join(self.root, "projects")
        self.repo = os.path.join(self.projects, "atlas")
        os.makedirs(self.repo)
        self.cfg = config.deep_merge(config.DEFAULTS, dict(OP_CFG, git={"roots": [self.projects], "max_depth": 2, "author_emails": []}))

    def git(self, *args, ts=None):
        env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL=self.ME, GIT_COMMITTER_NAME="T",
                   GIT_COMMITTER_EMAIL=self.ME, LC_ALL="C")
        if ts is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"{int(ts)} +0000"
        subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, env=env)

    def test_commit_on_a_key_branch_becomes_a_strong_suggestion_for_the_repo_context(self):
        self.git("init", "-q", "-b", "main")
        self.git("checkout", "-q", "-b", BRANCH17, ts=T + 60)
        Path(self.repo, "f.txt").write_text("x")
        self.git("add", "f.txt")
        self.git("commit", "-q", "-m", "csv export view", ts=T + 600)
        self.assertGreaterEqual(gitevidence.scan_commits(self.conn, self.cfg, DAY, DAY, now=NOW), 1)
        repo_path = os.path.realpath(self.repo)
        out = self.one([sl(0, 20, repo_path=repo_path)], FakeOp(WP17))
        c = self.cand(out, 4217)
        self.assertGreaterEqual(c["score"], 0.8)
        self.assertTrue(out["strong"])
        self.assertTrue(any(r.startswith("commit ") or r.startswith("checked out ") for r in c["reasons"]), c["reasons"])
        before = self.counts()
        self.run_s([sl(0, 20, repo_path=repo_path)], FakeOp(WP17))
        self.assertEqual(self.counts(), before)                                          # suggestions never write evidence


# --------------------------------------------------------------------------- weak candidates (G8)


def with_flags(w, **flags):
    return {**w, **flags}


OUT17 = wp(2001, "OTH-1", "Out of scope task", in_scope=False, project="Other department")
NOLOG17 = with_flags(wp(2100, "CUX-1", "Root project package", project="Customer Projects"), can_log_time=False)
FAMILY_REPO = "/home/u/projects/atlas"


class WeakCandidateFilterTest(SuggestCase):
    """Out-of-scope and non-loggable work packages are noise as weak candidates (below 0.5); strong evidence is untouched."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(enrich_hints, "_known", frozenset(KNOWN | {"OTH", "CUX"} or ()))
        patcher.start()
        self.addCleanup(patcher.stop)

    def weak_tab(self, wp_dict):
        # the page was open 5 minutes, 30 minutes of grace: 10 of the group's 60 minutes -> a tab score below 0.5
        self.tab(T - 25 * 60, T - 20 * 60, f"https://{OP_HOST}/work_packages/{wp_dict['id']}")
        return [sl(0, 60)]

    def test_control_an_in_scope_loggable_weak_candidate_is_still_offered(self):
        out = self.one(self.weak_tab(WP17), FakeOp(WP17))
        c = self.cand(out, 4217)
        self.assertLess(c["score"], 0.5)

    def test_weak_tab_candidate_that_is_out_of_scope_is_dropped(self):
        out = self.one(self.weak_tab(OUT17), FakeOp(OUT17))
        self.assertEqual(out["candidates"], [])

    def test_weak_tab_candidate_that_cannot_log_time_is_dropped(self):
        out = self.one(self.weak_tab(NOLOG17), FakeOp(NOLOG17))
        self.assertEqual(out["candidates"], [])

    def test_unknown_flags_are_not_a_reason_to_drop(self):
        unknown = with_flags(WP17, in_scope=None, can_log_time=None)
        self.assertEqual(self.cand(self.one(self.weak_tab(unknown), FakeOp(unknown)), 4217)["wp_id"], 4217)

    def test_a_tab_that_covers_the_whole_context_reaches_the_cap_and_stays_listed_with_its_warning(self):
        self.tab(T - 5 * 60, T + 60 * 60, f"https://{OP_HOST}/work_packages/{OUT17['id']}")
        c = self.cand(self.one([sl(0, 20)], FakeOp(OUT17)), 2001)
        self.assertEqual(c["score"], 0.5)                                                # "below 0.5" is the drop line
        self.assertIn("outside", " ".join(c["reasons"]))

    def test_family_history_of_an_out_of_scope_package_is_dropped_but_in_scope_stays(self):
        past = [sl(0, 60, "terminal", day_off=2, asg=assignment(OUT17), cwd=FAMILY_REPO, repo_path=FAMILY_REPO),
                sl(90, 60, "terminal", day_off=2, asg=assignment(NOLOG17, rule_id=2), cwd=FAMILY_REPO, repo_path=FAMILY_REPO),
                sl(180, 60, "terminal", day_off=2, asg=assignment(WP17, rule_id=3), cwd=FAMILY_REPO, repo_path=FAMILY_REPO)]
        op = FakeOp(OUT17, NOLOG17, WP17, mine=[OUT17, NOLOG17, WP17])                    # the state tells the flags
        out = self.one([sl(0, 20, repo_path=FAMILY_REPO)] + past, op)
        self.assertEqual([c["wp_id"] for c in out["candidates"]], [4217])

    def test_exact_history_of_an_out_of_scope_package_is_capped_and_a_small_share_is_dropped(self):
        past = [sl(0, 10, day_off=2, asg=assignment(OUT17)), sl(60, 110, day_off=2, asg=assignment(WP18, rule_id=2))]
        out = self.one([sl(0, 20)] + past, FakeOp(OUT17, WP18, mine=[OUT17]))
        self.assertEqual([c["wp_id"] for c in out["candidates"]], [4218])                # 8% share -> 0.27 -> dropped
        both = [sl(0, 20), sl(0, 120, day_off=2, asg=assignment(OUT17))]
        self.conn.execute("DELETE FROM cache")
        c = self.cand(self.one(both, FakeOp(OUT17, mine=[OUT17])), 2001)
        self.assertEqual(c["score"], 0.5)                                                # sole history: 0.55 capped to 0.5
        self.assertIn("outside", " ".join(c["reasons"]))

    def test_history_without_openproject_state_keeps_working(self):
        past = sl(0, 120, day_off=2, asg=assignment(OUT17))
        self.assertEqual(self.one([sl(0, 20), past])["candidates"][0]["wp_id"], 2001)    # nothing says it is out of scope

    def test_strong_evidence_is_never_dropped(self):
        # a branch for a package outside the scope / without the log-time right keeps its (capped) candidate
        out = self.run_s([branch_slice(0, 20, branch="task/oth-1-x"), branch_slice(30, 20, branch="task/cux-1-y")],
                         FakeOp(OUT17, NOLOG17, identifiers=KNOWN | {"OTH", "CUX"}))
        ids = sorted(s["candidates"][0]["wp_id"] for s in out if s["candidates"])
        self.assertEqual(ids, [2001, 2100])
        self.assertEqual(self.cand(next(s for s in out if s["clause"].get("branch") == "task/oth-1-x"), 2001)["score"], 0.5)

    def test_a_title_mention_with_a_small_share_is_kept_even_when_out_of_scope(self):
        # 5 of 65 minutes mention the key in the title: 0.70 * (0.6 + 0.4 * 0.08) = 0.44, below 0.5 but explicit evidence
        slices = [sl(0, 5, "other", wm_class="gedit", title="notes OTH-1 draft", ctx="other|gedit"),
                  sl(10, 60, "other", wm_class="gedit", title="plain", ctx="other|gedit")]
        out = self.one(slices, FakeOp(OUT17, identifiers=KNOWN | {"OTH"}))
        c = self.cand(out, 2001)
        self.assertLess(c["score"], 0.5)

    def test_a_weak_signal_next_to_explicit_evidence_does_not_hide_the_candidate(self):
        # the title names OTH-1 for a small part of the context and the same package was assigned here before: one
        # candidate with both reasons, never dropped as "weak" because it also rests on explicit evidence
        slices = [sl(0, 5, "other", wm_class="gedit", title="notes OTH-1 draft", ctx="other|gedit"),
                  sl(10, 60, "other", wm_class="gedit", title="plain", ctx="other|gedit"),
                  sl(0, 60, "other", day_off=2, wm_class="gedit", ctx="other|gedit", asg=assignment(OUT17))]
        op = FakeOp(OUT17, mine=[OUT17], identifiers=KNOWN | {"OTH"})
        c = self.cand(self.one(slices, op), 2001)
        self.assertTrue(any("title" in r for r in c["reasons"]) and any("before" in r for r in c["reasons"]), c)


class FakeOpWithFlags(FakeOp):
    """Adds the batched read of the real client: fresh ``in_scope`` / ``can_log_time`` for the ids it knows."""

    flags_fail = None

    def work_packages_by_ids(self, ids, *, refresh_scope=False):
        self.calls.append(("work_packages_by_ids", tuple(sorted(ids))))
        if self.flags_fail:
            raise self.flags_fail
        return {i: self.by_id[i] for i in ids if i in self.by_id}


WIKI = "wiki.acme.example"


class BlockedPackageCapTest(SuggestCase):
    """V-G8-BLOCKED-STRONG: SPEC 7.7 says a package a push would block never reaches the bulk-accept threshold."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(enrich_hints, "_known", frozenset(KNOWN | {"OTH", "CUX"} or ()))
        patcher.start()
        self.addCleanup(patcher.stop)

    def history_run(self, op, **kw):
        past = [sl(0, 120, day_off=2, asg=assignment(OUT17)),
                sl(0, 120, "chrome", day_off=2, domain=WIKI, asg=assignment(NOLOG17, rule_id=2))]
        out = self.run_s([sl(0, 20), sl(30, 20, "chrome", domain=WIKI)] + past, op, **kw)
        return {s["ctx_key"]: s for s in out}

    def test_strong_evidence_for_a_package_without_the_log_time_right_is_capped_and_not_strong(self):
        op = FakeOp(NOLOG17, WP17, identifiers=KNOWN | {"CUX"})
        got = {s["clause"]["branch"]: s for s in self.run_s([branch_slice(0, 20, branch="task/cux-1-fix"), branch_slice(30, 20)], op)}
        blocked = got["task/cux-1-fix"]
        c = blocked["candidates"][0]
        self.assertEqual((c["wp_id"], c["in_scope"], c["can_log_time"]), (2100, True, False))
        self.assertLessEqual(c["score"], 0.5)                       # was 0.99 and "strong": bulk-accepted, then refused by the push
        self.assertFalse(blocked["strong"])
        self.assertTrue(any("log time" in r and "push would be blocked" in r for r in c["reasons"]), c["reasons"])
        control = got[BRANCH17]["candidates"][0]                    # the same evidence for a package that can be logged on
        self.assertEqual((control["in_scope"], control["can_log_time"]), (True, True))
        self.assertGreaterEqual(control["score"], 0.8)
        self.assertTrue(got[BRANCH17]["strong"])

    def test_a_package_that_is_neither_in_scope_nor_loggable_says_both(self):
        both = with_flags(wp(2101, "CUX-2", "Nowhere", in_scope=False), can_log_time=False)
        op = FakeOp(both, identifiers=KNOWN | {"CUX"})
        c = self.one([branch_slice(0, 20, branch="task/cux-2-x")], op)["candidates"][0]
        self.assertEqual(c["score"], 0.5)
        self.assertTrue(any("outside" in r for r in c["reasons"]) and any("log time" in r for r in c["reasons"]), c["reasons"])

    def test_unknown_flags_of_history_candidates_come_from_one_batched_read_and_cap_them(self):
        op = FakeOpWithFlags(OUT17, NOLOG17, WP17)
        got = self.history_run(op)
        outside, nolog = got["vscode|atlas"]["candidates"][0], got[f"chrome|domain={WIKI}"]["candidates"][0]
        self.assertEqual((outside["wp_id"], outside["in_scope"], outside["score"]), (2001, False, 0.5))  # was None, 0.55
        self.assertTrue(any("outside" in r for r in outside["reasons"]), outside["reasons"])
        self.assertEqual((nolog["wp_id"], nolog["can_log_time"], nolog["score"]), (2100, False, 0.5))
        self.assertTrue(any("log time" in r for r in nolog["reasons"]), nolog["reasons"])
        self.assertEqual([c for c in op.calls if c[0] == "work_packages_by_ids"], [("work_packages_by_ids", (2001, 2100))])

    def test_the_read_flags_are_cached_for_five_minutes(self):
        op = FakeOpWithFlags(OUT17, NOLOG17)
        self.history_run(op)
        self.history_run(op, now=NOW + 120)
        self.assertEqual(op.names().count("work_packages_by_ids"), 1)
        again = self.history_run(op, now=NOW + 400)
        self.assertEqual(op.names().count("work_packages_by_ids"), 2)
        self.assertEqual(again["vscode|atlas"]["candidates"][0]["score"], 0.5)

    def test_packages_whose_flags_are_already_known_are_not_asked_again(self):
        op = FakeOpWithFlags(OUT17, NOLOG17, mine=[OUT17, NOLOG17])   # the assigned-to-me list carries the flags
        got = self.history_run(op)
        self.assertNotIn("work_packages_by_ids", op.names())
        self.assertEqual(got["vscode|atlas"]["candidates"][0]["score"], 0.5)

    def test_when_the_flags_cannot_be_read_nothing_is_assumed_and_nothing_raises(self):
        failing = FakeOpWithFlags(OUT17, NOLOG17)
        failing.flags_fail = RuntimeError("offline")
        for op in (failing, FakeOp(OUT17, NOLOG17), None):        # failing read, a client without the method, no client
            with self.subTest(op=type(op).__name__):
                self.conn.execute("DELETE FROM cache")
                got = self.history_run(op)
                outside = got["vscode|atlas"]["candidates"][0]
                self.assertEqual((outside["wp_id"], outside["in_scope"], outside["can_log_time"], outside["score"]),
                                 (2001, None, None, 0.55))        # unknown stays unknown: no cap, no drop, no warning

    def test_packages_the_batch_does_not_return_stay_unknown(self):
        op = FakeOpWithFlags(OUT17)                                # NOLOG17 is invisible to the batch
        got = self.history_run(op)
        self.assertEqual(got["vscode|atlas"]["candidates"][0]["score"], 0.5)
        self.assertEqual((got[f"chrome|domain={WIKI}"]["candidates"][0]["can_log_time"],
                          got[f"chrome|domain={WIKI}"]["candidates"][0]["score"]), (None, 0.55))

    def test_calendar_block_candidates_are_flagged_and_capped_too(self):
        past = sl(0, 60, "meeting", day_off=7, asg=assignment(OUT17), meeting="Design review", meeting_app="teams",
                  track="meeting")
        event = {"uid": "u1", "title": "Design review", "start": DAY0 + 14 * 3600, "end": DAY0 + 15 * 3600, "seconds": 3600,
                 "all_day": False, "online": "teams", "busy": "BUSY", "transparent": False, "source": 0}
        op = FakeOpWithFlags(OUT17)
        with mock.patch.object(calendar_ics, "calendar_events", return_value=[event]):
            out = self.run_s([sl(0, 20), past], op)
        block = next(s for s in out if s["kind"] == "block")
        c = block["candidates"][0]
        self.assertEqual((c["wp_id"], c["in_scope"], c["score"]), (2001, False, 0.5))
        self.assertTrue(any("outside" in r for r in c["reasons"]), c["reasons"])


class SeededMondayTest(SuggestCase):
    """The G8 repro: the seeded Monday of the end-to-end world (default fake OpenProject plus CUX-1, all assigned to the
    user and In progress) used to offer OTH-1 (outside the scope), SU-5 and CUX-1 (no log-time right) first on every
    context that had no hint, including the weekly review."""

    API_KEY = "fake-api-key-0123456789abcdef"

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            from fake_op_server import FakeOP, ROOTS
            from kiply.openproject import OpenProjectClient
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"collaborator missing: {type(exc).__name__}")
        patcher = mock.patch.dict(os.environ, {"KIPLY_ALLOW_INSECURE_OP": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake = FakeOP(self.API_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.add_work_package(2100, "CUX-1", "A package in a root project (cannot log time)", 300, assignee=42)
        self.client = OpenProjectClient(self.fake.base_url, self.API_KEY, timeout=3, allowed_project_ids=ROOTS, retries=0)

    def test_the_repro_has_the_signal_it_is_about(self):
        mine = {w["key"]: w for w in self.client.search_work_packages("", scope="mine", limit=50)}
        self.assertEqual((mine["OTH-1"]["in_scope"], mine["OTH-1"]["status"]), (False, "In progress"))
        self.assertEqual((mine["CUX-1"]["can_log_time"], mine["CUX-1"]["in_scope"]), (False, True))
        self.assertEqual((mine["SU-5"]["can_log_time"], mine["SU-5"]["in_scope"]), (True, True))

    def test_contexts_without_a_hint_get_no_assigned_to_me_candidates(self):
        slices = [sl(0, 60, "meeting", meeting="Weekly review", track="meeting", ctx="meeting|Weekly review"),
                  sl(70, 30, "chrome", domain="github.com"), sl(110, 30, project="harbor"), sl(150, 30, "terminal", cwd="/tmp")]
        out = self.run_s(slices, self.client)
        self.assertEqual(len([s for s in out if s["kind"] == "context"]), 4, out)
        self.assertEqual([c for s in out for c in s["candidates"]], [])
        self.assertTrue(self.fake.requests_to("GET", "/work_packages$"))                  # the state WAS read
        self.assertEqual({r["method"] for r in self.fake.requests}, {"GET"})

    def test_the_assigned_to_me_bonus_does_not_rescue_a_weak_tab_guess(self):
        # a page open 5 minutes (30 min of grace) covers 15 of 60 minutes: 0.425 from the tab, +0.10 for "assigned to me,
        # In progress" would lift it over the 0.5 line; the bonus is not evidence, so the two blocked packages are dropped
        for wp_id in (2001, 2100, 2003):                                                  # OTH-1, CUX-1, SU-5 (loggable control)
            self.tab(T - 20 * 60, T - 15 * 60, f"https://{OP_HOST}/work_packages/{wp_id}")
        out = self.one([sl(0, 60)], self.client)
        self.assertEqual([c["wp_key"] for c in out["candidates"]], ["SU-5"])
        self.assertGreater(out["candidates"][0]["score"], 0.5)                           # the bonus is still added where it may
        self.assertIn("assigned to me · In progress", out["candidates"][0]["reasons"])

    def test_a_branch_naming_a_package_without_the_log_time_right_is_not_bulk_acceptable(self):
        # V-G8-BLOCKED-STRONG: CUX-1 is in scope but the role cannot log time on it: it used to score 0.99, strong
        with mock.patch.object(enrich_hints, "_known", frozenset(KNOWN | {"CUX"} or ())):
            out = self.one([branch_slice(0, 20, branch="task/cux-1-fix-things")], self.client)
        c = out["candidates"][0]
        self.assertEqual((c["wp_key"], c["in_scope"], c["can_log_time"]), ("CUX-1", True, False))
        self.assertLessEqual(c["score"], 0.5)
        self.assertFalse(out["strong"])

    def test_history_candidates_of_a_package_nobody_assigned_to_me_get_their_scope_from_the_client(self):
        # OTH-2 is outside the scope, assigned to someone else and never logged on by me: no flags from my lists
        self.fake.add_work_package(3001, "OTH-2", "Another department's task", 700, assignee=90)
        oth2 = {"id": 3001, "key": "OTH-2", "subject": "Another department's task", "status": "In progress"}
        past = sl(0, 120, "chrome", day_off=2, domain=WIKI, asg=assignment(oth2))
        out = self.one([sl(0, 30, "chrome", domain=WIKI), past], self.client)
        c = out["candidates"][0]
        self.assertEqual((c["wp_id"], c["in_scope"]), (3001, False))                  # was None
        self.assertEqual(c["score"], 0.5)                                             # was 0.55
        self.assertTrue(any("outside" in r for r in c["reasons"]), c["reasons"])
        self.assertEqual({r["method"] for r in self.fake.requests}, {"GET"})

    def test_evidence_still_wins_in_the_same_run(self):
        slices = [sl(0, 60, "meeting", meeting="Weekly review", track="meeting", ctx="meeting|Weekly review"),
                  branch_slice(70, 20), branch_slice(100, 20, branch="task/oth-1-x"), branch_slice(130, 20, branch="task/cux-1-y")]
        with mock.patch.object(enrich_hints, "_known", frozenset(KNOWN | {"OTH", "CUX"} or ())):
            out = self.run_s(slices, self.client)
        by = {s["clause"].get("branch"): s for s in out}
        self.assertEqual(by[None]["candidates"], [])
        self.assertEqual(by[BRANCH17]["candidates"][0]["wp_key"], "APEX-17")
        self.assertTrue(by[BRANCH17]["strong"])
        self.assertEqual((by["task/oth-1-x"]["candidates"][0]["wp_key"], by["task/oth-1-x"]["candidates"][0]["in_scope"]), ("OTH-1", False))
        self.assertEqual(by["task/cux-1-y"]["candidates"][0]["wp_key"], "CUX-1")


# --------------------------------------------------------------------------- the real OpenProject client


class RealClientTest(SuggestCase):
    """The real ``OpenProjectClient`` against ``tests/fake_op_server.py`` (loopback; never the real OpenProject).
    Catches drift between what suggest expects of the client and what the client returns."""

    API_KEY = "fake-api-key-0123456789abcdef"

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            from fake_op_server import FakeOP, ROOTS
            from kiply.openproject import OpenProjectClient
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"collaborator missing: {type(exc).__name__}")
        patcher = mock.patch.dict(os.environ, {"KIPLY_ALLOW_INSECURE_OP": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake = FakeOP(self.API_KEY).start()
        self.addCleanup(self.fake.stop)
        self.client = OpenProjectClient(self.fake.base_url, self.API_KEY, timeout=3, allowed_project_ids=ROOTS, retries=0)

    def test_keys_resolve_through_the_real_client_and_scope_flags_survive(self):
        with mock.patch.object(enrich_hints, "_known", frozenset()):         # identifiers come from the client
            out = self.run_s([branch_slice(0, 20, branch="task/apex-17-export"), branch_slice(30, 20, branch="task/oth-1-x"),
                              branch_slice(60, 20, branch="task/apex-99-missing")], self.client)
        by = {s["clause"]["branch"]: s for s in out}
        good = by["task/apex-17-export"]
        c = good["candidates"][0]
        self.assertEqual((c["wp_id"], c["wp_key"], c["in_scope"]), (4217, "APEX-17", True))
        self.assertTrue(good["strong"])
        self.assertTrue(any(r.startswith("assigned to me") for r in c["reasons"]), c["reasons"])
        outside = by["task/oth-1-x"]["candidates"][0]
        self.assertEqual((outside["wp_id"], outside["in_scope"]), (2001, False))
        self.assertLessEqual(outside["score"], 0.5)
        self.assertFalse(by["task/oth-1-x"]["strong"])
        missing = by["task/apex-99-missing"]
        self.assertEqual(missing["candidates"], [])                                      # not even my tasks (G8)
        self.assertFalse(missing["strong"])
        self.assertNotIn("unresolved_keys", missing)                                     # a definite miss is not "unresolved"
        self.assertEqual({r["method"] for r in self.fake.requests}, {"GET"})              # suggestions only ever read

    def test_the_real_client_has_no_pr_index_so_the_signal_is_simply_absent(self):
        self.assertFalse(hasattr(self.client, "work_package_for_pr"))
        self.assertFalse(hasattr(self.client, "github_pull_requests"))


# --------------------------------------------------------------------------- the real collaborators


class RealCollaboratorsTest(unittest.TestCase):
    """Uses the real resolver / enrich / rules when they exist; skipped otherwise. Catches interface drift."""

    @classmethod
    def setUpClass(cls):
        try:
            from kiply import enrich, resolver, rules  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"collaborator missing: {type(exc).__name__}")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(os.path.join(self.tmp.name, "t.db"))
        self.addCleanup(self.conn.close)
        self.cfg = config.deep_merge(config.DEFAULTS, OP_CFG)
        patcher = mock.patch.object(calendar_ics, "calendar_events", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def segment(self, start, minutes, facets, label="VS Code · atlas", ctx="vscode|atlas", kind="active"):
        self.conn.execute("INSERT INTO segments(day, start_ts, end_ts, kind, app, label, ctx_key, facets, title, row_key) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (DAY, start, start + minutes * 60, kind, facets.get("app", "vscode"), label, ctx, json.dumps(facets),
                           facets.get("title"), f"k{start}"))

    def test_suggestions_over_the_real_resolver_and_enrich(self):
        facets = {"app": "vscode", "track": "foreground", "project": "atlas", "branch": BRANCH17,
                  "repo_path": "/home/u/projects/atlas"}
        self.segment(T, 20, facets)
        with mock.patch.object(enrich_hints, "_known", frozenset(KNOWN or ())):
            out = S.suggestions(self.conn, self.cfg, DAY, DAY, FakeOp(WP17), now=NOW, pr_lookup=lambda *a, **k: None)
        self.assertEqual(len(out), 1, out)
        s = out[0]
        self.assertEqual(s["clause"], {"app": "vscode", "project": "atlas", "branch": BRANCH17})
        self.assertEqual(s["seconds"], 1200)
        self.assertEqual(s["candidates"][0]["wp_id"], 4217)
        self.assertTrue(s["strong"])

    def test_clause_is_accepted_by_the_real_rules_matcher(self):
        from kiply import rules
        facets = {"app": "vscode", "track": "foreground", "project": "atlas", "branch": BRANCH17}
        clause = S.context_clause(facets)
        self.assertTrue(rules.clause_matches({**clause, "branch": BRANCH17}, facets))
        self.assertEqual(clause, {"app": "vscode", "project": "atlas"})

    def test_real_rule_warnings_are_unioned_by_string(self):
        from kiply import rules
        generic = rule(5, WP17, clauses=[{"app": "meeting", "meeting": {"op": "contains", "value": "Call"}}])
        ours = S.rule_conflict_warnings(self.conn, self.cfg, [generic], timeline=lambda *a: [], now=NOW)[5]
        self.assertEqual(set(ours), set(rules.rule_warnings(generic)))


class CommentPaddingTest(unittest.TestCase):
    """A trailing comment on a line that spells the product name must not keep the padding of the old, longer name
    (the rebrand left uneven gaps). Covers every source and test file of the enrichment area."""

    ROOT = Path(__file__).resolve().parents[1]
    PADDED = re.compile(r"(?i:kiply)[^#]*\S {3,}# ")

    def area_files(self):
        files = sorted((self.ROOT / "kiply" / "enrich").rglob("*.py"))
        files += [self.ROOT / "kiply" / name for name in ("suggest.py", "gitevidence.py", "github.py", "calendar_ics.py")]
        files += sorted((self.ROOT / "tests").glob("test_enrich_*.py"))
        files += [self.ROOT / "tests" / name for name in
                  ("test_suggest.py", "test_gitevidence.py", "test_github.py", "test_calendar_ics.py")]
        return files

    def test_no_comment_is_padded_to_the_old_name_width(self):
        files = self.area_files()
        self.assertTrue(files and all(f.is_file() for f in files), files)
        bad = [f"{f.relative_to(self.ROOT)}:{n}"
               for f in files for n, line in enumerate(f.read_text().splitlines(), 1) if self.PADDED.search(line)]
        self.assertEqual(bad, [])



ATLAS_PATH = "/home/u/projects/atlas"


class SuggestOnlyRuleTest(SuggestCase):
    """Action "suggest": the time a suggest-only rule wins stays unassigned and is offered as its suggestion (kind "rule")."""

    def suggest_rule(self, clauses=None, **kw):
        return rules.create_rule(self.conn, action="suggest", name=kw.pop("name", "APEX-17 export"),
                                 wp={"id": 4217, "key": "APEX-17", "subject": "Add CSV export to reports", "project_id": 100,
                                     "project_name": "Apex"},
                                 clauses=clauses or [rules.branch_clause(ATLAS_PATH, BRANCH17)], now=1.0, **kw)

    def rule_items(self, slices, op=None):
        return [x for x in self.run_s(slices, op) if x["kind"] == "rule"]

    def test_its_time_becomes_one_suggestion_with_the_exact_ranges_and_a_narrowed_clause(self):
        r = self.suggest_rule()
        slices = [branch_slice(0, 20), branch_slice(30, 10), sl(50, 20), branch_slice(80, 10, branch="task/apex-18")]
        out = self.run_s(slices, FakeOp(WP17))
        items = [x for x in out if x["kind"] == "rule"]
        self.assertEqual(len(items), 1, out)
        it = items[0]
        self.assertEqual((it["rule_id"], it["rule_name"], it["seconds"], it["track"], it["permanent"], it["strong"]),
                         (r["id"], "APEX-17 export", 1800, "foreground", False, False))
        self.assertEqual(it["ranges"], [{"start": T, "end": T + 1200, "track": "foreground"},
                                        {"start": T + 1800, "end": T + 2400, "track": "foreground"}])
        self.assertEqual(it["days"], {DAY: 1800})
        # the context AND the rule's clause: assigning it must not take the context's other branches
        self.assertEqual(it["clause"], {"app": "vscode", "project": "atlas", "repo_path": ATLAS_PATH, "branch": BRANCH17})
        cand = it["candidates"][0]
        self.assertEqual((len(it["candidates"]), cand["wp_id"], cand["score"]), (1, 4217, S.RULE_SCORE))
        self.assertIn('your suggest-only rule "APEX-17 export" names it', cand["reasons"])
        # that time is not offered a second time as a context of its own
        ctx = [x for x in out if x["kind"] == "context"]
        self.assertLessEqual(sum(x["seconds"] for x in ctx), 1800, ctx)
        self.assertEqual(out[0]["kind"], "rule", "the user's own rules come first")

    def test_a_clause_without_app_matches_in_every_app(self):
        self.suggest_rule()
        term = sl(0, 10, "terminal", cwd=ATLAS_PATH, repo_path=ATLAS_PATH, branch=BRANCH17)
        items = self.rule_items([branch_slice(20, 10), term])
        self.assertEqual(sorted((x["ctx_key"], x["seconds"]) for x in items),
                         [(f"terminal|cwd={ATLAS_PATH}", 600), ("vscode|atlas", 600)])

    def test_assigned_short_disabled_and_out_of_range_time_gives_no_rule_suggestion(self):
        r = self.suggest_rule()
        asg = assignment({"id": 4299, "key": "APEX-99", "subject": "x"}, source="manual", rule_id=None)
        self.assertEqual(self.rule_items([branch_slice(0, 20, asg=asg), branch_slice(30, 20, pushed=True)]), [])
        self.assertEqual(self.rule_items([branch_slice(0, 0.5)]), [], "under a minute")
        rules.update_rule(self.conn, r["id"], enabled=False, now=2.0)
        self.assertEqual(self.rule_items([branch_slice(0, 20)]), [])
        rules.update_rule(self.conn, r["id"], enabled=True, applies_from="2026-12-04", now=3.0)
        self.assertEqual(self.rule_items([branch_slice(0, 20)]), [], "the rule does not apply that day")

    def test_a_stronger_assign_rule_takes_the_time_first(self):
        self.suggest_rule()
        rules.create_rule(self.conn, action="assign", wp={"id": 4218, "key": "APEX-18", "subject": "s"}, priority=5,
                          clauses=[{"app": "vscode", "project": "atlas"}], now=4.0)
        self.assertEqual(self.rule_items([branch_slice(0, 20)]), [])


if __name__ == "__main__":
    unittest.main()
