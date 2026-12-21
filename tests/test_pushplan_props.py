"""Randomised property tests of the push plan (fixed seeds: every run is the same run).

The invariants that must hold however the tracked time, the rounding settings and the failures look:

* rounding: the day's pushed total is the rounded tracked total, every entry is a multiple of the quantum, and no
  tracked second is lost between the plan, the carried-over small items and the rounding residual;
* ledger: consumed intervals never overlap, never exceed (and always lie inside) the tracked time, there is exactly one
  POST per ledger row, and nothing is ever pushed twice;
* repeated pushes of the same day stay within half a quantum (``down``: below one quantum, ``up``: above) of the tracked
  total, and carried-over time is eventually pushed;
* nothing a client sends can make ``execute_plan`` raise anything but ``PushError`` or post something the plan did not
  contain."""

import json
import random
import sys
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pushplan_support import Env, MON, TUE, WED, WP_A, WP_B, WP_CS, at  # noqa: E402
from kiply import pushplan  # noqa: E402
from kiply.pushplan import PushError  # noqa: E402

SEED = 7_20261203
DAYS = (MON, TUE, WED)
WPS = (WP_A, WP_B, WP_CS)


def model_units(total_ms, quantum, mode):
    """Independent model of the day rounding (exact fractions, no shared code with pushplan)."""
    x = Fraction(total_ms, quantum * 60000)
    floor = x.numerator // x.denominator
    frac = x - floor
    if mode == "down":
        return floor
    if mode == "up":
        return floor + (1 if frac > 0 else 0)
    return floor + (1 if frac >= Fraction(1, 2) else 0)


class Scenario:
    """Random tracked time: non-overlapping whole-second chunks per day, bounded per day."""

    def __init__(self, rng, env, per_day_max_min=470):
        self.rng, self.env = rng, env
        self.next_start = {d: at(d, 6) for d in DAYS}
        self.tracked_s = {d: 0 for d in DAYS}
        self.tracked_ms = {d: 0 for d in DAYS}
        self.items = []  # (day, start, end)
        self.per_day_max_s = per_day_max_min * 60

    def add_chunks(self, count):
        for _ in range(count):
            day = self.rng.choice(DAYS)
            seconds = self.rng.randint(30, 150 * 60)
            if self.tracked_s[day] + seconds > self.per_day_max_s:
                continue
            gap = self.rng.choice([0, 0, 17, 300])
            start = self.next_start[day] + gap
            self.env.resolver.add(day, start, seconds, self.rng.choice(WPS))
            self.items.append((day, start, start + seconds))
            self.next_start[day] = start + seconds
            self.tracked_s[day] += seconds
            self.tracked_ms[day] += seconds * 1000


class RoundingModelTests(Env):
    def test_plan_matches_the_independent_rounding_model(self):
        rng = random.Random(SEED)
        for n in range(30):
            self.reset_world()
            quantum = rng.choice([1, 5, 10, 15, 30, 60])
            mode = rng.choice(["nearest", "up", "down"])
            minimum = rng.randint(1, quantum)
            self.cfg["push"].update(round_minutes=quantum, round_mode=mode, min_entry_minutes=minimum)
            sc = Scenario(rng, self, per_day_max_min=600)
            sc.add_chunks(rng.randint(1, 9))
            plan = self.preview(MON, WED)
            ctx = (n, quantum, mode, minimum)
            carried = {}
            for item in plan["unplanned"]["small_items"]:
                carried[item["date"]] = carried.get(item["date"], 0) + item["seconds"]
            for day in DAYS:
                entries = [e for e in plan["entries"] if e["date"] == day]
                if not sc.tracked_s[day]:
                    self.assertEqual(entries, [], ctx)
                    continue
                self.assertEqual(sum(e["minutes"] for e in entries), model_units(sc.tracked_ms[day], quantum, mode) * quantum, ctx)
                for e in entries:
                    self.assertEqual(e["minutes"] % quantum, 0, ctx)
                    self.assertGreaterEqual(e["minutes"], minimum, ctx)
                    self.assertLessEqual(e["minutes"] * 60, e["seconds"] + quantum * 60 + 1, ctx)  # at most one quantum over
                # no second is lost: entries + carried-over small items == tracked (rounded to whole seconds per group)
                listed = sum(e["seconds"] for e in entries) + carried.get(day, 0)
                self.assertLessEqual(abs(listed - sc.tracked_s[day]), len(WPS), ctx)
            self.assertEqual(self.consumed_seconds(), 0)  # a preview consumes nothing
            self.assertEqual(self.posts_count(), 0)

    def posts_count(self):
        return len(self.fake.requests_to("POST", r".*"))


class LedgerInvariantTests(Env):
    """Several rounds of 'track a bit more, preview, push' with random faults in between."""

    def check_invariants(self, sc, ctx):
        # intervals pairwise disjoint: nothing is ever pushed twice
        overlaps = self.conn.execute(
            "SELECT count(*) FROM pushed_intervals a JOIN pushed_intervals b ON a.id < b.id "
            "AND a.start_ts < b.end_ts - 0.0000001 AND b.start_ts < a.end_ts - 0.0000001").fetchone()[0]
        self.assertEqual(overlaps, 0, ctx)
        # every consumed interval lies inside tracked time
        for start, end in self.conn.execute("SELECT start_ts, end_ts FROM pushed_intervals"):
            self.assertTrue(any(s - 0.002 <= start and end <= e + 0.002 for _d, s, e in sc.items), (ctx, start, end))
        # a row's seconds are the sum of its intervals; only live rows keep intervals
        for row in self.conn.execute("SELECT id, seconds, status FROM pushes"):
            consumed = self.conn.execute("SELECT total(end_ts - start_ts) FROM pushed_intervals WHERE push_id = ?",
                                         (row["id"],)).fetchone()[0]
            if row["status"] in ("pending", "created", "unknown"):
                self.assertAlmostEqual(consumed, row["seconds"], delta=0.01, msg=ctx)
            else:
                self.assertEqual(consumed, 0, ctx)
        # consumed never exceeds tracked, per day
        for day in DAYS:
            lo, hi = at(day, 0), at(day, 23, 59, 59)
            consumed = self.conn.execute("SELECT total(end_ts - start_ts) FROM pushed_intervals "
                                         "WHERE start_ts >= ? AND end_ts <= ?", (lo, hi)).fetchone()[0]
            self.assertLessEqual(consumed, sc.tracked_s[day] + 0.01, ctx)
        # exactly one POST per ledger row: never a retry, never an unrecorded POST
        rows = self.conn.execute("SELECT count(*) FROM pushes").fetchone()[0]
        self.assertEqual(len(self.fake.requests_to("POST", r".*")), rows, ctx)
        # nothing but POSTs to time_entries ever left the machine
        for r in self.fake.requests:
            self.assertIn((r["method"]), ("GET", "POST"), ctx)
            if r["method"] == "POST":
                self.assertTrue(r["path"].endswith("/api/v3/time_entries"), ctx)

    def day_pushed_minutes(self, day):
        return self.conn.execute("SELECT total(hours * 60) FROM pushes WHERE spent_on = ? "
                                 "AND status IN ('pending', 'created', 'unknown')", (day,)).fetchone()[0]

    def assert_gap(self, mode, qm, gap, ctx):
        """gap = tracked - pushed (ms) for a day after a push: the rounding bounds of the mode (+- 50 ms of float noise)."""
        tol = 50
        if mode == "nearest":
            self.assertTrue(-qm / 2 - tol <= gap <= qm / 2 + tol, (ctx, gap))
        elif mode == "down":
            self.assertTrue(-tol <= gap < qm + tol, (ctx, gap))
        else:
            self.assertTrue(-qm - tol < gap <= tol, (ctx, gap))

    def run_rounds(self, rng, rounds, faults):
        self.reset_world()
        quantum = rng.choice([5, 10, 15, 30])
        mode = rng.choice(["nearest", "up", "down"])
        self.cfg["push"].update(round_minutes=quantum, round_mode=mode, min_entry_minutes=rng.randint(1, quantum))
        sc = Scenario(rng, self, per_day_max_min=450)
        qm = quantum * 60000
        for rnd in range(rounds):
            sc.add_chunks(rng.randint(1, 5))
            ctx = (rnd, quantum, mode)
            plan = self.preview(MON, WED)
            if not plan["entries"]:
                self.check_invariants(sc, ctx)
                continue
            confirm = [d["date"] for d in plan["days"] if d["flagged"]]
            if faults:
                fault = rng.choice([None, None, "422", "503", "drop_after", "drop_before"])
                if fault == "422":
                    self.fake.inject("status", method="POST", path=r"/time_entries$", times=1, code=422)
                elif fault == "503":
                    self.fake.inject("status", method="POST", path=r"/time_entries$", times=1, code=503)
                elif fault == "drop_after":
                    self.fake.inject("drop", method="POST", path=r"/time_entries$", times=1, phase="after")
                elif fault == "drop_before":
                    self.fake.inject("drop", method="POST", path=r"/time_entries$", times=1)
            res = self.execute(plan, request=self.request(plan, _top={"confirm_days": confirm}))
            self.fake.clear_injections()
            self.assertEqual(res["created"] + res["failed"] + res["unknown"] + sum(
                1 for r in res["results"] if r["status"] == "skipped"), len(plan["entries"]), ctx)
            self.check_invariants(sc, ctx)
            if not faults:
                for day in DAYS:
                    if sc.tracked_ms[day]:
                        self.assert_gap(mode, qm, sc.tracked_ms[day] - self.day_pushed_minutes(day) * 60000,
                                        (ctx, day))
        return sc, quantum, mode

    def test_clean_rounds_keep_the_day_within_the_rounding_bounds(self):
        rng = random.Random(SEED + 1)
        for _ in range(12):
            sc, quantum, mode = self.run_rounds(rng, rounds=4, faults=False)
            qm = quantum * 60000
            for day in DAYS:
                if sc.tracked_ms[day]:
                    # carried-over time is eventually pushed: what is left unpushed is below one quantum
                    self.assert_gap(mode, qm, sc.tracked_ms[day] - self.day_pushed_minutes(day) * 60000, (day,))

    def test_rounds_with_random_faults_keep_the_ledger_invariants(self):
        rng = random.Random(SEED + 2)
        for _ in range(14):
            self.run_rounds(rng, rounds=3, faults=True)

    def test_pushing_a_day_in_many_small_steps_does_not_inflate_it(self):
        """4 minutes at a time, a push after every step: the pushed total follows the tracked total."""
        self.cfg["push"].update(round_minutes=15, round_mode="nearest", min_entry_minutes=15)
        start = at(MON, 8)
        tracked = 0
        for step in range(30):
            self.resolver.add(MON, start + step * 240, 240, WP_A)
            tracked += 4
            plan = self.preview(MON, MON)
            confirm = [d["date"] for d in plan["days"] if d["flagged"]]
            if plan["entries"]:
                self.execute(plan, request=self.request(plan, _top={"confirm_days": confirm}))
            pushed = self.day_pushed_minutes(MON)
            self.assertLessEqual(pushed, tracked + 7.5 + 1e-9, (step, pushed, tracked))  # never over by > half a quantum
            self.assertGreaterEqual(pushed, tracked - 7.5 - 1e-9, (step, pushed, tracked))
        self.assertEqual(self.day_pushed_minutes(MON), 120)  # 30 x 4 = 120 minutes tracked

    def test_borrowed_rounding_of_other_entries_is_not_pushed_twice(self):
        """10 work packages x 20 minutes: the largest-remainder pass awards 3 entries more than their own time."""
        wps = []
        for n in range(10):
            wid = 5000 + n
            self.fake.add_work_package(wid, f"APEX-{100 + n}", f"Task {n}", 320, assignee=42)
            wps.append(wid)
        for n, wid in enumerate(wps):
            self.resolver.add(MON, at(MON, 6) + n * 1200, 1200, wid)
        plan = self.preview(MON, MON)
        self.assertEqual(plan["days"][0]["tracked_minutes"], 200)
        first = sum(e["minutes"] for e in plan["entries"])
        self.assertEqual(first, 195)
        self.execute(plan)
        again = self.preview(MON, MON)
        second = sum(e["minutes"] for e in again["entries"])
        self.assertGreater(again["days"][0]["carry_credit_minutes"], 0)
        self.assertLessEqual(first + second, 200 + 7.5)  # not 225
        if again["entries"]:
            self.execute(again)
        self.assertLessEqual(self.day_pushed_minutes(MON), 200 + 7.5)


class ConsumeAndNetProperties(unittest.TestCase):
    def test_consume_properties(self):
        rng = random.Random(SEED + 3)
        for _ in range(2000):
            cursor, ivs = 1000.0, []
            for _ in range(rng.randint(1, 6)):
                cursor += rng.choice([0, 0.5, 30])
                length = round(rng.uniform(0.5, 3600), 3)
                ivs.append((cursor, round(cursor + length, 3), rng.choice(["foreground", "meeting"])))
                cursor += length
            budget = rng.choice([0, rng.uniform(0, 7200), 1e9])
            out = pushplan._consume(ivs, budget)
            available = sum(e - s for s, e, _ in ivs)
            consumed = sum(e - s for s, e, _ in out)
            self.assertLessEqual(consumed, min(budget, available) + 0.003)
            self.assertGreaterEqual(consumed, min(budget, available) - 0.003 * (len(ivs) + 1))
            # a subset of the input, earliest first
            for s, e, t in out:
                self.assertTrue(any(s0 <= s and e <= e0 and t == t0 for s0, e0, t0 in ivs))
            self.assertEqual(out, sorted(out))
            if out and consumed < available - 0.01:
                first_unconsumed = None
                for s0, e0, _t in ivs:
                    covered = sum(min(e, e0) - max(s, s0) for s, e, _ in out if min(e, e0) > max(s, s0))
                    if covered < (e0 - s0) - 0.003:
                        first_unconsumed = s0
                        break
                if first_unconsumed is not None:  # nothing is consumed after the first partially/un-consumed one
                    for s, _e, _t in out:
                        self.assertLessEqual(s, first_unconsumed + (max(e0 - s0 for s0, e0, _ in ivs)) + 1)

    def test_net_credit_properties(self):
        rng = random.Random(SEED + 4)
        for _ in range(2000):
            ms = [rng.randint(0, 10 ** 7) for _ in range(rng.randint(0, 8))]
            credit = rng.choice([0, rng.randint(0, 10 ** 7), 10 ** 9])
            out = pushplan._net_credit(ms, credit)
            self.assertEqual(len(out), len(ms))
            self.assertTrue(all(0 <= o <= m for o, m in zip(out, ms)))
            self.assertEqual(sum(ms) - sum(out), min(credit, sum(ms)))
            self.assertEqual(out, pushplan._net_credit(ms, credit))  # deterministic


class CommentProperties(unittest.TestCase):
    NASTY = ["../../etc/passwd", "a\nb", "<script>alert(1)</script>", "x" * 400, "tok=SECRET123", "https://u:p@h/x",
             "Re: salary review", "‮evil", "café", "", "  ", "ok-name", "my project"]

    def test_generated_comments_are_always_safe(self):
        rng = random.Random(SEED + 5)
        apps = ["vscode", "chrome", "firefox", "teams", "outlook", "terminal", "files", "other", "private", "idle",
                "locked", "meeting", "weird\n"]
        for _ in range(1500):
            parts = []
            for _ in range(rng.randint(0, 6)):
                facets = {"app": rng.choice(apps), "project": rng.choice(self.NASTY), "domain": rng.choice(self.NASTY),
                          "title": "TITLE-" + rng.choice(self.NASTY), "url": "URL-" + rng.choice(self.NASTY),
                          "branch": "BRANCH-" + rng.choice(self.NASTY), "wm_class": rng.choice(self.NASTY),
                          "meeting_app": rng.choice(["teams", "zoom", "meet", "x"]),
                          "repo_path": "/home/u/" + rng.choice(self.NASTY)}
                parts.append((facets, rng.choice(["foreground", "meeting"]), rng.uniform(1, 5000)))
            for detail in ("none", "apps", "contexts"):
                out = pushplan.generated_comment(parts, detail)
                self.assertLessEqual(len(out), 255)
                self.assertNotIn("\n", out)
                self.assertTrue(all(ch.isprintable() for ch in out), out)
                for banned in ("TITLE-", "URL-", "BRANCH-", "SECRET", "script", "private", "idle", "locked",
                               "http", "salary", "/", "<", ">", "=", "@"):
                    self.assertNotIn(banned, out)
                if detail == "none":
                    self.assertEqual(out, "")
                if detail == "apps":
                    self.assertNotIn(":", out.replace("Meeting (Teams)", ""))

    def test_normalize_comment_is_idempotent_and_clean(self):
        rng = random.Random(SEED + 6)
        pool = [chr(c) for c in list(range(0, 0x250)) + [0x200b, 0x2028, 0x2029, 0x202e, 0xfeff, 0x3000, 0x65e5, 0x1f600]]
        for _ in range(3000):
            text = "".join(rng.choice(pool) for _ in range(rng.randint(0, 400)))
            out = pushplan.normalize_comment(text)
            self.assertLessEqual(len(out), 255)
            self.assertEqual(pushplan.normalize_comment(out), out)
            for ch in out:
                self.assertFalse(ch in "\r\n\t" or (ord(ch) < 32) or ord(ch) in (0x7f, 0x2028, 0x2029, 0x202e, 0xfeff))
            self.assertEqual(out, out.strip())
            self.assertNotIn("  ", out)


class RequestFuzzTests(Env):
    """Whatever a client sends, ``execute_plan`` raises ``PushError`` or pushes exactly what the plan contains."""

    def random_value(self, rng, depth=0):
        kind = rng.randint(0, 9 if depth < 2 else 6)
        if kind == 0:
            return None
        if kind == 1:
            return rng.choice([True, False])
        if kind == 2:
            return rng.choice([0, 1, -1, 15, 60, 1440, 1441, 10 ** 12, -10 ** 12])
        if kind == 3:
            return rng.choice([0.0, 1.5, 60.0, float("inf"), -0.0])
        if kind == 4:
            return rng.choice(["", "true", "e1", "p_x", "cap", "2026-12-01", "x" * 3000, "\u0000", "‮"])
        if kind == 5:
            return rng.choice([116, 117, 24, 99999])
        if kind == 6:
            return rng.choice(["cap", "scope", "weekend", "other"])
        if kind == 7:
            return [self.random_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
        return {rng.choice(["id", "include", "minutes", "comment", "x"]): self.random_value(rng, depth + 1)
                for _ in range(rng.randint(0, 3))}

    def test_fuzzed_requests(self):
        rng = random.Random(SEED + 7)
        for round_no in range(6):
            self.reset_world()
            self.store = pushplan.PlanStore(clock=self.mono)
            self.work(MON, WP_A, 120)
            self.work(MON, WP_B, 90, start=(12, 0))
            self.work(TUE, WP_CS, 75)
            plan = self.preview(MON, TUE)
            good = self.request(plan, _top={"confirm_days": []})
            for attempt in range(40):
                body = json.loads(json.dumps(good))
                for _ in range(rng.randint(1, 3)):  # a few random mutations
                    target = rng.choice(["top", "entry", "entry", "entry"])
                    if target == "top":
                        key = rng.choice(["plan_id", "confirm", "entries", "confirm_days", "extra"])
                        body[key] = self.random_value(rng)
                    else:
                        entry = rng.choice(body["entries"]) if isinstance(body.get("entries"), list) and body["entries"] \
                            and isinstance(body["entries"][0], dict) else None
                        if entry is not None:
                            key = rng.choice(["id", "include", "minutes", "comment", "activity_id", "overrides",
                                              "ack_language", "wp_id", "date"])
                            entry[key] = self.random_value(rng)
                before = len(self.fake.requests_to("POST", r".*"))
                try:
                    res = self.execute(plan, request=body)
                except PushError as exc:
                    self.assertIn(exc.status, (400, 409), (exc.code, exc.status))
                    self.assertEqual(len(self.fake.requests_to("POST", r".*")), before, body)
                    continue
                # an accepted request: everything sent is within what the plan contains
                posts = self.fake.posts
                self.assertLessEqual(len(posts), 3)
                for p in posts:
                    self.assertIn(p["spentOn"], (MON, TUE))
                    self.assertRegex(p["hours"], r"^PT(\d+H)?(\d+M)?$")
                    self.assertTrue(p["_links"]["entity"]["href"].endswith(tuple(f"/{w}" for w in WPS)))
                    self.assertEqual(p["_links"]["user"]["href"], f"/api/v3/users/{self.fake.me_id}")
                    self.assertLessEqual(len(p["comment"]["raw"]), 255)
                    self.assertNotIn("\n", p["comment"]["raw"])
                self.assertEqual(res["created"] + res["failed"] + res["unknown"]
                                 + sum(1 for r in res["results"] if r["status"] == "skipped"), len(plan["entries"]))
                break
            self.assertEqual(len(self.fake.requests_to("POST", r".*")), self.conn.execute(
                "SELECT count(*) FROM pushes").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
