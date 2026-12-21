"""``pushplan`` against the REAL ``kiply.resolver`` / ``rules`` (not the fake resolver of the other test files).

These tests pin the interface pushplan relies on: ``resolver.assigned_intervals(conn, cfg, day_from, day_to)`` (day
strings, ``AssignedInterval`` objects, pushed time already excluded) and ``resolver.days_summary``.  They are skipped
when those modules are absent."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pushplan_support import ACT_MEET, Env, MON, TUE, WED, WP_A, at, no_summary  # noqa: E402
from kiply import pushplan  # noqa: E402

try:
    from kiply import resolver, rules
except ImportError:  # pragma: no cover
    resolver = rules = None


@unittest.skipIf(resolver is None or rules is None, "kiply.resolver / kiply.rules are not available")
class RealResolverIntegrationTests(Env):
    def setUp(self):
        super().setUp()
        resolver.invalidate_caches()
        self.addCleanup(resolver.invalidate_caches)
        self.tick = 1000.0

    # ------------------------------------------------------------------ data
    def seg(self, day, hour, minute, minutes, ctx="vscode|project=atlas", app="vscode", facets=None, label="VS Code · atlas"):
        start = at(day, hour, minute)
        facets = facets if facets is not None else {"app": "vscode", "project": "atlas"}
        self.conn.execute(
            "INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets,title) VALUES(?,?,?,?,?,?,?,?,?)",
            (day, start, start + minutes * 60, "active", app, label, ctx, json.dumps(facets), None))
        return start, start + minutes * 60

    def assign(self, span, wp_id=WP_A, **kw):
        self.tick += 1
        rules.add_manual_assignments(
            self.conn, [{"start": span[0], "end": span[1], "track": "any"}], "assign",
            {"id": wp_id, "key": "APEX-17", "subject": "Add CSV export to reports"}, now=self.tick, **kw)

    def real_preview(self, a=MON, b=MON, **kw):
        kw.setdefault("clock", self.clock)
        return pushplan.build_plan(self.conn, self.cfg, self.op, a, b, store=self.store, **kw)

    def real_execute(self, plan, **edits):
        return pushplan.execute_plan(self.conn, self.cfg, self.op, plan["plan_id"], self.request(plan, **edits),
                                     store=self.store, clock=self.clock)

    # ------------------------------------------------------------------ tests
    def test_empty_database(self):
        plan = self.real_preview(MON, WED)
        self.assertEqual(plan["entries"], [])
        self.assertEqual(plan["unassigned"], {"seconds": 0, "by_day": {}})

    def test_the_real_resolver_returns_what_pushplan_reads(self):
        self.assign(self.seg(MON, 9, 0, 127))
        ivs = resolver.assigned_intervals(self.conn, self.cfg, MON, WED)
        self.assertEqual(len(ivs), 1)
        iv = ivs[0]
        for attr in ("day", "start_ts", "end_ts", "wp_id", "track", "label", "activity_id", "comment", "facets",
                     "wp_key", "wp_subject"):
            self.assertTrue(hasattr(iv, attr), attr)
        self.assertEqual((iv.day, iv.wp_id, iv.track), (MON, WP_A, "foreground"))
        self.assertAlmostEqual(iv.end_ts - iv.start_ts, 127 * 60, places=2)
        rows = resolver.days_summary(self.conn, self.cfg, MON, WED)
        self.assertEqual([r["date"] for r in rows], [MON, TUE, WED])
        for key in ("unassigned_s", "dismissed", "assigned_s", "pushed_s"):
            self.assertIn(key, rows[0])

    def test_manual_assignment_to_push_to_remainder(self):
        self.assign(self.seg(MON, 9, 0, 127))
        plan = self.real_preview(comment_detail="contexts")
        self.assertEqual(len(plan["entries"]), 1)
        e = plan["entries"][0]
        self.assertEqual((e["minutes"], e["wp"]["id"], e["comment"], e["comment_origin"]), (120, WP_A, "VS Code: atlas", "generated"))
        self.assertEqual(e["sources"][0]["label"], "VS Code · atlas")
        res = self.real_execute(plan)
        self.assertEqual(res["created"], 1)
        self.assertEqual(self.fake.posts[0]["comment"]["raw"], "VS Code: atlas")
        # the real resolver now treats the pushed seconds as pushed: only the 7 minute remainder is offered
        left = resolver.assigned_intervals(self.conn, self.cfg, MON, MON)
        self.assertEqual(len(left), 1)
        self.assertAlmostEqual(left[0].end_ts - left[0].start_ts, 7 * 60, places=2)
        self.assertAlmostEqual(left[0].start_ts, at(MON, 11), places=2)
        again = self.real_preview()
        self.assertEqual(again["entries"], [])
        self.assertEqual(again["unplanned"]["small_s"], 420)
        summary = {r["date"]: r for r in resolver.days_summary(self.conn, self.cfg, MON, MON)}
        self.assertAlmostEqual(summary[MON]["pushed_s"], 7200, places=2)

    def test_activity_and_comment_of_a_manual_assignment_are_used(self):
        self.assign(self.seg(MON, 9, 0, 60), activity_id=ACT_MEET, comment="Weekly team meeting")
        e = self.real_preview()["entries"][0]
        self.assertEqual((e["activity"]["id"], e["comment"], e["comment_origin"]), (ACT_MEET, "Weekly team meeting", "rule"))
        plan = self.real_preview()
        self.real_execute(plan)
        body = self.fake.posts[0]
        self.assertEqual(body["comment"]["raw"], "Weekly team meeting")
        self.assertTrue(body["_links"]["activity"]["href"].endswith(f"/{ACT_MEET}"))

    def test_a_refused_push_gives_the_time_back_to_the_real_resolver(self):
        self.assign(self.seg(MON, 9, 0, 127))
        plan = self.real_preview()
        self.fake.inject("status", method="POST", path=r"/time_entries$", times=1, code=422)
        self.assertEqual(self.real_execute(plan)["failed"], 1)
        ivs = resolver.assigned_intervals(self.conn, self.cfg, MON, MON)
        self.assertAlmostEqual(sum(i.end_ts - i.start_ts for i in ivs), 127 * 60, places=2)

    def test_an_unknown_push_keeps_the_time_consumed_in_the_real_resolver(self):
        self.assign(self.seg(MON, 9, 0, 120))
        plan = self.real_preview()
        self.fake.inject("status", method="POST", path=r"/time_entries$", times=1, code=503)
        self.assertEqual(self.real_execute(plan)["unknown"], 1)
        self.assertEqual(resolver.assigned_intervals(self.conn, self.cfg, MON, MON), [])
        self.assertEqual(self.real_preview()["entries"], [])

    def test_dismissed_days_are_reported_not_planned(self):
        self.assign(self.seg(MON, 9, 0, 127))
        resolver.set_day_dismissed(self.conn, MON, True)
        plan = self.real_preview()
        self.assertEqual(plan["entries"], [])
        self.assertAlmostEqual(plan["unplanned"]["dismissed_s"], 127 * 60, delta=1)

    def test_unassigned_time_is_reported_from_the_real_summary(self):
        self.seg(TUE, 9, 0, 45, ctx="vscode|project=harbor", facets={"app": "vscode", "project": "harbor"},
                 label="VS Code · harbor")
        plan = self.real_preview(MON, TUE)
        self.assertEqual(plan["entries"], [])
        self.assertAlmostEqual(plan["unassigned"]["by_day"][TUE], 45 * 60, delta=1)
        self.assertAlmostEqual(plan["unassigned"]["seconds"], 45 * 60, delta=1)

    def test_two_work_packages_one_day_rounding_with_the_real_timeline(self):
        self.assign(self.seg(MON, 8, 0, 200), wp_id=WP_A)
        self.assign(self.seg(MON, 12, 0, 150, ctx="vscode|project=harbor", facets={"app": "vscode", "project": "harbor"},
                             label="VS Code · harbor"), wp_id=4218)
        self.assign(self.seg(MON, 15, 0, 118, ctx="chrome|domain=github.com", app="chrome",
                             facets={"app": "chrome", "domain": "github.com"}, label="Chrome · github.com"),
                    wp_id=2003)
        plan = self.real_preview(days_summary=no_summary)
        self.assertEqual(plan["days"][0]["tracked_minutes"], 468)
        self.assertEqual(sum(e["minutes"] for e in plan["entries"]), 465)
        res = self.real_execute(plan)
        self.assertEqual(res["created"], 3)
        self.assertEqual(self.op.logged_minutes_by_day(MON, MON)[MON], 465)


if __name__ == "__main__":
    unittest.main()
