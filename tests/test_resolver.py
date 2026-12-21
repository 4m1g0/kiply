"""Tests for kiply.resolver: the exclusive timeline (SPEC 5.4), assignment precedence, totals and the views."""

import json
import os
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kiply import config, db, resolver, rules, timeutil  # noqa: E402

DAY = "2026-12-03"  # a Thursday
DAY2 = "2026-12-04"


def op(o, v):
    return {"op": o, "value": v}


# facets per test context ("track" is added by the resolver, like the collector does)
CTX = {
    "vscode|project=atlas": ("vscode", {"app": "vscode", "project": "atlas"}, "VS Code · atlas"),
    "vscode|project=harbor": ("vscode", {"app": "vscode", "project": "harbor"}, "VS Code · harbor"),
    "vscode|project=(none)": ("vscode", {"app": "vscode", "project": "(none)"}, "VS Code · (none)"),
    "chrome|domain=github.com": ("chrome", {"app": "chrome", "domain": "github.com"}, "Chrome · github.com"),
    "chrome|unmatched": ("chrome", {"app": "chrome"}, "Chrome (unmatched)"),
    "terminal|cwd=/x": ("terminal", {"app": "terminal", "cwd": "/x"}, "Terminal · /x"),
    "teams|chat=Ana": ("teams", {"app": "teams", "section": "chat", "chat": "Ana"}, "Teams · Ana"),
    "idle": ("idle", {"app": "idle"}, "Idle"),
    "locked": ("locked", {"app": "locked"}, "Locked"),
    "kiply": ("private", {"app": "private"}, "Kiply (not counted)"),
    "ide|project=atlas": ("ide", {"app": "ide", "project": "atlas"}, "PyCharm \u00b7 atlas"),
    "thunderbird|section=mail": ("thunderbird", {"app": "thunderbird", "section": "mail"}, "Thunderbird \u00b7 Mail"),
}


class FakeEnrich:
    """Stands in for kiply.enrich (written concurrently): same documented contract, tiny implementation."""

    @staticmethod
    def context_clause(facets):
        app = facets.get("app")
        if app == "vscode":
            return {"app": "vscode", "project": facets.get("project", "(none)")}
        if app in ("chrome", "firefox"):
            return {"app": app, "domain": facets["domain"]} if facets.get("domain") else {"app": app}
        if app == "meeting":
            return {"app": "meeting", "meeting_app": facets.get("meeting_app"), "meeting": facets.get("meeting")}
        if app == "terminal":
            return {"app": "terminal", "cwd": facets.get("cwd", "(unknown)")}
        if app == "teams":
            return {"app": "teams", "chat": facets["chat"]} if facets.get("chat") else {"app": "teams"}
        return {"app": app}

    @staticmethod
    def detail_nodes(facets):
        ctx = FakeEnrich.context_clause(facets)
        out = []
        if facets.get("app") == "vscode" and facets.get("branch"):
            out.append({"id": "branch=" + facets["branch"], "label": facets["branch"],
                        "clause": dict(ctx, branch=facets["branch"])})
        url = facets.get("url")
        if facets.get("app") == "chrome" and url:
            parts = url.split("://", 1)[-1].split("/")
            if len(parts) >= 3:
                repo = "/".join(parts[:3])
                out.append({"id": "repo=" + repo, "label": "/".join(parts[1:3]),
                            "clause": dict(ctx, url=op("prefix", repo))})
            if len(parts) >= 5:
                pull = "/".join(parts[:5])
                out.append({"id": "pull=" + pull, "label": "/".join(parts[3:5]),
                            "clause": dict(ctx, url=op("prefix", pull))})
        return out


class Case(unittest.TestCase):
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
        self.cfg = config.deep_merge(config.DEFAULTS, {})
        self.day = DAY
        self.ds, self.de = timeutil.day_bounds(DAY)
        self.t = 1000.0

    def _restore_tz(self):
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()

    def tick(self):
        self.t += 1.0
        return self.t

    def set_cfg(self, **meetings):
        self.cfg = config.deep_merge(config.DEFAULTS, {"meetings": meetings})

    # ------------------------------------------------------------------ data builders (offsets in seconds from midnight)
    def seg(self, s, e, ctx="vscode|project=atlas", kind=None, title=None, facets=None, day=None, absolute=False,
            base=None):
        app, f, label = CTX[ctx]
        f = dict(facets) if facets is not None else dict(f)
        if kind is None:
            kind = ctx if ctx in ("idle", "locked") else "active"
        ds = base if base is not None else self.ds
        start, end = (s, e) if absolute else (ds + s, ds + e)
        cur = self.conn.execute(
            "INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets,title) VALUES(?,?,?,?,?,?,?,?,?)",
            (day or timeutil.local_day(start), start, end, kind, app, label, ctx, json.dumps(f), title))
        return cur.lastrowid

    def meeting(self, s, e, title="Weekly", app="teams", evidence=("title",), manual=False, base=None):
        ds = base if base is not None else self.ds
        facets = {"app": "meeting", "track": "meeting", "meeting_app": "manual" if manual else app, "meeting": title}
        ctx = "meeting|%s|%s" % ("manual" if manual else app, title)
        cur = self.conn.execute(
            "INSERT INTO meetings(day,start_ts,end_ts,app,title,label,ctx_key,facets,evidence,closed)"
            " VALUES(?,?,?,?,?,?,?,?,?,1)",
            (self.day, ds + s, ds + e, "manual" if manual else app, title, "Meeting · " + title, ctx,
             json.dumps(facets), json.dumps(["manual"] if manual else list(evidence))))
        return cur.lastrowid

    def manual(self, s, e, wid=None, action="assign", track="any", created=None, base=None):
        ds = base if base is not None else self.ds
        wp = {"id": wid, "key": "K-%s" % wid, "subject": "manual %s" % wid} if action == "assign" else None
        return rules.add_manual_assignments(self.conn, [{"start": ds + s, "end": ds + e, "track": track}], action, wp,
                                            now=created if created is not None else self.tick())[0]

    def push(self, intervals, wid=40, status="created", subject="ledger subject", base=None, track="foreground"):
        ds = base if base is not None else self.ds
        cur = self.conn.execute(
            "INSERT INTO pushes(batch_id,created_at,spent_on,wp_id,wp_key,wp_subject,project_id,hours,seconds,status,"
            "activity_id,comment) VALUES('b',1,?,?,?,?,?,1,3600,?,?,?)",
            (self.day, wid, "K-%d" % wid, subject, 5, status, 7, "ledger comment"))
        pid = cur.lastrowid
        for s, e in intervals:
            self.conn.execute("INSERT INTO pushed_intervals(push_id,start_ts,end_ts,track) VALUES(?,?,?,?)",
                              (pid, ds + s, ds + e, track))
        return pid

    def rule(self, clause, wid=10, action="assign", **kw):
        if action == "assign":
            kw.setdefault("wp", {"id": wid, "key": "K-%d" % wid, "subject": "rule %d" % wid, "project_id": 3,
                                 "project_name": "Proj"})
        clauses = clause if isinstance(clause, list) else [clause]
        return rules.create_rule(self.conn, action=action, clauses=clauses, now=self.tick(), **kw)

    # ------------------------------------------------------------------ views
    def slices(self, day=None):
        return resolver.timeline_slices(self.conn, self.cfg, day or self.day)

    def rel(self, slices):
        return [(round(s["start"] - self.ds, 3), round(s["end"] - self.ds, 3)) for s in slices]

    def day_doc(self, day=None):
        return resolver.build_day(self.conn, self.cfg, day or self.day, enrich=FakeEnrich)

    def outcome(self, s):
        a = s["assignment"]
        return None if a is None else (a["source"], a["action"], a["wp_id"])


# --------------------------------------------------------------------------- step 1-3: selection, clipping, cutting


class TimelineSelectionTest(Case):
    def test_selects_by_time_overlap_and_ignores_the_day_column(self):
        self.seg(100, 200, day="1999-01-01")  # wrong day column: still this day by time
        self.seg(300, 400, day=DAY)
        sl = self.slices()
        self.assertEqual(self.rel(sl), [(100, 200), (300, 400)])

    def test_rows_crossing_midnight_are_clipped_into_both_days(self):
        self.seg(-3600, 1800)  # starts an hour before midnight
        d1, d2 = self.slices(), self.slices(timeutil.add_days(DAY, -1))
        self.assertEqual(self.rel(d1), [(0, 1800)])
        prev_ds, prev_de = timeutil.day_bounds(timeutil.add_days(DAY, -1))
        self.assertEqual([(s["start"], s["end"]) for s in d2], [(prev_de - 3600, prev_de)])
        self.assertEqual(d2[0]["seconds"], 3600)
        self.assertEqual(d1[0]["seconds"], 1800)
        rng = resolver.timeline_slices_range(self.conn, self.cfg, timeutil.add_days(DAY, -1), DAY)
        self.assertEqual([s["day"] for s in rng], [timeutil.add_days(DAY, -1), DAY])
        self.assertEqual(sum(s["seconds"] for s in rng), 5400)

    def test_rows_entirely_outside_are_ignored(self):
        self.seg(-7200, -3600)
        self.seg(86400, 90000)
        self.assertEqual(self.slices(), [])

    def test_later_start_wins_on_overlapping_segments(self):
        a = self.seg(0, 1000, "vscode|project=atlas")
        b = self.seg(400, 600, "vscode|project=harbor")
        self.assertLess(a, b)
        sl = self.slices()
        self.assertEqual(self.rel(sl), [(0, 400), (400, 600), (600, 1000)])
        self.assertEqual([s["ctx_key"] for s in sl], ["vscode|project=atlas", "vscode|project=harbor",
                                                      "vscode|project=atlas"])
        c = self.seg(400, 500, "chrome|domain=github.com")  # same start as b but higher id
        sl = self.slices()
        self.assertEqual(self.rel(sl), [(0, 400), (400, 500), (500, 600), (600, 1000)])
        self.assertEqual(sl[1]["ctx_key"], "chrome|domain=github.com")
        self.assertGreater(c, b)

    def test_cut_at_manual_and_pushed_boundaries_and_build_day_merges_invisible_cuts(self):
        self.seg(0, 1000)
        self.manual(300, 500, wid=5, track="meeting")  # a meeting-track range does not apply to foreground time
        self.push([(700, 800)], wid=6, status="failed")  # failed pushes are not consumed time
        sl = self.slices()
        self.assertEqual(self.rel(sl), [(0, 300), (300, 500), (500, 1000)])  # cut at the manual boundaries
        self.assertTrue(all(s["assignment"] is None for s in sl))
        merged = self.day_doc()["slices"]
        self.assertEqual([(round(s["start"] - self.ds), round(s["end"] - self.ds)) for s in merged], [(0, 1000)])
        self.assertEqual(merged[0]["seconds"], 1000)

    def test_quantised_to_milliseconds_and_sub_millisecond_rows_dropped(self):
        self.seg(10.0001, 10.0004)         # both quantise to 10.000: dropped
        self.seg(20.0004, 20.0006)         # 20.000 -> 20.001: one millisecond
        self.seg(30.0004, 31.0006)         # 30.000 -> 31.001
        sl = self.slices()
        self.assertEqual([s["seconds"] for s in sl], [0.001, 1.001])
        for s in sl:
            self.assertEqual(s["start"], round(s["start"], 3))
            self.assertEqual(s["end"], round(s["end"], 3))

    def test_zero_length_rows_make_no_slice(self):
        self.seg(50, 50)
        self.meeting(60, 60)
        self.assertEqual(self.slices(), [])

    def test_dst_days_have_23_and_25_hours(self):
        for day, hours in (("2026-03-29", 23), ("2026-10-25", 25), ("2026-12-03", 24)):
            ds, de = timeutil.day_bounds(day)
            self.assertEqual(de - ds, hours * 3600)
            self.seg(ds - 100, de + 100, absolute=True)
            doc = resolver.build_day(self.conn, self.cfg, day, enrich=FakeEnrich)
            self.assertEqual(doc["totals"]["tracked_s"], hours * 3600, day)
            self.assertEqual(len(doc["slices"]), 1)
            self.assertEqual((doc["slices"][0]["start"], doc["slices"][0]["end"]), (ds, de))
            self.assertEqual(doc["first_ts"], ds)
            self.assertEqual(doc["last_ts"], de)
        # rows crossing the DST midnight are split between the 24h and 23h days without loss
        self.conn.execute("DELETE FROM segments")
        ds, de = timeutil.day_bounds("2026-03-29")
        pds, pde = timeutil.day_bounds("2026-03-28")
        self.seg(pde - 600, ds + 600, "chrome|domain=github.com", absolute=True)
        a = resolver.timeline_slices(self.conn, self.cfg, "2026-03-28")
        b = resolver.timeline_slices(self.conn, self.cfg, "2026-03-29")
        chrome = lambda sl: sum(s["seconds"] for s in sl if s["ctx_key"] == "chrome|domain=github.com")  # noqa: E731
        self.assertEqual((chrome(a), chrome(b)), (600, 600))

    def test_no_data_is_an_empty_but_complete_document(self):
        doc = self.day_doc()
        self.assertEqual(doc["slices"], [])
        self.assertIsNone(doc["first_ts"])
        self.assertEqual(doc["totals"], {k: 0 for k in doc["totals"]})
        self.assertEqual(doc["quality"], {"gaps": [], "chrome_without_site_s": 0})
        with self.assertRaises(ValueError):
            resolver.timeline_slices(self.conn, self.cfg, "2026-13-45")


# --------------------------------------------------------------------------- step 4: precedence


class PrecedenceTest(Case):
    def kinds(self, sl):
        """(start, end, track, kind) with adjacent equal pieces coalesced (timeline_slices is cut at every boundary)."""
        out = []
        for s in sl:
            item = [round(s["start"] - self.ds), round(s["end"] - self.ds), s["track"], s["kind"]]
            if out and out[-1][1] == item[0] and out[-1][2:] == item[2:]:
                out[-1][1] = item[1]
            else:
                out.append(item)
        return [tuple(i) for i in out]

    def test_gaps_produce_no_slice(self):
        self.seg(0, 100)
        self.seg(300, 400)
        self.assertEqual(self.rel(self.slices()), [(0, 100), (300, 400)])

    def test_locked_wins_over_a_meeting_unless_count_while_locked(self):
        self.seg(0, 1000, "locked")
        self.meeting(200, 800)
        self.assertEqual(self.kinds(self.slices()), [(0, 1000, "foreground", "locked")])
        self.set_cfg(count_while_locked=True)
        self.assertEqual(self.kinds(self.slices()), [(0, 200, "foreground", "locked"), (200, 800, "meeting", "active"),
                                                     (800, 1000, "foreground", "locked")])

    def test_a_manual_block_counts_over_locked_time_but_a_detected_meeting_does_not(self):
        self.seg(0, 1000, "locked")
        self.meeting(200, 800, manual=True)
        self.meeting(900, 1000, title="Detected")
        self.assertEqual(self.kinds(self.slices()), [(0, 200, "foreground", "locked"), (200, 800, "meeting", "active"),
                                                     (800, 1000, "foreground", "locked")])
        self.set_cfg(count_while_locked=True)  # then a detected meeting counts as well
        self.assertEqual(self.kinds(self.slices())[-1], (900, 1000, "meeting", "active"))

    def test_locked_can_be_made_to_win_over_a_manual_block_with_one_switch(self):
        self.seg(0, 1000, "locked")
        self.meeting(200, 800, manual=True)
        old = resolver.MANUAL_BLOCKS_OVERRIDE_LOCKED
        resolver.MANUAL_BLOCKS_OVERRIDE_LOCKED = False
        self.addCleanup(setattr, resolver, "MANUAL_BLOCKS_OVERRIDE_LOCKED", old)
        self.assertEqual(self.kinds(self.slices()), [(0, 1000, "foreground", "locked")])
        self.set_cfg(count_while_locked=True)
        self.assertEqual(self.kinds(self.slices())[1], (200, 800, "meeting", "active"))

    def test_meeting_slices_exist_without_any_segment(self):
        self.meeting(500, 700)
        sl = self.slices()
        self.assertEqual(self.kinds(sl), [(500, 700, "meeting", "active")])
        self.assertEqual((sl[0]["app"], sl[0]["label"], sl[0]["ctx_key"], sl[0]["title"]),
                         ("meeting", "Meeting · Weekly", "meeting|teams|Weekly", "Weekly"))
        self.assertEqual(sl[0]["facets"]["track"], "meeting")

    def test_manual_blocks_override_idle_and_gaps(self):
        self.seg(0, 500, "idle")
        self.seg(900, 1000)
        self.meeting(200, 950, title="Customer visit", manual=True)
        self.assertEqual(self.kinds(self.slices()), [(0, 200, "foreground", "idle"), (200, 950, "meeting", "active"),
                                                     (950, 1000, "foreground", "active")])

    def test_detected_meeting_overrides_active_and_idle_when_enabled(self):
        self.seg(0, 300)
        self.seg(300, 600, "idle")
        self.meeting(100, 500)
        self.assertEqual(self.kinds(self.slices()), [(0, 100, "foreground", "active"), (100, 500, "meeting", "active"),
                                                     (500, 600, "foreground", "idle")])
        t = self.day_doc()["totals"]
        self.assertEqual((t["tracked_s"], t["active_s"], t["idle_s"], t["meeting_s"]), (600, 500, 100, 400))

    def test_detected_meeting_is_informational_when_overriding_is_off(self):
        self.set_cfg(meeting_overrides_foreground=False)
        self.seg(0, 300)
        self.seg(300, 600, "idle")
        m = self.meeting(100, 500)
        self.meeting(700, 800, title="In a gap")  # nothing else is recorded here
        self.assertEqual(self.kinds(self.slices()), [(0, 300, "foreground", "active"), (300, 600, "foreground", "idle")])
        doc = self.day_doc()
        self.assertEqual(doc["totals"]["meeting_s"], 0)
        by_id = {x["id"]: x for x in doc["meetings"]}
        self.assertTrue(by_id[m]["informational"])
        self.assertIsNone(by_id[m]["assignment"])
        self.assertEqual(by_id[m]["seconds"], 400)

    def test_manual_blocks_still_apply_when_overriding_is_off(self):
        self.set_cfg(meeting_overrides_foreground=False)
        self.seg(0, 600)
        m = self.meeting(100, 300, title="Block", manual=True)
        self.assertEqual(self.kinds(self.slices()), [(0, 100, "foreground", "active"), (100, 300, "meeting", "active"),
                                                     (300, 600, "foreground", "active")])
        doc = self.day_doc()
        self.assertFalse(doc["meetings"][0]["informational"])
        self.assertEqual(doc["meetings"][0]["id"], m)

    def test_a_manual_block_is_never_cut_by_a_detected_meeting_whatever_the_override_flag(self):
        self.seg(0, 1000)
        self.meeting(100, 700, title="Offsite", manual=True)
        self.meeting(300, 400, title="Weekly")             # detected, starts inside the block
        self.meeting(100, 200, title="Same start")         # detected, starts with the block (higher id)
        self.meeting(650, 800, title="Runs past")          # detected, starts inside and ends after the block
        self.manual(100, 700, wid=5, track="meeting")
        for overrides in (True, False):
            with self.subTest(overrides=overrides):
                self.set_cfg(meeting_overrides_foreground=overrides)
                inside = [s for s in self.slices() if 100 <= s["start"] - self.ds < 700]
                self.assertEqual({s["title"] for s in inside}, {"Offsite"})
                self.assertEqual({(s["track"], s["assignment"]["wp_id"]) for s in inside}, {("meeting", 5)})
                self.assertEqual(self.day_doc()["totals"]["assigned_s"], 600)

    def test_overlapping_meetings_later_start_wins(self):
        a = self.meeting(0, 600, title="A")
        b = self.meeting(200, 400, title="B")
        sl = self.slices()
        self.assertEqual([(s["title"], int(s["seconds"])) for s in sl], [("A", 200), ("B", 200), ("A", 200)])
        self.assertEqual(self.day_doc()["totals"]["meeting_s"], 600)
        self.assertEqual({m["id"] for m in self.day_doc()["meetings"]}, {a, b})

    def test_idle_and_locked_are_never_billable_or_assignable(self):
        self.seg(0, 100, "idle")
        self.seg(100, 200, "locked")
        self.rule({"app": "idle"})
        self.rule({"app": "locked"})
        self.manual(0, 200, wid=9)
        self.push([(0, 200)])
        for s in self.slices():
            self.assertIsNone(s["assignment"])
            self.assertFalse(s["billable"])
            self.assertFalse(s["pushed"])
        t = self.day_doc()["totals"]
        self.assertEqual((t["idle_s"], t["locked_s"], t["active_s"], t["billable_s"], t["assigned_s"]), (100, 100, 0, 0, 0))


class NestedInMeetingTest(Case):
    """SPEC 5.4: the meeting is the unit of assignment. What was in front during it is NESTED in it (shown, never assignable on its
    own), so no second can be assigned or pushed twice whatever rules, manual ranges and pushes say."""

    def build(self):
        self.seg(0, 3600)                                        # VS Code all along...
        self.seg(1800, 2400, "chrome|domain=github.com")         # ... GitHub for ten minutes
        self.seg(3300, 3400, "idle")
        self.seg(2450, 2500, "kiply")                            # Kiply's own screen is never anything
        self.meeting(600, 3000, title="Sprint review")
        self.rule({"app": "vscode", "project": "atlas"}, wid=10)
        self.rule({"app": "chrome", "domain": "github.com"}, wid=11)
        self.rule({"app": "meeting", "meeting_app": "teams", "meeting": "Sprint review"}, wid=20)
        self.manual(1000, 1200, wid=30, track="foreground")      # a range assigned "foreground only": not the meeting's time
        self.manual(2500, 2600, wid=40)                          # any track: the meeting's time is the meeting's
        self.push([(2700, 2800)], wid=50, track="meeting")

    def test_the_foreground_is_nested_in_the_meeting_and_assigned_once(self):
        self.build()
        sl = self.slices()
        inside = [s for s in sl if 600 <= s["start"] - self.ds < 3000]
        self.assertEqual({s["track"] for s in inside}, {"meeting"}, "the meeting owns all of its time")
        nested = sorted({(s["nested"]["ctx_key"], s["nested"]["app"]) for s in inside if "nested" in s})
        self.assertEqual(nested, [("chrome|domain=github.com", "chrome"), ("vscode|project=atlas", "vscode")])
        self.assertTrue(all("nested" not in s for s in sl if s["track"] == "foreground"))
        self.assertEqual({s["assignment"]["wp_id"] for s in inside}, {20, 40, 50}, "only the meeting's outcomes inside it")
        # every consumer counts each second at most once, and they agree with each other
        doc = self.day_doc()
        t = doc["totals"]
        self.assertEqual((t["tracked_s"], t["assigned_s"], t["idle_s"], t["meeting_s"]), (3600, 3500, 100, 2400))
        ivs = resolver.assigned_intervals(self.conn, self.cfg, DAY, DAY)
        spans = sorted((i.start_ts, i.end_ts) for i in ivs)
        self.assertTrue(all(a[1] <= b[0] + 1e-6 for a, b in zip(spans, spans[1:])), "assigned intervals overlap")
        self.assertAlmostEqual(sum(i.seconds for i in ivs), t["assigned_s"] - 100, places=3)   # minus what was pushed
        by_wp = {w["wp_id"]: w["seconds"] for w in doc["by_wp"]}
        self.assertEqual(by_wp, {10: 1100, 20: 2200, 40: 100, 50: 100})
        tree = resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich)
        groups = {g["app"]: g for g in tree["groups"]}
        self.assertAlmostEqual(sum(g["assigned_s"] for g in tree["groups"]), t["assigned_s"], places=3)
        self.assertAlmostEqual(sum(g["seconds"] for g in tree["groups"]), t["billable_s"] + t["ignored_s"], places=3)
        self.assertEqual(groups["vscode"]["seconds"], 1100, "VS Code outside the meeting only")
        self.assertNotIn("chrome", groups, "GitHub was only ever in front during the meeting")
        (mnode,) = groups["meeting"]["nodes"]
        kids = {c["ctx_key"]: c for c in mnode["children"]}
        self.assertEqual(set(kids), {"vscode|project=atlas", "chrome|domain=github.com"})
        for c in kids.values():
            self.assertEqual((c["level"], c["nested"], c["assignable"], c["clause"], c["track"]),
                             ("nested", True, False, None, "foreground"))
        self.assertEqual((kids["vscode|project=atlas"]["seconds"], kids["chrome|domain=github.com"]["seconds"]), (1750, 600))
        self.assertEqual(kids["chrome|domain=github.com"]["assignment"]["wp_id"], 20, "nested time goes where the meeting goes")
        self.assertLessEqual(sum(c["seconds"] for c in kids.values()), mnode["seconds"])
        (meeting,) = doc["meetings"]
        self.assertEqual([(n["ctx_key"], n["seconds"]) for n in meeting["nested"]],
                         [("vscode|project=atlas", 1750), ("chrome|domain=github.com", 600)])
        # the day's slices for the timeline: a run per nested activity, the meeting's outcome on each
        runs = [(s.get("nested") or {}).get("app") for s in doc["slices"] if s["track"] == "meeting"]
        self.assertEqual(runs[:4], ["vscode", "chrome", "vscode", None], runs)
        # what the push comment says of the meeting's time: the meeting, never what was nested in it
        from kiply import pushplan
        meet = [i for i in ivs if i.track == "meeting"]
        self.assertEqual(pushplan.generated_comment([(i.facets, i.track, i.seconds) for i in meet], "contexts"), "Meeting (Teams)")

    def test_a_rule_or_range_on_the_nested_activity_never_takes_the_meetings_time(self):
        self.build()
        clause = {"app": "chrome", "domain": "github.com"}
        self.assertEqual(resolver.matching_ranges(self.conn, self.cfg, [clause], DAY, DAY), [])
        before = {w["wp_id"]: w["seconds"] for w in self.day_doc()["by_wp"]}
        self.rule(clause, wid=99)
        self.manual(1800, 2400, wid=98, track="foreground")
        self.assertEqual({w["wp_id"]: w["seconds"] for w in self.day_doc()["by_wp"]}, before)

    def test_history_never_reports_a_nested_activity_as_a_pattern(self):
        self.build()
        hist = resolver.assignment_history(self.conn, self.cfg, DAY, DAY, min_seconds=0, enrich=FakeEnrich)
        self.assertNotIn("chrome", {p["app"] for p in hist["patterns"]})
        self.assertTrue(all(p["clause"] for p in hist["patterns"]))

    def test_a_window_of_the_tree_keeps_the_nesting_of_its_part(self):
        self.build()
        tree = resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich,
                                        ts_from=self.ds + 1700, ts_to=self.ds + 1900)
        (mnode,) = [g for g in tree["groups"] if g["app"] == "meeting"][0]["nodes"]
        self.assertEqual({c["ctx_key"]: c["seconds"] for c in mnode["children"]},
                         {"vscode|project=atlas": 100, "chrome|domain=github.com": 100})

    def test_with_meetings_not_overriding_nothing_is_nested_and_the_foreground_is_assigned_as_before(self):
        self.set_cfg(meeting_overrides_foreground=False)
        self.build()
        sl = self.slices()
        self.assertEqual({s["track"] for s in sl}, {"foreground"})
        self.assertTrue(all("nested" not in s for s in sl))
        doc = self.day_doc()
        self.assertEqual(doc["meetings"][0]["nested"], [])
        self.assertTrue(doc["meetings"][0]["informational"])
        tree = resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich)
        self.assertEqual({g["app"]: g["seconds"] for g in tree["groups"]}, {"vscode": 2850, "chrome": 600})


# --------------------------------------------------------------------------- assignment order


class AssignmentTest(Case):
    def test_pushed_beats_manual_beats_rule_beats_unassigned(self):
        self.seg(0, 4000)
        self.seg(5000, 5100, "vscode|project=harbor")  # no rule
        r = self.rule({"app": "vscode", "project": "atlas"}, wid=10)
        self.manual(1000, 3000, wid=20, created=10.0)
        self.manual(2000, 2500, wid=30, created=20.0)
        self.push([(2200, 2300)], wid=40)
        sl = self.slices()
        got = [(int(s["start"] - self.ds), int(s["end"] - self.ds), self.outcome(s), s["pushed"]) for s in sl]
        self.assertEqual(got, [
            (0, 1000, ("rule", "assign", 10), False),
            (1000, 2000, ("manual", "assign", 20), False),
            (2000, 2200, ("manual", "assign", 30), False),
            (2200, 2300, ("push", "assign", 40), True),
            (2300, 2500, ("manual", "assign", 30), False),
            (2500, 3000, ("manual", "assign", 20), False),
            (3000, 4000, ("rule", "assign", 10), False),
            (5000, 5100, None, False)])
        self.assertEqual(sl[0]["assignment"]["rule_id"], r["id"])
        self.assertEqual(sl[0]["assignment"]["rule_name"], r["name"])
        self.assertEqual(sl[1]["assignment"]["manual_id"] is not None, True)
        self.assertEqual(sl[3]["assignment"]["push_id"] is not None, True)
        self.assertEqual([s["billable"] for s in sl], [True] * 8)

    def test_assignment_json_shape(self):
        self.seg(0, 100)
        self.rule({"app": "vscode"}, wid=10)
        a = self.slices()[0]["assignment"]
        self.assertEqual(set(a), {"source", "rule_id", "rule_name", "manual_id", "push_id", "action", "wp_id", "wp_key",
                                  "wp_label", "project", "wp_subject", "project_id", "activity_id", "comment"})
        self.assertEqual((a["wp_key"], a["wp_label"], a["project"], a["manual_id"], a["push_id"]),
                         ("K-10", "#10 rule 10", "Proj", None, None))
        s = self.slices()[0]
        self.assertEqual(set(s), {"start", "end", "seconds", "track", "kind", "app", "label", "ctx_key", "title",
                                  "facets", "assignment", "pushed", "billable"})
        self.assertEqual(s["facets"], {"app": "vscode", "project": "atlas", "track": "foreground"})

    def test_pushed_slices_use_ledger_data_never_current_rules(self):
        self.seg(0, 1000)
        r = self.rule({"app": "vscode"}, wid=10)
        self.push([(100, 200)], wid=40, subject="as it was pushed")
        rules.update_rule(self.conn, r["id"], wp={"id": 77, "subject": "changed later"}, from_day=None)
        rules.delete_rule(self.conn, r["id"])
        self.rule({"app": "vscode"}, wid=88)
        a = [s for s in self.slices() if s["pushed"]][0]["assignment"]
        self.assertEqual((a["source"], a["wp_id"], a["wp_label"], a["wp_key"], a["project_id"], a["comment"],
                          a["activity_id"], a["rule_id"]), ("push", 40, "#40 as it was pushed", "K-40", 5,
                                                            "ledger comment", 7, None))

    def test_only_pending_created_and_unknown_pushes_consume_time(self):
        for i, status in enumerate(("pending", "created", "unknown", "failed", "released")):
            self.seg(i * 100, i * 100 + 100)
            self.push([(i * 100, i * 100 + 100)], wid=40 + i, status=status)
        got = [s["pushed"] for s in self.slices()]
        self.assertEqual(got, [True, True, True, False, False])

    def test_pushed_covers_any_track(self):
        self.seg(0, 100)
        self.push([(0, 100)], track="meeting")  # time pushed as a meeting must not become pushable again as foreground
        self.assertTrue(self.slices()[0]["pushed"])

    def test_latest_created_at_wins_regardless_of_insertion_order(self):
        self.seg(0, 100)
        self.manual(0, 100, wid=1, created=50.0)
        self.manual(0, 100, wid=2, created=10.0)  # higher id but older
        self.assertEqual(self.outcome(self.slices()[0]), ("manual", "assign", 1))

    def test_manual_track_filter(self):
        self.seg(0, 100)
        self.meeting(100, 200)
        self.manual(0, 200, wid=1, track="foreground")
        self.assertEqual([self.outcome(s) for s in self.slices()], [("manual", "assign", 1), None])
        self.manual(0, 200, wid=2, track="meeting", created=self.tick())
        self.assertEqual([self.outcome(s) for s in self.slices()], [("manual", "assign", 1), ("manual", "assign", 2)])
        self.manual(0, 200, wid=3, track="any", created=self.tick())
        self.assertEqual([self.outcome(s) for s in self.slices()], [("manual", "assign", 3)] * 2)

    def test_ignore_is_not_billable_and_not_assigned(self):
        self.seg(0, 100)
        self.seg(100, 300, "chrome|domain=github.com")
        self.rule({"app": "vscode"}, action="ignore")
        self.manual(100, 200, action="ignore")
        sl = self.slices()
        self.assertEqual([(s["assignment"]["action"], s["billable"]) for s in sl[:2]], [("ignore", False)] * 2)
        self.assertEqual((sl[2]["assignment"], sl[2]["billable"]), (None, True))
        t = self.day_doc()["totals"]
        self.assertEqual((t["ignored_s"], t["billable_s"], t["assigned_s"], t["unassigned_s"]), (200, 100, 0, 100))
        a = sl[0]["assignment"]
        self.assertEqual((a["wp_id"], a["wp_label"]), (None, None))

    def test_a_manual_assignment_overrides_a_rule_ignore_and_a_push_overrides_both(self):
        self.seg(0, 300)
        self.rule({"app": "vscode"}, action="ignore")
        self.manual(0, 200, wid=5)
        self.push([(100, 300)], wid=6)
        sl = self.slices()
        self.assertEqual([self.outcome(s) for s in sl], [("manual", "assign", 5), ("push", "assign", 6),
                                                         ("push", "assign", 6)])  # cut at the manual range end (200)

    def test_disabled_rule_and_validity_window_are_respected(self):
        self.seg(0, 100)
        r = self.rule({"app": "vscode"}, applies_from="2026-12-04")
        self.assertIsNone(self.slices()[0]["assignment"])  # rule starts the day after
        rules.update_rule(self.conn, r["id"], applies_from="2026-12-03")
        self.assertIsNotNone(self.slices()[0]["assignment"])
        rules.update_rule(self.conn, r["id"], enabled=False)
        self.assertIsNone(self.slices()[0]["assignment"])

    def test_kiply_own_ui_is_never_billable_or_assignable(self):
        self.seg(0, 100, "kiply", title="Kiply")
        self.seg(100, 200)
        self.rule({"app": "private"})
        self.manual(0, 200, wid=5)
        sl = self.slices()
        self.assertEqual((sl[0]["assignment"], sl[0]["billable"]), (None, False))
        self.assertEqual(self.outcome(sl[1]), ("manual", "assign", 5))
        t = self.day_doc()["totals"]
        self.assertEqual((t["tracked_s"], t["active_s"], t["ignored_s"], t["billable_s"], t["assigned_s"]),
                         (200, 200, 100, 100, 100))

    def test_meeting_slices_resolve_through_rules_with_their_own_facets(self):
        self.meeting(0, 100, title="Weekly sync")
        self.meeting(100, 200, title="Call")
        self.rule({"app": "meeting", "meeting": op("contains", "weekly")}, wid=70)
        sl = self.slices()
        self.assertEqual([self.outcome(s) for s in sl], [("rule", "assign", 70), None])

    def test_track_in_facets_comes_from_the_slice(self):
        # a meeting row whose facets forgot the track still matches track-based rules, a segment never matches 'meeting'
        self.conn.execute("INSERT INTO meetings(day,start_ts,end_ts,app,title,label,ctx_key,facets,evidence,closed)"
                          " VALUES(?,?,?,?,?,?,?,?,?,1)",
                          (self.day, self.ds, self.ds + 100, "teams", "x", "Meeting", "meeting|teams|x", "{}", '["title"]'))
        self.seg(100, 200)
        self.rule({"track": "meeting"}, wid=71)
        self.assertEqual([self.outcome(s) for s in self.slices()], [("rule", "assign", 71), None])


# --------------------------------------------------------------------------- totals and views


class TotalsTest(Case):
    def build(self):
        self.seg(0, 1000)                                        # atlas, rule 10
        self.seg(1000, 1500, "vscode|project=harbor")              # unassigned
        self.seg(1500, 1700, "idle")
        self.seg(1700, 1900, "locked")
        self.seg(1900, 2100, "chrome|domain=github.com")         # ignored
        self.seg(2100, 2400, "chrome|unmatched")                 # unassigned + chrome without site
        self.meeting(3000, 3600, title="Weekly sync", evidence=("title", "mic"))
        self.rule({"app": "vscode", "project": "atlas"}, wid=10)
        self.rule({"app": "chrome", "domain": "github.com"}, action="ignore")
        self.rule({"app": "meeting"}, wid=11)
        self.push([(0, 300)], wid=40)

    def test_totals_use_the_single_partition(self):
        self.build()
        t = self.day_doc()["totals"]
        self.assertEqual(t, {"tracked_s": 3000, "active_s": 2600, "billable_s": 2400, "assigned_s": 1600,
                             "unassigned_s": 800, "ignored_s": 200, "idle_s": 200, "locked_s": 200,
                             "meeting_s": 600, "pushed_s": 300, "pushable_s": 1300})
        self.assertEqual(t["tracked_s"], t["active_s"] + t["idle_s"] + t["locked_s"])
        self.assertEqual(t["billable_s"], t["active_s"] - t["ignored_s"])
        self.assertEqual(t["assigned_s"] + t["unassigned_s"], t["billable_s"])
        self.assertLessEqual(t["pushed_s"], t["assigned_s"])
        self.assertEqual(t["pushable_s"], t["assigned_s"] - t["pushed_s"])

    def test_day_document_shape_and_aggregates(self):
        self.build()
        doc = self.day_doc()
        self.assertEqual(set(doc), {"date", "timezone", "first_ts", "last_ts", "dismissed", "slices", "meetings", "agent_sessions",
                                    "open_windows", "open_tabs", "evidence", "quality", "totals", "by_wp", "by_app"})
        self.assertEqual((doc["date"], doc["dismissed"], doc["timezone"]), (DAY, False, timeutil.local_tz_name()))
        self.assertEqual((doc["first_ts"], doc["last_ts"]), (self.ds, self.ds + 3600))
        # by_wp comes from the slices: the pushed 300 s carry the LEDGER's work package (40), rule 10 keeps the rest
        self.assertEqual([(w["wp_id"], w["seconds"], w["pushed_s"], w["label"]) for w in doc["by_wp"]],
                         [(10, 700, 0, "#10 rule 10"), (11, 600, 0, "#11 rule 11"), (40, 300, 300, "#40 ledger subject")])
        self.assertEqual(doc["by_wp"][0]["wp_key"], "K-10")
        self.assertEqual(sum(w["seconds"] for w in doc["by_wp"]), doc["totals"]["assigned_s"])
        apps = {a["app"]: (a["label"], a["seconds"]) for a in doc["by_app"]}
        self.assertEqual(apps["vscode"], ("VS Code", 1500))
        self.assertEqual(apps["chrome"], ("Chrome", 500))
        self.assertEqual(apps["meeting"], ("Meetings", 600))
        self.assertNotIn("idle", apps)
        self.assertNotIn("locked", apps)
        self.assertEqual([a["seconds"] for a in doc["by_app"]], sorted((a["seconds"] for a in doc["by_app"]), reverse=True))
        self.assertEqual(doc["quality"]["chrome_without_site_s"], 300)

    def test_by_wp_includes_pushed_slices_under_the_ledger_work_package(self):
        self.seg(0, 1000)
        self.rule({"app": "vscode"}, wid=10)
        self.push([(0, 400)], wid=40)
        doc = self.day_doc()
        got = {w["wp_id"]: (w["seconds"], w["pushed_s"]) for w in doc["by_wp"]}
        self.assertEqual(got, {40: (400, 400), 10: (600, 0)})

    def test_merged_slices_share_assignment_and_title_but_not_different_titles(self):
        self.seg(0, 100, title="a.c")
        self.seg(100, 200, title="a.c")
        self.seg(200, 300, title="b.c")
        self.rule({"app": "vscode"})
        doc = self.day_doc()
        self.assertEqual([(int(s["start"] - self.ds), int(s["end"] - self.ds), s["title"]) for s in doc["slices"]],
                         [(0, 200, "a.c"), (200, 300, "b.c")])
        self.assertEqual(doc["slices"][0]["seconds"], 200)

    def test_quality_gaps_only_between_first_and_last_data_and_at_least_60_seconds(self):
        self.seg(100, 200)
        self.seg(259, 300)   # 59 s gap: not reported
        self.seg(360, 400)   # exactly 60 s: reported
        self.seg(2000, 2100)
        gaps = self.day_doc()["quality"]["gaps"]
        self.assertEqual([(round(g["start"] - self.ds), round(g["end"] - self.ds), g["reason"]) for g in gaps],
                         [(300, 360, "no_data"), (400, 2000, "no_data")])

    def test_meetings_listing_assignment_mixed_and_pushed(self):
        a = self.meeting(0, 1000, title="Weekly", evidence=("title", "mic"))
        b = self.meeting(2000, 3000, title="Maybe", evidence=("mic", "speaker"))
        c = self.meeting(4000, 5000, title="Mixed", evidence=("title",))
        d = self.meeting(6000, 7000, title="Whole", evidence=("title",))
        self.manual(4000, 4500, wid=3, track="meeting")
        self.manual(6000, 7000, wid=4, track="meeting")
        self.push([(100, 300)], wid=5, track="meeting")
        ms = {m["id"]: m for m in self.day_doc()["meetings"]}
        self.assertEqual(set(ms[a]), {"id", "start", "end", "seconds", "title", "app", "evidence", "weak", "assignment",
                                      "pushed_s", "informational", "nested"})
        self.assertEqual((ms[a]["title"], ms[a]["app"], ms[a]["evidence"], ms[a]["weak"], ms[a]["seconds"]),
                         ("Weekly", "teams", ["title", "mic"], False, 1000))
        self.assertEqual(ms[a]["pushed_s"], 200)
        self.assertEqual(ms[a]["assignment"], {"mixed": True})  # pushed slice + unassigned slices
        self.assertTrue(ms[b]["weak"])
        self.assertIsNone(ms[b]["assignment"])
        self.assertEqual(ms[c]["assignment"], {"mixed": True})
        self.assertEqual(ms[d]["assignment"]["wp_id"], 4)
        self.assertFalse(ms[d]["assignment"].get("mixed", False))

    def test_open_windows_open_tabs_and_evidence(self):
        ds = self.ds
        W = "INSERT INTO window_spans(day,window_id,start_ts,end_ts,app,label,ctx_key,facets,title) VALUES(?,?,?,?,?,?,?,?,?)"
        self.conn.execute(W, (DAY, "123", ds + 10, ds + 100, "vscode", "VS Code · atlas", "vscode|project=atlas",
                              json.dumps({"app": "vscode", "project": "atlas"}), "t1"))
        self.conn.execute(W, (DAY, "123", ds + 200, ds + 500, "vscode", "VS Code · atlas", "vscode|project=atlas",
                              json.dumps({"app": "vscode", "project": "atlas"}), "t2"))
        self.conn.execute(W, (DAY, "9", ds + 50, ds + 60, "private", "Kiply (not counted)", "kiply", "{}", None))
        T = ("INSERT INTO tab_spans(day,instance,browser_window_id,tab_id,start_ts,end_ts,url,domain,title,window_type,"
             "active,window_focused,audible,label,ctx_key,facets) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
        for tab, dom, act, foc, aud, s, e, title in ((1, "github.com", 1, 1, 0, 0, 300, "PR 1"), (2, "github.com", 0, 1, 1, 0, 600, None),
                                                      (3, "wiki.x", 1, 0, 0, 100, 200, "Wiki"), (1, "github.com", 1, 1, 0, 300, 400, "PR 2")):
            self.conn.execute(T, (DAY, "inst", 12, tab, ds + s, ds + e, None, dom, title, "normal", act, foc, aud, "L", "k", "{}"))
        self.conn.execute("INSERT INTO evidence(day,ts,kind,ref,label,repo,wp_hints) VALUES(?,?,?,?,?,?,?)",
                          (DAY, ds + 700, "commit", "r:abc", "abc [APEX-17] msg", "atlas",
                           json.dumps([{"kind": "key", "value": "APEX-17", "source": "commit"}])))
        doc = self.day_doc()
        ow = doc["open_windows"]
        self.assertEqual(len(ow), 1)  # same window id + context merged, Kiply UI hidden
        self.assertEqual((ow[0]["window_id"], ow[0]["app"], ow[0]["label"], ow[0]["start"], ow[0]["end"]),
                         ("123", "vscode", "VS Code · atlas", ds + 10, ds + 500))
        self.assertEqual(ow[0]["clause"], {"app": "vscode", "project": "atlas"})
        tabs = doc["open_tabs"]
        self.assertEqual(len(tabs), 1)
        self.assertEqual((tabs[0]["instance"], tabs[0]["window_id"], tabs[0]["type"]), ("inst", 12, "normal"))
        gh, wiki = tabs[0]["domains"]
        self.assertEqual((gh["domain"], gh["count"], gh["audible"], gh["focused_s"], gh["titles"]),
                         ("github.com", 2, True, 400, ["PR 1", "PR 2"]))
        self.assertEqual((wiki["domain"], wiki["count"], wiki["audible"], wiki["focused_s"]), ("wiki.x", 1, False, 0))
        self.assertEqual(doc["evidence"], [{"ts": ds + 700, "kind": "commit", "label": "abc [APEX-17] msg",
                                            "repo": "atlas", "wp_hints": [{"kind": "key", "value": "APEX-17",
                                                                            "source": "commit"}]}])

    def test_days_summary_zero_filled_dismissed_and_weekend(self):
        self.build()
        days = resolver.days_summary(self.conn, self.cfg, "2026-12-02", "2026-12-07")
        self.assertEqual([d["date"] for d in days], ["2026-12-02", DAY, DAY2, "2026-12-05", "2026-12-06", "2026-12-07"])
        keys = {"date", "tracked_s", "assigned_s", "unassigned_s", "ignored_s", "idle_s", "meeting_s", "pushed_s",
                "pushable_s", "is_weekend", "dismissed"}
        for d in days:
            self.assertEqual(set(d), keys)
        self.assertEqual([d["is_weekend"] for d in days], [False, False, False, True, True, False])
        self.assertEqual(days[0]["tracked_s"], 0)
        self.assertEqual(days[2]["pushable_s"], 0)
        thu = days[1]
        self.assertEqual((thu["tracked_s"], thu["assigned_s"], thu["unassigned_s"], thu["ignored_s"], thu["idle_s"],
                          thu["meeting_s"], thu["pushed_s"], thu["pushable_s"]), (3000, 1600, 800, 200, 200, 600, 300, 1300))
        self.assertFalse(thu["dismissed"])
        resolver.set_day_dismissed(self.conn, DAY, True)
        self.assertEqual(self.conn.execute("SELECT value FROM meta WHERE key=?", ("dismissed:" + DAY,)).fetchone()[0], "1")
        thu = resolver.days_summary(self.conn, self.cfg, DAY, DAY)[0]
        self.assertTrue(thu["dismissed"])
        self.assertEqual((thu["pushable_s"], thu["assigned_s"], thu["pushed_s"]), (0, 1600, 300))  # only pushable is zeroed
        self.assertTrue(self.day_doc()["dismissed"])
        self.assertTrue(resolver.is_day_dismissed(self.conn, DAY))
        resolver.set_day_dismissed(self.conn, DAY, False)
        self.assertFalse(resolver.is_day_dismissed(self.conn, DAY))
        self.assertEqual(resolver.days_summary(self.conn, self.cfg, DAY, DAY)[0]["pushable_s"], 1300)
        self.conn.execute("INSERT INTO meta(key,value) VALUES('dismissed:2026-12-04','false')")
        self.assertFalse(resolver.is_day_dismissed(self.conn, DAY2))

    def test_days_summary_matches_build_day_totals(self):
        self.build()
        doc, day = self.day_doc(), resolver.days_summary(self.conn, self.cfg, DAY, DAY)[0]
        for k in ("tracked_s", "assigned_s", "unassigned_s", "ignored_s", "idle_s", "meeting_s", "pushed_s", "pushable_s"):
            self.assertEqual(day[k], doc["totals"][k], k)


class SerialisationAndThreadsTest(Case):
    def test_every_view_is_strict_json(self):
        TotalsTest.build(self)
        self.meeting(5000, 5200, title="x")
        views = [self.day_doc(), resolver.days_summary(self.conn, self.cfg, DAY, DAY2),
                 resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich),
                 resolver.open_snapshot(self.conn, self.cfg, self.ds + 100, enrich=FakeEnrich),
                 resolver.timeline_slices_range(self.conn, self.cfg, DAY, DAY2),
                 rules.list_rules(self.conn, self.cfg, today=DAY),
                 rules.rule_preview(self.conn, self.cfg, {"clauses": [{"app": "vscode"}], "action": "ignore"}, DAY, DAY)]
        for view in views:
            json.dumps(view, allow_nan=False)

    def test_concurrent_readers_and_a_writer_do_not_interfere(self):
        import threading

        self.seg(0, 3000)
        self.seg(3000, 6000, "vscode|project=harbor")
        self.rule({"app": "vscode", "project": "atlas"}, wid=10)
        path = Path(self.tmp.name) / "t.db"
        errors, results = [], []

        def reader():
            conn = db.connect(path)
            try:
                for _ in range(15):
                    doc = resolver.build_day(conn, self.cfg, DAY, enrich=FakeEnrich)
                    t = doc["totals"]
                    results.append((t["tracked_s"], t["assigned_s"] + t["unassigned_s"] - t["billable_s"]))
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))
            finally:
                conn.close()

        threads = [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        for i in range(10):
            rules.create_rule(self.conn, action="assign", wp={"id": 100 + i}, clauses=[{"app": "chrome", "domain": "d%d" % i}],
                              now=self.tick())
        for t in threads:
            t.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(set(results), {(6000, 0)})


class AssignedIntervalsTest(Case):
    def test_exclusive_timeline_minus_ignored_idle_locked_pushed(self):
        self.seg(0, 1000)
        self.seg(1000, 1200, "idle")
        self.seg(1200, 1300, "chrome|domain=github.com")
        self.seg(1300, 1400, "chrome|unmatched")
        self.meeting(2000, 2500, title="Weekly")
        self.rule({"app": "vscode"}, wid=10, activity_id=3, comment="Firmware")
        self.rule({"app": "chrome", "domain": "github.com"}, action="ignore")
        self.rule({"app": "meeting"}, wid=11)
        self.push([(200, 400)], wid=40)
        out = resolver.assigned_intervals(self.conn, self.cfg, DAY, DAY)
        got = [(i.day, i.start_ts - self.ds, i.end_ts - self.ds, i.wp_id, i.track, i.source) for i in out]
        self.assertEqual(got, [(DAY, 0, 200, 10, "foreground", "rule"), (DAY, 400, 1000, 10, "foreground", "rule"),
                               (DAY, 2000, 2500, 11, "meeting", "rule")])
        first = out[0]
        self.assertEqual((first.label, first.ctx_key, first.wp_key, first.wp_subject, first.project_id,
                          first.project_name, first.activity_id, first.comment, first.rule_id, first.seconds),
                         ("VS Code · atlas", "vscode|project=atlas", "K-10", "rule 10", 3, "Proj", 3,
                          "Firmware", rules.list_rules(self.conn)[0]["id"], 200))
        self.assertEqual(first.facets, {"app": "vscode", "project": "atlas", "track": "foreground"})
        self.assertEqual(out[2].facets["track"], "meeting")

    def test_manual_source_activity_and_comment_and_adjacent_merge(self):
        self.seg(0, 500)
        self.seg(500, 1000)  # same context right after: one interval
        self.manual(100, 300, wid=7)
        out = resolver.assigned_intervals(self.conn, self.cfg, DAY, DAY)
        self.assertEqual([(i.start_ts - self.ds, i.end_ts - self.ds, i.source) for i in out], [(100, 300, "manual")])
        self.rule({"app": "vscode"}, wid=9)
        out = resolver.assigned_intervals(self.conn, self.cfg, DAY, DAY)
        self.assertEqual([(i.start_ts - self.ds, i.end_ts - self.ds, i.source, i.wp_id) for i in out],
                         [(0, 100, "rule", 9), (100, 300, "manual", 7), (300, 1000, "rule", 9)])

    def test_split_at_midnight_and_dismissed_days_excluded(self):
        self.seg(-1000, 1000)
        self.rule({"app": "vscode"}, wid=9)
        prev = timeutil.add_days(DAY, -1)
        out = resolver.assigned_intervals(self.conn, self.cfg, prev, DAY)
        self.assertEqual([(i.day, i.seconds) for i in out], [(prev, 1000), (DAY, 1000)])
        self.assertEqual(out[0].end_ts, out[1].start_ts)
        resolver.set_day_dismissed(self.conn, prev, True)
        out = resolver.assigned_intervals(self.conn, self.cfg, prev, DAY)
        self.assertEqual([i.day for i in out], [DAY])

    def test_kiply_ui_excluded(self):
        self.seg(0, 100, "kiply")
        self.rule({"app": "private"})
        self.assertEqual(resolver.assigned_intervals(self.conn, self.cfg, DAY, DAY), [])


class ActivitiesTreeTest(Case):
    def tree(self, a=DAY, b=DAY):
        return resolver.activities_tree(self.conn, self.cfg, a, b, enrich=FakeEnrich)

    def check_identities(self, node):
        s = node["seconds"]
        self.assertAlmostEqual(s, node["assigned_s"] + node["unassigned_s"] + node["ignored_s"], places=6, msg=node["id"])
        self.assertLessEqual(node["pushed_s"], node["assigned_s"], node["id"])
        for child in node["children"]:
            self.check_identities(child)

    def build(self):
        pr = {"app": "chrome", "domain": "github.com"}
        self.seg(0, 600, "chrome|domain=github.com", facets=dict(pr, url="https://github.com/o/r/pull/482"))
        self.seg(600, 800, "chrome|domain=github.com", facets=dict(pr, url="https://github.com/o/other/pull/9"))
        self.seg(800, 900, "chrome|domain=github.com", facets=dict(pr, url="https://github.com/o/r/issues"))
        self.seg(900, 1500, "vscode|project=atlas", facets={"app": "vscode", "project": "atlas", "branch": "task/a"})
        self.seg(1500, 1600, "vscode|project=atlas", facets={"app": "vscode", "project": "atlas", "branch": "task/b"})
        self.seg(1600, 1700, "idle")
        self.seg(1700, 1800, "locked")
        self.seg(1800, 1900, "kiply")
        self.meeting(3000, 3300, title="Weekly")
        self.rule({"app": "chrome", "domain": "github.com", "url": op("prefix", "github.com/o/r/pull/482")}, wid=10)
        self.rule({"app": "vscode", "project": "atlas"}, wid=20)
        self.rule({"app": "vscode", "project": "atlas", "branch": "task/b"}, action="ignore")

    def test_editors_and_mail_clients_have_their_own_groups_never_other_apps(self):
        self.seg(0, 600, "ide|project=atlas")
        self.seg(600, 900, "thunderbird|section=mail")
        tree = resolver.activities_tree(self.conn, self.cfg, DAY, DAY)  # the real enrich
        groups = {g["app"]: g for g in tree["groups"]}
        self.assertEqual({app: g["label"] for app, g in groups.items()}, {"ide": "IDEs", "thunderbird": "Thunderbird"})
        self.assertEqual(groups["ide"]["nodes"][0]["clause"], {"app": "ide", "project": "atlas"})
        self.assertEqual(groups["thunderbird"]["nodes"][0]["clause"], {"app": "thunderbird", "section": "mail"})

    def test_hierarchy_clauses_and_numbers(self):
        self.build()
        tree = self.tree()
        self.assertEqual((tree["from"], tree["to"]), (DAY, DAY))
        by_app = {g["app"]: g for g in tree["groups"]}
        self.assertEqual(set(by_app), {"chrome", "vscode", "meeting"})  # idle/locked/Kiply not listed
        self.assertEqual([g["app"] for g in tree["groups"]], ["chrome", "vscode", "meeting"])  # by seconds desc
        chrome = by_app["chrome"]
        self.assertEqual((chrome["label"], chrome["seconds"], chrome["assigned_s"], chrome["unassigned_s"]),
                         ("Chrome", 900, 600, 300))
        node = chrome["nodes"][0]
        self.assertEqual((node["id"], node["level"], node["label"], node["ctx_key"], node["track"]),
                         ("chrome|domain=github.com", "context", "github.com", "chrome|domain=github.com", "foreground"))
        self.assertEqual(node["clause"], {"app": "chrome", "domain": "github.com"})
        self.assertEqual((node["seconds"], node["assigned_s"], node["unassigned_s"], node["ignored_s"], node["pushed_s"]),
                         (900, 600, 300, 0, 0))
        self.assertEqual(node["assignment"], {"source": "rule", "rule_id": rules.list_rules(self.conn)[0]["id"],
                                              "action": "assign", "wp_id": 10, "wp_label": "#10 rule 10", "mixed": False})
        repo = [c for c in node["children"] if c["label"] == "o/r"][0]
        other = [c for c in node["children"] if c["label"] == "o/other"][0]
        self.assertEqual(len(node["children"]), 2)
        self.assertTrue(repo["id"].startswith("chrome|domain=github.com"))
        self.assertEqual(repo["level"], "detail")
        self.assertEqual(repo["clause"], {"app": "chrome", "domain": "github.com",
                                          "url": op("prefix", "github.com/o/r")})
        self.assertEqual((repo["seconds"], repo["assigned_s"], repo["unassigned_s"]), (700, 600, 100))
        pull = repo["children"][0]  # the pull/482 node nests under its repo node (its clause is narrower)
        self.assertEqual((pull["label"], pull["seconds"], pull["assigned_s"], pull["children"]), ("pull/482", 600, 600, []))
        self.assertEqual(pull["assignment"]["wp_id"], 10)
        self.assertIsNone(other["assignment"])
        self.assertEqual((other["seconds"], other["unassigned_s"]), (200, 200))
        # vscode: two outcomes on one context (task/a -> wp 20 by rule, task/b -> ignored by the detail rule)
        vs = by_app["vscode"]["nodes"][0]
        self.assertEqual((vs["label"], vs["seconds"], vs["assigned_s"], vs["ignored_s"], vs["unassigned_s"]),
                         ("atlas", 700, 600, 100, 0))
        self.assertTrue(vs["assignment"]["mixed"])
        self.assertEqual((vs["assignment"]["action"], vs["assignment"]["wp_id"]), ("assign", 20))  # the dominant outcome
        branches = {c["label"]: c for c in vs["children"]}
        self.assertEqual(branches["task/b"]["ignored_s"], 100)
        self.assertEqual(branches["task/b"]["assignment"]["action"], "ignore")
        self.assertFalse(branches["task/b"]["assignment"]["mixed"])
        # meeting group
        mt = by_app["meeting"]
        self.assertEqual((mt["label"], mt["seconds"]), ("Meetings", 300))
        mnode = mt["nodes"][0]
        self.assertEqual((mnode["label"], mnode["track"], mnode["ctx_key"]), ("Weekly", "meeting", "meeting|teams|Weekly"))
        self.assertEqual(mnode["clause"], {"app": "meeting", "meeting_app": "teams", "meeting": "Weekly"})
        for g in tree["groups"]:
            for n in g["nodes"]:
                self.check_identities(n)

    def test_pushed_manual_sources_and_mixed_flags(self):
        self.seg(0, 1000)
        self.rule({"app": "vscode"}, wid=10)
        self.manual(0, 200, wid=30)
        self.push([(500, 700)], wid=40)
        node = self.tree()["groups"][0]["nodes"][0]
        self.assertEqual((node["seconds"], node["assigned_s"], node["pushed_s"], node["unassigned_s"]), (1000, 1000, 200, 0))
        self.assertTrue(node["assignment"]["mixed"])  # wp 10, 30 and 40
        self.assertEqual(node["assignment"]["wp_id"], 10)
        self.check_identities(node)
        # a node assigned to a single work package through different sources is not mixed
        self.manual(200, 1000, wid=10)
        node = self.tree()["groups"][0]["nodes"][0]
        self.assertTrue(node["assignment"]["mixed"])  # 30 on [0,200) and 40 pushed
        self.assertEqual(node["pushed_s"], 200)

    def test_range_aggregates_days_and_unassigned_only_nodes_have_no_assignment(self):
        self.seg(0, 600)
        self.seg(0, 600, base=timeutil.day_bounds(DAY2)[0])
        self.rule({"app": "vscode"}, wid=10, applies_from=DAY2)
        tree = self.tree(DAY, DAY2)
        node = tree["groups"][0]["nodes"][0]
        self.assertEqual((node["seconds"], node["assigned_s"], node["unassigned_s"]), (1200, 600, 600))
        self.assertEqual(node["assignment"]["wp_id"], 10)
        self.assertFalse(node["assignment"]["mixed"])  # one assignment outcome; the unassigned part is shown by unassigned_s
        only_day1 = self.tree(DAY, DAY)["groups"][0]["nodes"][0]
        self.assertIsNone(only_day1["assignment"])

    def test_a_time_window_cuts_the_tree_to_that_part_of_the_day(self):
        self.build()
        day = self.tree()

        def windowed(lo, hi):
            return resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich, ts_from=self.ds + lo, ts_to=self.ds + hi)

        self.assertEqual(windowed(0, 86400), day, "a window over the whole day is the day")
        part = windowed(950, 1200)  # inside the atlas project time (900-1500), on its first branch
        self.assertEqual([g["app"] for g in part["groups"]], ["vscode"])
        (atlas,) = part["groups"][0]["nodes"]
        self.assertEqual((atlas["label"], atlas["seconds"]), ("atlas", 250))
        self.assertEqual([(c["label"], c["seconds"]) for c in atlas["children"]], [("task/a", 250)])
        self.check_identities(atlas)
        # a window across several contexts clips the ones it cuts: 100 s of github (800-900) and 100 s of atlas (900-1000)
        edge = windowed(800, 1000)
        self.assertEqual({g["app"]: g["seconds"] for g in edge["groups"]}, {"chrome": 100, "vscode": 100})
        for g in edge["groups"]:
            for n in g["nodes"]:
                self.check_identities(n)
        self.assertEqual(windowed(1600, 1900)["groups"], [], "idle, locked and Kiply's own UI are not activities")
        self.assertEqual(windowed(5000, 5100)["groups"], [])

    def test_a_time_window_needs_both_ends_and_a_positive_length(self):
        with self.assertRaises(ValueError):
            resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich, ts_from=self.ds)
        with self.assertRaises(ValueError):
            resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich, ts_from=self.ds + 10, ts_to=self.ds + 10)

    def test_identities_hold_for_every_node_and_details_are_capped(self):
        self.build()
        for g in self.tree()["groups"]:
            self.assertAlmostEqual(g["seconds"], g["assigned_s"] + g["unassigned_s"] + g["ignored_s"])
            self.assertAlmostEqual(sum(n["seconds"] for n in g["nodes"]), g["seconds"])
        for i in range(resolver.MAX_DETAIL_NODES + 20):
            self.seg(5000 + i * 2, 5000 + i * 2 + 1, "vscode|project=harbor",
                     facets={"app": "vscode", "project": "harbor", "branch": "b%d" % i})
        harbor = [n for g in self.tree()["groups"] for n in g["nodes"] if n["label"] == "harbor"][0]
        self.assertEqual(len(harbor["children"]), resolver.MAX_DETAIL_NODES)
        self.assertEqual(harbor["details_truncated"], 20)
        self.assertEqual(harbor["seconds"], resolver.MAX_DETAIL_NODES + 20)


class OpenSnapshotTest(Case):
    def test_groups_windows_and_tabs_with_clauses(self):
        ts = self.ds + 1000
        W = "INSERT INTO window_spans(day,window_id,start_ts,end_ts,app,label,ctx_key,facets,minimized) VALUES(?,?,?,?,?,?,?,?,?)"
        self.conn.execute(W, (DAY, "1", ts - 500, ts + 100, "vscode", "VS Code · atlas", "vscode|project=atlas",
                              json.dumps({"app": "vscode", "project": "atlas"}), 0))
        self.conn.execute(W, (DAY, "2", ts - 500, ts - 50, "teams", "Teams · Ana", "teams|chat=Ana",
                              json.dumps({"app": "teams", "chat": "Ana"}), 1))     # gone at ts (beyond the max gap)
        self.conn.execute(W, (DAY, "3", ts - 500, ts - 5, "terminal", "Terminal · /x", "terminal|cwd=/x",
                              json.dumps({"app": "terminal", "cwd": "/x"}), 0))    # within the gap tolerance
        self.conn.execute(W, (DAY, "4", ts - 500, ts + 100, "private", "Kiply", "kiply", "{}", 0))
        T = ("INSERT INTO tab_spans(day,instance,browser_window_id,tab_id,start_ts,end_ts,domain,window_type,active,"
             "window_focused,audible,label,ctx_key,facets) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
        for tab in (1, 2):
            self.conn.execute(T, (DAY, "i1", 12, tab, ts - 500, ts + 100, "github.com", "normal", int(tab == 1), 1, int(tab == 2),
                                  "Chrome · github.com", "chrome|domain=github.com",
                                  json.dumps({"app": "chrome", "domain": "github.com"})))
        self.conn.execute(T, (DAY, "i1", 12, 3, ts - 500, ts + 100, "wiki.x", "normal", 0, 0, 0, None, None, "{}"))
        snap = resolver.open_snapshot(self.conn, self.cfg, ts, enrich=FakeEnrich)
        self.assertEqual(snap["ts"], ts)
        groups = {g["app"]: g for g in snap["groups"]}
        self.assertEqual(set(groups), {"vscode", "terminal", "chrome"})
        vs = groups["vscode"]
        self.assertEqual((vs["label"], len(vs["items"])), ("VS Code", 1))
        self.assertEqual(vs["items"][0], {"kind": "window", "window_id": "1", "label": "VS Code · atlas",
                                          "ctx_key": "vscode|project=atlas", "clause": {"app": "vscode", "project": "atlas"},
                                          "minimized": False, "since": ts - 500})
        self.assertEqual(len(groups["terminal"]["items"]), 1)
        tabs = {t["domain"]: t for t in groups["chrome"]["items"]}
        self.assertEqual((tabs["github.com"]["count"], tabs["github.com"]["audible"], tabs["github.com"]["focused"]),
                         (2, True, True))
        self.assertEqual(tabs["github.com"]["clause"], {"app": "chrome", "domain": "github.com"})
        self.assertEqual(tabs["wiki.x"]["clause"], {"app": "chrome", "domain": "wiki.x"})  # fallback for inventory tabs
        self.assertEqual(resolver.open_snapshot(self.conn, self.cfg, self.ds + 50000, enrich=FakeEnrich)["groups"], [])
        self.assertIn("groups", resolver.open_snapshot(self.conn, self.cfg, None, enrich=FakeEnrich))


# --------------------------------------------------------------------------- the product's heart: permanence


class PermanenceTest(Case):
    def test_rule_from_day_one_resolves_day_two_automatically_but_one_off_does_not_carry_over(self):
        d1, d2 = DAY, DAY2
        ds1, ds2 = timeutil.day_bounds(d1)[0], timeutil.day_bounds(d2)[0]
        # day 1: the user works in three contexts
        self.seg(3600, 7200, "vscode|project=atlas", title="main.c - atlas", base=ds1,
                 facets={"app": "vscode", "project": "atlas", "branch": "task/a", "file": "main.c", "title": "main.c - atlas"})
        self.seg(7200, 9000, "chrome|domain=github.com", title="PR 482", base=ds1,
                 facets={"app": "chrome", "domain": "github.com", "url": "https://github.com/o/r/pull/482", "page_title": "PR 482"})
        self.seg(9000, 10800, "terminal|cwd=/x", title="make", base=ds1)
        windows = resolver.timeline_slices(self.conn, self.cfg, d1)
        # the user ticks the vscode and chrome windows -> a rule from the clauses of those contexts (enrich owns the clause)
        clauses = []
        for s in windows:
            if s["app"] in ("vscode", "chrome"):
                clauses.append(FakeEnrich.context_clause(s["facets"]))
        res = rules.upsert_rule_for_clauses(self.conn, clauses=clauses, action="assign",
                                            wp={"id": 1234, "key": "APEX-17", "subject": "CSV export"}, now=self.tick())
        # ... and assigns the terminal time to ANOTHER work package as a one-off over its time range
        term = [s for s in windows if s["app"] == "terminal"][0]
        rules.add_manual_assignments(self.conn, [{"start": term["start"], "end": term["end"], "track": "foreground"}],
                                     "assign", {"id": 99, "subject": "one-off"}, now=self.tick())
        day1 = resolver.timeline_slices(self.conn, self.cfg, d1)
        self.assertEqual([self.outcome(s) for s in day1], [("rule", "assign", 1234), ("rule", "assign", 1234),
                                                          ("manual", "assign", 99)])
        # day 2: brand new rows (new ids), same contexts, different titles/branches/files/urls, other times of day
        ids1 = {r[0] for r in self.conn.execute("SELECT id FROM segments")}
        self.seg(1800, 4000, "vscode|project=atlas", title="other.c - atlas", base=ds2,
                 facets={"app": "vscode", "project": "atlas", "branch": "task/b", "file": "other.c", "title": "other.c - atlas"})
        self.seg(4000, 5000, "chrome|domain=github.com", title="PR 999", base=ds2,
                 facets={"app": "chrome", "domain": "github.com", "url": "https://github.com/o/r/pull/999", "page_title": "PR 999"})
        self.seg(9000, 10800, "terminal|cwd=/x", title="make test", base=ds2)  # same time of day as day 1's one-off
        self.seg(12000, 13800, "vscode|project=harbor", title="x", base=ds2,
                 facets={"app": "vscode", "project": "harbor"})  # a different project: must NOT match the atlas rule
        ids2 = {r[0] for r in self.conn.execute("SELECT id FROM segments")} - ids1
        self.assertEqual(len(ids2), 4)
        day2 = resolver.timeline_slices(self.conn, self.cfg, d2)
        got = {(s["ctx_key"]): self.outcome(s) for s in day2}
        self.assertEqual(got["vscode|project=atlas"], ("rule", "assign", 1234))
        self.assertEqual(got["chrome|domain=github.com"], ("rule", "assign", 1234))
        self.assertIsNone(got["terminal|cwd=/x"])            # the one-off did not carry over
        self.assertIsNone(got["vscode|project=harbor"])
        self.assertEqual(res["rule"]["id"], day2[0]["assignment"]["rule_id"])
        totals = resolver.days_summary(self.conn, self.cfg, d1, d2)
        self.assertEqual((totals[0]["unassigned_s"], totals[0]["assigned_s"]), (0, 7200))
        self.assertEqual(totals[1]["assigned_s"], 3200)
        self.assertEqual(totals[1]["unassigned_s"], 1800 + 1800)
        # deleting the one-off range later changes only day 1, a new rule for the terminal fixes day 2 too
        rules.remove_manual_assignments(self.conn, [{"start": term["start"], "end": term["end"]}])
        self.assertIsNone(resolver.timeline_slices(self.conn, self.cfg, d1)[2]["assignment"])
        rules.upsert_rule_for_clauses(self.conn, clauses=[{"app": "terminal", "cwd": "/x"}], action="assign",
                                      wp={"id": 55}, now=self.tick())
        self.assertEqual({self.outcome(s) for s in resolver.timeline_slices(self.conn, self.cfg, d1)[2:]},
                         {("rule", "assign", 55)})

    def test_changing_a_rule_re_resolves_history_but_not_pushed_time(self):
        self.seg(0, 1000)
        r = self.rule({"app": "vscode"}, wid=10)
        self.push([(0, 100)], wid=40)
        self.assertEqual(resolver.days_summary(self.conn, self.cfg, DAY, DAY)[0]["pushable_s"], 900)
        rules.update_rule(self.conn, r["id"], wp={"id": 11}, from_day=None)   # "all history"
        sl = self.slices()
        self.assertEqual([self.outcome(s) for s in sl], [("push", "assign", 40), ("rule", "assign", 11)])
        rules.update_rule(self.conn, r["id"], enabled=False)
        self.assertEqual([self.outcome(s) for s in self.slices()], [("push", "assign", 40), None])
        self.assertEqual(resolver.days_summary(self.conn, self.cfg, DAY, DAY)[0]["pushed_s"], 100)

    def test_from_day_keeps_history_with_the_old_work_package(self):
        d0 = timeutil.add_days(DAY, -1)
        self.seg(0, 600)
        self.seg(0, 600, base=timeutil.day_bounds(d0)[0])
        r = self.rule({"app": "vscode"}, wid=10)
        rules.update_rule(self.conn, r["id"], wp={"id": 11}, from_day=DAY, now=self.tick())
        self.assertEqual(self.outcome(resolver.timeline_slices(self.conn, self.cfg, d0)[0]), ("rule", "assign", 10))
        self.assertEqual(self.outcome(self.slices()[0]), ("rule", "assign", 11))


# --------------------------------------------------------------------------- rules: stats and preview


class RuleStatsAndPreviewTest(Case):
    def test_stats_come_from_the_last_30_days(self):
        old = timeutil.day_bounds("2026-10-01")[0]
        mid = timeutil.day_bounds("2026-11-10")[0]
        self.seg(0, 600)
        self.seg(100, 400, base=mid)
        self.seg(0, 5000, base=old)
        r = self.rule({"app": "vscode"})
        other = self.rule({"app": "chrome"})
        stats = resolver.rule_stats(self.conn, self.cfg, today=DAY)
        self.assertEqual(stats[r["id"]], {"seconds_30d": 900, "last_matched_ts": self.ds + 600})
        self.assertNotIn(other["id"], stats)
        listed = rules.list_rules(self.conn, self.cfg, today=DAY)
        self.assertEqual({x["id"]: x["stats"] for x in listed}[r["id"]]["seconds_30d"], 900)
        self.assertEqual({x["id"]: x["stats"] for x in listed}[other["id"]], {"seconds_30d": 0, "last_matched_ts": 0})
        stats = resolver.rule_stats(self.conn, self.cfg, today="2026-12-20")  # 03 Dec is inside, 10 Nov is not
        self.assertEqual(stats[r["id"]]["seconds_30d"], 600)
        self.assertEqual(resolver.rule_stats(self.conn, self.cfg, today="2027-02-01"), {})

    def test_stats_count_rule_matches_even_when_a_manual_assignment_wins(self):
        self.seg(0, 600)
        r = self.rule({"app": "vscode"})
        self.manual(0, 300, wid=5)
        self.assertEqual(resolver.rule_stats(self.conn, self.cfg, today=DAY)[r["id"]]["seconds_30d"], 600)

    def test_preview_counts_only_time_the_rule_would_resolve(self):
        d2s = timeutil.day_bounds(DAY2)[0]
        self.seg(0, 1000)
        self.seg(1000, 1500, "vscode|project=harbor")
        self.seg(2000, 2600, "chrome|domain=github.com")
        self.seg(0, 3600, base=d2s)
        self.manual(100, 200, wid=5)               # a one-off beats any rule
        self.push([(300, 400)], wid=6)             # pushed time is untouched
        cand = {"clauses": [{"app": "vscode", "project": "atlas"}], "action": "assign", "wp": {"id": 1}}
        out = rules.rule_preview(self.conn, self.cfg, cand, DAY, DAY2)
        self.assertEqual(out, {"seconds": 800 + 3600, "days": {DAY: 800, DAY2: 3600}, "unpushed_days": 2})
        out = rules.rule_preview(self.conn, self.cfg, cand, DAY, DAY)
        self.assertEqual(out["days"], {DAY: 800})
        self.assertEqual(rules.rule_preview(self.conn, self.cfg, dict(cand, applies_from=DAY2), DAY, DAY2)["days"],
                         {DAY2: 3600})
        self.assertEqual(rules.rule_preview(self.conn, self.cfg, dict(cand, clauses=[{"app": "vscode"}]), DAY, DAY)["seconds"], 1300)
        self.assertEqual(rules.rule_preview(self.conn, self.cfg, {"clauses": [{"app": "terminal"}], "action": "ignore"},
                                            DAY, DAY2), {"seconds": 0, "days": {}, "unpushed_days": 0})

    def test_preview_respects_competing_rules_and_edit_previews(self):
        self.seg(0, 1000)
        specific = self.rule({"app": "vscode", "project": "atlas"}, wid=1)
        general = self.rule({"app": "vscode"}, wid=2)
        # a new general rule loses to the existing specific one; an equally specific new rule wins ties (newest)
        self.assertEqual(rules.rule_preview(self.conn, self.cfg, {"clauses": [{"app": "vscode"}], "action": "ignore"},
                                            DAY, DAY)["seconds"], 0)
        same = {"clauses": [{"app": "vscode", "project": "atlas"}], "action": "ignore"}
        self.assertEqual(rules.rule_preview(self.conn, self.cfg, same, DAY, DAY)["seconds"], 1000)
        # existing rules by id: what they currently win
        self.assertEqual(rules.rule_preview(self.conn, self.cfg, specific["id"], DAY, DAY)["seconds"], 1000)
        self.assertEqual(rules.rule_preview(self.conn, self.cfg, general["id"], DAY, DAY)["seconds"], 0)
        # editing the general rule to be specific (id + fields) previews its replacement
        edit = {"id": general["id"], "clauses": [{"app": "vscode", "project": "atlas", "title": op("contains", "zz")}]}
        self.assertEqual(rules.rule_preview(self.conn, self.cfg, edit, DAY, DAY)["seconds"], 0)
        with self.assertRaises(rules.RuleNotFound):
            rules.rule_preview(self.conn, self.cfg, 999, DAY, DAY)
        with self.assertRaises(ValueError):
            rules.rule_preview(self.conn, self.cfg, {"clauses": [{"evil": "x"}], "action": "ignore"}, DAY, DAY)
        with self.assertRaises(ValueError):
            rules.rule_preview(self.conn, self.cfg, "7", DAY, DAY)

    def test_matching_ranges_for_persist_false_assignments(self):
        self.seg(0, 500)
        self.seg(500, 800)
        self.seg(800, 900, "vscode|project=harbor")
        self.seg(900, 1000, "idle")
        self.push([(200, 300)])
        out = resolver.matching_ranges(self.conn, self.cfg, [{"app": "vscode", "project": "atlas"}], DAY, DAY)
        self.assertEqual([(r["start"] - self.ds, r["end"] - self.ds, r["track"]) for r in out],
                         [(0, 200, "foreground"), (300, 800, "foreground")])
        with self.assertRaises(ValueError):
            resolver.matching_ranges(self.conn, self.cfg, [{"evil": "x"}], DAY, DAY)

    def test_matching_ranges_cut_to_a_time_window(self):
        self.seg(0, 500)
        self.seg(500, 800, "vscode|project=harbor")
        self.seg(800, 1200)
        self.push([(1000, 1100)])
        atlas = [{"app": "vscode", "project": "atlas"}]
        out = resolver.matching_ranges(self.conn, self.cfg, atlas, DAY, DAY, ts_from=self.ds + 300, ts_to=self.ds + 1050)
        self.assertEqual([(r["start"] - self.ds, r["end"] - self.ds) for r in out], [(300, 500), (800, 1000)])
        # a window with no matching time, and one that only touches a slice
        self.assertEqual(resolver.matching_ranges(self.conn, self.cfg, atlas, DAY, DAY, ts_from=self.ds + 500, ts_to=self.ds + 800), [])
        self.assertEqual(resolver.matching_ranges(self.conn, self.cfg, atlas, DAY, DAY, ts_from=self.ds + 500, ts_to=self.ds + 500.0000001), [])


class AssignmentHistoryTest(Case):
    """``assignment_history``: what earlier days say about which context belongs to which work package."""

    def history(self, a=DAY, b=DAY2, **kw):
        return resolver.assignment_history(self.conn, self.cfg, a, b, enrich=FakeEnrich, **kw)

    def setUp(self):
        super().setUp()
        d2 = timeutil.day_bounds(DAY2)[0]
        # day 1: atlas 1 h goes to WP 10 through a rule, 10 min of github are manual to WP 11, 5 min of terminal stay unassigned
        self.seg(0, 3600)
        self.seg(3600, 4200, "chrome|domain=github.com")
        self.seg(4200, 4500, "terminal|cwd=/x")
        self.rule({"app": "vscode", "project": "atlas"}, wid=10)
        self.manual(3600, 4200, 11)
        # day 2: atlas 30 min again (the rule), github 10 min unassigned, a 30 s blip that is too short to count
        self.seg(0, 1800, base=d2)
        self.seg(1800, 2400, "chrome|domain=github.com", base=d2)
        self.seg(2400, 2430, "terminal|cwd=/x", base=d2)

    def by_label(self, out):
        return {p["label"]: p for p in out["patterns"]}

    def test_patterns_say_which_work_package_a_context_went_to_and_how(self):
        out = self.history()
        self.assertEqual((out["from"], out["to"], out["days_with_data"]), (DAY, DAY2, 2))
        pats = self.by_label(out)
        atlas = pats["atlas"]
        self.assertEqual((atlas["app"], atlas["clause"], atlas["days"], atlas["seconds"]), ("vscode", {"app": "vscode", "project": "atlas"}, 2, 5400))
        (wp,) = atlas["assigned"]
        self.assertEqual((wp["wp_id"], wp["seconds"], wp["days"], wp["via"]), (10, 5400, 2, {"rule": 5400}))
        self.assertEqual(atlas["unassigned_s"], 0)
        github = pats["github.com"]
        self.assertEqual((github["seconds"], github["unassigned_s"]), (1200, 600))
        (gwp,) = github["assigned"]
        self.assertEqual((gwp["wp_id"], gwp["seconds"], gwp["via"]), (11, 600, {"manual": 600}))

    def test_short_nodes_and_other_filters(self):
        pats = self.by_label(self.history())
        terminal = pats["/x"]
        self.assertEqual((terminal["days"], terminal["seconds"], terminal["assigned"]), (1, 300, []), "the 30 s blip of day 2 is below the 2 min floor")
        self.assertEqual(sorted(p["label"] for p in self.history(min_seconds=600)["patterns"]), ["atlas", "github.com"])
        self.assertEqual([p["label"] for p in self.history(max_patterns=1)["patterns"]], ["atlas"], "the largest are kept")

    def test_excluded_apps_never_appear(self):
        out = self.history(exclude_apps=["vscode", "Chrome"])
        self.assertTrue(out["patterns"])
        self.assertFalse({p["app"] for p in out["patterns"]} & {"vscode", "chrome"})

    def test_with_outcomes_lists_every_work_package_of_a_node(self):
        self.manual(0, 600, 12)  # the first 10 min of atlas on day 1 go to another work package: it beats the rule
        tree = resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich, with_outcomes=True)
        node = next(n for g in tree["groups"] if g["app"] == "vscode" for n in g["nodes"])
        self.assertEqual([(o["state"], o["wp_id"], o["seconds"]) for o in node["outcomes"]], [("assigned", 10, 3000), ("assigned", 12, 600)])
        self.assertEqual(node["outcomes"][1]["via"], {"manual": 600})
        plain = resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich)
        self.assertNotIn("outcomes", plain["groups"][0]["nodes"][0])

    def test_an_empty_range_is_an_empty_history(self):
        out = self.history("2026-11-01", "2026-11-02")
        self.assertEqual((out["days_with_data"], out["patterns"]), (0, []))


# --------------------------------------------------------------------------- caching and performance


class CacheTest(Case):
    def counting(self):
        calls = {"base": 0, "final": 0}
        orig_base, orig_final = resolver._build_base, resolver._resolve_final

        def base(*a, **k):
            calls["base"] += 1
            return orig_base(*a, **k)

        def final(*a, **k):
            calls["final"] += 1
            return orig_final(*a, **k)

        resolver._build_base, resolver._resolve_final = base, final
        self.addCleanup(lambda: (setattr(resolver, "_build_base", orig_base), setattr(resolver, "_resolve_final", orig_final)))
        return calls

    def test_cache_reuse_and_invalidation(self):
        self.seg(0, 600)
        r = self.rule({"app": "vscode"}, wid=10)
        calls = self.counting()
        first = self.day_doc()
        self.assertEqual(calls, {"base": 1, "final": 1})
        resolver.days_summary(self.conn, self.cfg, DAY, DAY)
        resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich)
        resolver.assigned_intervals(self.conn, self.cfg, DAY, DAY)
        self.assertEqual(calls, {"base": 1, "final": 1})
        resolver.rule_stats(self.conn, self.cfg, today=DAY)       # the 29 other days are empty: no work at all
        resolver.rule_stats(self.conn, self.cfg, today=DAY)
        self.assertEqual(calls, {"base": 1, "final": 1})
        self.assertEqual(self.day_doc(), first)
        # a new connection (a new request) sees the same cache
        conn2 = db.connect(Path(self.tmp.name) / "t.db")
        try:
            resolver.build_day(conn2, self.cfg, DAY, enrich=FakeEnrich)
        finally:
            conn2.close()
        self.assertEqual(calls, {"base": 1, "final": 1})
        # a rule change re-resolves (stage 2 only)
        rules.update_rule(self.conn, r["id"], wp={"id": 11}, from_day=None)
        self.assertEqual(self.slices()[0]["assignment"]["wp_id"], 11)
        self.assertEqual(calls, {"base": 1, "final": 2})
        # the same rule edit in the same clock tick still invalidates (generation counter)
        rules.update_rule(self.conn, r["id"], wp={"id": 12}, from_day=None, now=self.t)
        rules.update_rule(self.conn, r["id"], wp={"id": 13}, from_day=None, now=self.t)
        self.assertEqual(self.slices()[0]["assignment"]["wp_id"], 13)
        # data changes re-read the day: growth of the open row (same id, new end_ts)
        base_calls = calls["base"]
        self.conn.execute("UPDATE segments SET end_ts = end_ts + 100")
        self.assertEqual(self.slices()[0]["seconds"], 700)
        self.assertEqual(calls["base"], base_calls + 1)
        # a title upgrade of a meeting in place
        self.meeting(1000, 1100, title="Call")
        self.assertEqual(self.slices()[-1]["title"], "Call")
        self.conn.execute("UPDATE meetings SET title='Weekly sync', ctx_key='meeting|teams|Weekly sync'")
        self.assertEqual(self.slices()[-1]["ctx_key"], "meeting|teams|Weekly sync")
        # manual / push / config changes
        self.manual(0, 100, wid=3)
        self.assertEqual(self.outcome(self.slices()[0]), ("manual", "assign", 3))
        self.push([(0, 50)], wid=4)
        self.assertTrue(self.slices()[0]["pushed"])
        self.conn.execute("UPDATE pushes SET status='released'")
        self.assertFalse(self.slices()[0]["pushed"])
        self.set_cfg(meeting_overrides_foreground=False)
        self.assertEqual(sum(1 for s in self.slices() if s["track"] == "meeting"), 0)

    def test_a_same_length_meeting_rename_is_visible_at_once(self):
        self.seg(0, 3000)
        mid = self.meeting(1000, 2000, title="Alpha1")
        self.rule({"app": "meeting", "meeting": op("contains", "alpha")}, wid=10)
        before = [s for s in self.slices() if s["track"] == "meeting"]
        self.assertEqual((before[0]["title"], before[0]["assignment"]["wp_id"]), ("Alpha1", 10))
        self.conn.execute("UPDATE meetings SET title='Betaa1', label='Meeting · Betaa1', ctx_key='meeting|teams|Betaa1',"
                          " facets=? WHERE id=?", (json.dumps({"app": "meeting", "track": "meeting", "meeting_app": "teams",
                                                               "meeting": "Betaa1"}), mid))
        after = [s for s in self.slices() if s["track"] == "meeting"]
        self.assertEqual((after[0]["title"], after[0]["assignment"]), ("Betaa1", None))
        # a later, unrelated rule write must not bring the stale base back
        self.rule({"app": "vscode", "project": "zzz"}, wid=11)
        self.assertEqual([s["title"] for s in self.slices() if s["track"] == "meeting"], ["Betaa1"])
        self.assertEqual(self.day_doc()["totals"]["assigned_s"], 0)

    def test_a_meeting_shifted_without_changing_length_or_the_last_end_is_visible_at_once(self):
        self.seg(0, 3000)
        a = self.meeting(1000, 1600, title="Alpha")
        self.meeting(1800, 2000, title="Later")   # keeps max(end_ts), the count and max(id) of the day unchanged
        first = [(round(s["start"] - self.ds), s["title"]) for s in self.slices() if s["track"] == "meeting"]
        self.assertIn((1000, "Alpha"), first)
        self.conn.execute("UPDATE meetings SET start_ts = start_ts + 100, end_ts = end_ts + 100 WHERE id = ?", (a,))
        again = [(round(s["start"] - self.ds), s["title"]) for s in self.slices() if s["track"] == "meeting"]
        self.assertIn((1100, "Alpha"), again)
        self.assertNotIn((1000, "Alpha"), again)

    def test_concurrent_cold_readers_of_one_day_build_it_once(self):
        import threading
        self.seg(0, 600)
        orig = resolver._build_base
        guard, built = threading.Lock(), {"n": 0}

        def slow(*a, **k):
            with guard:
                built["n"] += 1
            time.sleep(0.3)  # keep the first builder busy long enough for the others to arrive
            return orig(*a, **k)

        resolver._build_base = slow
        self.addCleanup(setattr, resolver, "_build_base", orig)
        results, errors = [], []

        def reader():
            conn = db.connect(Path(self.tmp.name) / "t.db")
            try:
                results.append(len(resolver.timeline_slices(conn, self.cfg, DAY)))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=reader) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(results, [1] * 6)
        self.assertEqual(built["n"], 1)

    def test_a_failed_build_does_not_block_or_poison_the_next_reader(self):
        self.seg(0, 600)
        orig = resolver._build_base
        state = {"n": 0}

        def flaky(*a, **k):
            state["n"] += 1
            if state["n"] == 1:
                raise RuntimeError("boom")
            return orig(*a, **k)

        resolver._build_base = flaky
        self.addCleanup(setattr, resolver, "_build_base", orig)
        with self.assertRaises(RuntimeError):
            self.slices()
        self.assertEqual(len(self.slices()), 1)

    def test_the_cache_budget_is_bounded_in_slices_and_old_days_are_evicted_first(self):
        old_budget = resolver._CACHE_BUDGET
        resolver._CACHE_BUDGET = 40
        self.addCleanup(setattr, resolver, "_CACHE_BUDGET", old_budget)
        for i in range(30):  # 30 days of 6 slices each (a base and a final copy: 12 units per day)
            day = timeutil.add_days(DAY, -i)
            ds, _ = timeutil.day_bounds(day)
            for k in range(6):
                self.seg(k * 100, k * 100 + 100, ctx=("vscode|project=atlas" if k % 2 else "vscode|project=harbor"), base=ds)
            resolver.timeline_slices(self.conn, self.cfg, day)
        self.assertLessEqual(resolver._days_size, 40 + 14)
        self.assertEqual(sum(e["size"] for e in resolver._days.values()), resolver._days_size)
        self.assertLessEqual(len(resolver._days), 5)

    def test_the_default_budget_keeps_a_sweep_of_22_dense_days_cached(self):
        # 4800 stage-1 slices + 4800 final slices + 1 per day: a sweep that does not fit is rebuilt on every pass
        self.assertGreaterEqual(resolver._CACHE_BUDGET, 22 * (2 * 4800 + 1))
        self.assertLessEqual(resolver._CACHE_BUDGET, 300_000)   # and stays well under the 400k that held 650 MB

    def test_returned_documents_can_be_mutated_without_corrupting_the_cache(self):
        self.seg(0, 600)
        self.rule({"app": "vscode"}, wid=10)
        sl = self.slices()
        sl[0]["facets"]["app"] = "evil"
        sl[0]["assignment"]["wp_id"] = 666
        sl[0]["seconds"] = -1
        again = self.slices()
        self.assertEqual((again[0]["facets"]["app"], again[0]["assignment"]["wp_id"], again[0]["seconds"]), ("vscode", 10, 600))
        doc = self.day_doc()
        doc["slices"][0]["assignment"]["wp_id"] = 7
        doc["totals"]["tracked_s"] = 0
        self.assertEqual(self.day_doc()["slices"][0]["assignment"]["wp_id"], 10)

    def _many_days_without_cache(self, n):
        """``n`` days alternating atlas / harbor (and, in Chrome, a different repository each day), with the day cache
        unable to keep earlier days alive, so their slices and facets are freed while the range is still being read."""
        old_budget = resolver._CACHE_BUDGET
        resolver._CACHE_BUDGET = 0
        self.addCleanup(setattr, resolver, "_CACHE_BUDGET", old_budget)
        days = [timeutil.add_days(DAY, -i) for i in range(n)]
        for i, day in enumerate(days):
            ds, _ = timeutil.day_bounds(day)
            self.seg(0, 600, "vscode|project=atlas" if i % 2 == 0 else "vscode|project=harbor", base=ds)
            self.seg(600, 900, "chrome|domain=github.com", base=ds,
                     facets={"app": "chrome", "domain": "github.com", "url": "https://github.com/acme/repo%d/pull/%d" % (i, i)})
        return days

    def test_matching_ranges_never_reuse_a_result_of_a_freed_day(self):
        # the memo of the range was keyed on id(facets): a later day could reuse the id of an earlier day's freed facets
        # and inherit its match
        days = self._many_days_without_cache(40)
        for cache_off in (False, True):
            with self.subTest(cache_off=cache_off):
                resolver.invalidate_caches()
                if cache_off:
                    orig = resolver._db_key
                    resolver._db_key = lambda conn: None
                    self.addCleanup(setattr, resolver, "_db_key", orig)
                out = resolver.matching_ranges(self.conn, self.cfg, [{"app": "vscode", "project": "atlas"}],
                                               days[-1], days[0])
                got = sorted(timeutil.local_day(r["start"]) for r in out)
                self.assertEqual(got, sorted(d for i, d in enumerate(days) if i % 2 == 0))

    def test_the_activities_tree_never_reuses_details_of_a_freed_day(self):
        days = self._many_days_without_cache(40)
        orig_key, orig_final = resolver._db_key, resolver._final
        recycled: dict = {}

        def final(env, day):
            # CPython hands the address of a freed object to the next one: an uncached day is freed once the next day
            # is read, so simulate it deterministically by giving the Chrome facets of every day the same dict object
            fin = orig_final(env, day)
            for g in fin.groups.values():
                if g["app"] == "chrome":
                    recycled.clear()
                    recycled.update(g["facets"])
                    g["facets"] = recycled
            return fin

        resolver._db_key, resolver._final = (lambda conn: None), final
        self.addCleanup(lambda: (setattr(resolver, "_db_key", orig_key), setattr(resolver, "_final", orig_final)))
        tree = resolver.activities_tree(self.conn, self.cfg, days[-1], days[0], enrich=FakeEnrich)
        chrome = [g for g in tree["groups"] if g["app"] == "chrome"][0]["nodes"][0]
        repos = sorted(c["label"] for c in chrome["children"])
        self.assertEqual(repos, sorted("acme/repo%d" % i for i in range(40)))
        self.assertTrue(all(c["seconds"] == 300 for c in chrome["children"]))

    def test_different_databases_never_share_cached_days(self):
        self.seg(0, 600)
        self.assertEqual(len(self.slices()), 1)
        other = db.connect(Path(self.tmp.name) / "other.db")
        try:
            self.assertEqual(resolver.timeline_slices(other, self.cfg, DAY), [])
        finally:
            other.close()

    def test_empty_days_cost_nothing_and_a_400_day_summary_is_fast(self):
        self.seg(0, 600)
        self.manual(0, 100, wid=1)  # manual ranges alone (no segment or meeting) never produce slices
        calls = self.counting()
        start = time.perf_counter()
        days = resolver.days_summary(self.conn, self.cfg, "2026-01-01", "2027-02-04")
        self.assertLess(time.perf_counter() - start, 2.0)
        self.assertEqual(len(days), 400)
        self.assertEqual(sum(d["tracked_s"] for d in days), 600)
        self.assertEqual(calls, {"base": 1, "final": 1})
        empty = [d for d in days if d["date"] != DAY]
        self.assertTrue(all(d["tracked_s"] == 0 and d["pushable_s"] == 0 for d in empty))
        self.assertEqual(resolver.timeline_slices(self.conn, self.cfg, "2026-05-05"), [])

    def test_in_memory_databases_work_without_caching(self):
        conn = db.connect(":memory:")
        try:
            conn.execute("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets) VALUES(?,?,?,?,?,?,?,?)",
                         (DAY, self.ds, self.ds + 10, "active", "vscode", "L", "k", '{"app":"vscode"}'))
            self.assertEqual(len(resolver.timeline_slices(conn, self.cfg, DAY)), 1)
            conn.execute("UPDATE segments SET end_ts = end_ts + 5")
            self.assertEqual(resolver.timeline_slices(conn, self.cfg, DAY)[0]["seconds"], 15)
        finally:
            conn.close()

    def test_twenty_thousand_segments_build_a_day_well_under_two_seconds(self):
        self.conn.execute("BEGIN")
        n = 20000
        rows = []
        for i in range(n):
            project = "p%d" % (i % 200)
            rows.append((DAY, self.ds + i * 4, self.ds + i * 4 + 4, "active", "vscode", "VS Code · " + project,
                         "vscode|project=" + project, json.dumps({"app": "vscode", "project": project, "branch": "b%d" % (i % 7)}),
                         "t%d" % (i % 13)))
        self.conn.executemany("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets,title) VALUES(?,?,?,?,?,?,?,?,?)", rows)
        self.conn.execute("COMMIT")
        for i in range(0, 200, 4):
            self.rule({"app": "vscode", "project": "p%d" % i}, wid=100 + i)
        self.rule({"app": "vscode", "project": "p1", "branch": "b1"}, action="ignore")
        for i in range(6):
            self.meeting(1000 + i * 5000, 1600 + i * 5000, title="m%d" % i)
        self.manual(50, 90000, wid=3, track="meeting")
        self.push([(100, 200), (5000, 5200)], wid=77)
        start = time.perf_counter()
        doc = resolver.build_day(self.conn, self.cfg, DAY, enrich=FakeEnrich)
        cold = time.perf_counter() - start
        self.assertLess(cold, 2.0)
        start = time.perf_counter()
        resolver.build_day(self.conn, self.cfg, DAY, enrich=FakeEnrich)
        warm = time.perf_counter() - start
        self.assertLess(warm, cold + 0.5)
        self.assertEqual(doc["totals"]["tracked_s"], n * 4)
        self.assertGreater(len(doc["slices"]), 100)
        # stats, summary and tree reuse the cached resolution instead of re-resolving
        calls = {"n": 0}
        orig = resolver._resolve_final
        resolver._resolve_final = lambda *a, **k: (calls.__setitem__("n", calls["n"] + 1), orig(*a, **k))[1]
        try:
            start = time.perf_counter()
            resolver.rule_stats(self.conn, self.cfg, today=DAY)
            resolver.days_summary(self.conn, self.cfg, DAY, DAY)
            resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich)
            self.assertLess(time.perf_counter() - start, 1.0)
        finally:
            resolver._resolve_final = orig
        self.assertEqual(calls["n"], 0)  # the loaded day is cached and the 29 empty days need no resolution


# --------------------------------------------------------------------------- properties against an independent oracle


MINUTE = 60.0
CELLS = 480  # an 8 hour window starting at 08:00

SEG_CTXS = [
    ("vscode|project=atlas", "vscode", {"app": "vscode", "project": "atlas", "branch": "task/a"}),
    ("vscode|project=atlas", "vscode", {"app": "vscode", "project": "atlas", "branch": "task/b"}),
    ("vscode|project=harbor", "vscode", {"app": "vscode", "project": "harbor"}),
    ("chrome|domain=github.com", "chrome", {"app": "chrome", "domain": "github.com", "url": "https://github.com/o/r/pull/1"}),
    ("chrome|domain=github.com", "chrome", {"app": "chrome", "domain": "github.com", "url": "https://github.com/o/r/pull/2"}),
    ("chrome|domain=wiki.x", "chrome", {"app": "chrome", "domain": "wiki.x"}),
    ("chrome|unmatched", "chrome", {"app": "chrome"}),
    ("terminal|cwd=/x", "terminal", {"app": "terminal", "cwd": "/x"}),
    ("kiply", "private", {"app": "private"}),
]
MEETING_TITLES = ["Weekly sync", "Call", "Retro", "Customer visit"]
RULE_CLAUSES = [
    {"app": "vscode"}, {"app": "vscode", "project": "atlas"}, {"app": "vscode", "project": "atlas", "branch": "task/a"},
    {"app": "chrome", "domain": "github.com"},
    {"app": "chrome", "domain": "github.com", "url": op("prefix", "github.com/o/r/pull/1")},
    {"app": "meeting"}, {"app": "meeting", "meeting": op("contains", "week")}, {"app": "terminal"},
    {"track": "meeting"}, {"app": "chrome", "url": op("contains", "pull")}, {"app": "idle"}, {"app": "locked"},
]


def gen_case(rnd, ds):
    """A random day on a one-minute grid (all boundaries are minute multiples so a per-minute oracle is exact)."""
    t0 = ds + 8 * 3600

    def cell(i):
        return t0 + i * MINUTE

    case = {"segs": [], "mts": [], "mans": [], "pushes": [], "rules": []}
    cur = 0
    while cur < CELLS - 1:
        cur += rnd.choice([0, 0, 0, 1, 2, 5]) if case["segs"] else rnd.randint(0, 10)
        n = rnd.randint(1, 25)
        if cur >= CELLS:
            break
        r = rnd.random()
        if r < 0.12:
            ctx = ("idle", "idle", {"app": "idle"})
            kind = "idle"
        elif r < 0.18:
            ctx = ("locked", "locked", {"app": "locked"})
            kind = "locked"
        else:
            ctx = rnd.choice(SEG_CTXS)
            kind = "active"
        case["segs"].append({"start": cell(cur), "end": cell(min(CELLS, cur + n)), "kind": kind, "ctx": ctx[0],
                             "app": ctx[1], "facets": ctx[2]})
        cur += n
    for _ in range(rnd.randint(0, 2)):  # defensive overlaps: a later start inside an earlier segment
        if case["segs"]:
            base = rnd.choice(case["segs"])
            a = rnd.randint(1, 10)
            if base["start"] + (a + 1) * MINUTE < base["end"]:
                ctx = rnd.choice(SEG_CTXS)
                case["segs"].append({"start": base["start"] + a * MINUTE, "end": base["start"] + (a + rnd.randint(1, 8)) * MINUTE,
                                     "kind": "active", "ctx": ctx[0], "app": ctx[1], "facets": ctx[2]})
    starts = set(s["start"] for s in case["segs"])
    assert len(starts) == len(case["segs"]) or True
    used_starts = set()
    for _ in range(rnd.randint(0, 4)):
        a = rnd.randint(0, CELLS - 2)
        while cell(a) in used_starts:
            a += 1
        used_starts.add(cell(a))
        title = rnd.choice(MEETING_TITLES)
        manual = rnd.random() < 0.3
        case["mts"].append({"start": cell(a), "end": cell(min(CELLS, a + rnd.randint(1, 40))), "title": title,
                            "manual": manual})
    for i in range(rnd.randint(0, 5)):
        a = rnd.randint(0, CELLS - 2)
        case["mans"].append({"start": cell(a), "end": cell(min(CELLS, a + rnd.randint(1, 60))),
                             "track": rnd.choice(["any", "any", "foreground", "meeting"]),
                             "action": rnd.choice(["assign", "assign", "ignore"]), "wp": rnd.randint(1, 3),
                             "created": 100.0 + i * 3 + rnd.random() * 0.5 + i})
    cursor = 0
    for p in range(rnd.randint(0, 2)):
        ivs = []
        for _ in range(rnd.randint(1, 2)):
            a = cursor + rnd.randint(0, 60)
            b = a + rnd.randint(1, 40)
            if b >= CELLS:
                break
            ivs.append((cell(a), cell(b), rnd.choice(["foreground", "meeting"])))
            cursor = b + 1
        if ivs:
            case["pushes"].append({"wp": 50 + p, "status": rnd.choice(["pending", "created", "unknown", "failed", "released"]),
                                   "intervals": ivs})
    for i in range(rnd.randint(0, 5)):
        clauses = rnd.sample(RULE_CLAUSES, rnd.randint(1, 2))
        window = rnd.choice([(None, None)] * 4 + [(DAY, None), ("2026-12-04", None), (None, DAY), (None, "2026-12-02"),
                                                    (DAY, DAY), ("2026-12-02", "2026-12-04")])
        case["rules"].append({"clauses": clauses, "action": rnd.choice(["assign", "assign", "ignore"]), "wp": 10 + i,
                              "priority": rnd.choice([0, 0, 0, 1]), "updated_at": 500.0 + i * 7 + rnd.random(),
                              "applies_from": window[0], "applies_until": window[1]})
    case["overrides"] = rnd.random() < 0.7
    case["count_locked"] = rnd.random() < 0.3
    return case


def load_case(conn, case, order_rnd):
    """Insert a generated case; the insertion order is shuffled (ids differ, content does not)."""
    day = DAY
    items = ([("seg", s) for s in case["segs"]] + [("mt", m) for m in case["mts"]] + [("man", m) for m in case["mans"]]
             + [("push", p) for p in case["pushes"]] + [("rule", r) for r in case["rules"]])
    order_rnd.shuffle(items)
    for kind, it in items:
        if kind == "seg":
            conn.execute("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets,title) VALUES(?,?,?,?,?,?,?,?,?)",
                         (day, it["start"], it["end"], it["kind"], it["app"], "L " + it["ctx"], it["ctx"], json.dumps(it["facets"]), None))
        elif kind == "mt":
            facets = {"app": "meeting", "track": "meeting", "meeting_app": "manual" if it["manual"] else "teams", "meeting": it["title"]}
            conn.execute("INSERT INTO meetings(day,start_ts,end_ts,app,title,label,ctx_key,facets,evidence,closed) VALUES(?,?,?,?,?,?,?,?,?,1)",
                         (day, it["start"], it["end"], "manual" if it["manual"] else "teams", it["title"], "M " + it["title"],
                          "meeting|%s|%s" % ("manual" if it["manual"] else "teams", it["title"]), json.dumps(facets),
                          json.dumps(["manual"] if it["manual"] else ["title"])))
        elif kind == "man":
            wp = {"id": it["wp"], "key": "M-%d" % it["wp"], "subject": "man"} if it["action"] == "assign" else None
            rules.add_manual_assignments(conn, [{"start": it["start"], "end": it["end"], "track": it["track"]}],
                                         it["action"], wp, now=it["created"])
        elif kind == "push":
            cur = conn.execute("INSERT INTO pushes(batch_id,created_at,spent_on,wp_id,wp_key,wp_subject,hours,seconds,status)"
                               " VALUES('b',1,?,?,?,?,1,3600,?)", (day, it["wp"], "P-%d" % it["wp"], "ledger", it["status"]))
            for a, b, tr in it["intervals"]:
                conn.execute("INSERT INTO pushed_intervals(push_id,start_ts,end_ts,track) VALUES(?,?,?,?)", (cur.lastrowid, a, b, tr))
        else:
            wp = {"id": it["wp"], "key": "R-%d" % it["wp"], "subject": "rule"} if it["action"] == "assign" else None
            rules.create_rule(conn, action=it["action"], clauses=it["clauses"], wp=wp, priority=it["priority"],
                              applies_from=it["applies_from"], applies_until=it["applies_until"], now=it["updated_at"])


def oracle_cells(case, day=DAY):
    """Per-minute expected outcome, written independently of resolver.py from the SPEC 5.4 text."""
    ds, _ = timeutil.day_bounds(day)
    t0 = ds + 8 * 3600
    rule_list = [{"id": i + 1, "enabled": True, "priority": r["priority"], "updated_at": r["updated_at"],
                  "created_at": r["updated_at"], "applies_from": r["applies_from"], "applies_until": r["applies_until"], "clauses": r["clauses"],
                  "_src": r} for i, r in enumerate(case["rules"])]
    out = {}
    for c in range(CELLS):
        t = t0 + c * MINUTE
        segs = [s for s in case["segs"] if s["start"] <= t < s["end"]]
        seg = max(segs, key=lambda s: s["start"]) if segs else None
        mts = [m for m in case["mts"] if m["start"] <= t < m["end"]]
        mt = max(mts, key=lambda m: (m["manual"], m["start"])) if mts else None  # SPEC 5.4: a manual block outranks
        if seg and seg["kind"] == "locked" and not case["count_locked"] and not (mt and mt["manual"]):
            pick = "seg"  # locked wins, except under a block the user drew by hand
        elif mt and (mt["manual"] or case["overrides"]):
            pick = "mt"
        elif seg:
            pick = "seg"
        else:
            continue
        if pick == "mt":
            track, kind, ctx = "meeting", "active", "meeting|%s|%s" % ("manual" if mt["manual"] else "teams", mt["title"])
            facets = {"app": "meeting", "track": "meeting", "meeting_app": "manual" if mt["manual"] else "teams",
                      "meeting": mt["title"]}
        else:
            track, kind, ctx = "foreground", seg["kind"], seg["ctx"]
            facets = dict(seg["facets"], track="foreground")
        sys_ = ctx == "kiply"
        outcome, pushed, billable = None, False, False
        if kind == "active" and not sys_:
            pushes = [(p, iv) for p in case["pushes"] if p["status"] in ("pending", "created", "unknown")
                      for iv in p["intervals"] if iv[0] <= t < iv[1]]
            mans = [m for m in case["mans"] if m["start"] <= t < m["end"] and m["track"] in ("any", track)]
            if pushes:
                outcome, pushed = ("push", "assign", pushes[0][0]["wp"]), True
            elif mans:
                m = max(mans, key=lambda m: m["created"])
                outcome = ("manual", m["action"], m["wp"] if m["action"] == "assign" else None)
            else:
                rule = rules.find_rule(rule_list, facets, day)
                if rule:
                    src = rule["_src"]
                    outcome = ("rule", src["action"], src["wp"] if src["action"] == "assign" else None)
            billable = outcome is None or outcome[1] != "ignore"
        out[c] = {"track": track, "kind": kind, "ctx": ctx, "outcome": outcome, "pushed": pushed, "billable": billable,
                  "sys": sys_}
    return out


class PropertyTest(Case):
    def load(self, case, seed):
        self.cfg = config.deep_merge(config.DEFAULTS, {"meetings": {"meeting_overrides_foreground": case["overrides"],
                                                                    "count_while_locked": case["count_locked"]}})
        load_case(self.conn, case, random.Random(seed))
        resolver.invalidate_caches()

    def test_timeline_matches_the_oracle_and_the_invariants_hold(self):
        rnd = random.Random(20261203)
        for n in range(40):
            conn = db.connect(Path(self.tmp.name) / ("p%d.db" % n))
            original, self.conn = self.conn, conn
            try:
                self.check_case(n, gen_case(rnd, self.ds))
            finally:
                self.conn = original
                conn.close()

    def check_case(self, n, case):
        self.load(case, n)
        sl = self.slices()
        expected = oracle_cells(case)
        t0 = self.ds + 8 * 3600
        seen = {}
        prev_end = self.ds
        for s in sl:
            self.assertGreaterEqual(s["start"], prev_end, "slices overlap or are unordered")
            self.assertLess(s["start"], s["end"])
            prev_end = s["end"]
            self.assertEqual((s["start"] - t0) % MINUTE, 0)
            for c in range(int(round((s["start"] - t0) / MINUTE)), int(round((s["end"] - t0) / MINUTE))):
                seen[c] = s
        self.assertEqual(sorted(seen), sorted(expected), "covered minutes differ (case %d)" % n)
        for c, want in expected.items():
            s = seen[c]
            got = {"track": s["track"], "kind": s["kind"], "ctx": s["ctx_key"], "outcome": self.outcome(s),
                   "pushed": s["pushed"], "billable": s["billable"]}
            if want["kind"] != "active" or want["sys"]:
                want = dict(want, outcome=None, pushed=False, billable=False)
            self.assertEqual(got, {k: want[k] for k in got}, "minute %d of case %d" % (c, n))
        self.check_invariants(sl, n)

    def check_invariants(self, sl, n):
        doc = self.day_doc()
        ms = lambda x: int(round(x * 1000))  # noqa: E731
        t = doc["totals"]
        tracked = sum(ms(s["seconds"]) for s in sl)
        idle = sum(ms(s["seconds"]) for s in sl if s["kind"] == "idle")
        locked = sum(ms(s["seconds"]) for s in sl if s["kind"] == "locked")
        active = tracked - idle - locked
        ignored = sum(ms(s["seconds"]) for s in sl if s["kind"] == "active" and not s["billable"])
        assigned = sum(ms(s["seconds"]) for s in sl if s["billable"] and s["assignment"] and s["assignment"]["action"] == "assign")
        pushed = sum(ms(s["seconds"]) for s in sl if s["pushed"])
        meeting = sum(ms(s["seconds"]) for s in sl if s["track"] == "meeting")
        self.assertEqual(ms(t["tracked_s"]), tracked)
        self.assertEqual(ms(t["active_s"]), active)
        self.assertEqual(ms(t["idle_s"]), idle)
        self.assertEqual(ms(t["locked_s"]), locked)
        self.assertEqual(ms(t["ignored_s"]), ignored)
        self.assertEqual(ms(t["billable_s"]), active - ignored)
        self.assertEqual(ms(t["assigned_s"]), assigned)
        self.assertEqual(ms(t["unassigned_s"]), active - ignored - assigned)
        self.assertEqual(ms(t["pushed_s"]), pushed)
        self.assertEqual(ms(t["pushable_s"]), assigned - pushed)
        self.assertEqual(ms(t["meeting_s"]), meeting)
        self.assertLessEqual(pushed, assigned)
        self.assertLessEqual(tracked, ms(self.de - self.ds))
        for k, v in t.items():
            self.assertGreaterEqual(v, 0, k)
        summary = resolver.days_summary(self.conn, self.cfg, DAY, DAY)[0]
        for k in ("tracked_s", "assigned_s", "unassigned_s", "ignored_s", "idle_s", "meeting_s", "pushed_s", "pushable_s"):
            self.assertEqual(summary[k], t[k], k)
        # by_wp / by_app
        self.assertEqual(sum(ms(w["seconds"]) for w in doc["by_wp"]), assigned)
        self.assertEqual(sum(ms(w["pushed_s"]) for w in doc["by_wp"]), pushed)
        sys_ms = sum(ms(s["seconds"]) for s in sl if s["ctx_key"] == "kiply" and s["kind"] == "active")
        self.assertEqual(sum(ms(a["seconds"]) for a in doc["by_app"]), active - sys_ms)
        # the merged slices of build_day carry the same time
        self.assertEqual(sum(ms(s["seconds"]) for s in doc["slices"]), tracked)
        # tree identities
        tree = resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich)

        def walk(node):
            self.assertEqual(ms(node["seconds"]), ms(node["assigned_s"]) + ms(node["unassigned_s"]) + ms(node["ignored_s"]), node["id"])
            self.assertLessEqual(ms(node["pushed_s"]), ms(node["assigned_s"]), node["id"])
            for child in node["children"]:
                self.assertLessEqual(ms(child["seconds"]), ms(node["seconds"]), node["id"])
                walk(child)

        g_total = [0, 0, 0, 0]
        for g in tree["groups"]:
            self.assertEqual(ms(g["seconds"]), ms(g["assigned_s"]) + ms(g["unassigned_s"]) + ms(g["ignored_s"]))
            self.assertEqual(sum(ms(nd["seconds"]) for nd in g["nodes"]), ms(g["seconds"]))
            for node in g["nodes"]:
                walk(node)
            g_total[0] += ms(g["assigned_s"])
            g_total[1] += ms(g["unassigned_s"])
            g_total[2] += ms(g["ignored_s"])
            g_total[3] += ms(g["pushed_s"])
        self.assertEqual(g_total[0], assigned)
        self.assertEqual(g_total[1], active - ignored - assigned)
        self.assertEqual(g_total[2], ignored - sys_ms)
        self.assertEqual(g_total[3], pushed)
        # assigned intervals: disjoint, ordered, equal to the pushable time
        ivs = resolver.assigned_intervals(self.conn, self.cfg, DAY, DAY)
        last = 0
        for iv in ivs:
            self.assertGreaterEqual(iv.start_ts, last)
            last = iv.end_ts
        self.assertEqual(sum(ms(iv.seconds) for iv in ivs), assigned - pushed)

    def normalised(self, conn):
        sl = resolver.timeline_slices(conn, self.cfg, DAY)
        norm = []
        for s in sl:
            a = s["assignment"]
            norm.append((s["start"], s["end"], s["track"], s["kind"], s["ctx_key"],
                         None if a is None else (a["source"], a["action"], a["wp_id"], a["wp_key"], a["wp_label"]),
                         s["pushed"], s["billable"]))
        doc = resolver.build_day(conn, self.cfg, DAY, enrich=FakeEnrich)
        tree = resolver.activities_tree(conn, self.cfg, DAY, DAY, enrich=FakeEnrich)

        def strip(node):
            a = node["assignment"]
            return (node["id"], node["seconds"], node["assigned_s"], node["unassigned_s"], node["ignored_s"],
                    node["pushed_s"], None if a is None else (a["action"], a["wp_id"], a["mixed"]),
                    [strip(c) for c in node["children"]])

        return (norm, doc["totals"], [(w["wp_id"], w["seconds"], w["pushed_s"]) for w in doc["by_wp"]],
                [(g["app"], g["seconds"], [strip(n) for n in g["nodes"]]) for g in tree["groups"]])

    def test_results_do_not_depend_on_insertion_order(self):
        rnd = random.Random(777)
        for n in range(15):
            case = gen_case(rnd, self.ds)
            results = []
            for variant in range(3):
                conn = db.connect(Path(self.tmp.name) / ("o%d_%d.db" % (n, variant)))
                try:
                    self.cfg = config.deep_merge(config.DEFAULTS, {"meetings": {
                        "meeting_overrides_foreground": case["overrides"], "count_while_locked": case["count_locked"]}})
                    load_case(conn, case, random.Random(n * 10 + variant))
                    results.append(self.normalised(conn))
                finally:
                    conn.close()
            self.assertEqual(results[0], results[1], "case %d" % n)
            self.assertEqual(results[0], results[2], "case %d" % n)

    def test_no_double_counting_even_with_pathological_overlaps(self):
        rnd = random.Random(3)
        for _ in range(20):
            self.conn.execute("DELETE FROM segments")
            self.conn.execute("DELETE FROM meetings")
            resolver.invalidate_caches()
            for _ in range(60):
                a = rnd.uniform(-1000, 90000)
                self.seg(a, a + rnd.uniform(0.0004, 20000), rnd.choice(["vscode|project=atlas", "idle", "locked", "chrome|unmatched"]),
                         absolute=False)
            for _ in range(15):
                a = rnd.uniform(-1000, 90000)
                self.meeting(a, a + rnd.uniform(0.0004, 9000), manual=rnd.random() < 0.5)
            sl = self.slices()
            prev = self.ds
            for s in sl:
                self.assertGreaterEqual(s["start"], prev)
                prev = s["end"]
            self.assertLessEqual(sum(round(s["seconds"] * 1000) for s in sl), (self.de - self.ds) * 1000)
            t = self.day_doc()["totals"]
            ms = lambda x: int(round(x * 1000))  # noqa: E731
            self.assertEqual(ms(t["tracked_s"]), ms(t["active_s"]) + ms(t["idle_s"]) + ms(t["locked_s"]))


# --------------------------------------------------------------------------- integration with the real enrich module


@unittest.skipUnless((Path(__file__).resolve().parents[1] / "kiply" / "enrich" / "__init__.py").exists(),
                     "kiply.enrich is not present yet")
class RealEnrichIntegrationTest(Case):
    """The resolver against the real classifier: its clauses must validate, match, nest and resolve."""

    def setUp(self):
        super().setUp()
        from kiply import enrich

        self.enrich = enrich
        enrich.reset_caches()

    def win(self, wm, title, **kw):
        w = {"id": 1, "wm_class": wm, "app_id": None, "title": title, "pid": 4242, "workspace": 0, "minimized": False}
        w.update(kw)
        return w

    def tab(self, url, title, **extra):
        return {"url": url, "title": title, "window_type": "normal", "incognito": False, "audible": False,
                "instance": "i", "label": None, "active": True, **extra}

    def add(self, act, s, e, kind="active"):
        facets = dict(act.facets)
        self.conn.execute("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets,title) VALUES(?,?,?,?,?,?,?,?,?)",
                          (DAY, self.ds + s, self.ds + e, kind, act.app, act.label, act.ctx_key, json.dumps(facets),
                           facets.get("title")))

    def test_domain_children_add_up_to_the_domain_and_selecting_all_of_them_selects_all_of_it(self):
        """A domain's detail nodes must cover all of its time: repos, the "/" page and long (masked) repo names."""
        e = self.enrich
        gh = "https://github.com/"
        pages = {  # url -> seconds
            gh + "AcmeLabs/web-portal/pull/1614": 300,
            gh + "robinlee/notes": 180,
            gh: 140,  # the site's root page
            gh + "AcmeLabs/payment-gateway-server/pull/12": 420,  # 22 letters: the sessionizer masks it as "*"
            gh + "AcmeLabs/deploy-service": 60,
        }
        t = 0
        for url, seconds in pages.items():
            tab = self.tab(url, "page")
            act = e.classify(self.win("google-chrome", "page - Google Chrome"), tab, self.cfg)
            self.add(act, t, t + seconds)
            t += seconds
        total = sum(pages.values())
        chrome = [g for g in resolver.activities_tree(self.conn, self.cfg, DAY, DAY)["groups"] if g["app"] == "chrome"][0]
        (node,) = [n for n in chrome["nodes"] if n["clause"].get("domain") == "github.com"]
        self.assertEqual(node["seconds"], total)
        labels = {c["label"]: c["seconds"] for c in node["children"]}
        self.assertEqual(sum(labels.values()), total, labels)  # the children add up to the parent
        self.assertEqual(labels["/"], 140)
        self.assertEqual(labels["AcmeLabs/* (long or masked paths)"], 420)
        self.assertEqual(labels["AcmeLabs/deploy-service"], 60)  # a short name stays a node of its own
        self.assertNotIn("Everything else", labels)
        for child in node["children"]:
            rules.validate_clauses([child["clause"]])
        # one rule per child assigns exactly what one rule on the domain assigns: all of it
        for child in node["children"]:
            rules.upsert_rule_for_clauses(self.conn, clauses=[child["clause"]], action="assign",
                                          wp={"id": 7, "subject": "all"}, now=self.tick())
        doc = resolver.build_day(self.conn, self.cfg, DAY)
        self.assertEqual([(w["wp_id"], w["seconds"]) for w in doc["by_wp"]], [(7, total)])
        self.assertEqual(doc["totals"]["unassigned_s"], 0)

    def test_a_domain_visited_only_on_its_root_page_shows_no_lone_slash_child(self):
        e = self.enrich
        act = e.classify(self.win("google-chrome", "Home - Google Chrome"), self.tab("https://example.com/", "Home"), self.cfg)
        self.add(act, 0, 300)
        chrome = [g for g in resolver.activities_tree(self.conn, self.cfg, DAY, DAY)["groups"] if g["app"] == "chrome"][0]
        (node,) = chrome["nodes"]
        self.assertEqual((node["seconds"], node["children"]), (300, []))

    def test_time_no_detail_node_names_is_listed_as_everything_else(self):
        e = self.enrich
        with_url = e.classify(self.win("google-chrome", "page - Google Chrome"), self.tab("https://github.com/o/r", "page"), self.cfg)
        self.add(with_url, 0, 300)
        no_url = e.classify(self.win("google-chrome", "page - Google Chrome"), self.tab("https://github.com/o/r", "page"), self.cfg)
        no_url.facets.pop("url")  # e.g. a row written before urls were stored
        self.add(no_url, 300, 420)
        chrome = [g for g in resolver.activities_tree(self.conn, self.cfg, DAY, DAY)["groups"] if g["app"] == "chrome"][0]
        (node,) = chrome["nodes"]
        self.assertEqual([(c["label"], c["seconds"]) for c in node["children"]], [("o/r", 300), ("Everything else", 120)])
        rest = node["children"][-1]
        self.assertTrue(rest["residual"])
        self.assertEqual(rest["clause"], node["clause"])  # the context's own clause: the only one that can name it

    def test_outlook_messages_are_detail_nodes_that_add_up_to_their_context(self):
        e = self.enrich
        url, title = "https://outlook.office.com/mail/inbox/id/AAMk", "Mail - me@x.org - Outlook"

        def outlook(mail):
            return e.classify(self.win("google-chrome", title + " - Google Chrome"), self.tab(url, title, mail=mail), self.cfg)

        self.add(outlook({"subject": "Quarterly numbers", "to": ["bob@example.net"]}), 0, 300)
        self.add(outlook({"subject": "Quarterly numbers", "to": ["bob@example.net"]}), 300, 360)  # the same message again
        self.add(outlook({"subject": "Quarterly numbers", "to": ["carol@example.net"]}), 360, 420)  # same subject, other recipient
        self.add(outlook({"subject": "Lunch?", "to": []}), 420, 500)
        self.add(outlook(None), 500, 530)  # the page showed no message
        group = [g for g in resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=e)["groups"] if g["app"] == "outlook"][0]
        (node,) = group["nodes"]
        self.assertEqual((node["label"], node["clause"], node["seconds"]), ("Mail", {"app": "outlook", "section": "mail"}, 530))
        got = {c["label"]: (c["seconds"], c["clause"]) for c in node["children"]}
        self.assertEqual(got["Quarterly numbers (To: bob@example.net)"][0], 360)
        self.assertEqual(got["Quarterly numbers (To: bob@example.net)"][1],
                         {"app": "outlook", "section": "mail", "subject": "Quarterly numbers", "to": "bob@example.net"})
        self.assertEqual(got["Quarterly numbers (To: carol@example.net)"][0], 60)
        self.assertEqual(got["Lunch?"], (80, {"app": "outlook", "section": "mail", "subject": "Lunch?"}))
        self.assertEqual(got["Everything else"][0], 30)
        self.assertEqual(sum(c["seconds"] for c in node["children"]), node["seconds"], "children add up to the context")

    def test_the_page_titles_of_a_row_are_listed_with_their_time_but_change_nothing_else(self):
        e = self.enrich
        url = "https://acme-my.sharepoint.example/personal/robin_lee/Documents/doc.aspx"

        def page(title):
            return e.classify(self.win("google-chrome", title + " - Google Chrome"), self.tab(url, title), self.cfg)

        self.add(page("Budget 2027.xlsx"), 0, 300)
        self.add(page("Budget 2027.xlsx"), 300, 420)
        self.add(page("Offsite plan.docx"), 420, 500)
        self.add(page("Notes.docx"), 500, 530)
        group = [g for g in resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=e)["groups"] if g["app"] == "chrome"][0]
        (node,) = group["nodes"]
        rows = [node] + node["children"]
        carrier = next(r for r in rows if r.get("titles"))
        self.assertEqual([(t["title"], t["seconds"]) for t in carrier["titles"]],
                         [("Budget 2027.xlsx", 420), ("Offsite plan.docx", 80), ("Notes.docx", 30)])
        self.assertEqual(carrier["seconds"], 530, "the titles are information: the row still adds up the whole address")
        self.assertNotIn("page_title", carrier["clause"])

    def test_an_outlook_message_rule_assigns_only_that_message(self):
        e = self.enrich
        url, title = "https://outlook.office.com/mail/inbox/id/AAMk", "Mail - me@x.org - Outlook"
        for i, (subject, to) in enumerate((("Project Atlas kickoff", ["bob@example.net"]), ("Lunch?", ["bob@example.net"]))):
            act = e.classify(self.win("google-chrome", title + " - Google Chrome"),
                             self.tab(url, title, mail={"subject": subject, "to": to}), self.cfg)
            self.add(act, i * 100, i * 100 + 100)
        clause = {"app": "outlook", "section": "mail", "subject": {"op": "prefix", "value": "Project Atlas"}}
        rules.validate_clauses([clause])  # raises on a clause the engine would refuse
        self.rule(clause, wid=10)
        group = [g for g in resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=e)["groups"] if g["app"] == "outlook"][0]
        (node,) = group["nodes"]
        by = {c["label"]: c for c in node["children"]}
        self.assertEqual((by["Project Atlas kickoff (To: bob@example.net)"]["assigned_s"], by["Lunch? (To: bob@example.net)"]["assigned_s"]), (100, 0))

    def test_real_clauses_validate_match_and_drive_the_tree(self):
        e = self.enrich
        pr = self.tab("https://github.com/AcmeLabs/atlas/pull/482", "Add CSV export to reports by x · Pull Request #482")
        other = self.tab("https://github.com/AcmeLabs/harbor/issues/5", "An issue")
        acts = {
            "vscode": e.classify(self.win("code", "main.c - atlas - Visual Studio Code"), None, self.cfg),
            "pr": e.classify(self.win("google-chrome", pr["title"] + " - Google Chrome"), pr, self.cfg),
            "issue": e.classify(self.win("google-chrome", "An issue - Google Chrome"), other, self.cfg),
            "unmatched": e.classify(self.win("google-chrome", "Something - Google Chrome"), None, self.cfg),
            "files": e.classify(self.win("org.gnome.Nautilus", "Documents"), None, self.cfg),
            "own": e.kiply_activity(), "idle": e.idle_activity(), "locked": e.locked_activity(),
            "private": e.private_activity(),
        }
        meeting = e.meeting_activity("teams", "Weekly sync 2026-12-03", self.cfg)
        for name, act in acts.items():
            clause = e.context_clause(act.facets)
            rules.validate_clauses([clause])
            self.assertTrue(rules.clause_matches(clause, act.facets), name)
            for node in e.detail_nodes(act.facets):
                rules.validate_clauses([node["clause"]])
                self.assertTrue(rules.clause_matches(node["clause"], act.facets), name)
                self.assertTrue(rules.clause_subsumes(clause, node["clause"]), name)
        rules.validate_clauses([e.context_clause(meeting.facets)])
        t = 0
        for name in ("vscode", "pr", "issue", "unmatched", "files", "own", "private"):
            self.add(acts[name], t, t + 600)
            t += 600
        self.add(acts["idle"], t, t + 300, "idle")
        self.add(acts["locked"], t + 300, t + 600, "locked")
        self.conn.execute("INSERT INTO meetings(day,start_ts,end_ts,app,title,label,ctx_key,facets,evidence,closed) VALUES(?,?,?,?,?,?,?,?,?,1)",
                          (DAY, self.ds + 20000, self.ds + 20600, "teams", meeting.facets["meeting"], meeting.label, meeting.ctx_key,
                           json.dumps(meeting.facets), '["title"]'))
        # permanent rules from what the user sees: the github.com context -> wp 1, the PR detail -> wp 2 (beats it)
        gh = e.context_clause(acts["pr"].facets)
        detail = e.detail_nodes(acts["pr"].facets)[0]["clause"]
        proposed = e.meeting_proposed_clause(meeting.facets)
        rules.upsert_rule_for_clauses(self.conn, clauses=[gh], action="assign", wp={"id": 1, "subject": "ctx"}, now=self.tick())
        rules.upsert_rule_for_clauses(self.conn, clauses=[detail], action="assign", wp={"id": 2, "subject": "pr"}, now=self.tick())
        rules.upsert_rule_for_clauses(self.conn, clauses=[proposed], action="assign", wp={"id": 3, "subject": "weekly"}, now=self.tick())
        rules.upsert_rule_for_clauses(self.conn, clauses=[e.context_clause(acts["files"].facets)], action="ignore", now=self.tick())
        slices = self.slices()
        by_title = [(s["facets"].get("url"), self.outcome(s)) for s in slices if s["app"] == "chrome" and s["facets"].get("url")]
        self.assertIn(("https://github.com/AcmeLabs/atlas/pull/482", ("rule", "assign", 2)), by_title)
        self.assertIn(("https://github.com/AcmeLabs/harbor/issues/5", ("rule", "assign", 1)), by_title)
        meeting_slice = [s for s in slices if s["track"] == "meeting"][0]
        self.assertEqual(self.outcome(meeting_slice), ("rule", "assign", 3))
        own = [s for s in slices if s["ctx_key"] == "kiply"][0]
        self.assertEqual((own["billable"], own["assignment"]), (False, None))
        tree = resolver.activities_tree(self.conn, self.cfg, DAY, DAY)
        apps = {g["app"] for g in tree["groups"]}
        self.assertEqual(apps, {"vscode", "chrome", "files", "private", "meeting"})  # idle/locked/Kiply not listed
        chrome = [g for g in tree["groups"] if g["app"] == "chrome"][0]
        gh_node = [n for n in chrome["nodes"] if n["ctx_key"] == acts["pr"].ctx_key][0]
        self.assertEqual(gh_node["clause"], gh)
        self.assertEqual(len(gh_node["children"]), 2)
        pr_child = [c for c in gh_node["children"] if c["clause"] == detail][0]
        self.assertEqual((pr_child["seconds"], pr_child["assigned_s"], pr_child["assignment"]["wp_id"]), (600, 600, 2))
        self.assertTrue(gh_node["assignment"]["mixed"])  # wp 2 for the PR time and wp 1 for the issue time
        mnode = [g for g in tree["groups"] if g["app"] == "meeting"][0]["nodes"][0]
        self.assertEqual((mnode["clause"], mnode["proposed_clause"]), (e.context_clause(meeting.facets), proposed))
        self.assertEqual(mnode["assigned_s"], 600)
        files = [g for g in tree["groups"] if g["app"] == "files"][0]
        self.assertEqual((files["ignored_s"], files["assigned_s"]), (600, 0))
        doc = resolver.build_day(self.conn, self.cfg, DAY)
        t = doc["totals"]
        self.assertEqual((t["idle_s"], t["locked_s"], t["meeting_s"]), (300, 300, 600))
        self.assertEqual(t["tracked_s"], 600 * 7 + 600 + 600)
        self.assertEqual(t["ignored_s"], 600 + 600)           # files (rule) + the Kiply UI
        self.assertEqual(doc["quality"]["chrome_without_site_s"], 600)
        self.assertEqual(t["tracked_s"], t["active_s"] + t["idle_s"] + t["locked_s"])
        self.assertEqual(t["assigned_s"] + t["unassigned_s"], t["billable_s"])

    def test_open_snapshot_and_open_windows_use_the_real_context_clause(self):
        e = self.enrich
        act = e.classify(self.win("google-chrome", "An issue - Google Chrome"), self.tab("https://github.com/o/r/issues/5", "An issue"), self.cfg)
        self.conn.execute("INSERT INTO window_spans(day,window_id,start_ts,end_ts,app,label,ctx_key,facets,title) VALUES(?,?,?,?,?,?,?,?,?)",
                          (DAY, "7", self.ds + 10, self.ds + 900, act.app, act.label, act.ctx_key, json.dumps(act.facets), None))
        doc = resolver.build_day(self.conn, self.cfg, DAY)
        self.assertEqual(doc["open_windows"][0]["clause"], e.context_clause(act.facets))
        snap = resolver.open_snapshot(self.conn, self.cfg, self.ds + 500)
        item = snap["groups"][0]["items"][0]
        self.assertEqual((snap["groups"][0]["app"], item["clause"]), ("chrome", e.context_clause(act.facets)))


ATLAS = "/home/u/projects/atlas"
HARBOR = "/home/u/projects/harbor"
BR17 = "task/apex-17-export"


def vs(branch=BR17, repo=ATLAS, **extra):
    f = {"app": "vscode", "project": "atlas", "branch": branch}
    if repo is not None:
        f["repo_path"] = repo
    f.update(extra)
    return f


class SuggestRuleResolutionTest(Case):
    """A suggest-only rule never assigns: when it wins, its time stays unassigned (SPEC §5.4)."""

    def test_a_winning_suggest_rule_leaves_its_time_unassigned_and_carves_it_out_of_a_broader_rule(self):
        self.seg(0, 600, facets=vs())
        self.seg(600, 900, facets=vs("task/apex-18"))
        broad = self.rule({"app": "vscode", "project": "atlas"}, wid=20)
        sugg = self.rule({"app": "vscode", "project": "atlas", "branch": BR17}, wid=4217, action="suggest",
                         wp={"id": 4217, "key": "APEX-17", "subject": "Export"})
        out = [(round(s["start"] - self.ds), round(s["end"] - self.ds), self.outcome(s)) for s in self.slices()
               if s["kind"] == "active"]
        self.assertEqual(out, [(0, 600, None), (600, 900, ("rule", "assign", 20))])
        doc = self.day_doc()
        self.assertEqual(doc["totals"]["unassigned_s"], 600)
        # what the rule decides is still known (rule health, suggestions), without assigning it
        self.assertEqual(resolver._final(resolver._Env(self.conn, self.cfg), DAY).by_rule[sugg["id"]][0], 600_000)  # noqa: SLF001
        # a day assignment still wins over it, as over any rule
        self.manual(0, 300, wid=99)
        self.assertEqual([self.outcome(s) for s in self.slices() if s["kind"] == "active"][:2],
                         [("manual", "assign", 99), None])
        # disabling it gives the time back to the broad rule
        rules.update_rule(self.conn, sugg["id"], enabled=False, now=self.tick())
        self.assertEqual({self.outcome(s) for s in self.slices() if s["kind"] == "active" and s["start"] >= self.ds + 300},
                         {("rule", "assign", 20)})
        self.assertIsNotNone(broad)

    def test_the_preview_of_a_suggest_rule_counts_what_it_would_take(self):
        self.seg(0, 600, facets=vs())
        out = rules.rule_preview(self.conn, self.cfg, {"clauses": [{"repo_path": ATLAS, "branch": BR17}], "action": "suggest",
                                                       "wp": {"id": 4217}}, DAY, DAY)
        self.assertEqual((out["seconds"], out["days"]), (600, {DAY: 600}))


class BranchClauseResolutionTest(Case):
    """Clauses without ``app`` (a branch link: repository and branch) match in every app, in every reader."""

    def build(self):
        self.seg(0, 600, facets=vs())
        self.seg(600, 900, "terminal|cwd=/x", facets={"app": "terminal", "cwd": ATLAS, "repo_path": ATLAS, "branch": BR17})
        self.seg(900, 1000, facets=vs(repo=HARBOR))
        self.seg(1000, 1200, facets=vs("task/apex-18"))

    def test_rules_preview_and_matching_ranges_match_it_in_any_app(self):
        self.build()
        clause = rules.branch_clause(ATLAS, BR17)
        ranges = resolver.matching_ranges(self.conn, self.cfg, [clause], DAY, DAY)
        self.assertEqual([(r["start"] - self.ds, r["end"] - self.ds) for r in ranges], [(0, 900)])
        prev = rules.rule_preview(self.conn, self.cfg, {"clauses": [clause], "action": "assign", "wp": {"id": 4217}}, DAY, DAY)
        self.assertEqual(prev["seconds"], 900)
        link = self.rule(clause, wid=4217, until_branch={"repo_path": ATLAS, "branch": BR17}, origin="branch")
        out = {(round(s["start"] - self.ds), self.outcome(s)) for s in self.slices() if s["kind"] == "active"}
        self.assertEqual(out, {(0, ("rule", "assign", 4217)), (600, ("rule", "assign", 4217)), (900, None), (1000, None)})
        tree = resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich, with_outcomes=True)
        term = next(g for g in tree["groups"] if g["app"] == "terminal")
        self.assertEqual((term["assigned_s"], term["unassigned_s"]), (300, 0))
        self.assertTrue(link["id"])

    def test_a_branch_detail_node_offers_a_branch_link_with_the_hinted_work_package(self):
        hint = [{"kind": "key", "value": "APEX-17", "source": "branch"}]
        self.seg(0, 600, facets=vs(wp_hints=hint))
        self.seg(600, 700, facets=vs("main"))
        self.seg(700, 800, facets=vs("task/two-repos"))
        self.seg(800, 900, facets=vs("task/two-repos", repo=HARBOR))
        self.seg(900, 1000, facets=vs("task/no-repo", repo=None))
        tree = resolver.activities_tree(self.conn, self.cfg, DAY, DAY, enrich=FakeEnrich)
        node = next(n for g in tree["groups"] for n in g["nodes"] if n["id"] == "vscode|project=atlas")
        links = {c["label"]: c.get("branch_link") for c in node["children"]}
        self.assertEqual(links[BR17], {"repo_path": ATLAS, "branch": BR17, "wp_hint": {"kind": "key", "value": "APEX-17"}})
        self.assertIsNone(links["main"], "a default branch is never linked")
        self.assertIsNone(links["task/two-repos"], "the same name in two checkouts is two branches")
        self.assertIsNone(links["task/no-repo"], "time without a repository")
        keys = set()
        stack = list(node["children"])
        while stack:
            n = stack.pop()
            keys |= set(n)
            stack.extend(n["children"])
        self.assertFalse(keys & {"repos", "hint"}, "the bookkeeping does not leak into the answer")


if __name__ == "__main__":
    unittest.main()
