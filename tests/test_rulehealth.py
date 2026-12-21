"""Rule health (kiply.rulehealth, SPEC 7.6): what each rule did over the last 30 days and what is wrong with it."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kiply import config, db, resolver, rulehealth, rules, timeutil  # noqa: E402

TODAY = "2026-12-03"
ATLAS = {"app": "vscode", "project": "atlas"}
HARBOR = {"app": "vscode", "project": "harbor"}


class FakeOp:
    def __init__(self, scope):
        self.scope = scope

    def scope_project_ids(self):
        return set(self.scope)


class HealthCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["KIPLY_CONFIG_DIR"] = str(Path(self.tmp.name) / "cfg")
        os.environ["KIPLY_DATA_DIR"] = str(Path(self.tmp.name) / "data")
        self.old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Madrid"
        time.tzset()
        self.addCleanup(self._restore_tz)
        self.conn = db.connect(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.conn.close)
        resolver.invalidate_caches()
        self.addCleanup(resolver.invalidate_caches)
        self.cfg = config.deep_merge(config.DEFAULTS, {"git": {"roots": [str(Path(self.tmp.name) / "repos")]}})
        self.t = 1000.0

    def _restore_tz(self):
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()

    def seg(self, s, e, facets, day=TODAY):
        ds = timeutil.day_bounds(day)[0]
        ctx = "%s|project=%s" % (facets["app"], facets.get("project", ""))
        self.conn.execute("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets,title) "
                          "VALUES(?,?,?,'active',?,?,?,?,NULL)", (day, ds + s, ds + e, facets["app"], ctx, ctx, json.dumps(facets)))

    def rule(self, clause, wid=4217, action="assign", **kw):
        self.t += 1
        if action != "ignore":
            kw.setdefault("wp", {"id": wid, "key": "APEX-%d" % (wid - 4200), "subject": "s", "project_id": 100,
                                 "project_name": "Apex"})
        return rules.create_rule(self.conn, action=action, clauses=clause if isinstance(clause, list) else [clause],
                                 now=self.t, **kw)

    def cache_wp(self, wid, project_id=100, closed=False, status="In progress"):
        self.conn.execute("INSERT OR REPLACE INTO wp_cache(id, wp_key, subject, status, project_id, data, fetched_at) "
                          "VALUES(?,?,?,?,?,?,?)", (wid, "APEX-%d" % (wid - 4200), "s", status, project_id,
                                                    json.dumps({"status_closed": closed}), time.time()))

    def health(self, **kw):
        kw.setdefault("today", TODAY)
        out = rulehealth.rule_health(self.conn, self.cfg, **kw)
        return out, {h["id"]: h for h in out["rules"]}

    def codes(self, entry):
        return {p["code"]: p["severity"] for p in entry["problems"]}


class RuleHealthTest(HealthCase):
    def test_a_rule_that_does_its_job_is_ok_with_its_numbers(self):
        self.seg(0, 600, ATLAS)
        r = self.rule(ATLAS)
        self.cache_wp(4217)
        out, by = self.health()
        h = by[r["id"]]
        self.assertEqual((h["status"], h["problems"]), ("ok", []))
        self.assertEqual((h["matched_s"], h["won_s"], h["decided_s"], h["taken_s"], h["pushed_s"]), (600, 600, 600, 0, 0))
        self.assertEqual((h["last_matched_day"], h["taken_by"], h["overlaps"]), (TODAY, [], []))
        self.assertEqual((out["from"], out["to"], out["days"]), ("2026-11-04", TODAY, 30))
        self.assertEqual(out["summary"], {"rules": 1, "attention": 0, "problems": {}})
        self.assertEqual(rulehealth.health_note(h), "ok")

    def test_never_matched_versus_no_match_in_the_window(self):
        self.seg(0, 600, ATLAS)
        typo = self.rule({"app": "vscode", "project": "atlsa"})
        self.cache_wp(4217)
        _out, by = self.health()
        self.assertEqual(self.codes(by[typo["id"]]), {"never_matched": "warn"})
        self.assertEqual(by[typo["id"]]["status"], "attention")
        # data older than the window: a rule that only matched back then "did not match in 30 days" (a note, not a warning)
        self.seg(0, 600, HARBOR, day="2026-10-20")
        old = self.rule(HARBOR)
        _out, by = self.health()
        self.assertEqual(self.codes(by[old["id"]]), {"no_match_30d": "info"})
        self.assertEqual(by[old["id"]]["status"], "info")
        self.assertEqual(self.codes(by[typo["id"]]), {"no_match_30d": "info"})  # its lifetime goes back before the window
        recent = self.rule({"app": "vscode", "project": "atlsa2"}, applies_from="2026-11-30")
        _out, by = self.health()
        self.assertEqual(self.codes(by[recent["id"]]), {"never_matched": "warn"})  # it exists only inside the window

    def test_a_rule_that_a_higher_ranked_rule_always_beats_is_shadowed_and_both_see_the_overlap(self):
        self.seg(0, 600, ATLAS)
        self.cache_wp(4217)
        self.cache_wp(4218)
        low = self.rule(ATLAS, name="low")
        high = self.rule(ATLAS, wid=4218, priority=5, name="high")
        out, by = self.health()
        lo, hi = by[low["id"]], by[high["id"]]
        self.assertEqual(self.codes(lo), {"shadowed": "warn"})
        self.assertIn("rule #%d (high)" % high["id"], lo["problems"][0]["text"])
        self.assertEqual((lo["matched_s"], lo["won_s"], lo["decided_s"], lo["taken_s"]), (600, 0, 0, 600))
        self.assertEqual(lo["taken_by"], [{"rule_id": high["id"], "seconds": 600}])
        self.assertEqual(lo["overlaps"], [{"rule_id": high["id"], "seconds": 600, "wins_s": 0}])
        self.assertEqual((hi["status"], hi["overlaps"]), ("ok", [{"rule_id": low["id"], "seconds": 600, "wins_s": 600}]))
        self.assertEqual(out["summary"], {"rules": 2, "attention": 1, "problems": {"shadowed": 1}})
        self.assertTrue(rulehealth.health_note(lo).startswith("needs attention: shadowed"))

    def test_a_rule_whose_time_is_all_taken_by_day_assignments_is_shadowed_by_them(self):
        self.seg(0, 600, ATLAS)
        self.seg(600, 900, HARBOR)
        self.cache_wp(4217)
        r = self.rule(ATLAS)
        partly = self.rule(HARBOR)
        ds = timeutil.day_bounds(TODAY)[0]
        rules.add_manual_assignments(self.conn, [{"start": ds, "end": ds + 600, "track": "any"}], "assign",
                                     {"id": 4299, "key": "APEX-99", "subject": "m"}, now=5000.0)
        rules.add_manual_assignments(self.conn, [{"start": ds + 600, "end": ds + 700, "track": "any"}], "ignore", None,
                                     now=5001.0)
        _out, by = self.health()
        self.assertEqual(self.codes(by[r["id"]]), {"shadowed": "warn"})
        self.assertEqual(by[r["id"]]["taken_by"], [{"rule_id": None, "seconds": 600}])
        self.assertIn("day or window assignments", by[r["id"]]["problems"][0]["text"])
        self.assertEqual((by[partly["id"]]["status"], by[partly["id"]]["decided_s"], by[partly["id"]]["taken_s"]), ("ok", 200, 100))

    def test_expired_disabled_and_invalid_rules(self):
        self.seg(0, 600, ATLAS)
        self.cache_wp(4217)
        gone = self.rule(ATLAS, applies_from="2026-11-01", applies_until="2026-11-30", name="old")
        off = self.rule({"app": "vscode", "project": "nothing"})
        rules.update_rule(self.conn, off["id"], enabled=False, now=9000.0)
        self.conn.execute("INSERT INTO rules(name,action,wp_id,clauses,created_at,updated_at) "
                          "VALUES('broken','assign',4217,'[{\"evil\":\"x\"}]',1,1)")
        bad_id = self.conn.execute("SELECT max(id) FROM rules").fetchone()[0]
        out, by = self.health()
        self.assertEqual((by[gone["id"]]["status"], self.codes(by[gone["id"]])), ("info", {"expired": "info"}))
        self.assertEqual((by[off["id"]]["status"], by[off["id"]]["problems"]), ("off", []))
        self.assertEqual(rulehealth.health_note(by[off["id"]]), "disabled")
        self.assertEqual(self.codes(by[bad_id])["invalid_clause"], "warn")
        self.assertEqual(by[bad_id]["status"], "attention")
        self.assertEqual(out["summary"]["attention"], 1)

    def test_work_package_problems_closed_unknown_and_out_of_scope(self):
        self.seg(0, 600, ATLAS)
        self.cfg = config.deep_merge(self.cfg, {"openproject": {"allowed_project_ids": [100]}})
        closed = self.rule(ATLAS, wid=4217, name="closed")
        unknown = self.rule(ATLAS, wid=4218, priority=-1, name="unknown")
        outside = self.rule(ATLAS, wid=4219, priority=-2, name="outside")
        ignore = self.rule(HARBOR, action="ignore")
        self.cache_wp(4217, closed=True, status="Closed")
        self.cache_wp(4219, project_id=300)
        _out, by = self.health(op=FakeOp({100, 101}))
        self.assertIn("wp_closed", self.codes(by[closed["id"]]))
        self.assertIn("(Closed)", next(p["text"] for p in by[closed["id"]]["problems"] if p["code"] == "wp_closed"))
        self.assertIn("wp_unknown", self.codes(by[unknown["id"]]))
        self.assertIn("wp_out_of_scope", self.codes(by[outside["id"]]))
        self.assertNotIn("wp_unknown", self.codes(by[ignore["id"]]))
        # without the scope set (no client) a project that is not a root cannot be judged: nothing is flagged
        _out, by = self.health()
        self.assertNotIn("wp_out_of_scope", self.codes(by[outside["id"]]))
        # a fresh read replaces the cache for the ids it was asked about; an id it did not return was not found
        fresh = {4219: {"id": 4219, "status": "New", "status_closed": False, "project": {"id": 101}}}
        _out, by = self.health(op=FakeOp({100, 101}), fresh_wps=fresh, fresh_ids=[4218, 4219])
        self.assertIn("not found in OpenProject", next(p["text"] for p in by[unknown["id"]]["problems"] if p["code"] == "wp_unknown"))
        self.assertNotIn("wp_out_of_scope", self.codes(by[outside["id"]]))
        self.assertEqual(rulehealth.rule_wp_ids(self.conn), ([4217, 4218, 4219], [4218]))

    def test_a_branch_link_kiply_cannot_watch_needs_attention(self):
        repos = Path(self.tmp.name) / "repos"
        (repos / "atlas" / ".git").mkdir(parents=True)
        (repos / "atlas" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        self.cache_wp(4217)
        branch = "task/apex-17-export"
        watched = self.rule(rules.branch_clause(str(repos / "atlas"), branch), until_branch={"repo_path": str(repos / "atlas"), "branch": branch})
        lost = self.rule(rules.branch_clause("/home/u/elsewhere/harbor", branch), until_branch={"repo_path": "/home/u/elsewhere/harbor", "branch": branch})
        _out, by = self.health()
        self.assertNotIn("branch_unwatched", self.codes(by[watched["id"]]))
        self.assertEqual(self.codes(by[lost["id"]]).get("branch_unwatched"), "warn")
        ts = timeutil.day_bounds("2026-12-01")[0] + 3600
        rules.end_branch_rule(self.conn, watched["id"], reason="merged", ts=ts)
        _out, by = self.health()
        self.assertEqual(self.codes(by[watched["id"]]), {"expired": "info"})
        self.assertIn("was merged", by[watched["id"]]["problems"][0]["text"])

    def test_a_suggest_rule_is_judged_on_what_it_decides(self):
        self.seg(0, 600, ATLAS)
        self.cache_wp(4217)
        s = self.rule(ATLAS, action="suggest")
        _out, by = self.health()
        self.assertEqual((by[s["id"]]["status"], by[s["id"]]["won_s"], by[s["id"]]["decided_s"]), ("ok", 600, 600))

    def test_one_pass_over_the_cached_days_whatever_the_number_of_rules(self):
        self.seg(0, 600, ATLAS)
        self.cache_wp(4217)
        for i in range(12):
            self.rule({"app": "vscode", "project": "p%d" % i})
        real = resolver._final  # noqa: SLF001
        with mock.patch.object(resolver, "_final", side_effect=real) as final, \
                mock.patch.object(resolver, "_build_base", wraps=resolver._build_base) as base:  # noqa: SLF001
            self.health()
        self.assertEqual(final.call_count, rulehealth.WINDOW_DAYS)  # one read per day, not per rule
        self.assertLessEqual(base.call_count, rulehealth.WINDOW_DAYS)
        with mock.patch.object(resolver, "_build_base", wraps=resolver._build_base) as base:  # noqa: SLF001
            self.health()
        self.assertEqual(base.call_count, 0, "the second time every day comes from the resolver's cache")


if __name__ == "__main__":
    unittest.main()
