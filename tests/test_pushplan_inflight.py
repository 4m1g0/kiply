"""Ledger rows that THIS process is sending (LED-1).

A row that is ``pending`` while its POST is in flight (or ``unknown`` while the reconcile lookup runs) must not be
released or confirmed by the user, and a late outcome must never resurrect a settled row without its consumed
intervals: otherwise the entry exists in OpenProject while the same time is offered (and pushed) again."""

import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pushplan_support import MON, WP_A, at  # noqa: E402
from test_pushplan_execute import ExecBase  # noqa: E402
from kiply import pushplan  # noqa: E402
from kiply.pushplan import PushError  # noqa: E402


class InFlightBase(ExecBase):
    def setUp(self):
        super().setUp()
        self.hook_failures = []  # assertion failures raised inside a hook: re-raised here after the execute

    def soft(self, fn):
        """Run ``fn`` inside a client hook without letting its failure turn into an "unknown" outcome."""
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - reported by check_hooks
            self.hook_failures.append(exc)
            return None

    def check_hooks(self):
        if self.hook_failures:
            raise self.hook_failures[0]

    def only_push_id(self):
        rows = self.ledger()
        self.assertEqual(len(rows), 1)
        return rows[0]["id"]

    def resolve(self, pid, action, **kw):
        kw.setdefault("clock", self.clock)
        return pushplan.resolve_push(self.conn, self.op, pid, action, **kw)

    def refused_in_flight(self, pid, action, **kw):
        with self.assertRaises(PushError) as cm:
            self.resolve(pid, action, **kw)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "push_in_flight"))

    def run_with(self, plan, method, during):
        """Execute ``plan`` with ``during(push_id)`` running inside the call to ``method`` of the OpenProject client."""
        op = self.hooked()
        seen = []

        def hook(real, *a, **kw):
            seen.append(self.soft(during))
            return real(*a, **kw)
        op.hooks[method] = hook
        res = self.execute(plan, op=op)
        self.check_hooks()
        self.assertEqual(len(seen), 1)
        return res


class ReleaseWhileSendingTests(InFlightBase):
    def test_release_and_confirm_are_refused_while_the_post_is_in_flight(self):
        plan = self.single(minutes=60)

        def during():
            pid = self.only_push_id()
            self.assertEqual(self.ledger()[0]["status"], "pending")
            self.refused_in_flight(pid, "release", confirm=True)
            self.refused_in_flight(pid, "confirm", op_time_entry_id=3001, confirm=True)
        res = self.run_with(plan, "create_time_entry", during)
        row = self.ledger()[0]
        self.assertEqual((res["created"], row["status"]), (1, "created"))
        self.assertIsNone(row["released_at"])
        self.assertEqual(self.consumed_seconds(row["id"]), 3600)  # the time stays consumed
        self.assertEqual(self.preview(MON, MON)["entries"], [])  # ... so it is not offered again
        self.assertEqual(len(self.fake.posts), 1)

    def test_release_is_refused_while_the_reconcile_lookup_runs(self):
        plan = self.single(minutes=60)
        self.fake.inject("status", method="POST", path=r"/time_entries$", times=1, code=503)
        seen = []

        def probe():
            pid = self.only_push_id()
            self.assertEqual(self.ledger()[0]["status"], "unknown")
            self.refused_in_flight(pid, "release", confirm=True)
            seen.append(pid)

        def lookup(real, *a, **kw):
            if self.ledger():  # the reconcile lookup; the earlier ledger read of the execute has no row yet
                self.soft(probe)
            return real(*a, **kw)
        op = self.hooked()
        op.hooks["time_entries"] = lookup
        res = self.execute(plan, op=op)
        self.check_hooks()
        self.assertEqual(len(seen), 1)
        self.assertEqual(res["unknown"], 1)
        self.assertEqual(self.ledger()[0]["status"], "unknown")
        self.assertEqual(self.consumed_seconds(), 3600)

    def test_a_threaded_release_during_a_slow_post_is_refused_and_the_time_stays_consumed(self):
        plan = self.single(minutes=60)
        self.fake.inject("sleep", method="POST", path=r"/time_entries$", times=1, seconds=0.8)
        box = {}
        t = threading.Thread(target=lambda: box.update(res=self.threaded(lambda conn: self.execute(plan, conn=conn))()),
                             daemon=True)
        t.start()
        deadline = time.monotonic() + 10
        while not self.fake.requests_to("POST", r"/time_entries$"):
            self.assertLess(time.monotonic(), deadline, "the POST never started")
            time.sleep(0.01)
        pid = self.only_push_id()  # History during the POST window shows the row as pending
        self.assertEqual(pushplan.list_pushes(self.conn, self.cfg)[0]["status"], "pending")
        self.refused_in_flight(pid, "release", confirm=True)
        t.join(20)
        self.assertFalse(t.is_alive())
        self.assertEqual(box["res"]["created"], 1)
        self.assertEqual(self.ledger()[0]["status"], "created")
        self.assertEqual(self.consumed_seconds(pid), 3600)
        self.assertEqual(self.preview(MON, MON)["entries"], [])
        self.assertEqual(len(self.fake.posts), 1)

    def test_a_row_left_by_a_crash_is_not_in_flight_and_can_still_be_released_or_confirmed(self):
        # not sent by this process (a previous run died): the designed recovery path stays open
        cur = self.conn.execute(
            "INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, comment, status) "
            "VALUES('b_x', ?, ?, ?, 1.0, 3600, 'c', 'pending')", (self.clock(), MON, WP_A))
        pid = cur.lastrowid
        self.conn.execute("INSERT INTO pushed_intervals(push_id, start_ts, end_ts) VALUES(?, ?, ?)",
                          (pid, at(MON, 9), at(MON, 10)))
        self.assertFalse(pushplan.list_pushes(self.conn, self.cfg)[0]["in_flight"])
        self.assertEqual(self.resolve(pid, "release", confirm=True)["status"], "released")

    def test_the_row_is_in_flight_before_it_becomes_visible_as_pending(self):
        # the claim transaction registers the id BEFORE its COMMIT: no window where a pending row can be resolved
        plan = self.single(minutes=60)
        inflight_at_commit = []
        state = {"inserted": False}

        def trace(statement):
            if statement.startswith("INSERT INTO pushes "):
                state["inserted"] = True
            elif statement == "COMMIT" and state["inserted"] and not inflight_at_commit:
                with pushplan._INFLIGHT_LOCK:
                    inflight_at_commit.append(set(pushplan._INFLIGHT))
        self.conn.set_trace_callback(trace)
        self.addCleanup(self.conn.set_trace_callback, None)
        self.assertEqual(self.execute(plan)["created"], 1)
        self.assertEqual(len(inflight_at_commit), 1)
        self.assertEqual(inflight_at_commit[0], {self.only_push_id()})
        with pushplan._INFLIGHT_LOCK:
            self.assertEqual(pushplan._INFLIGHT, set())  # and it is gone again afterwards

    def test_list_pushes_reports_the_in_flight_flag_only_while_sending(self):
        plan = self.single(minutes=60)
        flags = []

        def during():
            flags.append(pushplan.list_pushes(self.conn, self.cfg)[0]["in_flight"])
        self.run_with(plan, "create_time_entry", during)
        self.assertEqual(flags, [True])
        self.assertIs(pushplan.list_pushes(self.conn, self.cfg)[0]["in_flight"], False)


class LateOutcomeTests(InFlightBase):
    """Defence in depth: even if a settle slipped in, a late outcome cannot flip the row back without its intervals."""

    def add_row(self, status, **kw):
        cur = self.conn.execute(
            "INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, comment, status) "
            "VALUES('b_x', ?, ?, ?, 1.0, 3600, 'c', ?)", (self.clock(), MON, WP_A, status))
        pid = cur.lastrowid
        if status in ("pending", "unknown", "created"):
            self.conn.execute("INSERT INTO pushed_intervals(push_id, start_ts, end_ts) VALUES(?, ?, ?)",
                              (pid, at(MON, 9), at(MON, 10)))
        return pid

    def test_finish_row_only_settles_pending_or_unknown_rows(self):
        for status in ("released", "created", "failed"):
            with self.subTest(status):
                pid = self.add_row(status)
                before = self.conn.execute("SELECT * FROM pushes WHERE id = ?", (pid,)).fetchone()
                self.assertIs(pushplan._finish_row(self.conn, pid, "created", 4242, "note"), False)
                self.assertIs(pushplan._finish_row(self.conn, pid, "failed", None, "x", release_intervals=True), False)
                after = self.conn.execute("SELECT * FROM pushes WHERE id = ?", (pid,)).fetchone()
                self.assertEqual(tuple(before), tuple(after))
                self.assertEqual(self.conn.execute("SELECT count(*) FROM pushed_intervals WHERE push_id = ?",
                                                   (pid,)).fetchone()[0], 1 if status == "created" else 0)
        for status in ("pending", "unknown"):
            with self.subTest(status):
                pid = self.add_row(status)
                self.assertIs(pushplan._finish_row(self.conn, pid, "created", 4243), True)

    def test_a_release_that_slips_in_is_undone_by_the_created_outcome_and_the_time_stays_consumed(self):
        plan = self.single(minutes=60)

        def during():  # bypasses the in-flight guard of resolve_push on purpose
            pid = self.only_push_id()
            pushplan._settle_row(self.conn, pid, ("pending",), "released", None, None, True, float(self.clock()))
            self.assertEqual(self.consumed_seconds(pid), 0)
        res = self.run_with(plan, "create_time_entry", during)
        row = self.ledger()[0]
        self.assertEqual((res["created"], row["status"]), (1, "created"))
        self.assertIsNotNone(row["op_time_entry_id"])
        self.assertEqual(row["op_time_entry_id"], res["results"][0]["op_time_entry_id"])
        self.assertIsNone(row["released_at"])
        self.assertEqual(self.consumed_seconds(row["id"]), 3600)
        self.assertIn("released", res["results"][0]["error"])  # reported, not silent
        self.assertEqual(self.preview(MON, MON)["entries"], [])
        self.assertEqual(len(self.fake.posts), 1)

    def test_a_late_failure_does_not_overwrite_a_released_row(self):
        plan = self.single(minutes=60)
        self.fake.inject("status", method="POST", path=r"/time_entries$", times=1, code=422)

        def during():
            pid = self.only_push_id()
            pushplan._settle_row(self.conn, pid, ("pending",), "released", None, None, True, float(self.clock()))
        res = self.run_with(plan, "create_time_entry", during)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(self.ledger()[0]["status"], "released")  # the user's decision stands
        self.assertEqual(self.consumed_seconds(), 0)

    def test_reconcile_does_not_resurrect_a_row_the_user_released_meanwhile(self):
        eid = self.fake.add_time_entry(MON, 60, WP_A, activity=116)
        pid = self.add_row("unknown")
        op = self.hooked()

        def lookup(real, *a, **kw):
            pushplan._settle_row(self.conn, pid, ("unknown",), "released", None, None, True, float(self.clock()))
            return real(*a, **kw)
        op.hooks["time_entries"] = lookup
        outcome = pushplan._reconcile_row(self.conn, op, pid)
        self.assertEqual(outcome["status"], "released")
        row = self.ledger()[0]
        self.assertEqual((row["status"], row["op_time_entry_id"]), ("released", None))
        self.assertEqual(self.consumed_seconds(pid), 0)
        self.assertIsNotNone(eid)


if __name__ == "__main__":
    unittest.main()
