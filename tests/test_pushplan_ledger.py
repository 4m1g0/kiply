"""The ledger side of the push plan: ``list_pushes``, ``verify_pushes``, ``resolve_push``, ``reconcile_pending``.

None of these may ever write to OpenProject: ``release`` is local only, ``verify`` and the reconcile lookup are GETs."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pushplan_support import ACT_ENG, Env, MON, TUE, WP_A, WP_B, WP_CS, at  # noqa: E402
from kiply import pushplan  # noqa: E402
from kiply.pushplan import PushError  # noqa: E402


class LedgerBase(Env):
    def add_row(self, status, *, day=MON, wp=WP_A, minutes=60, seconds=None, op_id=None, created_at=None, error=None,
                activity=ACT_ENG, intervals=True, start=None):
        """A ledger row (and, for pending/created/unknown, its consumed interval)."""
        seconds = minutes * 60 if seconds is None else seconds
        cur = self.conn.execute(
            "INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, wp_key, hours, seconds, comment, activity_id, "
            "op_time_entry_id, status, error) VALUES('b_x', ?, ?, ?, 'APEX-17', ?, ?, 'c', ?, ?, ?, ?)",
            (self.clock() if created_at is None else created_at, day, wp, minutes / 60, seconds, activity, op_id,
             status, error))
        pid = cur.lastrowid
        if intervals and status in ("pending", "created", "unknown"):
            s = at(day, 9) if start is None else start
            self.conn.execute("INSERT INTO pushed_intervals(push_id, start_ts, end_ts) VALUES(?, ?, ?)",
                              (pid, s, s + seconds))
        return pid

    def status(self, pid):
        return self.conn.execute("SELECT status FROM pushes WHERE id = ?", (pid,)).fetchone()[0]

    def intervals_of(self, pid):
        return self.conn.execute("SELECT count(*) FROM pushed_intervals WHERE push_id = ?", (pid,)).fetchone()[0]

    def no_writes(self):
        self.assertEqual(self.get_requests(), [])


class ListPushesTests(LedgerBase):
    def test_newest_first_with_links(self):
        a = self.add_row("created", op_id=11)
        b = self.add_row("pending", wp=WP_B, minutes=30)
        rows = pushplan.list_pushes(self.conn, self.cfg)
        self.assertEqual([r["id"] for r in rows], [b, a])
        self.assertEqual(rows[0]["minutes"], 30)
        self.assertEqual(rows[1]["wp_link"], f"{self.fake.base_url}/work_packages/{WP_A}")
        self.assertEqual(rows[1]["entry_link"], f"{self.fake.base_url}/time_entries/11")
        self.assertIsNone(rows[0]["entry_link"])

    def test_without_a_config_there_are_no_links_and_limit_is_validated(self):
        self.add_row("created", op_id=1)
        rows = pushplan.list_pushes(self.conn)
        self.assertIsNone(rows[0]["wp_link"])
        for bad in (True, "5", 1.5, None):
            with self.assertRaises(PushError):
                pushplan.list_pushes(self.conn, self.cfg, bad)
        for n in range(5):
            self.add_row("failed")
        self.assertEqual(len(pushplan.list_pushes(self.conn, self.cfg, 2)), 2)
        self.assertEqual(len(pushplan.list_pushes(self.conn, self.cfg, 0)), 1)  # clamped to at least 1
        self.assertEqual(len(pushplan.list_pushes(self.conn, self.cfg, 10 ** 9)), 6)

    def test_rows_are_plain_json(self):
        import json
        self.add_row("created", op_id=1)
        json.dumps(pushplan.list_pushes(self.conn, self.cfg))


class VerifyTests(LedgerBase):
    def test_created_entries_are_checked_and_missing_ones_flagged(self):
        eid_ok = self.fake.add_time_entry(MON, 60, WP_A)
        eid_gone = self.fake.add_time_entry(MON, 60, WP_B)
        ok = self.add_row("created", op_id=eid_ok)
        gone = self.add_row("created", wp=WP_B, op_id=eid_gone)
        self.fake.delete_time_entry(eid_gone)
        res = pushplan.verify_pushes(self.conn, self.cfg, self.op, MON, MON)
        self.assertEqual(res["checked"], 2)
        self.assertEqual(res["missing_in_op"], [gone])
        by_id = {p["id"]: p for p in res["pushes"]}
        self.assertIs(by_id[ok]["verified"], True)
        self.assertFalse(by_id[ok]["missing_in_op"])
        self.assertIs(by_id[gone]["verified"], False)
        self.assertTrue(by_id[gone]["missing_in_op"])
        self.assertEqual(res["unverified"], [])
        self.no_writes()

    def test_unverifiable_entries_are_listed_not_flagged(self):
        eid = self.fake.add_time_entry(MON, 60, WP_A)
        pid = self.add_row("created", op_id=eid)
        self.fake.inject("status", method="GET", path=r"/time_entries/\d+$", times=None, code=500)
        res = pushplan.verify_pushes(self.conn, self.cfg, self.op, MON, MON)
        self.assertEqual((res["missing_in_op"], res["unverified"]), ([], [pid]))
        self.assertIsNone(res["pushes"][0]["verified"])

    def test_unresolved_rows_are_listed_and_failed_and_released_are_not(self):
        pend = self.add_row("pending")
        unk = self.add_row("unknown", wp=WP_B)
        self.add_row("failed", intervals=False)
        self.add_row("released", intervals=False)
        res = pushplan.verify_pushes(self.conn, self.cfg, self.op, MON, MON)
        self.assertEqual(sorted(res["needs_resolution"]), sorted([pend, unk]))
        self.assertEqual(len(res["pushes"]), 2)
        self.assertEqual(res["checked"], 0)

    def test_only_the_requested_range(self):
        eid = self.fake.add_time_entry(TUE, 60, WP_A)
        self.add_row("created", day=TUE, op_id=eid)
        res = pushplan.verify_pushes(self.conn, self.cfg, self.op, MON, MON)
        self.assertEqual(res["pushes"], [])
        # verify has its own, wider limit than the 31-day preview (LED-3); beyond it the range is refused
        for bad in (("2026-12-02", "2026-11-30"), ("x", MON), ("2025-01-01", "2026-12-01")):
            with self.assertRaises(PushError):
                pushplan.verify_pushes(self.conn, self.cfg, self.op, *bad)

    def test_verify_covers_the_whole_span_the_history_view_asks_for(self):
        # push.js asks for oldest created push .. today (at most today-399); the preview's 31 days do not apply
        today = "2026-12-03"
        old_day = "2026-10-01"  # 63 days before today
        eid_old = self.fake.add_time_entry(old_day, 60, WP_A)
        eid_new = self.fake.add_time_entry(MON, 60, WP_B)
        old = self.add_row("created", day=old_day, op_id=eid_old)
        new = self.add_row("created", day=MON, wp=WP_B, op_id=eid_new)
        self.fake.delete_time_entry(eid_new)  # deleted in OpenProject: this week's entry must be flagged
        res = pushplan.verify_pushes(self.conn, self.cfg, self.op, old_day, today)
        self.assertEqual((res["checked"], res["missing_in_op"], res["unverified"]), (2, [new], []))
        res = pushplan.verify_pushes(self.conn, self.cfg, self.op, "2025-10-30", today)  # today-399: the UI's clamp
        self.assertEqual((res["checked"], res["missing_in_op"]), (2, [new]))
        self.assertIs({p["id"]: p for p in res["pushes"]}[old]["verified"], True)
        with self.assertRaises(PushError) as cm:
            pushplan.verify_pushes(self.conn, self.cfg, self.op, "2025-10-29", today)  # 401 days
        self.assertEqual(cm.exception.code, "bad_range")
        with self.assertRaises(PushError):  # the preview keeps its 31-day limit
            pushplan.build_plan(self.conn, self.cfg, self.op, old_day, today, clock=self.clock,
                                assigned_intervals=self.resolver, days_summary=lambda *a: [], store=self.store)
        self.no_writes()

    def test_check_budget(self):
        self.fake.add_time_entry(MON, 60, WP_A)
        for _ in range(3):
            self.add_row("created", op_id=3000)
        old = pushplan.VERIFY_MAX_CHECKS
        pushplan.VERIFY_MAX_CHECKS = 2
        self.addCleanup(setattr, pushplan, "VERIFY_MAX_CHECKS", old)
        res = pushplan.verify_pushes(self.conn, self.cfg, self.op, MON, MON)
        self.assertEqual(res["checked"], 2)
        self.assertEqual(len(res["unverified"]), 1)

    def test_when_the_budget_runs_out_the_newest_rows_are_checked_first(self):
        eids = [self.fake.add_time_entry(MON, 60, WP_A) for _ in range(3)]
        ids = [self.add_row("created", op_id=eid) for eid in eids]
        old = pushplan.VERIFY_MAX_CHECKS
        pushplan.VERIFY_MAX_CHECKS = 2
        self.addCleanup(setattr, pushplan, "VERIFY_MAX_CHECKS", old)
        res = pushplan.verify_pushes(self.conn, self.cfg, self.op, MON, MON)
        self.assertEqual(res["unverified"], [ids[0]])  # the oldest is left out, never the one pushed last
        self.assertEqual([p["id"] for p in res["pushes"]], ids)  # still listed oldest first


class ResolveTests(LedgerBase):
    def resolve(self, pid, action, **kw):
        kw.setdefault("clock", self.clock)
        return pushplan.resolve_push(self.conn, self.op, pid, action, **kw)

    def refused(self, pid, action, code, status=409, **kw):
        with self.assertRaises(PushError) as cm:
            self.resolve(pid, action, **kw)
        self.assertEqual((cm.exception.status, cm.exception.code), (status, code))

    # ---- confirm
    def test_confirm_marks_an_unknown_push_created(self):
        eid = self.fake.add_time_entry(MON, 60, WP_A)
        pid = self.add_row("unknown")
        row = self.resolve(pid, "confirm", op_time_entry_id=eid, confirm=True)
        self.assertEqual((row["status"], row["op_time_entry_id"]), ("created", eid))
        self.assertEqual(self.intervals_of(pid), 1)  # the time stays consumed
        self.no_writes()

    def test_confirm_works_for_pending_rows_and_accepts_an_unverifiable_entry(self):
        pid = self.add_row("pending")
        self.fake.inject("status", method="GET", path=r"/time_entries/\d+$", times=None, code=500)
        row = self.resolve(pid, "confirm", op_time_entry_id=424242, confirm=True)
        self.assertEqual(row["status"], "created")  # the user vouches for it; OpenProject could not say no

    def test_confirm_refuses_what_is_wrong(self):
        pid = self.add_row("unknown")
        self.refused(pid, "confirm", "confirm_required", status=400, op_time_entry_id=5)
        self.refused(pid, "confirm", "confirm_required", status=400, op_time_entry_id=5, confirm="true")
        for bad in (None, True, "5", 0, -1, 1.5):
            self.refused(pid, "confirm", "bad_request", status=400, op_time_entry_id=bad, confirm=True)
        self.refused(pid, "confirm", "entry_not_found", op_time_entry_id=987654, confirm=True)  # 404 in OpenProject
        eid = self.fake.add_time_entry(MON, 60, WP_A)
        other = self.add_row("created", op_id=eid, wp=WP_B)
        self.refused(pid, "confirm", "entry_already_linked", op_time_entry_id=eid, confirm=True)
        self.assertEqual(self.status(pid), "unknown")
        for status in ("created", "failed", "released"):
            row = self.add_row(status, op_id=77 if status == "created" else None, intervals=False)
            self.refused(row, "confirm", "invalid_state", op_time_entry_id=eid + 100, confirm=True)
        self.assertEqual(self.status(other), "created")

    def test_confirm_checks_that_the_entry_is_this_push(self):
        # LED-5: a typo in the id must not link an unrelated entry (another day, work package, minutes or user)
        pid = self.add_row("unknown")  # Monday, WP_A, 60 minutes
        wrong = {
            "day": self.fake.add_time_entry(TUE, 60, WP_A),
            "work package": self.fake.add_time_entry(MON, 60, WP_B),
            "minutes": self.fake.add_time_entry(MON, 45, WP_A),
            "owner": self.fake.add_time_entry(MON, 60, WP_A, user=90),
        }
        for what, eid in wrong.items():
            with self.subTest(what):
                with self.assertRaises(PushError) as cm:
                    self.resolve(pid, "confirm", op_time_entry_id=eid, confirm=True)
                self.assertEqual((cm.exception.status, cm.exception.code), (409, "entry_mismatch"))
                self.assertIn(what, cm.exception.details["mismatch"])
                self.assertEqual(self.status(pid), "unknown")
        self.assertEqual(self.resolve(pid, "confirm", op_time_entry_id=wrong["day"], confirm=True,
                                      acknowledge_mismatch=True)["status"], "created")  # an explicit second decision
        self.no_writes()

    def test_a_confirm_that_overrode_a_mismatch_does_not_lift_the_first_push_guard(self):
        # OPS-04: the user vouched for an entry whose values differ from the row: it is not a verified first entry
        self.cfg["push"]["first_push_single_entry"] = True
        pid = self.add_row("unknown")
        eid = self.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        self.assertEqual(self.resolve(pid, "confirm", op_time_entry_id=eid, confirm=True,
                                      acknowledge_mismatch=True)["status"], "created")
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT push_id, fields FROM kiply_push_mismatch")],
                         [(pid, "day")])
        self.assertTrue(pushplan._first_push(self.conn))
        self.work(TUE, WP_B, 60)
        self.assertTrue(self.preview(TUE, TUE)["first_push"])
        # a confirm of an entry that matches (here: a second row) is a verified one
        other = self.add_row("pending", wp=WP_B, day=TUE, start=at(TUE, 13))
        match = self.fake.add_time_entry(TUE, 60, WP_B, activity=ACT_ENG)
        self.resolve(other, "confirm", op_time_entry_id=match, confirm=True)
        self.assertFalse(pushplan._first_push(self.conn))

    def test_confirm_with_the_matching_entry_needs_no_second_decision(self):
        pid = self.add_row("pending")
        eid = self.fake.add_time_entry(MON, 60, WP_A, activity=ACT_ENG)
        self.assertEqual(self.resolve(pid, "confirm", op_time_entry_id=eid, confirm=True)["status"], "created")

    def test_only_an_exact_true_is_a_second_decision(self):
        pid = self.add_row("unknown")
        eid = self.fake.add_time_entry(TUE, 60, WP_A)
        for bad in ("true", 1, None, "yes"):
            self.refused(pid, "confirm", "entry_mismatch", op_time_entry_id=eid, confirm=True, acknowledge_mismatch=bad)
        self.add_lookalike(MON)
        for bad in ("true", 1, None, "yes"):
            self.refused(pid, "release", "entry_may_exist", confirm=True, acknowledge_duplicate_risk=bad)
        self.assertEqual(self.status(pid), "unknown")

    # ---- release
    def add_lookalike(self, day=MON, wp=WP_A, minutes=60, **kw):
        kw.setdefault("activity", ACT_ENG)
        return self.fake.add_time_entry(day, minutes, wp, **kw)

    def test_release_is_refused_when_a_lookalike_entry_exists_in_openproject(self):
        # LED-5: the automatic lookup misses an entry when OpenProject's clock is behind; the user must be told
        self.work(MON, WP_A, 60)
        plan = self.preview(MON, MON)
        self.fake.clock = lambda: self.clock() - 120  # OpenProject's clock is two minutes behind this machine
        self.fake.inject("drop", method="POST", path=r"/time_entries$", times=1, phase="after")
        res = self.execute(plan)
        self.assertEqual(res["unknown"], 1)  # createdAt is older than the row minus the 60 s slack: no automatic match
        pid = res["results"][0]["push_id"]
        entries = sorted(e for e in self.fake.entries if e != self._seed_entry)
        self.assertEqual(len(entries), 1)  # the entry exists in OpenProject
        with self.assertRaises(PushError) as cm:
            self.resolve(pid, "release", confirm=True)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "entry_may_exist"))
        self.assertEqual(cm.exception.details["candidate_ids"], entries)
        self.assertEqual(self.status(pid), "unknown")
        self.assertEqual(self.intervals_of(pid), 1)  # the time stays consumed: nothing is offered twice
        self.assertEqual(self.preview(MON, MON)["entries"], [])
        # linking the entry it found is the intended way out ...
        self.assertEqual(self.resolve(pid, "confirm", op_time_entry_id=entries[0], confirm=True)["status"], "created")
        self.assertEqual(len(self.fake.posts), 1)

    def test_release_with_the_second_acknowledgement_goes_through_and_leaves_a_note(self):
        pid = self.add_row("unknown")
        eid = self.add_lookalike(MON)
        row = self.resolve(pid, "release", confirm=True, acknowledge_duplicate_risk=True)
        self.assertEqual(row["status"], "released")
        self.assertEqual(self.intervals_of(pid), 0)
        self.assertIn(str(eid), row["error"])  # the ledger remembers that this release was a risk
        self.no_writes()

    def test_release_of_a_pending_row_checks_too(self):
        pid = self.add_row("pending")
        self.add_lookalike(MON)
        self.refused(pid, "release", "entry_may_exist", confirm=True)
        self.assertEqual(self.status(pid), "pending")

    def test_candidates_ignore_createdat_but_not_day_work_package_minutes_activity_or_other_pushes(self):
        pid = self.add_row("unknown")
        for eid in (self.add_lookalike(TUE), self.add_lookalike(MON, wp=WP_B), self.add_lookalike(MON, minutes=45),
                    self.add_lookalike(MON, activity=117)):
            self.assertIsNotNone(eid)
        linked = self.add_lookalike(MON)
        self.add_row("created", op_id=linked, wp=WP_A, intervals=False)  # belongs to another push: not a candidate
        self.assertEqual(self.resolve(pid, "release", confirm=True)["status"], "released")  # nothing looks like it
        pid2 = self.add_row("unknown", created_at=self.clock())
        old = self.add_lookalike(MON, created_at=self.clock() - 7200)  # created long before the row: still listed
        with self.assertRaises(PushError) as cm:
            self.resolve(pid2, "release", confirm=True)
        self.assertEqual(cm.exception.details["candidate_ids"], [old])

    def test_an_unreachable_openproject_does_not_block_the_release_but_is_noted(self):
        pid = self.add_row("unknown")
        self.add_lookalike(MON)
        self.fake.inject("status", method="GET", path=r"/time_entries$", times=None, code=500)
        row = self.resolve(pid, "release", confirm=True)  # offline recovery stays possible
        self.assertEqual(row["status"], "released")
        self.assertIn("could not be checked", row["error"])
        pid = self.add_row("unknown")
        row = pushplan.resolve_push(self.conn, None, pid, "release", confirm=True, clock=self.clock)
        self.assertEqual(row["status"], "released")
        self.assertIn("could not be checked", row["error"])

    def test_a_release_without_lookalikes_stays_a_single_decision_and_leaves_no_note(self):
        pid = self.add_row("unknown")
        row = self.resolve(pid, "release", confirm=True)
        self.assertEqual((row["status"], row["error"]), ("released", None))
        self.assertEqual(len(self.fake.requests_to("GET", r"/time_entries$")), 1)  # one lookup, never a write

    def test_release_of_an_unknown_push_frees_the_time(self):
        self.work(MON, WP_A, 120)
        pid = self.add_row("unknown", minutes=120, start=at(MON, 9))
        self.assertEqual(self.resolver(self.conn, self.cfg, MON, MON), [])
        self.refused(pid, "release", "confirm_required", status=400)
        self.refused(pid, "release", "confirm_required", status=400, confirm="yes")
        self.assertEqual(self.status(pid), "unknown")
        row = self.resolve(pid, "release", confirm=True)
        self.assertEqual(row["status"], "released")
        self.assertEqual(row["released_at"], self.clock())
        self.assertEqual(self.intervals_of(pid), 0)
        self.assertEqual(len(self.resolver(self.conn, self.cfg, MON, MON)), 1)  # offered again
        self.no_writes()

    def test_release_of_a_pending_push(self):
        pid = self.add_row("pending")
        self.assertEqual(self.resolve(pid, "release", confirm=True)["status"], "released")

    def test_release_of_a_created_push_needs_a_verified_404(self):
        eid = self.fake.add_time_entry(MON, 60, WP_A)
        pid = self.add_row("created", op_id=eid)
        self.refused(pid, "release", "entry_still_exists", confirm=True)  # even with confirm: it exists
        self.assertEqual(self.status(pid), "created")
        self.fake.inject("status", method="GET", path=r"/time_entries/\d+$", times=1, code=500)
        self.refused(pid, "release", "cannot_verify", confirm=True)
        self.assertEqual(self.status(pid), "created")
        self.fake.delete_time_entry(eid)
        row = self.resolve(pid, "release")  # no confirm needed once OpenProject says 404
        self.assertEqual(row["status"], "released")
        self.assertEqual(self.intervals_of(pid), 0)
        self.no_writes()  # in particular: nothing was ever deleted in OpenProject

    def test_release_of_a_created_push_without_a_client_is_refused(self):
        pid = self.add_row("created", op_id=5)
        with self.assertRaises(PushError) as cm:
            pushplan.resolve_push(self.conn, None, pid, "release", confirm=True)
        self.assertEqual(cm.exception.code, "cannot_verify")

    def test_failed_and_released_rows_cannot_be_released(self):
        for status in ("failed", "released"):
            pid = self.add_row(status, intervals=False)
            self.refused(pid, "release", "invalid_state", confirm=True)

    def test_releasing_twice_is_refused(self):
        pid = self.add_row("unknown")
        self.resolve(pid, "release", confirm=True)
        self.refused(pid, "release", "invalid_state", confirm=True)

    def test_bad_arguments(self):
        pid = self.add_row("unknown")
        self.refused(10 ** 6, "release", "not_found", status=404, confirm=True)
        for bad in (True, "1", None, 1.0):
            self.refused(bad, "release", "bad_request", status=400, confirm=True)
        for action in ("delete", "", None, "RELEASE"):
            self.refused(pid, action, "bad_request", status=400, confirm=True)
        self.assertEqual(self.status(pid), "unknown")

    def test_release_then_push_again_is_a_manual_decision(self):
        self.work(MON, WP_A, 120)
        plan = self.preview(MON, MON)
        self.fake.inject("status", method="POST", path=r"/time_entries$", times=1, code=503)
        res = self.execute(plan)
        self.assertEqual(res["unknown"], 1)
        self.assertEqual(self.preview(MON, MON)["entries"], [])  # nothing is re-offered automatically
        pid = res["results"][0]["push_id"]
        self.resolve(pid, "release", confirm=True)
        again = self.preview(MON, MON)
        self.assertEqual(len(again["entries"]), 1)
        self.assertEqual(self.execute(again)["created"], 1)


class ReconcileTests(LedgerBase):
    def reconcile(self, **kw):
        return pushplan.reconcile_pending(self.conn, self.cfg, self.op, **kw)

    def test_a_single_matching_entry_makes_the_row_created(self):
        pid = self.add_row("pending")
        eid = self.fake.add_time_entry(MON, 60, WP_A, activity=ACT_ENG)
        self.assertEqual(self.reconcile(), 1)
        row = self.conn.execute("SELECT status, op_time_entry_id FROM pushes WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(tuple(row), ("created", eid))
        self.assertEqual(self.reconcile(), 0)  # idempotent
        self.no_writes()

    def test_no_match_makes_it_unknown_and_keeps_the_time_consumed(self):
        pid = self.add_row("pending")
        self.assertEqual(self.reconcile(), 1)
        self.assertEqual(self.status(pid), "unknown")
        self.assertEqual(self.intervals_of(pid), 1)
        self.assertEqual(self.reconcile(), 0)

    def test_several_matches_are_ambiguous(self):
        pid = self.add_row("pending")
        self.fake.add_time_entry(MON, 60, WP_A, activity=ACT_ENG)
        self.fake.add_time_entry(MON, 60, WP_A, activity=ACT_ENG)
        self.assertEqual(self.reconcile(), 1)
        self.assertEqual(self.status(pid), "unknown")
        self.assertIsNone(self.conn.execute("SELECT op_time_entry_id FROM pushes WHERE id = ?", (pid,)).fetchone()[0])

    def test_only_entries_created_after_the_push_row_minus_a_minute_match(self):
        pid = self.add_row("pending", created_at=self.clock())
        self.fake.add_time_entry(MON, 60, WP_A, activity=ACT_ENG, created_at=self.clock() - 61)  # too old
        self.assertEqual(self.reconcile(), 1)
        self.assertEqual(self.status(pid), "unknown")
        pid2 = self.add_row("pending", wp=WP_B, created_at=self.clock())
        self.fake.add_time_entry(MON, 60, WP_B, activity=ACT_ENG, created_at=self.clock() - 59)  # inside the slack
        self.assertEqual(self.reconcile(), 1)
        self.assertEqual(self.status(pid2), "created")

    def test_wrong_day_work_package_minutes_or_activity_do_not_match(self):
        pid = self.add_row("pending")
        self.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        self.fake.add_time_entry(MON, 60, WP_B, activity=ACT_ENG)
        self.fake.add_time_entry(MON, 45, WP_A, activity=ACT_ENG)
        self.fake.add_time_entry(MON, 60, WP_A, activity=117)
        self.assertEqual(self.reconcile(), 1)
        self.assertEqual(self.status(pid), "unknown")

    def test_entries_linked_to_another_push_are_excluded(self):
        eid = self.fake.add_time_entry(MON, 60, WP_A, activity=ACT_ENG)
        self.add_row("created", op_id=eid)
        pid = self.add_row("pending")
        self.assertEqual(self.reconcile(), 1)
        self.assertEqual(self.status(pid), "unknown")

    def test_two_identical_rows_and_two_identical_entries_stay_unknown(self):
        a = self.add_row("pending", start=at(MON, 9))
        b = self.add_row("pending", start=at(MON, 11))
        self.fake.add_time_entry(MON, 60, WP_A, activity=ACT_ENG)
        self.fake.add_time_entry(MON, 60, WP_A, activity=ACT_ENG)
        self.assertEqual(self.reconcile(), 2)
        self.assertEqual((self.status(a), self.status(b)), ("unknown", "unknown"))  # never guess

    def test_a_failing_lookup_leaves_the_row_untouched(self):
        pid = self.add_row("pending")
        self.fake.inject("status", method="GET", path=r"/time_entries$", times=None, code=500)
        self.assertEqual(self.reconcile(), 0)
        self.assertEqual(self.status(pid), "pending")
        self.fake.clear_injections()
        self.assertEqual(self.reconcile(), 1)

    def test_rows_of_pushes_running_in_this_process_are_skipped(self):
        pid = self.add_row("pending")
        with pushplan._INFLIGHT_LOCK:
            pushplan._INFLIGHT.add(pid)
        try:
            self.assertEqual(self.reconcile(), 0)
            self.assertEqual(self.status(pid), "pending")
        finally:
            with pushplan._INFLIGHT_LOCK:
                pushplan._INFLIGHT.discard(pid)
        self.assertEqual(self.reconcile(), 1)

    def test_unknown_rows_are_only_revisited_on_request(self):
        pid = self.add_row("unknown")
        eid = self.fake.add_time_entry(MON, 60, WP_A, activity=ACT_ENG)
        self.assertEqual(self.reconcile(), 0)
        self.assertEqual(self.status(pid), "unknown")
        self.assertEqual(self.reconcile(include_unknown=True), 1)
        self.assertEqual(self.conn.execute("SELECT op_time_entry_id FROM pushes WHERE id = ?", (pid,)).fetchone()[0], eid)

    def test_only_pending_rows_are_looked_at_by_default_and_other_states_are_never_touched(self):
        ids = {s: self.add_row(s, intervals=False) for s in ("created", "failed", "released")}
        self.assertEqual(self.reconcile(include_unknown=True), 0)
        for s, pid in ids.items():
            self.assertEqual(self.status(pid), s)

    def test_nothing_pending_means_no_openproject_call(self):
        before = len(self.fake.requests)
        self.assertEqual(self.reconcile(), 0)
        self.assertEqual(len(self.fake.requests), before)

    def test_the_batch_size_is_bounded(self):
        old = pushplan.RECONCILE_MAX_ROWS
        pushplan.RECONCILE_MAX_ROWS = 2
        self.addCleanup(setattr, pushplan, "RECONCILE_MAX_ROWS", old)
        for i in range(3):
            self.add_row("pending", wp=(WP_A, WP_B, WP_CS)[i])
        self.assertEqual(self.reconcile(), 2)
        self.assertEqual(self.reconcile(), 1)

    def test_reconcile_never_posts(self):
        self.add_row("pending")
        self.reconcile()
        self.assertEqual(self.posts_made(), 0)

    def posts_made(self):
        return len(self.fake.requests_to("POST", r".*"))


if __name__ == "__main__":
    unittest.main()
