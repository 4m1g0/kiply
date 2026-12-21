"""Tests of the deterministic day simulator and of the realistic data it seeds.

The standard day is simulated once per class (about 3 s with a 15 s heartbeat) and the resulting database is read by
many small assertions. This is also the end-to-end check of the whole COLLECT pipeline: sessionizer, meetings and
spans fed by a full working day with a daemon restart, an outage, idle, lock, a private window and a branch change.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import day_simulator as ds  # noqa: E402
from kiply import db  # noqa: E402
from kiply.sessionizer import FallbackEnrich  # noqa: E402
from kiply.timeutil import local_day  # noqa: E402

DAY = "2026-12-02"
HEARTBEAT = 15.0


def at(h: int, m: int, s: float = 0.0, day: str = DAY) -> float:
    return ds._at(day, h, m, s)


TOL = 2.0  # the scenario adds a little jitter to every sample timestamp (a second at most)


def near(test: unittest.TestCase, got: float, want: float, msg: str = "") -> None:
    test.assertAlmostEqual(got, want, delta=TOL, msg=msg)


def read(path: str, sql: str, params=()) -> list[dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def dump(path: str) -> dict:
    out = {}
    for table in ("segments", "window_spans", "tab_spans", "meetings"):
        rows = read(path, f"SELECT * FROM {table} ORDER BY start_ts, end_ts, ctx_key")
        for r in rows:
            r.pop("id", None)
        out[table] = rows
    return out


_SHARED: dict = {}


def tearDownModule():
    tmp = _SHARED.pop("tmp", None)
    if tmp is not None:
        tmp.cleanup()
    _SHARED.clear()


def standard_run() -> tuple[str, dict]:
    """The standard day, simulated once per test run with the fallback enrich (independent of the enrich package)."""
    if "path" not in _SHARED:
        tmp = tempfile.TemporaryDirectory()
        _SHARED["tmp"] = tmp
        path = str(Path(tmp.name) / "day.db")
        _SHARED["summary"] = ds.simulate_day(path, DAY, enrich=FallbackEnrich, heartbeat_s=HEARTBEAT)
        _SHARED["path"] = path
    return _SHARED["path"], _SHARED["summary"]


class StandardDay(unittest.TestCase):
    """The shared simulated day, read by many small assertions."""

    @classmethod
    def setUpClass(cls):
        cls.path, cls.summary = standard_run()
        cls.segs = read(cls.path, "SELECT * FROM segments ORDER BY start_ts, id")
        cls.meetings = read(cls.path, "SELECT * FROM meetings ORDER BY start_ts")

    def seg_at(self, ts: float) -> dict | None:
        for s in self.segs:
            if s["start_ts"] <= ts < s["end_ts"]:
                return s
        return None

    # -- summary
    def test_summary_describes_the_run(self):
        s = self.summary
        self.assertEqual((s["day"], s["scenario"], s["db"]), (DAY, "standard", self.path))
        self.assertEqual(s["events"]["restarts"], 2)
        self.assertEqual(s["rows"]["meetings"], 2)
        self.assertEqual(s["rows"]["segments"], len(self.segs))
        self.assertGreater(s["rows"]["window_spans"], 50)
        self.assertGreater(s["rows"]["tab_spans"], 100)
        self.assertEqual(s["stats"]["errors"], 0)
        self.assertEqual(s["stats"]["malformed"], 0)
        self.assertEqual(s["stats"]["late_dropped"], 0)
        self.assertTrue(s["first_ts"] < s["last_ts"])

    def test_the_database_has_the_real_schema_and_private_permissions(self):
        conn = db.connect(self.path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        finally:
            conn.close()
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    # -- timeline invariants (what every downstream consumer relies on)
    def test_the_timeline_is_exclusive_ordered_and_split_per_day(self):
        for a, b in zip(self.segs, self.segs[1:]):
            self.assertLessEqual(a["end_ts"], b["start_ts"], (a["label"], b["label"]))
        for s in self.segs:
            self.assertGreater(s["end_ts"], s["start_ts"])
            self.assertEqual(s["day"], local_day(s["start_ts"]))
            self.assertIn(s["kind"], ("active", "idle", "locked"))
            self.assertEqual(len(s["row_key"]), 40)
            json.loads(s["facets"])

    def test_the_day_is_covered_except_the_outage(self):
        covered = sum(s["end_ts"] - s["start_ts"] for s in self.segs)
        window = at(17, 10) - at(8, 25)
        self.assertGreater(covered, window - 21 * 60 - 60)
        self.assertLess(covered, window - 19 * 60)  # the 20 minute outage is not attributed

    # -- scripted situations
    def test_idle_is_trimmed_back_to_the_last_input_and_lock_follows(self):
        idle = self.seg_at(at(14, 30))
        self.assertEqual((idle["kind"], idle["ctx_key"], idle["title"]), ("idle", "idle", None))
        near(self, idle["start_ts"], at(14, 0))
        near(self, idle["end_ts"], at(15, 0))
        locked = self.seg_at(at(15, 5))
        self.assertEqual(locked["kind"], "locked")
        near(self, locked["start_ts"], at(15, 0))
        near(self, locked["end_ts"], at(15, 10))
        before = self.seg_at(at(13, 59, 30))
        self.assertEqual(before["kind"], "active")
        near(self, before["end_ts"], at(14, 0))  # the last input was at 14:00:00: the idle minutes are not work

    def test_the_daemon_outage_is_a_hole_in_the_timeline(self):
        self.assertIsNone(self.seg_at(at(15, 40)))
        self.assertIsNone(self.seg_at(at(15, 50)))
        self.assertLessEqual(self.seg_at(at(15, 30))["end_ts"], at(15, 35))
        resumed = self.seg_at(at(15, 56))
        near(self, resumed["start_ts"], at(15, 55))

    def test_a_restart_in_the_middle_of_the_morning_is_continuity(self):
        spanning = [s for s in self.segs if s["start_ts"] < at(10, 0) < s["end_ts"]]
        self.assertEqual(len(spanning), 1)
        self.assertEqual(spanning[0]["ctx_key"], "vscode|project=atlas")

    def test_the_private_window_stores_no_text_and_is_not_in_the_file(self):
        row = self.seg_at(at(12, 1))
        self.assertEqual((row["app"], row["title"], row["label"]), ("private", None, "Private"))
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        for suffix in ("", "-wal"):
            p = Path(self.path + suffix)
            if p.exists():
                self.assertNotIn(b"Bitwarden", p.read_bytes(), suffix)
        for table in ("window_spans",):
            for r in read(self.path, "SELECT * FROM " + table + " WHERE app = 'private'"):
                self.assertIsNone(r["title"])

    def test_the_git_checkout_is_its_own_row_in_the_same_context(self):
        before, after = self.seg_at(at(8, 27, 29)), self.seg_at(at(8, 27, 31))
        self.assertEqual(before["ctx_key"], after["ctx_key"])
        near(self, after["start_ts"], at(8, 27, 30))
        self.assertEqual(json.loads(before["facets"])["branch"], "main")
        self.assertEqual(json.loads(after["facets"])["branch"], ds.TASK_BRANCH)
        harbor = self.seg_at(at(11, 55))
        self.assertEqual(json.loads(harbor["facets"])["branch"], ds.HARBOR_BRANCH)

    def test_the_terminal_session_is_attributed_to_its_directory(self):
        row = self.seg_at(at(12, 15))
        self.assertEqual(row["ctx_key"], "terminal|cwd=/home/robin/projects/atlas")
        near(self, row["start_ts"], at(12, 2))
        near(self, row["end_ts"], at(12, 30))

    def test_a_tab_switch_never_leaves_an_unmatched_sliver(self):
        self.assertEqual([s for s in self.segs if "unmatched" in s["ctx_key"]], [])
        chrome = [s for s in self.segs if s["ctx_key"].startswith("chrome|domain=")]
        self.assertGreater(len(chrome), 20)
        for s in chrome:
            self.assertGreaterEqual(s["end_ts"] - s["start_ts"], 2.0)

    def test_the_long_chrome_stretch_has_forty_tabs_and_the_expected_domains(self):
        domains = {s["ctx_key"] for s in self.segs if s["ctx_key"].startswith("chrome|")}
        for d in ("github.com", "openproject.acme.example", "docs.python.org", "wiki.acme.example"):
            self.assertIn(f"chrome|domain={d}", domains)
        main = read(self.path, "SELECT DISTINCT tab_id FROM tab_spans WHERE tab_id < 500")
        self.assertEqual(len(main), 40)
        self.assertEqual(len(read(self.path, "SELECT DISTINCT tab_id FROM tab_spans WHERE tab_id >= 500")), 1)  # the Teams PWA

    def test_teams_chats_with_two_people(self):
        chats = [s["ctx_key"] for s in self.segs if s["ctx_key"].startswith("teams|chat=")]
        self.assertEqual(len(set(chats)), 2)

    # -- meetings
    def test_two_meetings_one_with_a_strong_title_and_one_weak(self):
        daily, weekly = self.meetings
        self.assertEqual((daily["title"], daily["app"], daily["closed"]), ("Daily stand-up meeting", "teams", 1))
        near(self, daily["start_ts"], at(8, 30))
        near(self, daily["end_ts"], at(8, 45))
        self.assertEqual(json.loads(daily["evidence"]), ["title", "mic", "speaker"])
        self.assertEqual((weekly["title"], weekly["closed"]), ("Weekly review", 1))
        self.assertEqual(json.loads(weekly["evidence"]), ["mic", "speaker"])
        near(self, weekly["end_ts"], at(17, 0))
        near(self, weekly["start_ts"], at(16, 0))

    def test_meetings_do_not_overlap_each_other_and_overlap_the_foreground(self):
        self.assertLess(self.meetings[0]["end_ts"], self.meetings[1]["start_ts"])
        mid = (self.meetings[0]["start_ts"] + self.meetings[0]["end_ts"]) / 2
        self.assertEqual(self.seg_at(mid)["ctx_key"], "vscode|project=atlas")  # VS Code stayed focused during the call

    def test_no_meeting_is_left_open_at_the_end_of_the_day(self):
        self.assertEqual([m for m in self.meetings if not m["closed"]], [])

    # -- privacy of everything stored
    def test_idle_and_locked_rows_carry_no_window_text(self):
        for s in self.segs:
            if s["kind"] != "active":
                self.assertIsNone(s["title"])
                self.assertEqual(json.loads(s["facets"]).get("title"), None)

    def test_no_url_with_a_query_or_fragment_is_stored(self):
        for r in read(self.path, "SELECT url, facets FROM tab_spans UNION ALL SELECT NULL, facets FROM segments"):
            blob = (r["url"] or "") + r["facets"]
            self.assertNotIn("?", r["url"] or "")
            self.assertNotIn("#", r["url"] or "")
            self.assertNotIn("token=", blob)

    def test_inventory_tabs_keep_only_their_domain(self):
        rows = read(self.path, "SELECT * FROM tab_spans WHERE active = 0")
        self.assertGreater(len(rows), 100)
        for r in rows:
            self.assertIsNone(r["url"])
            self.assertIsNone(r["title"])
            self.assertTrue(r["domain"])


class Determinism(unittest.TestCase):
    def test_same_arguments_give_the_same_rows_and_a_classify_override_is_used(self):
        calls = []

        def classify(window, tab, cfg):
            calls.append(1)
            return FallbackEnrich.classify(window, tab, cfg)

        a, sa = standard_run()
        with tempfile.TemporaryDirectory() as tmp:
            b = str(Path(tmp) / "b.db")
            sb = ds.simulate_day(b, DAY, classify=classify, enrich=FallbackEnrich, heartbeat_s=HEARTBEAT)
            self.assertGreater(len(calls), 1000)
            self.assertEqual(dump(a), dump(b))
        self.assertEqual(sa["rows"], sb["rows"])
        self.assertEqual(sa["events"], sb["events"])

    def test_a_different_day_shifts_every_event_by_whole_days(self):
        a = ds.build_events("2026-12-02", heartbeat_s=HEARTBEAT)
        b = ds.build_events("2026-12-03", heartbeat_s=HEARTBEAT)
        self.assertEqual(len(a), len(b))
        for x, y in zip(a, b):
            self.assertAlmostEqual(y.ts - x.ts, 86400.0, places=3)
            self.assertEqual((x.kind, x.restart), (y.kind, y.restart))


class Events(unittest.TestCase):
    def test_events_are_time_ordered_and_well_formed(self):
        events = ds.build_events(DAY, heartbeat_s=HEARTBEAT)
        self.assertEqual([e.ts for e in events], sorted(e.ts for e in events))
        self.assertEqual({e.kind for e in events}, {"w", "b", "s", "tick"})
        windows = [e.payload for e in events if e.kind == "w"]
        for p in windows:
            self.assertEqual(set(p), {"v", "ts", "reason", "locked", "idle_ms", "focus", "windows"})
            self.assertEqual(p["v"], 1)
        self.assertTrue(any(p["windows"] is None for p in windows))
        self.assertTrue(any(isinstance(p["windows"], list) for p in windows))
        self.assertEqual(sum(1 for e in events if e.restart), 2)
        for e in events:
            if e.kind == "b":
                self.assertEqual(e.payload["browser"], "chrome")
            if e.kind == "s":
                self.assertEqual(set(e.payload), {"ts", "mic", "camera", "speaker"})

    def test_heartbeats_never_exceed_the_gap_rule_inside_the_active_periods(self):
        events = [e for e in ds.build_events(DAY, heartbeat_s=HEARTBEAT) if e.kind == "w"]
        gaps = [b.ts - a.ts for a, b in zip(events, events[1:])]
        big = [g for g in gaps if g > 20]
        self.assertEqual(len(big), 1)  # exactly the scripted outage
        self.assertGreater(big[0], 19 * 60)

    def test_events_are_deterministic(self):
        a = ds.build_events(DAY, heartbeat_s=HEARTBEAT, seed=7)
        b = ds.build_events(DAY, heartbeat_s=HEARTBEAT, seed=7)
        self.assertEqual([(e.ts, e.kind, e.payload, e.restart) for e in a], [(e.ts, e.kind, e.payload, e.restart) for e in b])

    def test_unknown_scenario_and_bad_day_are_rejected(self):
        with self.assertRaises(ValueError):
            ds.build_events(DAY, "nope")
        with self.assertRaises(ValueError):
            ds.build_events("not-a-day")

    def test_helpers_build_contract_shaped_payloads(self):
        w = ds.window(1, "t", "code")
        self.assertEqual(set(w), {"id", "wm_class", "app_id", "title", "pid", "workspace", "minimized"})
        s = ds.window_sample(5.0, w)
        self.assertEqual((s["v"], s["reason"], s["locked"], s["windows"]), (1, "heartbeat", False, None))
        t = ds.tab(1, "https://a.example/", "A", active=True)
        self.assertEqual(set(t), {"id", "index", "active", "pinned", "audible", "url", "title"})
        b = ds.browser_sample(5.0, [ds.browser_window(1, [t])], 1)
        self.assertEqual((b["v"], b["browser"], b["focused_window_id"]), (1, "chrome", 1))
        sig = ds.signals_snapshot(5.0, mic=True, speaker=True)
        self.assertTrue(sig["mic"]["active"] and sig["speaker"]["active"] and not sig["camera"]["active"])
        self.assertIsNone(ds.signals_snapshot(5.0, unknown=True)["mic"]["active"])

    def test_the_fake_clock_only_moves_when_told(self):
        c = ds.FakeClock(10.0)
        self.assertEqual(c(), 10.0)
        self.assertEqual(c.advance(2.5), 12.5)
        self.assertEqual(c(), 12.5)


class Safety(unittest.TestCase):
    def test_refuses_to_write_into_the_real_database(self):
        real = Path.home() / ".local" / "share" / "kiply" / "kiply.db"
        with self.assertRaises(SystemExit):
            ds.simulate_day(real, DAY)
        with self.assertRaises(SystemExit):
            ds.simulate_day(str(real.parent / ".." / "kiply" / "kiply.db"), DAY)

    def test_refuses_the_configured_data_directory_and_xdg(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"KIPLY_DATA_DIR": tmp}):
                with self.assertRaises(SystemExit):
                    ds.simulate_day(Path(tmp) / "kiply.db", DAY)
            with mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp}, clear=False):
                os.environ.pop("KIPLY_DATA_DIR", None)
                with self.assertRaises(SystemExit):
                    ds.simulate_day(Path(tmp) / "kiply" / "kiply.db", DAY)
            self.assertEqual(os.listdir(tmp), [])  # nothing was created

    ENV_KEYS = ("KIPLY_DATA_DIR", "KIPLY_CONFIG_DIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME")

    def fake_home(self, home, **extra):
        env = {k: v for k, v in os.environ.items() if k not in self.ENV_KEYS}
        env.update(HOME=home, **extra)
        return mock.patch.dict(os.environ, env, clear=True)

    def test_a_scratch_database_is_still_allowed(self):
        with tempfile.TemporaryDirectory() as home, self.fake_home(home):
            for rel in ("scratch/kiply.db", ".local/share/kiply-scratch.db", ".local/share/other/kiply.db"):
                with self.subTest(path=rel):
                    ds._refuse_real_db(Path(home) / rel)  # does not raise


class Cli(unittest.TestCase):
    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = ds.main(list(args))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_cli_writes_the_given_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "cli.db")
            code, out, err = self.run_cli("--db", path, "--day", DAY, "--scenario", "standard", "--heartbeat", "15")
            self.assertEqual(code, 0, err)
            self.assertIn(DAY, out)
            self.assertIn("standard", out)
            self.assertEqual(len(read(path, "SELECT * FROM meetings")), 2)
            self.assertNotIn("Daily stand-up", out)  # the summary prints counts, never row text

    def test_cli_requires_db_and_day_and_validates_the_scenario(self):
        for args in ((), ("--db", "/tmp/x.db"), ("--day", DAY), ("--db", "/tmp/x.db", "--day", DAY, "--scenario", "nope"),
                     ("--db", "/tmp/x.db", "--day", DAY, "--heartbeat", "20")):
            code, _, _ = self.run_cli(*args)
            self.assertNotEqual(code, 0, args)
        self.assertFalse(os.path.exists("/tmp/x.db"))

    def test_cli_rejects_a_bad_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                ds.main(["--db", str(Path(tmp) / "a.db"), "--day", "yesterday"])


try:
    import kiply.enrich as real_enrich  # noqa: E402
except Exception:  # noqa: BLE001
    real_enrich = None


@unittest.skipIf(real_enrich is None, "kiply.enrich is not available")
class WithTheRealEnrich(unittest.TestCase):
    """The same day through the real classifier: whatever it infers, the invariants and the headline facts hold."""

    @classmethod
    def setUpClass(cls):
        real_enrich.reset_caches()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.path = str(Path(cls.tmp.name) / "real.db")
        cls.summary = ds.simulate_day(cls.path, DAY, heartbeat_s=HEARTBEAT)  # enrich=None: the real package
        cls.segs = read(cls.path, "SELECT * FROM segments ORDER BY start_ts, id")

    def test_headline_facts(self):
        self.assertEqual(self.summary["stats"]["errors"], 0)
        self.assertEqual(self.summary["rows"]["meetings"], 2)
        kinds = [s["kind"] for s in self.segs]
        self.assertEqual(kinds.count("idle"), 1)
        self.assertEqual(kinds.count("locked"), 1)
        idle = next(s for s in self.segs if s["kind"] == "idle")
        near(self, idle["start_ts"], at(14, 0))
        near(self, idle["end_ts"], at(15, 0))
        self.assertEqual([s for s in self.segs if s["ctx_key"] == "chrome|unmatched"], [])

    def test_timeline_invariants(self):
        for a, b in zip(self.segs, self.segs[1:]):
            self.assertLessEqual(a["end_ts"], b["start_ts"])
        for s in self.segs:
            self.assertGreater(s["end_ts"], s["start_ts"])

    def test_the_private_window_and_terminal(self):
        priv = [s for s in self.segs if s["app"] == "private"]
        self.assertEqual(len(priv), 1)
        self.assertIsNone(priv[0]["title"])
        term = [s for s in self.segs if s["app"] == "terminal"]
        self.assertEqual(len(term), 1)
        self.assertEqual(term[0]["ctx_key"], "terminal|cwd=/home/robin/projects/atlas")

    def test_the_weekly_review_and_standup_names(self):
        titles = [m["title"] for m in read(self.path, "SELECT * FROM meetings ORDER BY start_ts")]
        self.assertEqual(titles, ["Daily stand-up meeting", "Weekly review"])


if __name__ == "__main__":
    unittest.main()
