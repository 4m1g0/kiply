"""``kiply.app.Tracker`` and the daemon entry point ``server.run``: start-up, supervised helper threads,
retention, reload, the OpenProject client factory, the aggregated status and real signal handling.

Threads are real but fast (tiny intervals, patched start-up delays); the signal poller is a fake so no ``pactl`` runs.
The subprocess tests start ``server.run`` in a child interpreter that has a temporary HOME and config, an empty PATH
and its own port; the child is stopped through its own ``Popen`` handle (never by name).

Run: ``python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_app.py'``
"""

import contextlib
import io
import json
import logging
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from serverkit import ACT_ENG, MON, THU, TUE, WED, WP_A, Clock, Harness, at, fast_op_factory  # noqa: E402
from kiply import app, calendar_ics, config, openproject, pushplan, retention, server  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
ATLAS = {"app": "vscode", "project": "atlas"}


class FakePoller:
    """Stands in for ``signals.SignalPoller``: records start/stop, can be 'killed'."""

    instances: list = []

    def __init__(self, on_snapshot, cfg_loader):
        self.alive = False
        self.stopped = False
        FakePoller.instances.append(self)

    def start(self):
        self.alive = True

    def stop(self, timeout=None):
        self.alive = False
        self.stopped = True

    def is_alive(self):
        return self.alive


def wait_for(predicate, timeout: float = 5.0, step: float = 0.01) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


# --------------------------------------------------------------------------- start-up


class StartTests(unittest.TestCase):
    def tracker_for(self, h) -> "app.Tracker":
        t = app.Tracker(clock=h.clock, background=False, db_path=h.root / "data" / "second.db",
                        sessionizer_kwargs={"notifier": lambda *a: None, "lock_check": lambda: False})
        self.addCleanup(t.stop)
        return t

    def test_start_writes_extension_json_with_a_private_mode_and_leaves_the_chrome_directory_alone(self):
        """INS-4: ``pairing.json`` is a link to ``extension.json`` made by install-app; the unit no longer grants the
        Chrome extension directory, and an atomic write there would also replace the link by a regular file."""
        h = Harness(self)
        chrome = h.root / "chrome-ext"
        chrome.mkdir()
        link = chrome / "pairing.json"
        link.symlink_to(config.extension_file())
        config.update({"integrations": {"chrome_extension_dir": str(chrome)}})
        self.tracker_for(h).start(h.port)
        data = json.loads(config.extension_file().read_text())
        self.assertEqual(data, {"url": f"http://127.0.0.1:{h.port}", "token": h.ingest_token})
        self.assertEqual(config.extension_file().stat().st_mode & 0o777, 0o600)
        self.assertTrue(link.is_symlink(), "the daemon replaced the pairing link by a regular file")
        self.assertEqual(json.loads(link.read_text()), data)  # what the Chrome extension fetches
        self.assertNotIn(h.ui_token, link.read_text())
        self.assertEqual([p.name for p in chrome.iterdir()], ["pairing.json"])

    def test_a_chrome_extension_directory_nobody_can_write_is_not_an_issue_at_all(self):
        """INS-2 turned a failing pairing write into a warning; INS-4 removes the write, so there is nothing to warn about
        (and nothing that could stop the window collector, the web UI or the push from starting)."""
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        h = Harness(self)
        chrome = h.root / "chrome-ext"
        chrome.mkdir()
        os.chmod(chrome, 0o500)
        self.addCleanup(os.chmod, chrome, 0o700)
        config.update({"integrations": {"chrome_extension_dir": str(chrome)}})
        t = self.tracker_for(h)
        t.start(h.port)
        self.assertEqual(json.loads(config.extension_file().read_text())["token"], h.ingest_token)
        self.assertEqual([w for w in t.warnings if "pairing" in w.lower() or "chrome" in w.lower()], [])
        self.assertEqual([w for w in t.status(h.db())["warnings"] if "pairing" in w.lower()], [])
        t.reload()
        self.assertEqual([w for w in t.warnings if "pairing" in w.lower()], [])
        self.assertEqual(list(chrome.iterdir()), [])

    def test_start_moves_history_of_an_app_that_is_recognised_now(self):
        """Rows stored as an unknown app before the classifier knew its window class (VS Code's ``com.microsoft.VSCode``)
        are classified again before tracking resumes."""
        from kiply import db
        h = Harness(self)
        path = h.root / "data" / "second.db"
        conn = db.connect(path)
        try:
            title = "main.c - Visual Studio Code"
            conn.execute(
                "INSERT INTO segments (day, start_ts, end_ts, kind, app, label, ctx_key, facets, window_id, wm_class, app_id, "
                "pid, title, row_key) VALUES ('2026-12-02', 100, 200, 'active', 'other', 'Com.microsoft.VSCode', "
                "'other|wm=com.microsoft.VSCode', ?, '7', 'com.microsoft.VSCode', NULL, 4242, ?, 'old')",
                (json.dumps({"app": "other", "track": "foreground", "wm_class": "com.microsoft.VSCode", "title": title}), title))
        finally:
            conn.close()
        self.tracker_for(h).start(h.port)
        conn = db.connect(path)
        try:
            row = conn.execute("SELECT app, ctx_key, start_ts, end_ts FROM segments").fetchone()
        finally:
            conn.close()
        self.assertEqual(tuple(row), ("vscode", "vscode|project=(none)", 100.0, 200.0))

    def test_start_merges_a_call_that_history_split_into_several_rows(self):
        """A call stored as consecutive rows by an earlier version becomes one row before the sessionizer opens."""
        from kiply import db
        h = Harness(self)
        path = h.root / "data" / "second.db"
        conn = db.connect(path)
        try:
            for start, end in ((1000.0, 1600.3), (1600.5, 2400.0), (2430.0, 3000.0)):
                conn.execute(
                    "INSERT INTO meetings (day, start_ts, end_ts, app, title, label, ctx_key, facets, evidence, closed) "
                    "VALUES (?, ?, ?, 'teams', 'Sprint review', 'Meeting - Sprint review', "
                    "'meeting|teams|Sprint review', '{}', '[\"title\"]', 1)", (TUE, at(TUE, 10) + start, at(TUE, 10) + end))
        finally:
            conn.close()
        self.tracker_for(h).start(h.port)
        conn = db.connect(path)
        try:
            rows = [tuple(r) for r in conn.execute("SELECT start_ts, end_ts FROM meetings")]
        finally:
            conn.close()
        self.assertEqual(rows, [(at(TUE, 10) + 1000.0, at(TUE, 10) + 3000.0)])

    def test_the_calendar_callback_returns_the_busy_timed_events_overlapping_the_span(self):
        h = Harness(self)
        t = self.tracker_for(h)
        base = at(TUE, 10)

        def event(uid, start, end, **kw):
            return {"uid": uid, "title": uid.title(), "start": base + start, "end": base + end, "seconds": end - start,
                    "all_day": False, "online": True, "busy": "BUSY", "transparent": False, "source": 0, **kw}

        events = [event("review", 0, 3600), event("lunch", 0, 3600, busy="FREE"), event("focus", 0, 3600, transparent=True),
                  event("holiday", -36000, 50400, all_day=True), event("later", 7200, 9000)]
        with mock.patch.object(calendar_ics, "sources", return_value=[{"url": "https://cal.example/feed.ics"}]), \
                mock.patch.object(calendar_ics, "calendar_events", return_value=events) as feed:
            got = t._calendar_events(base + 600, base + 1200)
            self.assertEqual(got, [{"uid": "review", "title": "Review", "start": base, "end": base + 3600}])
            t._calendar_events(base + 600, base + 1200)
            self.assertEqual(feed.call_count, 1, "a day's events are cached for a minute")
            self.assertEqual([e["uid"] for e in t._calendar_events(base + 3000, base + 7500)], ["review", "later"])
        with mock.patch.object(calendar_ics, "sources", side_effect=RuntimeError("boom")):
            self.assertEqual(t._calendar_events(base, base + 60), [])

    def test_a_missing_extension_json_is_still_fatal(self):
        """The GNOME collector cannot authenticate without extension.json: that failure must not be swallowed."""
        h = Harness(self)
        t = app.Tracker(clock=h.clock, background=False, db_path=h.root / "data" / "second.db",
                        sessionizer_kwargs={"notifier": lambda *a: None, "lock_check": lambda: False})
        self.addCleanup(t.stop)
        with mock.patch.object(config, "_atomic_write", side_effect=OSError(30, "Read-only file system")):
            with self.assertRaises(OSError):
                t.start(h.port)

    def test_directories_and_files_are_private(self):
        h = Harness(self)
        self.assertEqual(config.config_dir().stat().st_mode & 0o077, 0)
        self.assertEqual(config.data_dir().stat().st_mode & 0o077, 0)
        for path in (config.token_file(), config.ui_token_file(), config.extension_file()):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path.name)
        self.assertEqual(Path(h.tracker.db_path).stat().st_mode & 0o077, 0)

    def test_loose_permissions_are_repaired_and_reported(self):
        h = Harness(self)
        self.assertEqual([w for w in h.tracker.warnings if "permissions" in w], [])  # a clean tree starts clean
        os.chmod(config.token_file(), 0o644)
        os.chmod(h.tracker.db_path, 0o664)
        os.chmod(config.config_dir(), 0o755)
        os.chmod(config.data_dir(), 0o750)
        t = app.Tracker(clock=h.clock, background=False, db_path=h.root / "data" / "second.db",
                        sessionizer_kwargs={"notifier": lambda *a: None, "lock_check": lambda: False})
        self.addCleanup(t.stop)
        t.start(h.port)
        self.assertIn("repaired permissions of token", " ".join(t.warnings).replace(config.token_file().name, "token"))
        self.assertIn("repaired permissions of the config directory", t.warnings)
        self.assertIn("repaired permissions of the data directory", t.warnings)
        self.assertEqual(config.token_file().stat().st_mode & 0o077, 0)
        self.assertEqual(Path(h.tracker.db_path).stat().st_mode & 0o077, 0)
        self.assertEqual(config.config_dir().stat().st_mode & 0o777, 0o700)
        self.assertEqual(config.data_dir().stat().st_mode & 0o777, 0o700)
        status = t.status(h.db())
        self.assertTrue(any("repaired permissions" in w for w in status["warnings"]))

    def test_permission_warnings_reach_the_status(self):
        h = Harness(self)
        h.tracker.warnings.append("repaired permissions of token")
        conn = h.db()
        st = h.tracker.status(conn)
        self.assertIn("repaired permissions of token", st["warnings"])

    def test_background_false_starts_no_threads(self):
        before = {t.name for t in threading.enumerate()}
        h = Harness(self)
        new = {t.name for t in threading.enumerate()} - before
        self.assertFalse([n for n in new if n.startswith("kiply-")], new)
        self.assertIsNotNone(h.tracker.sessionizer)

    def test_stop_checkpoints_the_database_and_is_idempotent(self):
        import shutil
        import sqlite3
        h = Harness(self)
        for back in (30, 20, 10, 0):
            h.post("/api/ingest/window", h.window_payload(ts=h.clock() - back), token="ingest")
        h.tracker.stop()
        h.tracker.stop()
        copy = h.root / "main-file-only.db"
        shutil.copyfile(h.tracker.db_path, copy)  # without the -wal file: only what a graceful stop has merged
        conn = sqlite3.connect(copy)
        try:
            rows = conn.execute("SELECT app, end_ts - start_ts FROM segments").fetchall()
        finally:
            conn.close()
        self.assertEqual([(r[0], r[1]) for r in rows], [("vscode", 30.0)])


# --------------------------------------------------------------------------- helper threads


class ThreadTests(unittest.TestCase):
    def background(self, **kw) -> Harness:
        FakePoller.instances = []
        patches = [mock.patch.object(app, "MAINTENANCE_FIRST_DELAY_S", 0.0), mock.patch.object(app, "CALENDAR_FIRST_DELAY_S", 0.0),
                   mock.patch.object(app, "GIT_FIRST_DELAY_S", 0.0), mock.patch.object(app, "MAINTENANCE_CHECK_S", 0.01),
                   mock.patch.object(app, "CALENDAR_CHECK_S", 0.01), mock.patch.object(app, "GIT_SCAN_EVERY_S", 0.01)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        tk = {"poller_factory": FakePoller, "tick_interval": 0.01, "supervise_interval": 0.01}
        tk.update(kw.pop("tracker_kwargs", {}))
        h = Harness(self, background=True, tracker_kwargs=tk, **kw)
        return h

    def test_all_helpers_run_and_stop_cleanly(self):
        h = self.background()
        names = {t.name for t in threading.enumerate()}
        for expected in ("tick", "maintenance", "calendar", "git", "supervisor"):
            self.assertIn(f"kiply-{expected}", names)
        self.assertEqual(len(FakePoller.instances), 1)
        self.assertTrue(FakePoller.instances[0].is_alive())
        h.stop()
        self.assertTrue(FakePoller.instances[0].stopped)
        self.assertTrue(wait_for(lambda: not any(t.name.startswith("kiply-") and t.name != "kiply-signals"
                                                 for t in threading.enumerate())))

    def test_the_tick_loop_ticks(self):
        h = self.background()
        seen = threading.Event()
        count = []

        def tick():
            count.append(1)
            if len(count) >= 3:
                seen.set()

        with mock.patch.object(h.tracker.sessionizer, "tick", tick):
            self.assertTrue(seen.wait(5))

    def test_a_crashing_helper_is_restarted_logged_and_shown_as_a_warning(self):
        h = self.background(tracker_kwargs={"supervise_interval": 3600})  # drive the supervisor by hand
        runs = []

        def flaky():
            runs.append(1)
            if len(runs) == 1:
                raise RuntimeError("secret-text-must-not-be-logged")
            h.tracker._stop.wait(5)

        h.tracker._register("flaky", flaky)
        self.assertTrue(wait_for(lambda: not h.tracker._workers["flaky"]["thread"].is_alive()))
        self.assertEqual(h.tracker.supervise_once(), ["flaky"])
        self.assertTrue(wait_for(lambda: len(runs) == 2))
        self.assertEqual(h.tracker.thread_restarts, {"flaky": 1})
        self.assertEqual(h.tracker.supervise_once(), [])  # alive now: nothing to do
        self.assertIn("helper thread flaky stopped: RuntimeError", h.logs.text)
        self.assertNotIn("secret-text-must-not-be-logged", h.logs.text)
        warnings = h.get("/api/status").json["warnings"]
        self.assertIn("helper thread flaky was restarted 1 time(s)", warnings)

    def test_the_supervisor_thread_restarts_a_dead_helper_by_itself(self):
        h = self.background()
        runs = []

        def once():
            runs.append(1)
            if len(runs) == 1:
                raise ValueError("boom")
            h.tracker._stop.wait(5)

        h.tracker._register("once", once)
        self.assertTrue(wait_for(lambda: len(runs) >= 2))
        self.assertGreaterEqual(h.tracker.thread_restarts.get("once", 0), 1)

    def test_a_dead_signal_poller_is_restarted(self):
        h = self.background(tracker_kwargs={"supervise_interval": 3600})
        first = FakePoller.instances[0]
        first.alive = False
        self.assertEqual(h.tracker.supervise_once(), ["signals"])
        self.assertEqual(len(FakePoller.instances), 2)
        self.assertTrue(FakePoller.instances[1].is_alive())
        self.assertEqual(h.tracker.thread_restarts["signals"], 1)

    def test_a_poller_that_cannot_restart_does_not_crash_the_daemon(self):
        h = self.background(tracker_kwargs={"supervise_interval": 3600})
        FakePoller.instances[0].alive = False
        with mock.patch.object(h.tracker, "_start_poller", side_effect=OSError("no")):
            self.assertEqual(h.tracker.supervise_once(), [])
        self.assertIn("restarting the signal poller failed: OSError", h.logs.text)

    def test_no_supervision_while_stopping(self):
        h = self.background(tracker_kwargs={"supervise_interval": 3600})
        h.tracker._stopping = True
        FakePoller.instances[0].alive = False
        self.assertEqual(h.tracker.supervise_once(), [])
        h.tracker._stopping = False

    def test_maintenance_calendar_and_git_loops_call_their_work(self):
        FakePoller.instances = []
        done = {name: threading.Event() for name in ("maintenance", "calendar", "git")}
        with mock.patch.object(app.Tracker, "maintenance_once", lambda self, now=None: done["maintenance"].set()), \
                mock.patch.object(app.Tracker, "calendar_once", lambda self: done["calendar"].set() or []), \
                mock.patch.object(app.Tracker, "git_once", lambda self: done["git"].set() or 0):
            self.background()
            for name, ev in done.items():
                self.assertTrue(ev.wait(5), name)

    def test_a_failing_helper_iteration_does_not_stop_the_loop(self):
        calls = []

        def boom(self, now=None):
            calls.append(1)
            raise RuntimeError("db is locked")

        with mock.patch.object(app.Tracker, "maintenance_once", boom):
            h = self.background()
            self.assertTrue(wait_for(lambda: len(calls) >= 3))
            self.assertTrue(h.tracker._workers["maintenance"]["thread"].is_alive())
        self.assertIn("maintenance failed: RuntimeError", h.logs.text)
        self.assertNotIn("db is locked", h.logs.text)


# --------------------------------------------------------------------------- start-up job (reconcile)


class StartupJobTests(unittest.TestCase):
    def test_without_a_key_nothing_is_contacted(self):
        FakePoller.instances = []
        h = Harness(self, fake_op=True, background=True, tracker_kwargs={"poller_factory": FakePoller})
        config.clear_api_key()
        h.tracker.drop_op_client()
        h.tracker._startup_job()
        self.assertEqual(h.fake.requests, [])

    def test_pending_pushes_are_reconciled_at_start_when_a_key_exists(self):
        FakePoller.instances = []
        h = Harness(self, fake_op=True)
        conn = h.db()
        pushplan.ensure_schema(conn)
        conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status)"
                     " VALUES('b', 1, ?, ?, 1.0, 3600, 'pending')", (TUE, WP_A))
        h.tracker._startup_job()
        status = conn.execute("SELECT status FROM pushes").fetchone()[0]
        self.assertEqual(status, "unknown")  # no matching entry in OpenProject: the user decides
        self.assertTrue(h.fake.requests_to("GET", r"/time_entries"))
        self.assertEqual(h.fake.posts, [])
        self.assertIn("reconciled 1 pending push", h.logs.text)

    def test_a_matching_entry_makes_the_pending_push_created(self):
        h = Harness(self, fake_op=True)
        eid = h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG, comment="x")
        conn = h.db()
        pushplan.ensure_schema(conn)
        conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, comment, activity_id, status)"
                     " VALUES('b', ?, ?, ?, 1.0, 3600, 'x', ?, 'pending')", (h.clock(), TUE, WP_A, ACT_ENG))
        h.tracker._startup_job()
        row = conn.execute("SELECT status, op_time_entry_id FROM pushes").fetchone()
        self.assertEqual((row[0], row[1]), ("created", eid))

    def test_failures_are_logged_by_class_and_never_with_the_key(self):
        h = Harness(self, fake_op=True)
        conn = h.db()
        pushplan.ensure_schema(conn)
        conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status)"
                     " VALUES('b', 1, ?, ?, 1.0, 3600, 'pending')", (TUE, WP_A))
        h.fake.inject("status", method="GET", path=r"/", times=None, code=401)
        h.tracker._startup_job()
        self.assertNotIn(h.fake.api_key, h.logs.text)
        self.assertNotIn(h.fake.base_url, h.logs.text)
        self.assertEqual(conn.execute("SELECT status FROM pushes").fetchone()[0], "pending")  # untouched
        rows = {r["id"]: r for r in h.tracker.status(conn)["setup"]}
        self.assertEqual(rows["openproject"]["state"], "error")

    def test_the_startup_thread_is_joined_by_stop(self):
        FakePoller.instances = []
        h = Harness(self, fake_op=True, background=True, tracker_kwargs={"poller_factory": FakePoller})
        h.stop()
        self.assertFalse(h.tracker._startup.is_alive())

    def test_known_project_identifiers_are_learned(self):
        h = Harness(self, fake_op=True)
        with mock.patch.object(h.tracker.enrich, "set_known_project_identifiers") as learn:
            h.tracker._startup_job()
        learn.assert_called_once()
        self.assertIn("APEX", set(learn.call_args[0][0]))


# --------------------------------------------------------------------------- reconcile worker (LED-4)


class ReconcileWorkerTests(unittest.TestCase):
    """The start-up job is ONE attempt. A pending row left by a crash used to stay pending (time consumed, counted in the
    cap, offered as 'Pending' with a button that releases it - and a duplicate when the entry does exist) for as long as the
    daemon ran if OpenProject was unreachable in the first seconds after login."""

    def background(self, **timing) -> Harness:
        FakePoller.instances = []
        values = {"MAINTENANCE_FIRST_DELAY_S": 3600.0, "CALENDAR_FIRST_DELAY_S": 3600.0, "GIT_FIRST_DELAY_S": 3600.0,
                  "RECONCILE_FIRST_DELAY_S": 0.0, "RECONCILE_MIN_S": 0.05, "RECONCILE_MAX_S": 0.2,
                  "RECONCILE_IDLE_S": 0.05, "RECONCILE_GRACE_S": 0.0}
        values.update(timing)
        for name, value in values.items():
            p = mock.patch.object(app, name, value)
            p.start()
            self.addCleanup(p.stop)
        h = Harness(self, fake_op=True, background=True,
                    tracker_kwargs={"poller_factory": FakePoller, "tick_interval": 5.0, "supervise_interval": 5.0})
        return h

    def pending(self, h, status="pending", created_at=1.0) -> int:
        conn = h.db()
        pushplan.ensure_schema(conn)
        cur = conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, activity_id, status)"
                           " VALUES('b', ?, ?, ?, 1.0, 3600, ?, ?)", (created_at, TUE, WP_A, ACT_ENG, status))
        return int(cur.lastrowid)

    def state(self, h, pid: int) -> tuple:
        row = h.db().execute("SELECT status, op_time_entry_id FROM pushes WHERE id = ?", (pid,)).fetchone()
        return row[0], row[1]

    def test_a_pending_row_converges_once_openproject_answers_without_a_restart(self):
        h = self.background()
        eid = h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG, comment="x")
        pid = self.pending(h)
        h.fake.inject("drop", method="GET", path=r"/", times=None)  # OpenProject is unreachable (VPN not up yet)
        h.tracker._startup_job()  # the one-shot at login: the lookup fails
        self.assertEqual(self.state(h, pid), ("pending", None))
        self.assertIn("reconcile", h.logs.text)  # the failure is visible in the log (class only)
        self.assertNotIn(h.fake.api_key, h.logs.text)
        with mock.patch.object(h.tracker, "_startup_job") as again:
            h.fake.clear_injections()  # the network comes back
            self.assertTrue(wait_for(lambda: self.state(h, pid) == ("created", eid), 8), self.state(h, pid))
        again.assert_not_called()

    def test_a_pending_row_with_no_entry_becomes_unknown_and_is_not_polled_any_more(self):
        h = self.background()
        pid = self.pending(h)
        self.assertTrue(wait_for(lambda: self.state(h, pid)[0] == "unknown", 8))
        n = len(h.fake.requests_to("GET", r"/time_entries"))
        time.sleep(0.4)
        self.assertEqual(len(h.fake.requests_to("GET", r"/time_entries")), n, "nothing is pending: no more requests")

    def test_unknown_rows_are_never_rechecked_in_the_background(self):
        """An unbounded background re-check could adopt an unrelated, later entry with the same values: the user decides."""
        h = self.background()
        h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        pid = self.pending(h, "unknown")
        time.sleep(0.5)
        self.assertEqual(self.state(h, pid), ("unknown", None))
        self.assertEqual(h.fake.requests_to("GET", r"/time_entries"), [])

    def test_a_row_that_may_still_be_in_flight_is_left_alone(self):
        startup = mock.patch.object(app.Tracker, "_startup_job")  # the one-shot at login settles every pending row: it has
        startup.start()                                           # no push of its own yet, so it needs no grace period
        self.addCleanup(startup.stop)
        h = self.background(RECONCILE_GRACE_S=3600.0)
        h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        pid = self.pending(h, created_at=h.clock())
        time.sleep(0.5)
        self.assertEqual(self.state(h, pid), ("pending", None))
        self.assertEqual(h.fake.requests_to("GET", r"/time_entries"), [])

    def test_after_a_rejected_key_nothing_more_is_sent_until_the_settings_change(self):
        h = self.background()
        pid = self.pending(h)
        h.fake.inject("status", method="GET", path=r"/", times=None, code=401)
        self.assertTrue(wait_for(lambda: h.tracker._op_problem == "auth", 8))
        time.sleep(0.2)
        n = len(h.fake.requests)
        time.sleep(0.6)
        self.assertEqual(len(h.fake.requests), n, "the worker keeps hammering a key that OpenProject refused")
        self.assertEqual(self.state(h, pid), ("pending", None))
        h.fake.clear_injections()
        h.tracker.drop_op_client()  # saving the settings (or a SIGHUP) makes it try again
        self.assertTrue(wait_for(lambda: self.state(h, pid)[0] == "unknown", 8))

    def test_failures_back_off(self):
        h = self.background(RECONCILE_MIN_S=0.05, RECONCILE_MAX_S=0.4)
        self.pending(h)
        h.fake.inject("drop", method="GET", path=r"/time_entries", times=None)
        time.sleep(1.2)
        attempts = len(h.fake.requests_to("GET", r"/time_entries"))
        self.assertGreaterEqual(attempts, 3)
        self.assertLess(attempts, 15, "constant-rate retries: no back-off")

    def test_the_worker_is_supervised_and_stopped_with_the_tracker(self):
        h = self.background()
        self.assertIn("kiply-reconcile", {t.name for t in threading.enumerate()})
        h.stop()
        self.assertTrue(wait_for(lambda: "kiply-reconcile" not in {t.name for t in threading.enumerate()}))


# --------------------------------------------------------------------------- maintenance


class MaintenanceTests(unittest.TestCase):
    DAY = 86400.0

    def test_daily_purge_by_the_retention_setting(self):
        h = Harness(self)
        now = h.clock()
        h.add_segment(now - 200 * self.DAY, now - 200 * self.DAY + 600)  # older than 180 days
        h.add_segment(now - 10 * self.DAY, now - 10 * self.DAY + 600)
        res = h.tracker.maintenance_once(now)
        self.assertEqual(res["counts"]["segments"], 1)
        self.assertEqual(h.db().execute("SELECT COUNT(*) FROM segments").fetchone()[0], 1)
        self.assertIsNone(h.tracker.maintenance_once(now + 3600))  # once a day
        self.assertIsNone(h.tracker.maintenance_once(now + 22 * 3600))
        self.assertIsNotNone(h.tracker.maintenance_once(now + 24 * 3600))

    def seed_recent_history(self, h, now: float) -> None:
        for back in (3, 2, 1):
            h.add_segment(now - back * self.DAY, now - back * self.DAY + 3600)
        h.add_meeting(now - 2 * self.DAY, now - 2 * self.DAY + 1800)
        conn = h.db()
        pushplan.ensure_schema(conn)
        conn.execute("INSERT INTO evidence(day, ts, kind, ref, label) VALUES('2026-12-01', ?, 'commit', 'r', 'l')", (now - self.DAY,))
        cur = conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status)"
                           " VALUES('b', ?, '2026-12-02', 1, 1.0, 3600, 'created')", (now - self.DAY,))
        conn.execute("INSERT INTO pushed_intervals(push_id, start_ts, end_ts) VALUES(?,?,?)",
                     (cur.lastrowid, now - 2 * self.DAY, now - 2 * self.DAY + 3600))

    def counts(self, h) -> dict:
        return {t: h.db().execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                for t in ("segments", "meetings", "evidence", "pushed_intervals", "pushes")}

    def test_a_clock_a_year_ahead_does_not_erase_the_history(self):
        """OPE-04: the daily purge trusted the wall clock; at +365 days it deleted every segment, meeting and pushed
        interval, and its stored time made every later purge wait until the clock caught up."""
        h = Harness(self)
        now = h.clock()
        self.seed_recent_history(h, now)
        before = self.counts(h)
        self.assertIsNone(h.tracker.maintenance_once(now + 365 * self.DAY))
        self.assertEqual(self.counts(h), before)
        self.assertIn("clock", h.logs.text)
        # the refusal does not latch: with the right clock the next purge runs at once
        later = h.tracker.maintenance_once(now)
        self.assertIsNotNone(later)
        self.assertEqual(later["counts"]["segments"], 0)

    def test_a_last_purge_stored_in_the_future_does_not_block_the_next_purge(self):
        h = Harness(self)
        now = h.clock()
        conn = h.db()
        conn.execute("INSERT INTO meta(key, value) VALUES('maintenance:last_purge', ?)", (repr(now + 365 * self.DAY),))
        self.assertIsNotNone(h.tracker.maintenance_once(now))
        self.assertIsNone(h.tracker.maintenance_once(now + 3600))  # and the normal once-a-day rhythm is back

    def test_a_forward_clock_step_while_the_daemon_runs_holds_the_purge_for_a_day(self):
        """The newest-data guard cannot see this one: the tracker keeps stamping new rows at the stepped time. The wall clock
        is compared with the system uptime (which includes suspend) instead."""
        h = Harness(self)
        boot = [1000.0]
        h.tracker._boot_clock = lambda: boot[0]
        now = h.clock()
        h.add_segment(now - 3 * self.DAY, now - 3 * self.DAY + 3600)
        self.assertIsNotNone(h.tracker.maintenance_once())  # first run: nothing to compare with
        h.clock.advance(self.DAY)
        boot[0] += self.DAY  # a day passes (a suspend counts for both clocks): no false alarm
        self.assertIsNotNone(h.tracker.maintenance_once())
        h.clock.advance(365 * self.DAY)  # the step
        h.add_segment(h.clock() - 120, h.clock() - 60)  # the tracker records at the stepped time
        self.assertIsNone(h.tracker.maintenance_once())
        self.assertEqual(self.counts(h)["segments"], 2)
        self.assertIn("uptime", h.logs.text)
        h.clock.advance(-365 * self.DAY)  # NTP corrects it a moment later
        self.assertIsNone(h.tracker.maintenance_once(), "still on hold")
        h.clock.advance(23.5 * 3600)  # a purge is due again, but the day's hold (counted in uptime) is not over
        boot[0] += 23.5 * 3600
        self.assertIsNone(h.tracker.maintenance_once(), "due, but inside the hold")
        h.clock.advance(3600)
        boot[0] += 3600
        self.assertIsNotNone(h.tracker.maintenance_once(), "the hold is over and the clock agrees with the uptime again")

    def test_a_last_vacuum_stored_in_the_future_does_not_postpone_the_next_one(self):
        h = Harness(self)
        now = h.clock()
        h.db().execute("INSERT INTO meta(key, value) VALUES('maintenance:last_vacuum', ?)", (repr(now + 365 * self.DAY),))
        self.assertTrue(h.tracker.maintenance_once(now)["vacuumed"])

    def test_a_wal_truncation_that_a_purge_could_not_finish_is_retried_by_the_maintenance_check(self):
        """PRV-004 / OPE-06: a checkpoint blocked by a reader reports it and leaves a flag; the loop that already runs every ten
        minutes finishes the job once the reader is gone, even when no purge is due."""
        h = Harness(self)
        now = h.clock()
        self.assertIsNotNone(h.tracker.maintenance_once(now))  # the daily purge has run: the next one is not due
        h.add_segment(now - 120, now - 60)
        conn = h.db()
        conn.execute("INSERT INTO meta(key, value) VALUES(?, '1')", (retention.WAL_PENDING_KEY,))  # a truncation is owed
        reader = sqlite3.connect(h.tracker.db_path, isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM segments").fetchone()  # a snapshot older than the segment just written
        h.add_segment(now - 50, now - 40)
        with mock.patch.object(retention, "WAL_ATTEMPTS", 1), mock.patch.object(retention, "WAL_BUSY_MS", 50):
            self.assertIsNone(h.tracker.maintenance_once(now + 60))
        self.assertIsNotNone(conn.execute("SELECT 1 FROM meta WHERE key = ?", (retention.WAL_PENDING_KEY,)).fetchone(),
                             "still owed: a reader holds the log")
        reader.execute("ROLLBACK")
        self.assertIsNone(h.tracker.maintenance_once(now + 120))
        self.assertIsNone(conn.execute("SELECT 1 FROM meta WHERE key = ?", (retention.WAL_PENDING_KEY,)).fetchone())
        wal = Path(str(h.tracker.db_path) + "-wal")
        self.assertTrue(not wal.exists() or wal.stat().st_size == 0, "the log was emptied")

    def test_the_automatic_purge_still_deletes_what_is_older_than_the_retention(self):
        h = Harness(self)
        now = h.clock()
        h.add_segment(now - 200 * self.DAY, now - 200 * self.DAY + 600)
        h.add_segment(now - 100 * self.DAY, now - 100 * self.DAY + 600)
        h.add_segment(now - 60, now)
        res = h.tracker.maintenance_once(now)
        self.assertEqual(res["counts"]["segments"], 1)
        self.assertEqual(self.counts(h)["segments"], 2)

    def test_vacuum_runs_monthly(self):
        h = Harness(self)
        now = h.clock()
        first = h.tracker.maintenance_once(now)
        self.assertTrue(first["vacuumed"])  # never vacuumed before
        second = h.tracker.maintenance_once(now + 2 * self.DAY)
        self.assertFalse(second["vacuumed"])
        third = h.tracker.maintenance_once(now + 31 * self.DAY)
        self.assertTrue(third["vacuumed"])
        fourth = h.tracker.maintenance_once(now + 33 * self.DAY)
        self.assertFalse(fourth["vacuumed"])

    def test_retention_follows_the_setting(self):
        h = Harness(self)
        config.update({"tracking": {"retention_days": 30}})
        now = h.clock()
        h.add_segment(now - 40 * self.DAY, now - 40 * self.DAY + 600)
        h.add_segment(now - 20 * self.DAY, now - 20 * self.DAY + 600)
        h.tracker.maintenance_once(now)
        self.assertEqual(h.db().execute("SELECT COUNT(*) FROM segments").fetchone()[0], 1)

    def test_pushed_ledger_and_rules_survive_a_purge(self):
        h = Harness(self)
        now = h.clock()
        conn = h.db()
        pushplan.ensure_schema(conn)
        conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status)"
                     " VALUES('b', ?, '2025-01-02', 1, 1.0, 3600, 'created')", (now - 300 * self.DAY,))
        h.tracker.maintenance_once(now)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM pushes").fetchone()[0], 1)

    def test_calendar_once_without_feeds_does_nothing(self):
        h = Harness(self)
        with mock.patch.object(calendar_ics, "refresh_calendars") as refresh:
            self.assertEqual(h.tracker.calendar_once(), [])
        refresh.assert_not_called()

    def test_calendar_once_refreshes_configured_feeds_and_the_status_reports_them(self):
        h = Harness(self)
        ics = Path(os.environ["HOME"]) / "work.ics"
        ics.write_text("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\nBEGIN:VEVENT\r\nUID:1@test\r\n"
                       "DTSTAMP:20261201T080000Z\r\nDTSTART:20261203T090000Z\r\nDTEND:20261203T100000Z\r\n"
                       "SUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
        config.update({"meetings": {"calendar_ics": [str(ics)]}})
        h.tracker.calendar_once()
        rows = {r["id"]: r for r in h.tracker.status(h.db())["setup"]}
        self.assertEqual(rows["calendar"]["state"], "ok", rows["calendar"])
        self.assertIn("1 calendar feed", rows["calendar"]["detail"])

    def test_a_failing_feed_is_an_error_row_without_the_url(self):
        h = Harness(self)
        secret_url = "https://calendar.example.com/private/abcdef0123456789/basic.ics"
        config.update({"meetings": {"calendar_ics": [secret_url]}})
        with mock.patch.object(calendar_ics, "calendar_status", return_value=[{"error": "timeout"}]):
            rows = {r["id"]: r for r in h.tracker.status(h.db())["setup"]}
        self.assertEqual(rows["calendar"]["state"], "error")
        self.assertNotIn("abcdef0123456789", json.dumps(rows["calendar"]))
        self.assertNotIn("abcdef0123456789", h.get("/api/status").text)

    def test_git_once_scans_only_when_enabled(self):
        h = Harness(self)
        with mock.patch.object(app.gitevidence, "scan_commits", return_value=2) as scan:
            self.assertEqual(h.tracker.git_once(), 2)  # one range (yesterday..today), two commits
        self.assertEqual(scan.call_count, 1)
        config.update({"git": {"enabled": False}})
        with mock.patch.object(app.gitevidence, "scan_commits") as scan:
            self.assertEqual(h.tracker.git_once(), 0)
        scan.assert_not_called()

    def test_the_git_worker_also_ends_branch_rules_and_only_when_enabled(self):
        h = Harness(self)
        with mock.patch.object(app.gitevidence, "scan_commits", return_value=0), \
                mock.patch.object(app.gitevidence, "check_branch_rules", return_value=1) as check:
            h.tracker.git_once()
        self.assertEqual(check.call_count, 1)
        self.assertEqual(check.call_args.kwargs["now"], h.tracker.clock())
        config.update({"git": {"enabled": False}})
        with mock.patch.object(app.gitevidence, "check_branch_rules") as check:
            h.tracker.git_once()
        check.assert_not_called()

    def test_requested_git_ranges_are_scanned_once(self):
        h = Harness(self)
        h.tracker.request_git_scan(MON, TUE)
        with mock.patch.object(app.gitevidence, "scan_commits", return_value=0) as scan:
            h.tracker.git_once()
            h.tracker.git_once()
        ranges = [c.args[2:4] for c in scan.call_args_list]
        self.assertEqual(ranges.count((MON, TUE)), 1)

    def test_git_repository_count_in_the_status(self):
        h = Harness(self)
        for name in ("alpha", "beta"):
            git = h.root / "repos" / name / ".git"
            git.mkdir(parents=True)
            (git / "HEAD").write_text("ref: refs/heads/main\n")
        rows = {r["id"]: r for r in h.tracker.status(h.db())["setup"]}
        self.assertEqual((rows["git_roots"]["state"], rows["git_roots"]["detail"]), ("ok", "2 repos"))
        config.update({"git": {"enabled": False}})
        h.tracker._git_count = None
        rows = {r["id"]: r for r in h.tracker.status(h.db())["setup"]}
        self.assertEqual(rows["git_roots"]["state"], "optional")


# --------------------------------------------------------------------------- reload (SIGHUP)


class ReloadTests(unittest.TestCase):
    def test_reload_rereads_tokens_and_rewrites_the_extension_files(self):
        h = Harness(self)
        chrome = h.root / "chrome-ext"
        chrome.mkdir()
        link = chrome / "pairing.json"
        link.symlink_to(config.extension_file())  # install-app makes the link; the daemon only writes its target
        config.update({"integrations": {"chrome_extension_dir": str(chrome)}})
        old_ingest, old_ui = h.ingest_token, h.ui_token
        new_ingest, new_ui = "a" * 64, "b" * 64
        config.token_file().write_text(new_ingest + "\n")  # what `kiply rotate-token` does from another process
        config.ui_token_file().write_text(new_ui + "\n")
        resume = {"action": "resume"}
        self.assertEqual(h.post("/api/ingest/pause", resume, token=("ingest", old_ingest)).status, 200)  # still cached
        h.tracker.reload()
        self.assertEqual(h.post("/api/ingest/pause", resume, token=("ingest", old_ingest)).status, 401)
        self.assertEqual(h.post("/api/ingest/pause", resume, token=("ingest", new_ingest)).status, 200)
        self.assertEqual(h.get("/api/status", token=old_ui).status, 401)
        self.assertEqual(h.get("/api/status", token=new_ui).status, 200)
        self.assertEqual(json.loads(config.extension_file().read_text())["token"], new_ingest)
        self.assertTrue(link.is_symlink(), "the daemon replaced the pairing link by a regular file")
        self.assertEqual(json.loads(link.read_text())["token"], new_ingest)  # the Chrome extension follows the rotation
        self.assertEqual([p.name for p in chrome.iterdir()], ["pairing.json"])
        self.assertIn("tokens reloaded", h.logs.text)
        self.assertNotIn(new_ingest, h.logs.text)

    def test_reload_drops_the_openproject_client(self):
        h = Harness(self, fake_op=True)
        client = h.tracker.op_client()
        h.tracker.reload()
        self.assertIsNot(h.tracker.op_client(), client)

    def test_a_read_only_chrome_directory_does_not_keep_a_replaced_openproject_key_from_being_picked_up(self):
        """INS-2: the pairing write and ``drop_op_client`` shared one try block. The write is gone (INS-4); this keeps
        the reload working whatever state the Chrome extension directory is in."""
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        h = Harness(self, fake_op=True)
        chrome = h.root / "chrome-ext"
        chrome.mkdir()
        os.chmod(chrome, 0o500)
        self.addCleanup(os.chmod, chrome, 0o700)
        config.update({"integrations": {"chrome_extension_dir": str(chrome)}})
        client = h.tracker.op_client()
        h.tracker.reload()
        self.assertIsNot(h.tracker.op_client(), client)
        self.assertEqual([w for w in h.tracker.warnings if "pairing" in w.lower()], [])
        self.assertIn("tokens reloaded", h.logs.text)
        self.assertNotIn(str(chrome), h.logs.text)

    def test_a_failed_reload_does_not_kill_the_daemon(self):
        h = Harness(self)
        with mock.patch.object(config, "reload_tokens", side_effect=OSError("disk gone")):
            h.tracker.reload()
        self.assertIn("reload failed: OSError", h.logs.text)
        self.assertNotIn("disk gone", h.logs.text)
        self.assertEqual(h.get("/api/status").status, 200)


# --------------------------------------------------------------------------- OpenProject client factory


class ClientFactoryTests(unittest.TestCase):
    def test_not_configured(self):
        h = Harness(self)
        with self.assertRaises(app.OpNotConfigured) as cm:
            h.tracker.op_client()
        self.assertIn("not configured", cm.exception.message)
        self.assertIsNone(h.tracker.op_client_or_none())
        self.assertEqual(h.tracker.op_state(), (False, None))

    def test_the_real_factory_builds_a_client_for_the_saved_key_and_url(self):
        h = Harness(self, fake_op=True, fast_op=False)
        client = h.tracker.op_client()
        self.assertIsInstance(client, openproject.OpenProjectClient)
        self.assertIs(h.tracker.op_client(), client)  # cached
        self.assertEqual(h.tracker.op_state(), (True, "secrets"))
        self.assertTrue(client.test_connection()["ok"])
        self.assertNotIn(h.fake.api_key, repr(client))

    def test_the_client_is_rebuilt_when_key_url_or_scope_change(self):
        h = Harness(self, fake_op=True, fast_op=False)
        first = h.tracker.op_client()
        config.set_api_key(h.fake.api_key)  # same key, same client
        self.assertIs(h.tracker.op_client(), first)
        config.set_api_key("another-key-0123456789")
        second = h.tracker.op_client()
        self.assertIsNot(second, first)
        config.update({"openproject": {"allowed_project_ids": [100]}})
        third = h.tracker.op_client()
        self.assertIsNot(third, second)
        h.tracker.drop_op_client()
        self.assertIsNot(h.tracker.op_client(), third)

    def test_an_untrusted_url_means_no_client_and_no_key_sent(self):
        h = Harness(self, fake_op=True, tracker_kwargs={"op_factory": mock.Mock(side_effect=config.ConfigError("host"))})
        with self.assertRaises(app.OpNotConfigured) as cm:
            h.tracker.op_client()
        self.assertIn("trusted host", cm.exception.message)
        self.assertEqual(h.fake.requests, [])

    def test_an_unusable_key_is_reported_without_the_key(self):
        h = Harness(self, fake_op=True, tracker_kwargs={"op_factory": mock.Mock(
            side_effect=openproject.OPAuthError("bad key " + "fake-api-key-0123456789abcdef", code="auth"))})
        with self.assertRaises(app.OpNotConfigured) as cm:
            h.tracker.op_client()
        self.assertNotIn("fake-api-key", cm.exception.message)

    def test_note_op_ok_and_failure_only_apply_to_the_current_client(self):
        h = Harness(self, fake_op=True)
        client = h.tracker.op_client()
        stranger = fast_op_factory(config.load_cached())
        h.tracker.note_op_failure(stranger, openproject.OPAuthError("x", code="auth"))
        self.assertIsNone(h.tracker._op_problem)
        h.tracker.note_op_failure(client, openproject.OPAuthError("x", code="auth"))
        self.assertEqual(h.tracker._op_problem, "auth")
        h.tracker.note_op_ok(client)
        self.assertIsNone(h.tracker._op_problem)
        self.assertEqual(h.tracker.status(h.db())["openproject"]["user"]["name"], "Jane Doe")

    def test_a_non_auth_failure_does_not_mark_the_key_bad(self):
        h = Harness(self, fake_op=True)
        client = h.tracker.op_client()
        h.tracker.note_op_failure(client, openproject.OPError("down"))
        self.assertIsNone(h.tracker._op_problem)


# --------------------------------------------------------------------------- status aggregation


class StatusTests(unittest.TestCase):
    def test_current_assignment_is_the_resolved_one_for_what_is_on_screen(self):
        h = Harness(self, fake_op=True)
        for back in (40, 30, 20, 10, 0):
            h.post("/api/ingest/window", h.window_payload(ts=h.clock() - back), token="ingest")
        self.assertIsNone(h.tracker.status(h.db())["tracker"]["current"]["assignment"])
        self.assertEqual(h.post("/api/assign", {"action": "assign", "persist": True, "clauses": [dict(ATLAS)],
                                                "wp": {"id": WP_A}}).status, 200)
        h.tracker._assignment_cache = None
        cur = h.tracker.status(h.db())["tracker"]["current"]
        self.assertEqual((cur["assignment"]["wp_key"], cur["assignment"]["source"]), ("APEX-17", "rule"))

    def test_assignment_is_cached_briefly(self):
        h = Harness(self, fake_op=True)
        for back in (40, 30, 20, 10, 0):
            h.post("/api/ingest/window", h.window_payload(ts=h.clock() - back), token="ingest")
        conn = h.db()
        h.tracker.status(conn)
        with mock.patch.object(app.resolver, "timeline_slices", side_effect=AssertionError("must be cached")):
            h.tracker.status(conn)
        h.clock.advance(5)
        with mock.patch.object(app.resolver, "timeline_slices", return_value=[]) as call:
            h.tracker.status(conn)
        call.assert_called_once()

    def test_uptime_follows_the_clock(self):
        h = Harness(self)
        h.clock.advance(125)
        self.assertEqual(h.tracker.status(h.db())["uptime_s"], 125)

    def test_status_never_calls_openproject(self):
        h = Harness(self, fake_op=True)
        for _ in range(3):
            h.get("/api/status")
        self.assertEqual(h.fake.requests, [])

    def test_sessionizer_errors_show_as_a_warning(self):
        h = Harness(self)
        h.tracker.sessionizer.stats["errors"] = 3
        self.assertTrue(any("3 internal error" in w for w in h.tracker.status(h.db())["warnings"]))

    def test_status_documents_the_paths_without_secrets(self):
        h = Harness(self, fake_op=True)
        st = h.get("/api/status")
        self.assertEqual(set(st.json["paths"]), {"config_dir", "data_dir", "db"})
        self.assertNotIn(h.fake.api_key, st.text)


# --------------------------------------------------------------------------- server.run in-process failure paths


class RunFailureTests(unittest.TestCase):
    def setUp(self):
        self._umask = os.umask(0o022)
        self.addCleanup(os.umask, self._umask)
        self._env = {k: os.environ.get(k) for k in ("KIPLY_CONFIG_DIR", "KIPLY_DATA_DIR", "HOME")}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for k, v in (("KIPLY_CONFIG_DIR", "cfg"), ("KIPLY_DATA_DIR", "data"), ("HOME", "home")):
            os.environ[k] = str(Path(self.tmp.name) / v)
        (Path(self.tmp.name) / "home").mkdir()
        self.addCleanup(self._restore_env)
        # server.run() installs a root log handler when there is none: give it one so the test run keeps its own setup
        self.null = logging.NullHandler()
        logging.getLogger().addHandler(self.null)
        self.addCleanup(logging.getLogger().removeHandler, self.null)

    def _restore_env(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        config._tokens.clear()
        config._cache.update(key=None, cfg=None, warned=None)

    def test_port_in_use_is_a_clear_message_and_exit_code_2(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            port = busy.getsockname()[1]
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                server.run(port=port)
        self.assertEqual(cm.exception.code, 2)
        text = err.getvalue()
        self.assertIn(f"127.0.0.1:{port}", text)
        self.assertIn("already in use", text)
        self.assertIn("systemctl --user status kiply", text)
        self.assertNotIn("Traceback", text)

    def test_only_loopback_is_accepted(self):
        for host in ("0.0.0.0", "192.168.0.10", "::"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                server.run(host=host, port=1)
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("127.0.0.1", err.getvalue())

    def test_run_sets_umask_077(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                server.run(port=busy.getsockname()[1])
        current = os.umask(0o077)
        os.umask(current)
        self.assertEqual(current, 0o077)


# --------------------------------------------------------------------------- the daemon as a real process


class DaemonProcessTests(unittest.TestCase):
    """``server.run`` in a child interpreter: signals, graceful shutdown, reload and permissions for real."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for d in ("home", "cfg", "data", "bin", "vscode", "apps", "repos"):
            (root / d).mkdir(mode=0o700)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        (root / "cfg" / "config.json").write_text(json.dumps({"git": {"roots": [str(root / "repos")]},
                                                               "github": {"enabled": False}}))
        self.env = {"PATH": str(root / "bin"), "HOME": str(root / "home"), "KIPLY_CONFIG_DIR": str(root / "cfg"),
                    "KIPLY_DATA_DIR": str(root / "data"), "KIPLY_VSCODE_DIR": str(root / "vscode"),
                    "KIPLY_APPLICATIONS_DIR": str(root / "apps"), "KIPLY_PORT": str(self.port),
                    "LANG": "C.UTF-8"}
        self.err_path = root / "daemon.err"
        self.proc = None

    def start(self) -> None:
        code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from kiply import server; server.run()"
        with open(self.err_path, "wb") as err:
            self.proc = subprocess.Popen([sys.executable, "-I", "-W", "error::ResourceWarning", "-c", code], env=self.env,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
        self.addCleanup(self.reap)
        self.assertTrue(wait_for(self.healthy, 15, 0.05), self.stderr())

    def reap(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)

    def stderr(self) -> str:
        return self.err_path.read_text(errors="replace") if self.err_path.exists() else ""

    def http(self, method: str, path: str, body=None, headers=None):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            data = None if body is None else json.dumps(body).encode()
            hdrs = dict(headers or {})
            if method != "GET":
                hdrs["Content-Type"] = "application/json"
                data = data or b"{}"
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def healthy(self) -> bool:
        try:
            return self.http("GET", "/api/health")[0] == 200
        except OSError:
            return False

    def tokens(self) -> tuple[str, str]:
        root = Path(self.tmp.name)
        return ((root / "cfg" / "ingest-token").read_text().strip() if (root / "cfg" / "ingest-token").exists() else "",
                (root / "cfg" / "ui-token").read_text().strip() if (root / "cfg" / "ui-token").exists() else "")

    def token_paths(self):
        saved = {k: os.environ.get(k) for k in ("KIPLY_CONFIG_DIR", "KIPLY_DATA_DIR")}
        os.environ["KIPLY_CONFIG_DIR"] = self.env["KIPLY_CONFIG_DIR"]
        os.environ["KIPLY_DATA_DIR"] = self.env["KIPLY_DATA_DIR"]
        try:
            return config.token_file(), config.ui_token_file(), config.extension_file(), config.db_path()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_sigterm_flushes_and_exits_zero(self):
        self.start()
        token_file, ui_file, ext_file, db_file = self.token_paths()
        ingest = token_file.read_text().strip()
        now = time.time()
        for back in (30, 20, 10, 0):
            payload = {"v": 1, "ts": now - back, "reason": "heartbeat", "locked": False, "idle_ms": 10,
                       "focus": {"id": 1, "wm_class": "code", "app_id": None, "title": "CANARY-7f3a - atlas - Visual Studio Code",
                                 "pid": 1, "workspace": 0, "minimized": False}, "windows": None}
            status, _ = self.http("POST", "/api/ingest/window", payload, {"X-Kiply-Token": ingest})
            self.assertEqual(status, 200)
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(15), 0, self.stderr())
        import sqlite3
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        try:
            apps = [r[0] for r in conn.execute("SELECT app FROM segments")]
        finally:
            conn.close()
        self.assertEqual(apps, ["vscode"])  # the open segment was flushed on the way out
        err = self.stderr()
        self.assertIn("stopped", err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("CANARY", err)
        self.assertNotIn(ingest, err)
        self.assertNotIn(ui_file.read_text().strip(), err)

    def test_sigint_exits_zero_too(self):
        self.start()
        self.proc.send_signal(signal.SIGINT)
        self.assertEqual(self.proc.wait(15), 0, self.stderr())

    def test_sighup_reloads_the_tokens_and_keeps_serving(self):
        self.start()
        token_file, ui_file, ext_file, _db = self.token_paths()
        old_ingest, old_ui = token_file.read_text().strip(), ui_file.read_text().strip()
        self.assertEqual(self.http("GET", "/api/status", headers={"Authorization": "Bearer " + old_ui})[0], 200)
        new_ingest, new_ui = "c" * 64, "d" * 64
        token_file.write_text(new_ingest + "\n")
        ui_file.write_text(new_ui + "\n")
        self.proc.send_signal(signal.SIGHUP)
        self.assertTrue(wait_for(lambda: self.http("GET", "/api/status",
                                                   headers={"Authorization": "Bearer " + new_ui})[0] == 200, 10, 0.05),
                        self.stderr())
        self.assertEqual(self.http("GET", "/api/status", headers={"Authorization": "Bearer " + old_ui})[0], 401)
        self.assertEqual(json.loads(ext_file.read_text())["token"], new_ingest)
        self.assertIsNone(self.proc.poll())  # still running
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(15), 0)

    def test_files_created_by_the_daemon_are_private(self):
        self.start()
        token_file, ui_file, ext_file, db_file = self.token_paths()
        for path in (token_file, ui_file, ext_file, db_file):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path.name)
        self.assertEqual(token_file.parent.stat().st_mode & 0o077, 0)
        self.assertEqual(db_file.parent.stat().st_mode & 0o077, 0)

    def test_a_second_daemon_on_the_same_port_exits_2_with_a_clear_message(self):
        self.start()
        code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from kiply import server; server.run()"
        second = subprocess.run([sys.executable, "-I", "-c", code], env=self.env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=30)
        self.assertEqual(second.returncode, 2)
        text = second.stderr.decode()
        self.assertIn("already in use", text)
        self.assertNotIn("Traceback", text)
        self.assertTrue(self.healthy())  # the first one is untouched

    def test_the_daemon_survives_a_missing_pactl_and_serves_status(self):
        self.start()
        token_file, ui_file, _e, _d = self.token_paths()
        status, body = self.http("GET", "/api/status", headers={"Authorization": "Bearer " + ui_file.read_text().strip()})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["tracker"]["mic"], {"active": False, "apps": []})


if __name__ == "__main__":
    unittest.main()


class OpenProjectSetupStepsTest(unittest.TestCase):
    """What the Setup row says is left to do for OpenProject, in the order it can be done (nothing is preconfigured)."""

    def steps(self, op: dict, key: bool) -> list[str]:
        cfg = json.loads(json.dumps(config.DEFAULTS))
        cfg["openproject"].update(op)
        return [detail for detail, _ in app._op_setup_missing(cfg, key)]  # noqa: SLF001

    def test_a_fresh_installation_lists_every_step(self):
        self.assertEqual(self.steps({}, False), ["OpenProject host not trusted yet", "OpenProject URL not set",
                                                 "API key missing", "Allowed projects not set"])

    def test_each_step_disappears_once_done(self):
        host = {"trusted_hosts": ["openproject.acme.example"]}
        url = {**host, "base_url": "https://openproject.acme.example"}
        self.assertEqual(self.steps(host, False), ["OpenProject URL not set", "API key missing", "Allowed projects not set"])
        self.assertEqual(self.steps(url, True), ["Allowed projects not set"])
        self.assertEqual(self.steps({**url, "allowed_project_ids": [100]}, True), [])
        self.assertEqual(self.steps({**url, "allowed_project_ids": [100]}, False), ["API key missing"])
