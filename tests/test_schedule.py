"""The tracking schedule (``tracking.schedule``, SPEC 5.1): validation, the wall-clock arithmetic (boundary minutes, midnight,
DST), the sessionizer gate that reuses the pause (nothing stored, open rows end, status and ingest answers report it) and the
settings route.

Run: ``python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_schedule.py'``
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from day_simulator import Rig, browser_window, tab, window  # noqa: E402
from serverkit import Clock, Harness  # noqa: E402
from shimenv import FakeDaemon  # noqa: E402
from test_cli import CliCase  # noqa: E402
from kiply import config, schedule  # noqa: E402

VSCODE = "vscode|project=atlas"


def code() -> dict:
    return window(1, "main.c - atlas - atlas - Visual Studio Code", "code", "code", 4242)


def local(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: float = 0.0) -> float:
    return dt.datetime(y, mo, d, h, mi).timestamp() + s


def sched(days=("mon", "tue", "wed", "thu", "fri"), start="08:00", end="19:00", enabled=True) -> schedule.Schedule:
    s = schedule.from_value({"enabled": enabled, "days": list(days), "start": start, "end": end})
    assert s is not None
    return s


class TzCase(unittest.TestCase):
    TZ = "Europe/Madrid"

    def setUp(self) -> None:
        old = os.environ.get("TZ")

        def restore() -> None:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

        self.addCleanup(restore)
        os.environ["TZ"] = self.TZ
        time.tzset()


# --------------------------------------------------------------------------- shape and validation


class CheckTest(unittest.TestCase):
    def test_the_default_is_off_and_weekdays_eight_to_seven(self):
        self.assertEqual(config.DEFAULTS["tracking"]["schedule"],
                         {"enabled": False, "days": ["mon", "tue", "wed", "thu", "fri"], "start": "08:00", "end": "19:00"})
        self.assertEqual(config.DEFAULTS["tracking"]["schedule"], schedule.DEFAULT)
        self.assertEqual(config._SCHEMA["tracking.schedule"], "schedule")
        self.assertIsNone(schedule.from_value(config.DEFAULTS["tracking"]["schedule"]))

    def test_canonical_form(self):
        out = schedule.check({"enabled": True, "days": ["fri", "mon", "fri"], "start": "07:05", "end": "23:59"})
        self.assertEqual(out, {"enabled": True, "days": ["mon", "fri"], "start": "07:05", "end": "23:59"})

    def test_left_out_fields_come_from_the_base(self):
        base = {"enabled": False, "days": ["sat"], "start": "10:00", "end": "12:00"}
        self.assertEqual(schedule.check({"enabled": True}, base), {"enabled": True, "days": ["sat"], "start": "10:00", "end": "12:00"})
        self.assertEqual(schedule.check({"end": "13:30"}), dict(schedule.DEFAULT, end="13:30"))

    def test_refusals(self):
        bad = [
            None, [], "08:00-19:00",
            {"enabled": "yes"}, {"enabled": 1},
            {"days": "mon"}, {"days": ["monday"]}, {"days": ["Mon"]}, {"days": [1]}, {"days": ["mon"] * 8},
            {"enabled": True, "days": []},
            {"start": "8:00"}, {"start": "24:00"}, {"end": "19:60"}, {"end": 1900}, {"start": "08:00:00"}, {"end": ""},
            {"timezone": "UTC"},
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(schedule.ScheduleError):
                schedule.check(value)

    def test_an_empty_day_list_is_fine_while_it_is_off(self):
        self.assertEqual(schedule.check({"enabled": False, "days": []})["days"], [])
        self.assertIsNone(schedule.from_value({"enabled": False, "days": []}))

    def test_from_value_never_applies_an_unusable_schedule(self):
        for value in ({"enabled": True, "days": []}, {"enabled": True, "start": "25:00"}, {"enabled": "true"}, None, "x"):
            self.assertIsNone(schedule.from_value(value), value)

    def test_hhmm(self):
        self.assertEqual(schedule.hhmm_minutes("00:00"), 0)
        self.assertEqual(schedule.hhmm_minutes("23:59"), 1439)
        for bad in ("7:00", "24:00", "12:60", " 12:00", "12:00 ", None, 1200):
            with self.assertRaises(schedule.ScheduleError):
                schedule.hhmm_minutes(bad)


# --------------------------------------------------------------------------- the arithmetic


class InsideTest(TzCase):
    def test_boundary_minutes_of_a_working_day(self):
        s = sched()
        wed = (2026, 12, 2)
        self.assertFalse(schedule.inside(s, local(*wed, 7, 59, 59.999)))
        self.assertTrue(schedule.inside(s, local(*wed, 8, 0, 0)))
        self.assertTrue(schedule.inside(s, local(*wed, 18, 59, 59.999)))
        self.assertFalse(schedule.inside(s, local(*wed, 19, 0, 0)))
        self.assertFalse(schedule.inside(s, local(2026, 12, 5, 12)), "Saturday is not listed")

    def test_a_period_that_crosses_midnight_belongs_to_the_day_it_starts_on(self):
        s = sched(days=("mon",), start="22:00", end="06:00")
        self.assertFalse(schedule.inside(s, local(2026, 11, 30, 21, 59, 59)))
        self.assertTrue(schedule.inside(s, local(2026, 11, 30, 22, 0)))
        self.assertTrue(schedule.inside(s, local(2026, 12, 1, 0, 0)), "Monday's night goes on past midnight")
        self.assertTrue(schedule.inside(s, local(2026, 12, 1, 5, 59, 59)))
        self.assertFalse(schedule.inside(s, local(2026, 12, 1, 6, 0)))
        self.assertFalse(schedule.inside(s, local(2026, 12, 1, 22, 30)), "Tuesday is not listed")
        self.assertFalse(schedule.inside(s, local(2026, 11, 30, 3, 0)), "Monday morning belongs to Sunday's night")

    def test_start_equal_to_end_is_24_hours(self):
        allday = sched(days=("mon",), start="00:00", end="00:00")
        self.assertTrue(schedule.inside(allday, local(2026, 11, 30, 0, 0)))
        self.assertTrue(schedule.inside(allday, local(2026, 11, 30, 23, 59, 59)))
        self.assertFalse(schedule.inside(allday, local(2026, 12, 1, 0, 0)))
        self.assertFalse(schedule.inside(allday, local(2026, 11, 29, 23, 59, 59)))
        noon = sched(days=("mon",), start="12:00", end="12:00")
        self.assertTrue(schedule.inside(noon, local(2026, 12, 1, 11, 59)))
        self.assertFalse(schedule.inside(noon, local(2026, 12, 1, 12, 0)))

    def test_next_start(self):
        s = sched()
        fri_evening = local(2026, 12, 4, 19, 0)
        self.assertEqual(schedule.next_start(s, fri_evening), local(2026, 12, 7, 8, 0))
        inside = local(2026, 12, 4, 10, 30, 12.5)
        self.assertEqual(schedule.next_start(s, inside), inside, "inside: now")
        self.assertEqual(schedule.next_start(s, local(2026, 12, 2, 7, 59, 59.5)), local(2026, 12, 2, 8, 0))
        night = sched(days=("sun",), start="22:00", end="06:00")
        self.assertEqual(schedule.next_start(night, local(2026, 12, 7, 6, 0)), local(2026, 12, 13, 22, 0))

    def test_covers_day(self):
        s = sched()
        self.assertTrue(schedule.covers_day(s, "2026-12-04"))
        self.assertFalse(schedule.covers_day(s, "2026-12-05"))


class DstTest(TzCase):
    """Europe/Madrid: 2027-03-28 02:00 CET -> 03:00 CEST (the clock skips an hour), 2026-10-25 03:00 CEST -> 02:00 CET (it repeats one)."""

    def test_a_start_in_the_skipped_hour_begins_when_the_clock_jumps(self):
        s = sched(days=("sun",), start="02:30", end="05:00")
        jump = local(2027, 3, 28, 3, 0)  # the instant the clock shows 03:00 CEST (= 01:00 UTC)
        self.assertEqual(jump - local(2027, 3, 28, 1, 59, 59), 1, "one second from 01:59:59 CET to 03:00:00 CEST")
        self.assertFalse(schedule.inside(s, jump - 1))
        self.assertTrue(schedule.inside(s, jump))
        self.assertEqual(schedule.next_start(s, local(2027, 3, 28, 1, 0)), jump)

    def test_the_working_day_after_the_spring_change_starts_at_eight_local(self):
        s = sched()
        nxt = schedule.next_start(s, local(2027, 3, 26, 19, 0))  # Friday evening, before the change
        self.assertEqual(nxt, local(2027, 3, 29, 8, 0))
        self.assertEqual(time.localtime(nxt).tm_hour, 8)
        self.assertEqual(time.localtime(nxt).tm_isdst, 1)

    def test_the_repeated_hour_follows_the_wall_clock_both_times(self):
        s = sched(days=("sun",), start="00:00", end="02:30")
        first_two = local(2026, 10, 25, 1, 0) + 3600  # 02:00 CEST
        self.assertEqual(time.localtime(first_two).tm_hour, 2)
        self.assertTrue(schedule.inside(s, first_two + 29 * 60))       # 02:29 CEST
        self.assertFalse(schedule.inside(s, first_two + 30 * 60))      # 02:30 CEST
        second_two = first_two + 3600                                  # 02:00 CET
        self.assertEqual(time.localtime(second_two).tm_hour, 2)
        self.assertTrue(schedule.inside(s, second_two))
        self.assertFalse(schedule.inside(s, second_two + 30 * 60))
        self.assertEqual(schedule.next_start(s, first_two + 31 * 60), second_two)

    def test_a_night_schedule_over_the_autumn_change_lasts_one_more_hour(self):
        s = sched(days=("sat",), start="22:00", end="06:00")
        start, end = local(2026, 10, 24, 22, 0), local(2026, 10, 25, 6, 0)
        self.assertEqual(end - start, 9 * 3600)
        self.assertTrue(schedule.inside(s, end - 1))
        self.assertFalse(schedule.inside(s, end))


# --------------------------------------------------------------------------- the sessionizer gate


class GateTest(TzCase):
    """Rig days are Wednesday 2026-12-02, t0 = 10:00 local."""

    def rig(self, sch: dict, **cfg) -> Rig:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg.setdefault("tracking", {})["schedule"] = {**schedule.DEFAULT, "enabled": True, **sch}
        r = Rig(tmp.name, cfg=cfg)
        self.addCleanup(r.close)
        return r

    def test_samples_outside_are_not_recorded_and_the_boundary_minute_counts(self):
        r = self.rig({"days": ["wed"], "start": "08:00", "end": "10:05"})
        r.run(280, 295, 5, code())          # 10:04:40 .. 10:04:55
        r.w(299.9, code())                  # 10:04:59.9: still inside
        self.assertEqual(r.segs(), [(280.0, 299.9, "active", VSCODE)])
        self.assertIsNone(r.s.pause_reason())
        r.w(300, code())                    # 10:05:00: the first minute outside
        self.assertEqual(r.segs(), [(280.0, 299.9, "active", VSCODE)])
        r.run(305, 400, 5, code())
        self.assertEqual(r.segs(), [(280.0, 299.9, "active", VSCODE)], "nothing after 10:05:00 is stored")
        self.assertIsNone(r.s.status()["current"])
        self.assertEqual(r.s.pause_reason(), "schedule")
        self.assertEqual(r.s.paused_until(), local(2026, 12, 9, 8, 0), "the next Wednesday, 08:00")
        self.assertNotIn("paused_until", {x["key"] for x in r.rows("meta", "key")}, "the schedule is not a stored pause")

    def test_browser_and_signal_samples_are_dropped_too(self):
        r = self.rig({"days": ["wed"], "start": "08:00", "end": "09:00"})
        r.b(5, [browser_window(1, [tab(1, "https://a.example/", "A", active=True)], focused=True)], 1)
        r.sig(5, mic=True, speaker=True)
        r.w(6, code())
        self.assertEqual(r.rows("tab_spans"), [])
        self.assertEqual(r.rows("window_spans"), [])
        self.assertEqual(r.segs(), [])
        self.assertEqual(r.meetings(), [])
        self.assertEqual(r.s.stats["errors"], 0)

    def test_leaving_the_schedule_ends_the_open_rows_like_a_pause(self):
        # outside only from 10:05:00 to 10:06:00; a long max_gap_s would otherwise join the two stretches into one row
        r = self.rig({"days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "start": "10:06", "end": "10:05"},
                     **{"tracking": {"max_gap_s": 600}})
        r.run(240, 420, 5, code())
        self.assertEqual(r.segs(), [(240.0, 295.0, "active", VSCODE), (360.0, 420.0, "active", VSCODE)])
        self.assertIsNone(r.s.pause_reason())
        self.assertIsNone(r.s.paused_until())

    def test_no_outage_notification_outside_the_schedule(self):
        r = self.rig({"days": ["wed"], "start": "08:00", "end": "09:00"})
        for t in (400, 800, 1200):
            r.tick(t)
        self.assertEqual(r.notes, [])

    def test_a_disabled_schedule_changes_nothing(self):
        r = self.rig({"days": ["wed"], "start": "08:00", "end": "09:00", "enabled": False})
        r.run(0, 10, 5, code())
        self.assertEqual(r.segs(), [(0.0, 10.0, "active", VSCODE)])
        self.assertIsNone(r.s.paused_until())
        self.assertIsNone(r.s.pause_reason())

    def test_recording_starts_again_with_the_schedule(self):
        r = self.rig({"days": ["wed"], "start": "10:01", "end": "11:00"})
        r.run(0, 55, 5, code())
        self.assertEqual(r.segs(), [])
        self.assertEqual(r.s.paused_until(), local(2026, 12, 2, 10, 1))
        r.run(60, 70, 5, code())
        self.assertEqual(r.segs(), [(60.0, 70.0, "active", VSCODE)])
        self.assertIsNone(r.s.paused_until())

    def test_a_pause_and_the_schedule_together(self):
        r = self.rig({"days": ["wed"], "start": "08:00", "end": "10:30"})
        r.at(0)
        r.s.pause(r.ts(20 * 60))            # until 10:20, inside the schedule: the pause decides
        self.assertEqual(r.s.paused_until(), r.ts(20 * 60))
        self.assertEqual(r.s.pause_reason(), "manual")
        r.s.pause(r.ts(40 * 60))            # until 10:40, after the schedule ended: recording starts next Wednesday
        self.assertEqual(r.s.paused_until(), local(2026, 12, 9, 8, 0))
        self.assertEqual(r.s.pause_reason(), "manual")
        r.at(45 * 60)
        self.assertEqual(r.s.pause_reason(), "schedule", "the pause is over, the schedule still holds")
        r.s.pause(None)                     # a resume cannot override the schedule
        self.assertEqual(r.s.pause_reason(), "schedule")
        self.assertEqual(r.s.paused_until(), local(2026, 12, 9, 8, 0))

    def test_a_settings_change_applies_to_the_next_sample(self):
        r = self.rig({"days": ["wed"], "start": "08:00", "end": "09:00"})
        r.w(0, code())
        self.assertEqual(r.segs(), [])
        r.cfg["tracking"]["schedule"] = dict(r.cfg["tracking"]["schedule"], enabled=False)
        r.run(5, 10, 5, code())
        self.assertEqual(r.segs(), [(5.0, 10.0, "active", VSCODE)])


# --------------------------------------------------------------------------- settings and the HTTP answers


class ApiTest(TzCase):
    """The harness clock is Thursday 2026-12-03 15:00 local."""

    def setUp(self) -> None:
        super().setUp()
        self.h = Harness(self, clock=Clock(local(2026, 12, 3, 15, 0)))

    def ok(self, resp):
        self.assertEqual(resp.status, 200, resp.text)
        return resp.json

    def put(self, patch: dict):
        return self.h.request("PUT", "/api/settings", patch)

    def test_a_partial_patch_is_stored_whole_and_canonical(self):
        out = self.ok(self.put({"tracking": {"schedule": {"enabled": True, "days": ["fri", "mon"]}}}))
        want = {"enabled": True, "days": ["mon", "fri"], "start": "08:00", "end": "19:00"}
        self.assertEqual(out["settings"]["tracking"]["schedule"] if "settings" in out else out["tracking"]["schedule"], want)
        self.assertEqual(json.loads(config.config_file().read_text())["tracking"]["schedule"], want)
        self.ok(self.put({"tracking": {"schedule": {"end": "17:30"}}}))
        self.assertEqual(config.load()["tracking"]["schedule"], dict(want, end="17:30"))

    def test_bad_patches_are_refused_and_change_nothing(self):
        self.ok(self.put({"tracking": {"schedule": {"enabled": True}}}))
        before = config.config_file().read_text()
        for value in ({"enabled": True, "days": []}, {"start": "8"}, {"days": ["mon", "funday"]}, {"zone": "x"}, "on", [1]):
            with self.subTest(value=value):
                resp = self.put({"tracking": {"schedule": value}})
                self.assertEqual(resp.status, 400, resp.text)
                self.assertEqual(resp.error_code, "bad_settings")
                self.assertIn("tracking.schedule", resp.json["error"]["message"])
        self.assertEqual(config.config_file().read_text(), before)

    def test_a_hand_edited_bad_schedule_makes_config_json_invalid(self):
        raw = config.load_raw()
        raw.setdefault("tracking", {})["schedule"] = {"enabled": True, "days": []}
        config.config_file().write_text(json.dumps(raw))
        with self.assertRaises(config.ConfigError):
            config.load()

    def test_status_ingest_and_pause_answers_carry_the_schedule(self):
        self.ok(self.put({"tracking": {"schedule": {"enabled": True, "start": "08:00", "end": "14:00"}}}))
        friday_eight = local(2026, 12, 4, 8, 0)
        st = self.ok(self.h.get("/api/status"))
        self.assertEqual((st["paused_until"], st["pause_reason"]), (friday_eight, "schedule"))
        out = self.ok(self.h.post("/api/ingest/window", self.h.window_payload(), token="ingest"))
        self.assertEqual((out["paused_until"], out["pause_reason"]), (friday_eight, "schedule"))
        self.assertIsNone(self.ok(self.h.get("/api/status"))["tracker"]["current"], "nothing was recorded")
        out = self.ok(self.h.post("/api/ingest/browser", self.h.browser_payload(), token="ingest"))
        self.assertEqual(out["pause_reason"], "schedule")
        self.assertEqual(self.ok(self.h.post("/api/pause", {"resume": True})),
                         {"paused_until": friday_eight, "pause_reason": "schedule"})
        self.assertEqual(self.ok(self.h.post("/api/ingest/pause", {"action": "resume"}, token="ingest")),
                         {"ok": True, "paused_until": friday_eight, "pause_reason": "schedule"})
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM segments").fetchone()[0], 0)
        # inside the schedule again
        self.h.clock.t = local(2026, 12, 4, 9, 0)
        out = self.ok(self.h.post("/api/ingest/window", self.h.window_payload(), token="ingest"))
        self.assertEqual((out["paused_until"], out["pause_reason"]), (None, None))
        self.assertEqual(self.ok(self.h.get("/api/status"))["tracker"]["current"]["app"], "vscode")

    def test_status_says_null_while_recording(self):
        st = self.ok(self.h.get("/api/status"))
        self.assertIn("pause_reason", st)
        self.assertIsNone(st["pause_reason"])
        self.assertIsNone(st["paused_until"])


class ResumeCliTest(CliCase):
    def test_resume_outside_the_schedule_says_when_recording_starts(self):
        _, ui = self.tokens()
        with FakeDaemon(ui_token=ui) as daemon:
            daemon.pause_body = (200, {"paused_until": local(2026, 12, 7, 8, 0), "pause_reason": "schedule"})
            self.use_port(daemon.port)
            code, out, err = self.run_cli("resume")
        self.assertEqual(code, 0, err)
        self.assertIn("outside your tracking schedule", out)
        self.assertNotIn("Tracking resumed", out)

    def test_a_plain_resume_is_unchanged(self):
        _, ui = self.tokens()
        with FakeDaemon(ui_token=ui) as daemon:
            daemon.pause_body = (200, {"paused_until": None, "pause_reason": None})
            self.use_port(daemon.port)
            code, out, err = self.run_cli("resume")
        self.assertEqual(code, 0, err)
        self.assertIn("Tracking resumed.", out)


if __name__ == "__main__":
    unittest.main()
