"""Push plan: pure helpers, the plan store and the preview (``build_plan``).

The preview must never write anywhere (neither to OpenProject nor to the ledger) and must fail closed: whatever
cannot be verified shows up as a blocking error, never as permission."""

import copy
import json
import random
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pushplan_support import (  # noqa: E402
    ACT_ENG, ACT_MEET, Env, FRI, MON, SAT, SUN, THU, TUE, WED, WP_A, WP_B, WP_CS, WP_DONE, WP_OTHER_SCOPE, WP_VIEW,
    ManualClock, at)
from kiply import pushplan  # noqa: E402
from kiply.openproject import OPError  # noqa: E402
from kiply.pushplan import PushError  # noqa: E402

SEED = 20261203


class HelperTests(unittest.TestCase):
    def test_half_up_div_never_bankers_rounding(self):
        for n in range(0, 200):
            for d in (1, 2, 3, 5, 15, 60):
                exact = n / d
                expect = int(exact) + (1 if exact - int(exact) >= 0.5 else 0)
                self.assertEqual(pushplan.half_up_div(n, d), expect, (n, d))
        self.assertEqual(pushplan.half_up_div(1, 2), 1)  # Python's round(0.5) is 0
        self.assertEqual(pushplan.half_up_div(5, 2), 3)  # Python's round(2.5) is 2

    def test_cap_minutes_exact(self):
        self.assertEqual(pushplan.cap_minutes(8.5), 510)
        self.assertEqual(pushplan.cap_minutes(7.1), 426)  # 7.1 * 60 == 425.99999999999994 in floats
        self.assertEqual(pushplan.cap_minutes(24), 1440)
        self.assertEqual(pushplan.cap_minutes(0.25), 15)

    def test_round_day_example_of_the_spec(self):
        # tracked 7h48 -> pushing 7h45 with quantum 15
        self.assertEqual(pushplan.round_day_minutes([468 * 60000], 15, "nearest"), [465])
        self.assertEqual(sum(pushplan.round_day_minutes([a * 60000 for a in (200, 150, 118)], 15, "nearest")), 465)

    def test_round_day_modes_and_halves(self):
        q = 15
        ms = lambda m: [round(m * 60000)]  # noqa: E731
        self.assertEqual(pushplan.round_day_minutes(ms(7.5), q, "nearest"), [15])  # exact half goes up
        self.assertEqual(pushplan.round_day_minutes(ms(7.4999), q, "nearest"), [0])
        self.assertEqual(pushplan.round_day_minutes(ms(22.5), q, "nearest"), [30])  # not banker's
        self.assertEqual(pushplan.round_day_minutes(ms(16), q, "up"), [30])
        self.assertEqual(pushplan.round_day_minutes(ms(15), q, "up"), [15])
        self.assertEqual(pushplan.round_day_minutes(ms(29.99), q, "down"), [15])
        self.assertEqual(pushplan.round_day_minutes([], q, "nearest"), [])
        with self.assertRaises(ValueError):
            pushplan.round_day_minutes(ms(5), 0, "nearest")
        with self.assertRaises(ValueError):
            pushplan.round_day_minutes(ms(5), 15, "sideways")

    def test_round_day_largest_remainder_distribution(self):
        # shares 10, 10, 10 -> total 30 -> 2 quanta: the tie goes to the earlier entries
        out = pushplan.round_day_minutes([600000, 600000, 600000], 15, "nearest")
        self.assertEqual(out, [15, 15, 0])
        # the largest remainder wins: 14 and 16 minutes -> total 30 -> 2 quanta: the 14 keeps 0 + remainder 14
        out = pushplan.round_day_minutes([14 * 60000, 16 * 60000], 15, "nearest")
        self.assertEqual(sum(out), 30)
        self.assertEqual(out, [15, 15])
        self.assertTrue(all(m % 15 == 0 for m in out))

    def test_round_day_randomised_invariants(self):
        rng = random.Random(SEED)
        for _ in range(3000):
            n = rng.randint(1, 7)
            quantum = rng.choice([1, 5, 10, 15, 30, 60])
            mode = rng.choice(["nearest", "up", "down"])
            ms = [rng.randint(0, 6 * 3600 * 1000) for _ in range(n)]
            out = pushplan.round_day_minutes(ms, quantum, mode)
            total = sum(ms)
            qm = quantum * 60000
            floor_units, rem = divmod(total, qm)
            units = {"down": floor_units, "up": floor_units + (1 if rem else 0),
                     "nearest": floor_units + (1 if 2 * rem >= qm else 0)}[mode]
            self.assertEqual(sum(out), units * quantum, (ms, quantum, mode))
            self.assertTrue(all(o % quantum == 0 and o >= 0 for o in out))
            for o, m in zip(out, ms):  # no entry strays more than one quantum from its own tracked time
                self.assertLessEqual(abs(o * 60000 - m), qm, (ms, quantum, mode, out))

    def test_normalize_comment(self):
        self.assertEqual(pushplan.normalize_comment("a\r\nb\tc\x00d\u202ee  f"), "a b cde f")
        self.assertEqual(pushplan.normalize_comment("x" * 300), "x" * 254 + "\u2026")
        self.assertEqual(len(pushplan.normalize_comment("y" * 255)), 255)
        self.assertEqual(pushplan.normalize_comment(None), "")
        self.assertEqual(pushplan.normalize_comment("  \n\t "), "")
        self.assertNotIn("\n", pushplan.normalize_comment("line1\nline2\u2028line3\u0085line4"))

    def test_language_heuristic(self):
        for text in ("Reuni\u00f3n con el equipo", "revision de la tarea", "\u65e5\u672c\u8a9e", "caf\u00e9"):
            self.assertTrue(pushplan.looks_non_english(text), text)
        for text in ("VS Code, Chrome", "Weekly team meeting", "Fix the build", "", "de", "the code de"):
            self.assertFalse(pushplan.looks_non_english(text), text)

    def test_generated_comment_policy(self):
        parts = [
            ({"app": "vscode", "project": "atlas", "title": "SECRET.py - atlas", "branch": "feature/secret"}, "foreground", 3000),
            ({"app": "chrome", "domain": "github.com", "title": "Private chat", "url": "https://x/secret"}, "foreground", 600),
            ({"app": "teams", "title": "Weekly with Bob"}, "meeting", 900),
            ({"app": "private"}, "foreground", 100),
            ({"app": "idle"}, "foreground", 100),
        ]
        self.assertEqual(pushplan.generated_comment(parts, "none"), "")
        apps = pushplan.generated_comment(parts, "apps")
        self.assertEqual(apps, "VS Code, Meeting, Chrome")
        ctx = pushplan.generated_comment(parts, "contexts")
        self.assertEqual(ctx, "VS Code: atlas; Meeting; Chrome: github.com")
        for text in (apps, ctx):
            for banned in ("SECRET", "secret", "Bob", "Private", "feature", "private", "idle"):
                self.assertNotIn(banned, text)
        teams = [({"app": "teams", "meeting_app": "teams"}, "meeting", 900),
                 ({"app": "vscode", "project": "atlas"}, "foreground", 300)]
        self.assertEqual(pushplan.generated_comment(teams, "contexts"), "Meeting (Teams); VS Code: atlas")
        other = [({"app": "meeting", "meeting_app": "zoom", "meeting": "Salary talk"}, "meeting", 900)]
        self.assertEqual(pushplan.generated_comment(other, "contexts"), "Meeting")  # only Teams is named
        self.assertEqual(pushplan.generated_comment(
            [({"app": "vscode", "project": "(none)", "repo_path": "/home/u/code/atlas"}, "foreground", 5)], "contexts"),
            "VS Code: atlas")  # no project: the repository folder name
        self.assertEqual(pushplan.generated_comment(
            [({"app": "vscode", "project": "caf\u00e9"}, "foreground", 5)], "contexts"), "VS Code")  # ASCII names only

    def test_generated_comment_names_ide_projects_and_never_a_mail_subject(self):
        parts = [({"app": "ide", "project": "harbor", "file": "secret.py", "title": "harbor \u2013 secret.py"}, "foreground", 900),
                 ({"app": "thunderbird", "section": "mail", "subject": "APEX-17 salary review"}, "foreground", 600),
                 ({"app": "gmail", "section": "mail", "subject": "Offer", "to": "robin.lee@example.net"}, "foreground", 300)]
        out = pushplan.generated_comment(parts, "contexts")
        self.assertEqual(out, "IDE: harbor; Thunderbird; Gmail")
        for banned in ("secret", "salary", "APEX", "Offer", "robin"):
            self.assertNotIn(banned, out)

    def test_generated_comment_rejects_hostile_values(self):
        parts = [({"app": "chrome", "domain": "evil.com/path?token=1"}, "foreground", 60),
                 ({"app": "vscode", "project": "na\nme<script>"}, "foreground", 50)]
        out = pushplan.generated_comment(parts, "contexts")
        self.assertNotIn("token", out)
        self.assertNotIn("<", out)
        self.assertNotIn("\n", out)
        self.assertEqual(pushplan.generated_comment([({"app": "other", "wm_class": "my-app"}, "foreground", 1)], "apps"),
                         "My app")

    def test_consume_takes_the_earliest_seconds_and_splits(self):
        ivs = [(100.0, 160.0, "foreground"), (200.0, 260.0, "meeting")]
        self.assertEqual(pushplan._consume(ivs, 30), [(100.0, 130.0, "foreground")])
        self.assertEqual(pushplan._consume(ivs, 60), [(100.0, 160.0, "foreground")])
        self.assertEqual(pushplan._consume(ivs, 90), [(100.0, 160.0, "foreground"), (200.0, 230.0, "meeting")])
        self.assertEqual(pushplan._consume(ivs, 10_000), ivs)
        self.assertEqual(pushplan._consume(ivs, 0), [])
        self.assertEqual(pushplan._consume(list(reversed(ivs)), 30), [(100.0, 130.0, "foreground")])

    def test_check_range(self):
        ok = pushplan._check_range("2026-11-30", "2026-12-02")
        self.assertEqual(ok, ("2026-11-30", "2026-12-02"))
        for a, b in (("2026-12-02", "2026-11-30"), ("2026-13-01", "2026-12-01"), ("x", "2026-12-01"),
                     ("2026-11-01", "2026-12-15"), (None, "2026-12-01"), ("2026-1-1", "2026-12-01"),
                     ("\uff12026-12-01", "2026-12-01")):
            with self.assertRaises(PushError, msg=(a, b)) as cm:
                pushplan._check_range(a, b)
            self.assertEqual(cm.exception.status, 400)

    def test_push_error_shape(self):
        err = PushError("plan_stale", "msg", status=409, details={"stale_reasons": []})
        self.assertEqual(err.to_dict(), {"error": {"code": "plan_stale", "message": "msg",
                                                    "details": {"stale_reasons": []}}})

    def test_import_has_no_side_effects(self):
        code = ("import sys, socket\n"
                "def boom(*a, **k): raise SystemExit('network at import')\n"
                "socket.socket.connect = boom\n"
                "socket.create_connection = boom\n"
                "socket.getaddrinfo = boom\n"
                "sys.path.insert(0, %r)\n"
                "import kiply.pushplan, kiply.openproject\n"
                "print('ok')\n") % str(Path(__file__).resolve().parents[1])
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("ok", out.stdout)


class PlanStoreTests(unittest.TestCase):
    def make_plan(self, store, pid, state="open"):
        plan = pushplan.Plan(plan_id=pid, created=0.0, created_mono=store.clock(), public={}, entries={}, days={},
                             flagged_days=set(), st=None, state=state)
        store.add(plan)
        return plan

    def test_capacity_evicts_the_oldest_open_plan(self):
        clock = ManualClock(0.0)
        store = pushplan.PlanStore(max_plans=3, clock=clock)
        for n in range(5):
            self.make_plan(store, f"p{n}")
            clock.advance(1)
        self.assertEqual(len(store), 3)
        self.assertIsNone(store.get("p0"))
        self.assertIsNone(store.get("p1"))
        self.assertIsNotNone(store.get("p4"))

    def test_executing_plans_are_never_evicted(self):
        store = pushplan.PlanStore(max_plans=2, clock=ManualClock(0.0))
        self.make_plan(store, "a", "executing")
        self.make_plan(store, "b", "executing")
        with self.assertRaises(PushError) as cm:
            self.make_plan(store, "c")
        self.assertEqual(cm.exception.status, 429)

    def test_ttl_uses_the_injected_clock(self):
        clock = ManualClock(0.0)
        store = pushplan.PlanStore(ttl_s=100, clock=clock)
        self.make_plan(store, "a")
        clock.advance(99)
        self.assertIsNotNone(store.get("a"))
        clock.advance(2)
        self.assertIsNone(store.get("a"))
        with self.assertRaises(PushError) as cm:
            store.claim("a")
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "plan_expired"))

    def test_default_ttl_is_two_hours_and_ten_plans(self):
        store = pushplan.PlanStore()
        self.assertEqual((store.max_plans, store.ttl_s), (10, 7200.0))
        self.assertEqual((pushplan.STORE.max_plans, pushplan.STORE.ttl_s), (10, 7200.0))

    # ---- OPS-01: the default clock must keep running while the machine sleeps
    def test_default_clock_counts_a_suspend(self):
        """A laptop that slept for 3 h: CLOCK_BOOTTIME advanced, CLOCK_MONOTONIC did not.  The plan is 3 h old."""
        boot, mono = ManualClock(5000.0), ManualClock(100.0)

        def clock_gettime(clk_id):
            self.assertEqual(clk_id, time.CLOCK_BOOTTIME)  # the one clock that runs through a suspend
            return boot()
        with mock.patch.object(time, "clock_gettime", clock_gettime), mock.patch.object(time, "monotonic", mono):
            store = pushplan.PlanStore()
            self.make_plan(store, "a")
            boot.advance(3600)
            mono.advance(3600)  # an hour awake
            self.assertIsNotNone(store.get("a"))
            boot.advance(2 * 3600)  # asleep for 2 h more: the monotonic clock stands still
            self.assertIsNone(store.get("a"))
            with self.assertRaises(PushError) as cm:
                store.claim("a")
            self.assertEqual((cm.exception.status, cm.exception.code), (409, "plan_expired"))

    def test_default_clock_falls_back_to_monotonic_where_boottime_is_missing(self):
        mono = ManualClock(7.0)
        for exc in (AttributeError("no CLOCK_BOOTTIME"), OSError("EINVAL")):
            def clock_gettime(clk_id, exc=exc):
                raise exc
            with mock.patch.object(time, "clock_gettime", clock_gettime), mock.patch.object(time, "monotonic", mono):
                self.assertEqual(pushplan.PlanStore().clock(), 7.0)

    @unittest.skipUnless(hasattr(time, "CLOCK_BOOTTIME"), "Linux only")
    def test_the_real_default_clock_is_the_boottime_clock(self):
        for store in (pushplan.PlanStore(), pushplan.STORE):
            self.assertLess(abs(store.clock() - time.clock_gettime(time.CLOCK_BOOTTIME)), 5.0)
        self.assertIsNot(pushplan.PlanStore().clock, time.monotonic)

    def test_an_injected_clock_still_drives_the_ttl(self):
        clock = ManualClock(0.0)
        store = pushplan.PlanStore(clock=clock)
        self.assertIs(store.clock, clock)

    def test_claim_state_machine(self):
        store = pushplan.PlanStore(clock=ManualClock(0.0))
        plan = self.make_plan(store, "a")
        got, replay = store.claim("a")
        self.assertIs(got, plan)
        self.assertFalse(replay)
        with self.assertRaises(PushError) as cm:
            store.claim("a")
        self.assertEqual(cm.exception.code, "plan_in_progress")
        store.settle(plan, "open")
        store.claim("a")
        store.settle(plan, "done")
        self.assertTrue(store.claim("a")[1])
        plan.state = "failed"
        with self.assertRaises(PushError) as cm:
            store.claim("a")
        self.assertEqual(cm.exception.code, "plan_consumed")
        for junk in (None, 5, ["a"], {"a": 1}):
            with self.assertRaises(PushError):
                store.claim(junk)


class PreviewTests(Env):
    def seed_week(self):
        self.work(MON, WP_A, 127)  # 2h07 -> 2h00 (nearest, 15 min)
        self.work(MON, WP_B, 70, start=(12, 0))
        self.work(TUE, WP_A, 480 - 15, start=(8, 0))
        self.work(WED, WP_CS, 45)

    def test_basic_plan_shape(self):
        self.seed_week()
        plan = self.preview()
        for key in ("plan_id", "created", "from", "to", "entries", "days", "unassigned", "unplanned", "matrix",
                    "totals", "blocking_errors", "settings"):
            self.assertIn(key, plan)
        self.assertTrue(plan["plan_id"].startswith("p_"))
        self.assertGreaterEqual(len(plan["plan_id"]), 2 + 32)
        self.assertEqual(plan["created"], self.clock())
        self.assertEqual((plan["from"], plan["to"]), (MON, WED))
        self.assertEqual(plan["settings"], {"round_minutes": 15, "round_mode": "nearest", "cap_hours": 8.5,
                                            "allow_weekends": False, "comment_detail": "apps"})
        ids = [e["id"] for e in plan["entries"]]
        self.assertEqual(ids, [f"e{n}" for n in range(1, len(ids) + 1)])
        keys = [(e["date"], e["wp"]["id"]) for e in plan["entries"]]
        self.assertEqual(keys, sorted(keys))
        e = self.entry(plan, MON, WP_A)
        self.assertEqual((e["minutes"], e["hours"], e["seconds"]), (120, 2.0, 127 * 60))
        for e in plan["entries"]:
            for key in ("id", "date", "include", "wp", "seconds", "minutes", "hours", "comment", "activity",
                        "activity_required", "activity_options", "sources", "already_on_wp_hours", "warnings", "errors",
                        "allowed_overrides"):
                self.assertIn(key, e)
            self.assertIn(e["wp"]["project"]["id"], (320, 310))
            self.assertTrue(e["wp"]["in_scope"])
            self.assertIs(e["wp"]["can_log_time"], True)
            self.assertEqual(e["activity"]["id"], ACT_ENG)
            self.assertFalse(e["activity_required"])
            self.assertEqual(e["errors"], [])
        self.assertEqual(plan["blocking_errors"], [])
        self.assertEqual(plan["totals"]["entries"], len(plan["entries"]))
        self.assertEqual(plan["totals"]["minutes"], sum(e["minutes"] for e in plan["entries"]))
        json.dumps(plan)  # plain JSON

    def test_preview_never_writes(self):
        self.seed_week()
        self.preview()
        self.assertEqual(self.get_requests(), [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.ledger(), [])
        self.assertEqual(self.consumed_seconds(), 0)

    def test_day_level_rounding_total(self):
        # 3 work packages on one day: tracked 7h48 -> pushing 7h45, entries are multiples of 15
        self.work(MON, WP_A, 200, start=(8, 0))
        self.work(MON, WP_B, 150, start=(12, 0))
        self.work(MON, WP_CS, 118, start=(15, 0))
        plan = self.preview(MON, MON)
        day = plan["days"][0]
        self.assertEqual(day["tracked_minutes"], 468)
        self.assertEqual(day["planned_minutes"], 465)
        self.assertEqual(sum(e["minutes"] for e in plan["entries"]), 465)
        self.assertTrue(all(e["minutes"] % 15 == 0 for e in plan["entries"]))

    def test_small_entries_are_carried_over_not_consumed(self):
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 5, start=(14, 0))
        plan = self.preview(MON, MON)
        self.assertEqual([e["wp"]["id"] for e in plan["entries"]], [WP_A])
        self.assertEqual(plan["unplanned"]["small_s"], 300)
        self.assertEqual(plan["unplanned"]["small_items"], [{"date": MON, "wp_id": WP_B, "seconds": 300}])
        self.assertEqual(self.consumed_seconds(), 0)

    def test_everything_small_gives_an_empty_plan(self):
        self.work(MON, WP_A, 5)
        plan = self.preview(MON, MON)
        self.assertEqual(plan["entries"], [])
        self.assertEqual(plan["unplanned"]["small_s"], 300)
        self.assertEqual(plan["totals"], {"entries": 0, "minutes": 0})
        self.assertEqual(self.consumed_seconds(), 0)

    def test_empty_range_needs_no_openproject_call(self):
        before = len(self.fake.requests)
        plan = self.preview(MON, WED)
        self.assertEqual((plan["entries"], plan["days"]), ([], []))
        self.assertEqual(len(self.fake.requests), before)

    def test_rounding_residual_is_reported_as_excluded(self):
        self.work(MON, WP_A, 127)
        plan = self.preview(MON, MON)
        self.assertEqual(plan["entries"][0]["minutes"], 120)
        self.assertEqual(plan["unplanned"]["excluded_s"], 7 * 60)

    def test_today_future_dismissed_and_weekend(self):
        self.work(THU, WP_A, 60)
        self.work(FRI, WP_A, 60)
        self.work(SAT, WP_A, 60)
        self.work(TUE, WP_A, 60)
        self.work(WED, WP_A, 60)
        self.conn.execute("INSERT INTO meta(key, value) VALUES('dismissed:2026-12-02', '1')")
        plan = self.preview(SAT, THU, include_today=False)
        self.assertEqual({e["date"] for e in plan["entries"]}, {SAT, TUE})
        self.assertEqual(plan["unplanned"]["today_s"], 3600)
        self.assertEqual(plan["unplanned"]["dismissed_s"], 3600)
        sat = self.entry(plan, SAT)
        self.assertFalse(sat["include"])
        self.assertEqual(plan["unplanned"]["weekend_s"], 3600)
        self.assertIn("weekend", sat["allowed_overrides"])
        self.assertTrue(any("eekend" in m for m in sat["errors"]))
        # an unticked weekend entry is not a blocker and not in the totals
        self.assertEqual(plan["blocking_errors"], [])
        self.assertEqual(plan["totals"]["entries"], 1)
        plan2 = self.preview(SAT, THU, include_today=True)
        self.assertIn(THU, {e["date"] for e in plan2["entries"]})
        self.assertEqual(plan2["unplanned"]["today_s"], 0)

    def test_future_time_never_enters_a_plan(self):
        self.work(FRI, WP_A, 60)  # after plan.created: cut away
        plan = self.preview(FRI, FRI)
        self.assertEqual(plan["entries"], [])
        self.assertEqual(plan["days"], [])

    def test_blocked_seconds_count_included_entries_with_errors(self):
        self.work(MON, WP_OTHER_SCOPE, 60)
        self.work(MON, WP_A, 60, start=(11, 0))
        plan = self.preview(MON, MON)
        self.assertEqual(plan["unplanned"]["blocked_s"], 3600)

    def test_allow_weekends_makes_weekend_entries_included(self):
        self.cfg["push"]["allow_weekends"] = True
        self.work(SAT, WP_A, 60)
        plan = self.preview(SAT, SAT)
        e = plan["entries"][0]
        self.assertTrue(e["include"])
        self.assertEqual(e["errors"], [])
        self.assertEqual(plan["unplanned"]["weekend_s"], 0)

    def test_intervals_are_cut_at_plan_created_and_split_at_midnight(self):
        # an interval that runs past "now" is cut at plan.created
        start = at(THU, 14, 0)
        self.resolver.add(THU, start, 3 * 3600, WP_A)  # ends 17:00, now is 15:00
        plan = self.preview(THU, THU, include_today=True)
        self.assertEqual(plan["entries"][0]["seconds"], 3600)
        # an interval across local midnight is split between the two days
        self.resolver.clear()
        self.resolver.add(TUE, at(TUE, 23, 0), 2 * 3600, WP_A)
        plan = self.preview(TUE, WED)
        by_date = {e["date"]: e["seconds"] for e in plan["entries"]}
        self.assertEqual(by_date, {TUE: 3600, WED: 3600})

    def test_overlapping_intervals_are_made_disjoint(self):
        self.resolver.add(MON, at(MON, 9), 3600, WP_A)
        self.resolver.add(MON, at(MON, 9, 30), 3600, WP_A)  # overlaps the first by 30 min
        plan = self.preview(MON, MON)
        self.assertEqual(plan["entries"][0]["seconds"], 90 * 60)

    def test_sources_and_matrix(self):
        self.work(MON, WP_A, 60, label="VS Code · atlas")
        self.work(MON, WP_A, 30, start=(11, 0), label="Chrome · github.com")
        self.work(TUE, WP_B, 60)
        plan = self.preview(MON, TUE)
        e = self.entry(plan, MON, WP_A)
        self.assertEqual([s["label"] for s in e["sources"]], ["VS Code · atlas", "Chrome · github.com"])
        self.assertEqual(sum(s["seconds"] for s in e["sources"]), 5400)
        self.assertEqual(plan["matrix"]["days"], [MON, TUE])
        rows = {r["wp_id"]: r["minutes"] for r in plan["matrix"]["rows"]}
        self.assertEqual(rows, {WP_A: {MON: 90}, WP_B: {TUE: 60}})

    # ------------------------------------------------------------------ comments and activities
    def test_comment_detail_variants(self):
        facets = {"app": "vscode", "project": "atlas"}
        self.work(MON, WP_A, 60, facets=facets)
        self.work(MON, WP_A, 30, start=(11, 0), facets={"app": "chrome", "domain": "github.com"})
        for detail, expect in (("none", ""), ("apps", "VS Code, Chrome"), ("contexts", "VS Code: atlas; Chrome: github.com")):
            plan = self.preview(MON, MON, comment_detail=detail)
            self.assertEqual(plan["entries"][0]["comment"], expect)
            self.assertEqual(plan["entries"][0]["comment_origin"], "generated")
            self.assertEqual(plan["settings"]["comment_detail"], detail)
        with self.assertRaises(PushError):
            self.preview(MON, MON, comment_detail="everything")

    def test_rule_comment_replaces_generated_text(self):
        self.work(MON, WP_A, 60, facets={"app": "vscode"}, comment="Weekly team meeting", source="rule", rule_id=5)
        plan = self.preview(MON, MON)
        e = plan["entries"][0]
        self.assertEqual((e["comment"], e["comment_origin"]), ("Weekly team meeting", "rule"))
        self.assertEqual(e["errors"], [])

    def test_non_english_rule_comment_warns_at_preview_but_does_not_block(self):
        self.work(MON, WP_A, 60, comment="Reuni\u00f3n semanal de equipo", source="rule", rule_id=5)
        plan = self.preview(MON, MON)
        e = plan["entries"][0]
        self.assertTrue(any("English" in w for w in e["warnings"]))
        self.assertEqual(e["errors"], [])  # the tick is asked for at execute
        self.assertEqual(plan["blocking_errors"], [])

    def test_comment_is_single_line_and_capped(self):
        self.work(MON, WP_A, 60, comment="line one\nline two " + "z" * 400, source="rule", rule_id=1)
        e = self.preview(MON, MON)["entries"][0]
        self.assertNotIn("\n", e["comment"])
        self.assertEqual(len(e["comment"]), 255)
        self.assertTrue(e["comment"].endswith("\u2026"))

    def test_activity_resolution_order(self):
        self.cfg["openproject"]["default_activity_id"] = ACT_MEET
        self.cfg["openproject"]["activity_by_project"] = {"320": 121}
        self.work(MON, WP_A, 60)
        self.work(MON, WP_B, 60, start=(11, 0), activity_id=122)  # the interval's own activity wins
        plan = self.preview(MON, MON)
        self.assertEqual(self.entry(plan, MON, WP_A)["activity"]["id"], 121)  # by project beats the default
        e_b = self.entry(plan, MON, WP_B)
        self.assertEqual(e_b["activity"]["id"], 122)
        self.assertEqual(e_b["activity"]["name"], "Software Development")
        del self.cfg["openproject"]["activity_by_project"]
        self.assertEqual(self.entry(self.preview(MON, MON), MON, WP_A)["activity"]["id"], ACT_MEET)
        self.cfg["openproject"]["default_activity_id"] = None
        # the work package's own is_default (name hint "Engineering" in the fake) is the last resort
        self.assertEqual(self.entry(self.preview(MON, MON), MON, WP_A)["activity"]["id"], ACT_ENG)

    def test_invalid_configured_activity_is_skipped_and_none_means_required(self):
        self.cfg["openproject"]["default_activity_id"] = 24  # Holiday: never enabled in a work project
        self.fake.activities[116]["projects"].clear()
        self.fake.activities[122]["projects"].clear()
        self.op.clear_caches()
        self.work(MON, WP_A, 60)
        e = self.preview(MON, MON)["entries"][0]
        self.assertIsNone(e["activity"])
        self.assertTrue(e["activity_required"])
        self.assertIn("activity_required", e["error_codes"])
        # fixable by the user: it must not deadlock the plan-level blockers of the UI
        self.assertEqual(self.preview(MON, MON)["blocking_errors"], [])

    def test_rule_activity_not_enabled_for_the_project_warns(self):
        self.work(MON, WP_A, 60, activity_id=24)
        e = self.preview(MON, MON)["entries"][0]
        self.assertEqual(e["activity"]["id"], ACT_ENG)
        self.assertTrue(any("not enabled" in w for w in e["warnings"]))

    # ------------------------------------------------------------------ scope, permission, cap
    def test_scope_and_permission_errors(self):
        self.work(MON, WP_OTHER_SCOPE, 60)
        self.work(MON, WP_VIEW, 60, start=(11, 0))
        self.work(MON, WP_A, 60, start=(13, 0))
        plan = self.preview(MON, MON)
        out = self.entry(plan, wp=WP_OTHER_SCOPE)
        self.assertFalse(out["wp"]["in_scope"])
        self.assertIn("out_of_scope", out["error_codes"])
        self.assertIn("scope", out["allowed_overrides"])
        view = self.entry(plan, wp=WP_VIEW)
        self.assertIs(view["wp"]["can_log_time"], False)
        self.assertIn("cannot_log_time", view["error_codes"])
        self.assertNotIn("scope", view["allowed_overrides"])  # can_log_time:false is never overridable
        self.assertEqual(self.entry(plan, wp=WP_A)["errors"], [])
        # the hard error is a plan-level blocker, the overridable one is not (the UI recomputes it)
        self.assertEqual(len(plan["blocking_errors"]), 2)  # out of scope AND no permission: both are hard
        self.assertTrue(all(f"#{WP_VIEW}" in m for m in plan["blocking_errors"]))

    def test_no_allowed_projects_blocks_everything_without_override(self):
        """Until the user sets the scope nothing is in it, and no tick can push anyway (an unset scope is a setup
        step, not an entry outside it)."""
        self.cfg["openproject"]["allowed_project_ids"] = []
        self.work(MON, WP_A, 60)
        self.work(MON, WP_OTHER_SCOPE, 60, start=(11, 0))
        plan = self.preview(MON, MON)
        for e in plan["entries"]:
            self.assertIn("scope_not_set", e["error_codes"])
            self.assertNotIn("out_of_scope", e["error_codes"])
            self.assertNotIn("scope", e["allowed_overrides"])
        self.assertEqual(len(plan["blocking_errors"]), 2)
        self.assertTrue(all("No allowed projects are set yet" in m for m in plan["blocking_errors"]))

    def test_unverifiable_scope_blocks_everything_without_override(self):
        self.work(MON, WP_A, 60)
        self.fake.inject("status", method="GET", path=r"/projects$", times=None, code=500)
        self.op.clear_caches()
        plan = self.preview(MON, MON)
        e = plan["entries"][0]
        self.assertIn("scope_unverified", e["error_codes"])
        self.assertNotIn("scope", e["allowed_overrides"])
        self.assertEqual(len(plan["blocking_errors"]), 1)

    def test_unknown_work_package_is_a_hard_error(self):
        self.work(MON, 987654, 60)
        plan = self.preview(MON, MON)
        e = plan["entries"][0]
        self.assertEqual(e["error_codes"], ["wp_not_found"])
        self.assertEqual(e["allowed_overrides"], ["cap"])
        self.assertEqual(len(plan["blocking_errors"]), 1)

    def test_logged_hours_and_daily_cap(self):
        self.fake.add_time_entry(MON, 60, WP_B)
        self.work(MON, WP_A, 8 * 60, start=(8, 0))
        plan = self.preview(MON, MON)
        day = plan["days"][0]
        self.assertEqual(day["already_logged_minutes"], 60)
        self.assertEqual(day["pending_ledger_minutes"], 0)
        self.assertEqual(day["cap_minutes"], 510)
        self.assertEqual(day["planned_minutes"], 480)
        self.assertEqual(day["over_cap_by_minutes"], 30)
        self.assertEqual(day["remaining_minutes"], 0)
        e = plan["entries"][0]
        self.assertIn("over_cap", e["error_codes"])
        self.assertIn("cap", e["allowed_overrides"])
        self.assertEqual(len(plan["blocking_errors"]), 1)
        self.assertIn("daily cap", plan["blocking_errors"][0])
        self.assertEqual(e["already_on_wp_hours"], 0)

    def test_cap_boundary_is_integer_exact(self):
        self.cfg["push"]["max_hours_per_day"] = 7.1  # 426 minutes, not 425
        self.fake.add_time_entry(MON, 60, WP_B)
        self.work(MON, WP_A, 366)  # 6h06 -> 6h00 (nearest 15): 60 + 360 = 420 <= 426
        self.assertEqual(self.preview(MON, MON)["days"][0]["over_cap_by_minutes"], 0)
        self.resolver.clear()
        self.work(MON, WP_A, 375)  # 6h15 -> 375 min: 435 > 426
        self.assertEqual(self.preview(MON, MON)["days"][0]["over_cap_by_minutes"], 9)

    def test_exactly_at_the_cap_is_allowed(self):
        self.work(MON, WP_A, 510, start=(6, 0))
        plan = self.preview(MON, MON)
        self.assertEqual(plan["days"][0]["over_cap_by_minutes"], 0)
        self.assertEqual(plan["entries"][0]["errors"], [])

    def test_ledger_fetch_failure_blocks_and_cap_override_does_not_bypass_it(self):
        self.work(MON, WP_A, 60)
        self.fake.inject("status", method="GET", path=r"/time_entries$", times=None, code=500)
        plan = self.preview(MON, MON)
        day = plan["days"][0]
        self.assertTrue(day["ledger_fetch_failed"])
        self.assertEqual(day["already_logged_minutes"], 0)
        e = plan["entries"][0]
        self.assertIn("cannot_verify_hours", e["error_codes"])
        self.assertNotIn("cap", e["allowed_overrides"])
        # /time_entries is down, so the activity seed cannot be read either: that is reported as its own cause
        # (activity_unverified) and no longer as a misleading "An activity is required" (OPS-02)
        self.assertIn("activity_unverified", e["error_codes"])
        hours_blockers = [m for m in plan["blocking_errors"] if "hours" in m]
        self.assertEqual(len(hours_blockers), 1)
        self.assertIn("cannot verify", hours_blockers[0])
        self.assertEqual(len(plan["blocking_errors"]), 2)

    def test_ongoing_timers_are_not_counted_but_warned(self):
        self.fake.add_time_entry(MON, None, WP_B, ongoing=True, hours="PT0S")
        self.work(MON, WP_A, 60)
        plan = self.preview(MON, MON)
        self.assertEqual(plan["days"][0]["already_logged_minutes"], 0)
        self.assertTrue(any("timer" in w for w in plan["days"][0]["warnings"]))

    def test_the_first_preview_makes_a_bounded_number_of_requests(self):
        # OPE-09: the activity catalogue used to be probed over min-20 .. max+20 (41 ids for one seed) before the first preview
        for day in (MON, TUE, WED):
            self.work(day, WP_A, 60)
        self.work(WED, WP_B, 60, start=(12, 0))
        self.preview(MON, WED)
        probes = len(self.fake.requests_to("GET", "/time_entries/activities/"))
        self.assertLessEqual(probes, 20)
        self.assertLessEqual(len(self.fake.requests_to("GET", ".*")), 45)
        before = len(self.fake.requests)
        self.preview(MON, WED)
        self.assertLessEqual(len(self.fake.requests) - before, 10)  # the second one is served from the caches

    def test_a_running_timer_with_null_hours_inside_the_range_only_warns(self):
        # OPS-02: OpenProject may send "hours": null while a timer runs; it must not make the whole range unreadable
        self.fake.add_time_entry(TUE, 30, WP_A)
        self.fake.add_time_entry(TUE, None, WP_B, ongoing=True, null_hours=True)
        for day in (MON, TUE, WED):
            self.work(day, WP_A, 60)
        plan = self.preview(MON, WED)
        days = {d["date"]: d for d in plan["days"]}
        self.assertEqual({d["ledger_fetch_failed"] for d in days.values()}, {False})
        self.assertEqual([d["already_logged_minutes"] for d in days.values()], [0, 30, 0])
        self.assertTrue(any("timer" in w and "not counted" in w for w in days[TUE]["warnings"]))
        self.assertEqual(plan["blocking_errors"], [])
        for e in plan["entries"]:
            self.assertNotIn("cannot_verify_hours", e["error_codes"])
            self.assertEqual(e["activity"]["id"], ACT_ENG)  # the activity lookup works too

    def test_a_running_timer_with_null_hours_today_keeps_the_activity_lookup_working(self):
        self.fake.add_time_entry(THU, None, WP_B, ongoing=True, null_hours=True)
        self.work(MON, WP_A, 60)
        plan = self.preview(MON, THU)  # today is not in the ledger range, but it is in the 90 day activity seed
        e = plan["entries"][0]
        self.assertEqual((e["activity"]["id"], e["activity_required"]), (ACT_ENG, False))
        self.assertEqual((e["error_codes"], e["errors"]), ([], []))
        self.assertEqual(plan["blocking_errors"], [])
        res = self.execute(plan)
        self.assertEqual((res["created"], len(self.fake.posts)), (1, 1))

    def test_every_entry_carries_the_activities_it_can_be_pushed_with(self):
        # the Push view fills its Activity list from the plan: no second request, and never an empty list by accident
        self.work(MON, WP_A, 60)
        e = self.preview(MON, MON)["entries"][0]
        options = e["activity_options"]
        self.assertTrue(options)
        self.assertEqual(set(options[0]), {"id", "name"})
        self.assertIn(e["activity"]["id"], [o["id"] for o in options])
        self.assertNotIn("Holiday", [o["name"] for o in options])

    def test_activity_options_are_none_when_openproject_could_not_list_them(self):
        self.fake.inject("status", method="GET", path=r"/time_entries/activities/\d+$", times=None, code=500)
        self.work(MON, WP_A, 60)
        e = self.preview(MON, MON)["entries"][0]
        self.assertIsNone(e["activity_options"])  # "could not load", not "none enabled": the UI offers a retry

    def test_activities_that_cannot_be_verified_are_reported_as_such_not_as_missing(self):
        self.fake.inject("status", method="GET", path=r"/time_entries/activities/\d+$", times=None, code=500)
        self.work(MON, WP_A, 60)
        plan = self.preview(MON, MON)
        e = plan["entries"][0]
        self.assertIn("activity_unverified", e["error_codes"])
        self.assertNotIn("activity_required", e["error_codes"])
        self.assertFalse(any("An activity is required" in m for m in e["errors"]))
        self.assertTrue(any("activities" in m for m in plan["blocking_errors"]))  # nothing can be sent until it works
        with self.assertRaises(PushError) as cm:
            self.execute(plan)
        self.assertEqual(cm.exception.code, "validation_failed")
        self.assertEqual(self.fake.posts, [])

    def test_pending_ledger_rows_count_until_visible_in_openproject(self):
        self.work(MON, WP_A, 60)
        now = self.clock()
        self.conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status) "
                          "VALUES('b', ?, ?, ?, 1.5, 5400, 'pending')", (now, MON, WP_B))
        self.conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status, "
                          "op_time_entry_id) VALUES('b', ?, ?, ?, 2.0, 7200, 'created', 4242)", (now, MON, WP_B))
        plan = self.preview(MON, MON)
        day = plan["days"][0]
        self.assertEqual(day["pending_ledger_minutes"], 90)  # the pending row counts
        self.assertEqual(day["already_logged_minutes"], 90)  # the created row is never added on top
        # once the entry is visible in OpenProject it is counted there, and not twice
        self.fake.add_time_entry(MON, 90, WP_B)
        plan = self.preview(MON, MON)
        day = plan["days"][0]
        self.assertEqual(day["pending_ledger_minutes"], 0)
        self.assertEqual(day["already_logged_minutes"], 90)
        # unknown rows behave like pending ones
        self.conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status) "
                          "VALUES('b', ?, ?, ?, 0.5, 1800, 'unknown')", (now, MON, WP_CS))
        self.assertEqual(self.preview(MON, MON)["days"][0]["pending_ledger_minutes"], 30)

    def test_ledger_rows_of_other_states_are_ignored(self):
        self.work(MON, WP_A, 60)
        for status in ("failed", "released"):
            self.conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status) "
                              "VALUES('b', ?, ?, ?, 4, 14400, ?)", (self.clock(), MON, WP_B, status))
        day = self.preview(MON, MON)["days"][0]
        self.assertEqual((day["pending_ledger_minutes"], day["already_logged_minutes"]), (0, 0))

    # ------------------------------------------------------------------ flagged days and warnings
    def test_normal_weekday_is_not_flagged(self):
        self.work(MON, WP_A, 120)
        day = self.preview(MON, MON)["days"][0]
        self.assertFalse(day["flagged"])
        self.assertIsNone(day["flag_reason"])

    def test_holiday_leave_low_hours_and_calendar_failure_are_flagged(self):
        self.fake.holidays[TUE] = "Company closure"
        self.fake.leave.append(("2026-12-02", "2026-12-02", "Vacation"))
        self.work(MON, WP_A, 40)  # < 60 tracked on a weekday
        self.work(TUE, WP_A, 120)
        self.work(WED, WP_A, 120)
        plan = self.preview(MON, WED)
        days = {d["date"]: d for d in plan["days"]}
        self.assertTrue(days[MON]["flagged"])
        self.assertIn("40 min", days[MON]["flag_reason"])
        self.assertTrue(days[TUE]["flagged"])
        self.assertIn("holiday", days[TUE]["flag_reason"].lower())
        self.assertIn("Company closure", days[TUE]["flag_reason"])
        self.assertTrue(days[WED]["flagged"])
        self.assertIn("leave", days[WED]["flag_reason"].lower())
        # confirmation happens at execute: it is not a plan-level blocker
        self.assertEqual(plan["blocking_errors"], [])

    def test_calendar_failure_flags_every_weekday_fail_closed(self):
        self.work(MON, WP_A, 120)
        self.fake.inject("status", method="GET", path=r"/days", times=None, code=500)
        self.op.clear_caches()
        day = self.preview(MON, MON)["days"][0]
        self.assertTrue(day["flagged"])
        self.assertIn("Cannot verify", day["flag_reason"])

    def test_weekend_days_are_not_flagged_by_the_calendar(self):
        self.cfg["push"]["allow_weekends"] = True
        self.work(SUN, WP_A, 120)
        self.assertFalse(self.preview(SUN, SUN)["days"][0]["flagged"])

    def test_warnings_for_existing_entries_closed_work_packages_and_overlaps(self):
        self.fake.add_time_entry(MON, 30, WP_A, activity=ACT_ENG)
        self.fake.add_time_entry(MON, 60, WP_B, start=at(MON, 9, 30), end=at(MON, 10, 30))
        self.work(MON, WP_A, 60)  # 09:00-10:00 overlaps the timed entry
        self.work(MON, WP_DONE, 60, start=(13, 0))
        plan = self.preview(MON, MON)
        a = self.entry(plan, wp=WP_A)
        self.assertEqual(a["already_on_wp_hours"], 0.5)
        self.assertTrue(any("Already logged" in w for w in a["warnings"]))
        self.assertTrue(any("overlaps" in w for w in a["warnings"]))
        done = self.entry(plan, wp=WP_DONE)
        self.assertTrue(done["wp"]["status_closed"])
        self.assertTrue(any("closed" in w for w in done["warnings"]))
        self.assertEqual(done["errors"], [])  # a closed work package is a warning only

    def test_scheduled_hours_are_only_a_soft_hint(self):
        # Fridays are 6 h in the fake's schedule: 2026-11-27 is a Friday
        self.work("2026-11-27", WP_A, 420, start=(8, 0))
        plan = self.preview("2026-11-27", "2026-11-27")
        day = plan["days"][0]
        self.assertTrue(any("scheduled" in w for w in day["warnings"]))
        self.assertEqual(day["over_cap_by_minutes"], 0)
        self.assertEqual(plan["entries"][0]["errors"], [])

    # ------------------------------------------------------------------ first push, failures, bookkeeping
    def test_first_push_notice_until_something_was_created(self):
        self.cfg["push"]["first_push_single_entry"] = True
        self.work(MON, WP_A, 60)
        plan = self.preview(MON, MON)
        self.assertTrue(plan["first_push"])
        self.assertTrue(plan["notices"])
        self.conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status, "
                          "op_time_entry_id) VALUES('b', 1, ?, ?, 1, 3600, 'created', 7)", (TUE, WP_B))
        plan = self.preview(MON, MON)
        self.assertFalse(plan["first_push"])
        self.assertEqual(plan["notices"], [])

    def test_unreachable_or_refused_openproject_fails_the_preview(self):
        self.work(MON, WP_A, 60)
        bad = self.make_client(api_key="x" * 12)
        with self.assertRaises(OPError):
            self.preview(MON, MON, op=bad)
        self.assertEqual(len(self.store), 0)  # nothing was registered
        self.fake.inject("status", method="GET", path=r"/work_packages", times=None, code=500)
        self.op.clear_caches()
        with self.assertRaises(OPError):
            self.preview(MON, MON)
        self.assertEqual(len(self.store), 0)

    def test_bad_arguments(self):
        with self.assertRaises(PushError):
            self.preview("2026-12-03", "2026-11-30")
        with self.assertRaises(PushError):
            self.preview(MON, WED, include_today="yes")
        self.cfg["push"]["round_mode"] = "sideways"
        with self.assertRaises(PushError):
            self.preview(MON, WED)

    def test_plans_are_registered_and_deep_copied(self):
        self.work(MON, WP_A, 60)
        plan = self.preview(MON, MON)
        stored = self.store.get(plan["plan_id"])
        self.assertIsNotNone(stored)
        plan["entries"][0]["minutes"] = 9999
        plan["entries"][0]["allowed_overrides"].append("scope")
        self.assertNotEqual(stored.public["entries"][0]["minutes"], 9999)
        self.assertEqual(stored.entries["e1"].minutes, 60)
        self.assertNotIn("scope", stored.entries["e1"].allowed_overrides)

    def test_plan_ids_are_unique_and_unguessable(self):
        self.work(MON, WP_A, 60)
        ids = {self.preview(MON, MON)["plan_id"] for _ in range(5)}
        self.assertEqual(len(ids), 5)
        self.assertTrue(all(len(i) >= 34 for i in ids))

    def test_unassigned_figure_comes_from_the_summary(self):
        self.work(MON, WP_A, 60)

        def summary(conn, cfg, a, b):
            return [{"date": MON, "unassigned_s": 1200}, {"date": TUE, "unassigned_s": 0}]
        plan = self.preview(MON, MON, days_summary=summary)
        self.assertEqual(plan["unassigned"], {"seconds": 1200, "by_day": {MON: 1200}})

        def broken(conn, cfg, a, b):
            raise RuntimeError("boom")
        with self.assertLogs("kiply.pushplan", level="WARNING"):
            plan = self.preview(MON, MON, days_summary=broken)
        self.assertEqual(plan["unassigned"], {"seconds": 0, "by_day": {}})

    def test_dismissed_days_dropped_by_the_resolver_still_count_in_the_summary(self):
        self.work(MON, WP_A, 60)

        def summary(conn, cfg, a, b):
            return [{"date": TUE, "dismissed": True, "assigned_s": 3000, "pushed_s": 600, "unassigned_s": 0}]
        plan = self.preview(MON, TUE, days_summary=summary)
        self.assertEqual(plan["unplanned"]["dismissed_s"], 2400)

    def test_issue_wording_matches_the_override_the_ui_infers(self):
        """web/views/push.js classifies entry error TEXT with regexes; the wording must agree with the override each
        issue really has (an overridable problem the UI cannot tick would deadlock the user)."""
        import re

        def classify(text):
            hay = text.lower()
            if re.search(r"ledger|cannot verify|could not verify|can_log_time|cannot log|log time|permission", hay):
                return None
            if re.search(r"weekend|saturday|sunday", hay):
                return "weekend"
            if re.search(r"scope|outside|project", hay):
                return "scope"
            if re.search(r"over[ _-]?cap|daily cap|\bcap\b|over the|exceed", hay):
                return "cap"
            return None

        st = pushplan._settings(self.cfg, None, None)
        pe = pushplan.PlanEntry(id="e1", day=MON, wp_id=1, activity_id=None, intervals=[], ms=0, available_s=0,
                                minutes=60, include=True, comment="x", comment_origin="rule", sources=[], wp=None)
        good = {"id": 1, "in_scope": True, "can_log_time": True, "project": {"id": 320}}

        def run(*, wp=good, scope_ok=True, activities=frozenset({116}), activity=116, weekend=False, day=MON,
                minutes=60, ledger_failed=False, logged=0, planned=60, flagged=False, confirmed=False, comment="x",
                execute=True):
            pe.day = day
            fresh = pushplan._Fresh(wp, scope_ok, activities)
            v = pushplan._EntryValues(True, minutes, comment, activity, frozenset(), False, False)
            ctx = pushplan._DayCtx(day, weekend, ledger_failed, logged, planned, flagged, confirmed)
            return pushplan._issues(pe, v, fresh, st, ctx, THU, execute=execute)

        found = {}
        for issues in (
                run(wp=None), run(wp=dict(good, in_scope=False)), run(scope_ok=False),
                run(wp=dict(good, can_log_time=False)), run(wp=dict(good, can_log_time=None)),
                run(wp=dict(good, in_scope=False, can_log_time=False)), run(activity=None), run(activities=None),
                run(activity=24), run(weekend=True), run(day=FRI), run(minutes=5), run(ledger_failed=True),
                run(logged=500, planned=60), run(comment="Reuni\u00f3n de la semana"), run(flagged=True)):
            for i in issues:
                found.setdefault(i.code, i)
        expect = {"wp_not_found": None, "out_of_scope": "scope", "scope_unverified": None, "cannot_log_time": None,
                  "log_permission_unknown": "scope", "activity_required": None, "activity_unverified": None,
                  "activity_invalid": None, "weekend": "weekend", "future_date": None, "min_entry": None,
                  "cannot_verify_hours": None, "over_cap": "cap", "language_ack": None, "day_unconfirmed": None}
        self.assertEqual(set(found), set(expect))
        for code, want in expect.items():
            self.assertEqual(found[code].override, want, code)
            self.assertEqual(classify(found[code].message), want, (code, found[code].message))
        # out of scope AND a definite no permission: the scope override would be pointless, so it is not offered
        both = [i for i in run(wp=dict(good, in_scope=False, can_log_time=False)) if i.code == "out_of_scope"][0]
        self.assertIsNone(both.override)

    def test_permission_map_unavailable_gives_unknown_permission_which_scope_can_override(self):
        self.fake.loggable.discard(320)  # no logTime link on the work package ...
        self.fake.inject("status", method="GET", path=r"/time_entries/available_projects", times=None, code=500)
        self.op.clear_caches()  # ... and the permission map cannot be read: unknown, not "no"
        self.work(MON, WP_A, 60)
        plan = self.preview(MON, MON)
        e = plan["entries"][0]
        self.assertIsNone(e["wp"]["can_log_time"])
        self.assertIn("log_permission_unknown", e["error_codes"])
        self.assertIn("scope", e["allowed_overrides"])
        self.assertEqual(plan["blocking_errors"], [])  # overridable: the UI recomputes it from the ticks

    def test_definite_no_permission_is_never_overridable(self):
        self.fake.loggable.discard(320)
        self.op.clear_caches()
        self.work(MON, WP_A, 60)
        e = self.preview(MON, MON)["entries"][0]
        self.assertIs(e["wp"]["can_log_time"], False)
        self.assertNotIn("scope", e["allowed_overrides"])
        self.assertIn("cannot_log_time", e["error_codes"])


class SnapshotImmutabilityTests(Env):
    def test_settings_changes_after_preview_do_not_alter_the_plan(self):
        self.work(MON, WP_A, 120)
        plan = self.preview(MON, MON)
        before = copy.deepcopy(self.store.get(plan["plan_id"]).public)
        self.cfg["push"]["round_minutes"] = 60
        self.assertEqual(self.store.get(plan["plan_id"]).public, before)


if __name__ == "__main__":
    unittest.main()
