"""Sessionizer tests (SPEC 5.1, CONTRACT "Behavioural rules for the daemon").

Every test drives a REAL ``Sessionizer`` on a throw-away SQLite file with an injected clock, so nothing sleeps and
nothing touches the network, the desktop or the user's data. Classification uses the sessionizer's built-in
``FallbackEnrich`` (deterministic, no file system access) except in ``RealEnrichTest``, which is skipped when the enrich
package is absent. Run with ``python3 -I -W error::ResourceWarning`` to prove no connection or file is left open.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import random
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from day_simulator import (  # noqa: E402
    FakeClock, Rig, browser_sample, browser_window, signals_snapshot, tab, window, window_sample,
)
from kiply import config, db, retention, timeutil  # noqa: E402
from kiply import sessionizer as sz  # noqa: E402
from kiply.sessionizer import FallbackEnrich, Sessionizer  # noqa: E402

CODE_TITLE = "main.c - atlas - atlas - Visual Studio Code"
VSCODE = "vscode|project=atlas"
CHROME_UNMATCHED = "chrome|unmatched"
SECRET = "SECRET-TITLE-9f3a"


def code(title: str = CODE_TITLE, wid: int = 1) -> dict:
    return window(wid, title, "code", "code", 4242)


def chrome(title: str, wid: int = 201) -> dict:
    return window(wid, f"{title} - Google Chrome", "google-chrome", "google-chrome", 5100)


def terminal(title: str, wid: int = 401) -> dict:
    return window(wid, title, "org.gnome.Ptyxis", "org.gnome.Ptyxis", 6200)


def notes(title: str, wid: int = 601) -> dict:
    """An app whose ONLY identity beyond its class is the title: a title change is a *pure* title change."""
    return window(wid, title, "gedit", "org.gnome.gedit", 99)


NOTES = "other|wm=gedit"


def vault(wid: int = 501) -> dict:
    return window(wid, SECRET, "bitwarden", "com.bitwarden.desktop", 7400)


def one_window(tabs: list[dict], bid: int = 1) -> list[dict]:
    return [browser_window(bid, tabs, focused=True)]


class RigCase(unittest.TestCase):
    def rig(self, **kw) -> Rig:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r = Rig(tmp.name, **kw)
        self.addCleanup(r.close)
        return r

    def at_tz(self, name: str) -> None:
        old = os.environ.get("TZ")

        def restore() -> None:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

        self.addCleanup(restore)
        os.environ["TZ"] = name
        time.tzset()


# ---------------------------------------------------------------------------------------------- 1. sampling model


class SamplingModelTest(RigCase):
    def test_heartbeats_make_one_continuous_row(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        self.assertEqual(r.segs(), [(0.0, 10.0, "active", VSCODE)])

    def test_single_sample_is_a_zero_length_row_that_grows(self):
        r = self.rig()
        r.w(0, code())
        self.assertEqual(r.segs(), [(0.0, 0.0, "active", VSCODE)])
        r.w(5, code())
        self.assertEqual(r.segs(), [(0.0, 5.0, "active", VSCODE)])

    def test_gap_longer_than_max_gap_is_not_attributed(self):
        r = self.rig()
        r.run(0, 5, 5, code())
        r.run(40, 45, 5, code())
        self.assertEqual(r.segs(), [(0.0, 5.0, "active", VSCODE), (40.0, 45.0, "active", VSCODE)])

    def test_gap_of_exactly_max_gap_is_attributed(self):
        r = self.rig()
        r.w(0, code())
        r.w(20, code())
        self.assertEqual(r.segs(), [(0.0, 20.0, "active", VSCODE)])

    def test_a_millisecond_over_max_gap_breaks_the_row(self):
        r = self.rig()
        r.w(0, code())
        r.w(20.001, code())
        self.assertEqual(r.segs(), [(0.0, 0.0, "active", VSCODE), (20.001, 20.001, "active", VSCODE)])

    def test_max_gap_comes_from_the_config(self):
        r = self.rig(cfg={"tracking": {"max_gap_s": 10}})
        r.w(0, code())
        r.w(15, code())
        self.assertEqual(len(r.segs()), 2)
        r2 = self.rig(cfg={"tracking": {"max_gap_s": 60}})
        r2.w(0, code())
        r2.w(50, code())
        self.assertEqual(r2.segs(), [(0.0, 50.0, "active", VSCODE)])

    def test_stored_timestamps_are_quantised_to_a_millisecond(self):
        r = self.rig()
        r.w(0.123456, code())
        r.w(5.987654, code())
        row = r.rows("segments")[0]
        self.assertEqual(row["start_ts"], timeutil.q(r.ts(0.123456)))
        self.assertEqual(row["end_ts"], timeutil.q(r.ts(5.987654)))

    def test_duplicate_sample_is_harmless(self):
        r = self.rig()
        r.w(0, code())
        r.w(5, code())
        r.w(5, code())
        self.assertEqual(r.segs(), [(0.0, 5.0, "active", VSCODE)])
        self.assertEqual(r.s.stats["errors"], 0)

    def test_unknown_extra_fields_are_ignored(self):
        r = self.rig()
        payload = window_sample(r.ts(0), code(), [code()])
        payload["future_field"] = {"x": 1}
        payload["focus"]["shiny"] = True
        payload["windows"][0]["extra"] = [1, 2]
        r.s.on_window_sample(payload)
        self.assertEqual(r.s.stats["malformed"], 0)
        self.assertEqual(r.segs(), [(0.0, 0.0, "active", VSCODE)])

    def test_malformed_payloads_are_counted_and_never_raise(self):
        r = self.rig()
        bad = [None, "x", 5, [], {}, {"ts": "5"}, {"ts": float("nan")}, {"ts": float("inf")}, {"ts": True},
               {"ts": None, "focus": {}}]
        for p in bad:
            r.s.on_window_sample(p)
            r.s.on_browser_sample(p)
        self.assertEqual(r.s.stats["malformed"], 2 * len(bad))
        self.assertEqual(r.rows("segments"), [])
        r.s.on_signals(None)
        self.assertEqual(r.s.stats["malformed"], 2 * len(bad) + 1)

    def test_bad_focus_and_window_entries_degrade_gracefully(self):
        r = self.rig()
        payload = window_sample(r.ts(0), None, [{"id": None}, "junk", code(), {"id": True}])
        payload["focus"] = "not a window"
        r.s.on_window_sample(payload)
        self.assertEqual(r.s.stats["malformed"], 0)
        self.assertEqual(r.segs(), [(0.0, 0.0, "active", "other|wm=none")])
        self.assertEqual(len(r.rows("window_spans")), 1)  # only the one valid window

    def test_oversized_strings_are_truncated(self):
        r = self.rig()
        r.w(0, code("x" * 5000 + " - Visual Studio Code"))
        self.assertLessEqual(len(r.rows("segments")[0]["title"] or ""), 512)

    def test_far_future_sample_is_dropped_and_does_not_poison_later_ones(self):
        r = self.rig()
        r.at(0)
        r.s.on_window_sample(window_sample(r.ts(10000), code()))
        self.assertEqual(r.s.stats["future_dropped"], 1)
        r.run(1, 6, 5, code())
        self.assertEqual(r.segs(), [(1.0, 6.0, "active", VSCODE)])

    def test_near_future_sample_does_not_make_later_legitimate_ones_be_dropped(self):
        r = self.rig()
        r.at(0)
        r.s.on_window_sample(window_sample(r.ts(200), code()))  # a skewed collector clock, within the tolerance
        r.at(1)
        r.s.on_window_sample(window_sample(r.ts(1), code()))
        r.at(6)
        r.s.on_window_sample(window_sample(r.ts(6), code()))
        self.assertEqual(r.s.stats["late_dropped"], 0)
        self.assertEqual(r.s.stats["errors"], 0)
        self.assertEqual(r.segs()[0], (1.0, 6.0, "active", VSCODE))

    def test_ordering_uses_the_server_clock_not_a_sample_clock(self):
        r = self.rig()
        # The sample claims 300 s ahead of the daemon's clock: still accepted (defence in depth only beyond that).
        r.at(0)
        r.s.on_window_sample(window_sample(r.ts(299), code()))
        self.assertEqual(r.s.stats["future_dropped"], 0)
        r.s.on_window_sample(window_sample(r.ts(301), code()))
        self.assertEqual(r.s.stats["future_dropped"], 1)

    def test_a_queued_burst_after_an_outage_is_attributed_by_sample_time_not_arrival_time(self):
        r = self.rig()
        r.at(700)  # the collector queued ten minutes of samples and delivers them at once, in ts order
        for i in range(0, 601, 5):
            r.s.on_window_sample(window_sample(r.ts(i), code() if i < 300 else chrome("x"), [code()]))
        self.assertEqual([(s[0], s[1], s[3]) for s in r.segs()], [(0.0, 300.0, VSCODE), (300.0, 600.0, CHROME_UNMATCHED)])
        self.assertEqual(r.s.stats["future_dropped"] + r.s.stats["late_dropped"] + r.s.stats["errors"], 0)

    def test_a_queued_burst_that_overlaps_what_the_previous_run_stored_is_deduplicated(self):
        r = self.rig()
        r.run(0, 100, 5, code())
        r.restart()
        r.at(400)
        for i in range(50, 301, 5):  # the first 10 were already stored before the crash
            r.s.on_window_sample(window_sample(r.ts(i), code()))
        self.assertEqual(r.segs(), [(0.0, 300.0, "active", VSCODE)])  # the first new sample continues the stored row

    def test_a_row_never_spans_a_gap_even_when_the_state_is_identical(self):
        r = self.rig()
        r.run(0, 100, 10, code())
        r.run(200, 210, 10, code())
        segs = r.segs()
        self.assertEqual(segs, [(0.0, 100.0, "active", VSCODE), (200.0, 210.0, "active", VSCODE)])


# ---------------------------------------------------------------------------------------------------- 2. state


class StateTest(RigCase):
    def test_locked_stops_attribution_although_focus_names_a_window(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        r.run(15, 30, 5, code(), locked=True, idle_ms=0)
        r.w(35, code())
        self.assertEqual(r.segs(), [(0.0, 15.0, "active", VSCODE), (15.0, 35.0, "locked", "locked"),
                                    (35.0, 35.0, "active", VSCODE)])

    def test_locked_row_does_not_carry_the_window_title(self):
        r = self.rig()
        r.w(0, code(SECRET + " - Visual Studio Code"), locked=True)
        r.w(5, code(SECRET + " - Visual Studio Code"), locked=True)
        row = r.rows("segments")[0]
        self.assertEqual((row["kind"], row["title"]), ("locked", None))
        self.assertNotIn(SECRET, row["facets"] + row["label"])

    def test_idle_trims_the_active_row_back_to_the_last_input(self):
        r = self.rig()
        r.run(0, 100, 5, code(), idle_ms=500)  # last input at t=100
        for t in range(105, 420, 5):
            r.w(t, code(), idle_ms=(t - 100) * 1000.0)
        # idle_ms first exceeds 300 s at t=405 (305 s), so the active row ends at 100 and idle starts there
        self.assertEqual(r.segs(), [(0.0, 100.0, "active", VSCODE), (100.0, 415.0, "idle", "idle")])

    def test_idle_trim_is_clamped_to_the_start_of_the_row(self):
        r = self.rig()
        r.w(0, code(), idle_ms=500)
        r.w(5, code(), idle_ms=400_000.0)  # "last input 400 s ago" but this row only began at 0
        self.assertEqual(r.segs(), [(0.0, 5.0, "idle", "idle")])

    def test_idle_threshold_comes_from_the_config(self):
        r = self.rig(cfg={"tracking": {"idle_threshold_s": 60}})
        r.w(0, code(), idle_ms=0)
        r.w(5, code(), idle_ms=5_000.0)
        r.w(70, code(), idle_ms=61_000.0)
        self.assertEqual([s[2] for s in r.segs()], ["active", "idle"])

    def test_idle_exactly_at_the_threshold_is_still_active(self):
        r = self.rig()
        r.w(0, code(), idle_ms=0)
        r.w(5, code(), idle_ms=300_000.0)
        self.assertEqual(r.segs(), [(0.0, 5.0, "active", VSCODE)])

    def test_activity_after_idle_starts_a_new_active_row(self):
        r = self.rig(cfg={"tracking": {"idle_threshold_s": 10}})
        r.run(0, 10, 5, code(), idle_ms=100)  # last input at t=10
        r.w(15, code(), idle_ms=5_000.0)
        r.w(21, code(), idle_ms=11_000.0)
        r.w(25, code(), idle_ms=100)
        self.assertEqual(r.segs(), [(0.0, 10.0, "active", VSCODE), (10.0, 25.0, "idle", "idle"),
                                    (25.0, 25.0, "active", VSCODE)])

    def test_unknown_idle_is_treated_as_active(self):
        r = self.rig()
        r.w(0, code(), idle_ms=None)
        r.w(5, code(), idle_ms=None)
        self.assertEqual(r.segs(), [(0.0, 5.0, "active", VSCODE)])

    def test_locked_wins_over_idle(self):
        r = self.rig()
        r.w(0, code(), locked=True, idle_ms=999_000.0)
        r.w(5, code(), locked=True, idle_ms=999_000.0)
        self.assertEqual(r.segs(), [(0.0, 5.0, "locked", "locked")])

    def test_no_focused_window_is_a_row_of_its_own(self):
        r = self.rig()
        r.run(0, 10, 5, None)
        self.assertEqual(r.segs(), [(0.0, 10.0, "active", "other|wm=none")])
        self.assertEqual(r.rows("segments")[0]["label"], "No focused window")

    def test_focus_lost_then_regained_makes_three_rows(self):
        r = self.rig()
        r.run(0, 5, 5, code())
        r.run(10, 15, 5, None)
        r.run(20, 25, 5, code())
        self.assertEqual([s[3] for s in r.segs()], [VSCODE, "other|wm=none", VSCODE])

    def test_shutdown_then_startup_is_continuity(self):
        r = self.rig()
        r.run(0, 10, 5, code(), windows=[code()])
        r.w(12, None, [], reason="shutdown")  # the collector says goodbye with an empty desktop
        r.w(14, code(), [code()], reason="startup")
        self.assertEqual(r.segs(), [(0.0, 14.0, "active", VSCODE)])
        self.assertEqual(len(r.rows("window_spans")), 1)
        self.assertEqual(r.rel(r.rows("window_spans")[0]["end_ts"]), 14.0)

    def test_shutdown_startup_pair_at_the_first_lock_stops_attribution_at_the_lock(self):
        r = self.rig()
        r.run(0, 10, 5, code(), windows=[code()])
        r.w(12, None, [], reason="shutdown", locked=True)  # GNOME rebases the extension when the screen first locks
        r.w(13, code(), [code()], reason="startup", locked=True)
        r.run(18, 28, 5, code(), windows=None, locked=True)
        self.assertEqual(r.segs(), [(0.0, 12.0, "active", VSCODE), (12.0, 28.0, "locked", "locked")])
        self.assertEqual(len(r.rows("window_spans")), 1)
        self.assertEqual(r.rel(r.rows("window_spans")[0]["end_ts"]), 28.0)

    def test_shutdown_startup_pair_while_already_locked_is_continuity(self):
        r = self.rig()
        r.run(0, 10, 5, code(), locked=True)
        r.w(12, None, [], reason="shutdown", locked=True)
        r.w(13, code(), [code()], reason="startup", locked=True)
        r.w(18, code(), locked=True)
        self.assertEqual(r.segs(), [(0.0, 18.0, "locked", "locked")])

    def test_shutdown_while_locked_after_which_the_user_unlocks(self):
        r = self.rig()
        r.run(0, 10, 5, code(), locked=True)
        r.w(12, None, [], reason="shutdown", locked=True)
        r.w(13, code(), [code()], reason="startup")
        self.assertEqual(r.segs(), [(0.0, 13.0, "locked", "locked"), (13.0, 13.0, "active", VSCODE)])

    def test_shutdown_without_startup_ends_the_row_at_the_shutdown_sample(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        r.w(12, None, [], reason="shutdown")
        r.w(100, code())
        self.assertEqual(r.segs(), [(0.0, 12.0, "active", VSCODE), (100.0, 100.0, "active", VSCODE)])

    def test_shutdown_sample_alone_does_not_invent_a_no_focus_row(self):
        r = self.rig()
        r.w(0, None, [], reason="shutdown")
        self.assertEqual(r.segs(), [])

    def test_unknown_reason_is_treated_as_a_heartbeat(self):
        r = self.rig()
        r.w(0, code(), reason="from-the-future")
        r.w(5, code(), reason="from-the-future")
        self.assertEqual(r.segs(), [(0.0, 5.0, "active", VSCODE)])

    def test_windows_null_keeps_the_previous_window_list_open(self):
        r = self.rig()
        r.w(0, code(), [code(), chrome("A")])
        r.w(5, code(), None)
        r.w(10, code(), None)
        spans = r.rows("window_spans")
        self.assertEqual([(r.rel(s["start_ts"]), r.rel(s["end_ts"])) for s in spans], [(0.0, 10.0), (0.0, 10.0)])


# ------------------------------------------------------------------------------------------- 3. row identity


class RowIdentityTest(RigCase):
    def test_same_title_keeps_one_row_with_a_stable_row_key(self):
        r = self.rig()
        r.run(0, 30, 1, code())
        self.assertEqual(len(r.rows("segments")), 1)
        self.assertEqual(len(r.rows("segments")[0]["row_key"]), 40)

    def test_row_key_is_deterministic_across_instances(self):
        keys = []
        for _ in range(2):
            r = self.rig()
            r.w(0, code())
            keys.append(r.rows("segments")[0]["row_key"])
        self.assertEqual(keys[0], keys[1])

    def test_row_key_excludes_pid_and_title_from_the_facets_hash(self):
        a = sz.facets_hash({"app": "vscode", "project": "x", "title": "one", "pid": 1, "wp_hints": ["a"]})
        b = sz.facets_hash({"app": "vscode", "project": "x", "title": "two", "pid": 2, "wp_hints": []})
        c = sz.facets_hash({"app": "vscode", "project": "y"})
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_row_key_excludes_the_page_title_of_a_browser_tab_too(self):
        tab = {"app": "chrome", "domain": "github.com", "url": "https://github.com/o/r/pull/1"}
        a = sz.facets_hash(dict(tab, page_title="Fix the build by Ana"))
        b = sz.facets_hash(dict(tab, page_title="Fix the build by Ana (2 new comments)"))
        c = sz.facets_hash(dict(tab, url="https://github.com/o/r/pull/2", page_title="Fix the build by Ana"))
        self.assertEqual(a, b)  # a page title that ticks (unread counters, spinners) must not open a new row
        self.assertNotEqual(a, c)  # a different page does

    def test_title_flicker_shorter_than_three_seconds_does_not_split(self):
        r = self.rig()
        r.run(0, 10, 1, notes("a.txt"))
        for t in (11, 12, 13):
            r.w(t, notes("b.txt"))
        r.w(13.9, notes("a.txt"))  # back to the original title: b.txt lasted 2.9 s, so it never became a row
        r.run(14.9, 20.9, 1, notes("a.txt"))
        self.assertEqual(len(r.segs()), 1)
        self.assertEqual(r.rel(r.rows("segments")[0]["end_ts"]), 20.9)

    def test_title_change_persisting_three_seconds_splits_back_dated(self):
        r = self.rig()
        r.run(0, 10, 1, notes("a.txt"))
        r.run(11, 20, 1, notes("b.txt"))
        self.assertEqual(r.segs(), [(0.0, 11.0, "active", NOTES), (11.0, 20.0, "active", NOTES)])
        rows = r.rows("segments")
        self.assertEqual((rows[0]["title"], rows[1]["title"]), ("a.txt", "b.txt"))
        self.assertNotEqual(rows[0]["row_key"], rows[1]["row_key"])

    def test_title_change_is_confirmed_at_exactly_three_seconds(self):
        r = self.rig()
        r.run(0, 10, 1, notes("a.txt"))
        r.w(11, notes("b.txt"))
        r.w(13.999, notes("b.txt"))
        self.assertEqual(len(r.segs()), 1)
        r.w(14, notes("b.txt"))
        self.assertEqual([s[:2] for s in r.segs()], [(0.0, 11.0), (11.0, 14.0)])

    def test_a_new_title_that_lasted_three_seconds_before_reverting_is_a_real_row(self):
        r = self.rig()
        r.run(0, 10, 1, notes("a.txt"))
        r.run(11, 13, 1, notes("b.txt"))
        r.run(14, 20, 1, notes("a.txt"))
        self.assertEqual([s[:2] for s in r.segs()], [(0.0, 11.0), (11.0, 14.0), (14.0, 20.0)])

    def test_a_file_change_in_vscode_is_a_facets_change_needing_two_seconds(self):
        r = self.rig()
        r.run(0, 10, 1, code())
        r.w(11, code("b.c - atlas - atlas - Visual Studio Code"))
        r.w(12.5, code())  # only 1.5 s: a flicker
        self.assertEqual(len(r.segs()), 1)
        r.run(13.5, 15.5, 1, code("b.c - atlas - atlas - Visual Studio Code"))
        r.w(17.5, code("b.c - atlas - atlas - Visual Studio Code"))
        self.assertEqual([s[:2] for s in r.segs()], [(0.0, 13.5), (13.5, 17.5)])

    def test_stored_title_is_the_latest_raw_title_of_the_row(self):
        r = self.rig()
        r.w(0, notes("Draft 1"))
        r.w(1, notes("draft 1"))  # same title_key (case folded): same row, newest raw text kept
        self.assertEqual(len(r.rows("segments")), 1)
        self.assertEqual(r.rows("segments")[0]["title"], "draft 1")

    def test_animated_terminal_title_stays_one_row(self):
        r = self.rig()
        spin = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        for i in range(120):
            r.w(float(i), terminal(f"{spin[i % len(spin)]} robin@localhost: /home/robin/projects/atlas"))
        rows = r.rows("segments")
        self.assertEqual(len(rows), 1)
        self.assertEqual(r.rel(rows[0]["end_ts"]), 119.0)
        self.assertTrue(rows[0]["ctx_key"].startswith("terminal|cwd="))

    def test_animated_title_with_a_counter_prefix_and_a_clock_suffix_stays_one_row(self):
        r = self.rig()
        for i in range(60):
            r.w(float(i), code(f"({i % 7 + 1}) main.c - atlas - atlas - Visual Studio Code {10 + i // 60}:{i % 60:02d}"))
        self.assertEqual(len(r.rows("segments")), 1)

    def test_hard_change_is_immediate_and_kept_however_short(self):
        r = self.rig()
        tabs = one_window([tab(1, "https://github.com/o/r/pull/1", "PR", active=True)])
        r.b(0, tabs, 1)
        r.w(0, code())
        r.w(1, code())
        r.w(2, chrome("PR"))
        r.w(3, code())
        r.w(4, code())
        self.assertEqual(r.segs(), [(0.0, 2.0, "active", VSCODE), (2.0, 3.0, "active", "chrome|domain=github.com"),
                                    (3.0, 4.0, "active", VSCODE)])

    def test_window_change_inside_one_context_needs_two_seconds(self):
        r = self.rig()
        w1, w2 = terminal("robin@localhost: /x", 1), terminal("robin@localhost: /x", 2)
        r.run(0, 5, 1, w1)
        r.w(6, w2)
        r.w(7, w1)  # a one-second flicker to another terminal window
        r.run(8, 12, 1, w1)
        self.assertEqual(len(r.segs()), 1)
        r2 = self.rig()
        r2.run(0, 5, 1, w1)
        r2.run(6, 12, 1, w2)
        self.assertEqual([s[:2] for s in r2.segs()], [(0.0, 6.0), (6.0, 12.0)])
        self.assertEqual({s[3] for s in r2.segs()}, {r2.segs()[0][3]})  # same context, two rows

    def test_window_change_confirmed_at_exactly_two_seconds(self):
        r = self.rig()
        w1, w2 = terminal("robin@localhost: /x", 1), terminal("robin@localhost: /x", 2)
        r.run(0, 5, 1, w1)
        r.w(6, w2)
        r.w(7.9, w2)
        self.assertEqual(len(r.segs()), 1)
        r.w(8, w2)
        self.assertEqual([s[:2] for s in r.segs()], [(0.0, 6.0), (6.0, 8.0)])

    def _branch_classifier(self, branch: dict):
        def classify(window, tab_, cfg):
            act = FallbackEnrich.classify(window, tab_, cfg)
            if act.app == "vscode":
                act.facets["branch"] = branch["v"]
                act.facets["repo_path"] = "/home/user/projects/atlas"
            return act
        return classify

    def test_git_checkout_splits_the_row_when_it_persists(self):
        branch = {"v": "main"}
        r = self.rig(classify=self._branch_classifier(branch))
        r.run(0, 10, 1, code())
        branch["v"] = "task/apex-17-add-csv-export-to-reports"
        r.run(11, 20, 1, code())
        segs = r.segs()
        self.assertEqual(segs, [(0.0, 11.0, "active", VSCODE), (11.0, 20.0, "active", VSCODE)])
        rows = r.rows("segments")
        self.assertIn('"branch":"main"', rows[0]["facets"])
        self.assertIn("task/apex-17", rows[1]["facets"])

    def test_git_checkout_flicker_does_not_split(self):
        branch = {"v": "main"}
        r = self.rig(classify=self._branch_classifier(branch))
        r.run(0, 10, 1, code())
        branch["v"] = "wip"
        r.w(11, code())
        branch["v"] = "main"
        r.run(12, 20, 1, code())
        self.assertEqual(len(r.segs()), 1)

    def test_git_checkout_back_and_forth_in_a_second_never_makes_rows(self):
        branch = {"v": "main"}
        r = self.rig(classify=self._branch_classifier(branch))
        for i in range(30):
            branch["v"] = "a" if i % 2 else "b"
            r.w(float(i), code())
        self.assertLessEqual(len(r.segs()), 1)

    def test_private_window_stores_no_text_anywhere(self):
        r = self.rig()
        r.run(0, 20, 5, vault(), windows=[vault(), code()])
        row = r.rows("segments")[0]
        self.assertEqual((row["app"], row["title"]), ("private", None))
        for table in ("segments", "window_spans"):
            for rw in r.rows(table):
                self.assertTrue(all(SECRET not in str(v) for v in rw.values()), table)
        self.assertEqual(len(r.rows("window_spans")), 2)
        conn = sqlite3.connect(r.path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        for suffix in ("", "-wal"):
            p = Path(r.path + suffix)
            if p.exists():
                self.assertNotIn(SECRET.encode(), p.read_bytes(), suffix)

    def test_redacted_activity_title_is_forced_to_null(self):
        def classify(window, tab_, cfg):
            act = FallbackEnrich.classify(window, tab_, cfg)
            from kiply.model import Activity
            return Activity("vscode", "VS Code", {"app": "vscode", "title": SECRET, "url": SECRET, "page_title": SECRET},
                            "vscode|project=x", redacted=True)
        r = self.rig(classify=classify)
        r.w(0, code())
        row = r.rows("segments")[0]
        self.assertIsNone(row["title"])
        self.assertNotIn(SECRET, row["facets"])

    def test_title_column_is_the_title_facet_chosen_by_enrich(self):
        r = self.rig()
        r.w(0, chrome("Some Tab"))  # no browser report: unmatched, enrich stores no title
        self.assertIsNone(r.rows("segments")[0]["title"])

    def test_label_and_ctx_key_come_from_enrich(self):
        r = self.rig()
        r.w(0, code())
        row = r.rows("segments")[0]
        self.assertEqual((row["label"], row["ctx_key"], row["app"]), ("VS Code · atlas", VSCODE, "vscode"))

    def test_broken_classifier_falls_back_to_an_other_row(self):
        def boom(window, tab_, cfg):
            raise RuntimeError(SECRET)
        r = self.rig(classify=boom)
        with self.assertLogs("kiply.sessionizer", level="WARNING") as cm:
            r.w(0, code())
        self.assertEqual(r.segs(), [(0.0, 0.0, "active", "other|wm=code")])
        self.assertNotIn(SECRET, "\n".join(cm.output))
        self.assertIn("RuntimeError", "\n".join(cm.output))

    def test_midnight_splits_a_row_into_one_row_per_local_day(self):
        r = self.rig(hour=23)
        r.run(3590, 3610, 5, code())  # 23:59:50 .. 00:00:10
        rows = r.rows("segments")
        self.assertEqual([(r.rel(x["start_ts"]), r.rel(x["end_ts"]), x["day"]) for x in rows],
                         [(3590.0, 3600.0, "2026-12-02"), (3600.0, 3610.0, "2026-12-03")])
        self.assertEqual(rows[0]["row_key"], rows[1]["row_key"])

    def test_midnight_split_on_a_dst_day(self):
        if not Path("/usr/share/zoneinfo/Europe/Madrid").exists():
            self.skipTest("no tz database")
        for day, hours in (("2026-03-29", 23), ("2026-10-25", 25)):  # 23 h and 25 h local days
            self.at_tz("Europe/Madrid")
            start, end = timeutil.day_bounds(day)
            self.assertEqual(round((end - start) / 3600), hours)
            r = self.rig(day=day, hour=23)
            r.t0 = end - 30
            r.run(0, 60, 10, code())
            rows = r.rows("segments")
            self.assertEqual([(x["start_ts"], x["end_ts"], x["day"]) for x in rows],
                             [(end - 30, end, day), (end, end + 30, timeutil.local_day(end))])

    def test_a_long_row_across_many_midnights_is_split_each_day(self):
        r = self.rig(cfg={"tracking": {"max_gap_s": 3 * 86400}})
        r.w(0, code())
        r.w(3 * 86400.0 - 1, code())
        days = [x["day"] for x in r.rows("segments")]
        self.assertEqual(days, ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"])
        for a, b in zip(r.rows("segments"), r.rows("segments")[1:]):
            self.assertEqual(a["end_ts"], b["start_ts"])


# ------------------------------------------------------------------------------------ 4. restart continue-or-close


class RestartTest(RigCase):
    def test_restart_continues_the_open_row_within_the_gap(self):
        r = self.rig()
        r.run(0, 100, 5, code())
        r.restart()
        r.w(105, code())
        r.w(110, code())
        self.assertEqual(r.segs(), [(0.0, 110.0, "active", VSCODE)])

    def test_restart_after_a_longer_gap_opens_a_new_row(self):
        r = self.rig()
        r.run(0, 100, 5, code())
        r.restart()
        r.run(121, 125, 4, code())
        self.assertEqual(r.segs(), [(0.0, 100.0, "active", VSCODE), (121.0, 125.0, "active", VSCODE)])

    def test_restart_with_a_different_state_does_not_extend_the_old_row(self):
        r = self.rig()
        r.run(0, 100, 5, code())
        r.restart()
        r.run(105, 110, 5, chrome("Whatever"))
        self.assertEqual(r.segs()[0], (0.0, 100.0, "active", VSCODE))
        self.assertEqual(r.segs()[1][0], 105.0)

    def test_restart_continues_only_by_row_key(self):
        r = self.rig()
        r.run(0, 100, 5, code())
        r.restart()
        r.run(105, 110, 5, code("other.c - atlas - atlas - Visual Studio Code"))
        self.assertEqual([s[:2] for s in r.segs()], [(0.0, 100.0), (105.0, 110.0)])

    def test_first_sample_not_newer_than_the_stored_watermark_is_dropped(self):
        r = self.rig()
        r.run(0, 100, 5, code())
        before = r.rows("segments")
        r.restart()
        r.at(101)
        r.s.on_window_sample(window_sample(r.ts(100), code()))
        r.s.on_window_sample(window_sample(r.ts(60), chrome("old")))
        self.assertEqual(r.s.stats["stale_dropped"], 2)
        self.assertEqual(r.rows("segments"), before)

    def test_restart_on_an_empty_database_is_fine(self):
        r = self.rig()
        r.restart()
        r.w(0, code())
        self.assertEqual(r.segs(), [(0.0, 0.0, "active", VSCODE)])

    def test_window_spans_continue_across_a_restart(self):
        r = self.rig()
        r.run(0, 100, 5, code(), windows=[code(), chrome("A")])
        r.restart()
        r.w(105, code(), [code(), chrome("A")])
        spans = r.rows("window_spans")
        self.assertEqual(len(spans), 2)
        self.assertEqual({r.rel(s["end_ts"]) for s in spans}, {105.0})

    def test_window_that_closed_during_the_restart_is_not_resurrected(self):
        r = self.rig()
        r.run(0, 100, 5, code(), windows=[code(), chrome("A")])
        r.restart()
        r.w(105, code(), [code()])
        ends = sorted(r.rel(s["end_ts"]) for s in r.rows("window_spans"))
        self.assertEqual(ends, [100.0, 105.0])

    def test_tab_spans_continue_across_a_restart_up_to_ninety_seconds(self):
        r = self.rig()
        tabs = one_window([tab(1, "https://github.com/o/r/pull/1", "PR", active=True), tab(2, "https://docs.python.org/3/", "Docs")])
        r.b(0, tabs, 1)
        r.b(30, tabs, 1)
        r.restart()
        r.b(100, tabs, 1)  # 70 s later: the same tab spans continue
        spans = r.rows("tab_spans")
        self.assertEqual(len(spans), 2)
        self.assertEqual({r.rel(s["end_ts"]) for s in spans}, {100.0})
        r.restart()
        r.b(300, tabs, 1)  # far beyond 90 s: new spans
        self.assertEqual(len(r.rows("tab_spans")), 4)

    def test_spans_continue_even_when_the_first_event_after_a_restart_is_a_stale_replay(self):
        r = self.rig()
        tabs = one_window([tab(1, "https://github.com/o/r/pull/1", "PR", active=True)])
        r.run(0, 100, 5, code(), windows=[code(), chrome("A")])
        r.b(100, tabs, 1)
        r.restart()
        r.at(110)
        r.s.on_window_sample(window_sample(r.ts(40), code(), [code()]))  # queued sample from before the crash
        self.assertEqual(r.s.stats["stale_dropped"], 1)
        r.w(105, code(), [code(), chrome("A")], at=110)
        r.b(106, tabs, 1, at=110)
        self.assertEqual(r.segs(), [(0.0, 105.0, "active", VSCODE)])
        self.assertEqual(len(r.rows("window_spans")), 2)
        self.assertEqual({r.rel(x["end_ts"]) for x in r.rows("window_spans")}, {105.0})
        self.assertEqual([(r.rel(x["start_ts"]), r.rel(x["end_ts"])) for x in r.rows("tab_spans")], [(100.0, 106.0)])

    def test_restart_continuity_survives_several_restarts(self):
        r = self.rig()
        r.w(0, code())
        for i in range(1, 6):
            r.restart()
            r.w(i * 5.0, code())
        self.assertEqual(r.segs(), [(0.0, 25.0, "active", VSCODE)])

    def test_crash_without_close_is_recoverable(self):
        r = self.rig()
        r.run(0, 50, 5, code())
        r.s._conn.close()  # simulate an abrupt end: nothing was buffered, everything is committed per event
        r.s = r.open()
        r.w(55, code())
        self.assertEqual(r.segs(), [(0.0, 55.0, "active", VSCODE)])

    def test_pending_title_candidate_is_not_lost_as_a_phantom_row_after_restart(self):
        r = self.rig()
        r.run(0, 10, 1, code())
        r.w(11, code("b.c - atlas - atlas - Visual Studio Code"))  # candidate pending, not a row yet
        r.restart()
        r.run(12, 20, 1, code("b.c - atlas - atlas - Visual Studio Code"))
        self.assertEqual([s[:2] for s in r.segs()], [(0.0, 11.0), (12.0, 20.0)])


# ------------------------------------------------------------------------------------------- 5. browser join


class Recorder:
    """A classify wrapper that records what the sessionizer handed to enrich."""

    def __init__(self) -> None:
        self.calls: list[tuple[dict, dict | None]] = []

    def __call__(self, window_, tab_, cfg):
        self.calls.append((dict(window_), None if tab_ is None else dict(tab_)))
        return FallbackEnrich.classify(window_, tab_, cfg)


class BrowserJoinTest(RigCase):
    PR = ("https://github.com/o/r/pull/1", "PR One")
    DOCS = ("https://docs.python.org/3/library/", "Python Docs")

    def report(self, r: Rig, rel: float, active: int, **kw) -> None:
        tabs = [tab(1, self.PR[0], self.PR[1], active=active == 1, index=0),
                tab(2, self.DOCS[0], self.DOCS[1], active=active == 2, index=1)]
        r.b(rel, one_window(tabs), 1, **kw)

    def test_active_tab_is_joined_to_the_focused_chrome_window(self):
        r = self.rig()
        self.report(r, 0, 1)
        r.run(0.5, 10.5, 5, chrome(self.PR[1]))
        self.assertEqual(r.segs(), [(0.5, 10.5, "active", "chrome|domain=github.com")])
        self.assertIn("github.com/o/r/pull/1", r.rows("segments")[0]["facets"])

    def test_inactive_tab_title_never_matches(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        self.report(r, 0, 1)
        r.w(1, chrome(self.DOCS[1]))  # the title of a background tab: no match
        self.assertIsNone(rec.calls[0][1])

    def test_title_prefix_match_ignores_the_browser_suffix(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        self.report(r, 0, 2)
        r.w(1, window(201, "Python Docs - Google Chrome - Work", "google-chrome", "google-chrome", 5100))
        self.assertEqual(rec.calls[0][1]["url"], self.DOCS[0])

    def test_title_containment_needs_three_characters(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        r.b(0, one_window([tab(1, "https://x.example/", "ab", active=True)]), 1)
        r.w(1, window(201, "Zabx - Google Chrome", "google-chrome", "google-chrome", 5100))
        self.assertIsNone(rec.calls[0][1])
        r.b(2, one_window([tab(1, "https://x.example/", "abc", active=True)]), 1)
        r.w(3, window(201, "Zabcx - Google Chrome", "google-chrome", "google-chrome", 5100))
        self.assertIsNotNone(rec.calls[-1][1])

    def test_unmatched_while_connected_is_marked_so_enrich_stores_no_title(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        self.report(r, 0, 1)
        r.w(1, chrome("Not any tab title"))
        w, t = rec.calls[0]
        self.assertIsNone(t)
        self.assertIs(w["_browser_connected"], True)

    def test_without_a_browser_report_the_source_is_not_connected(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        r.w(1, chrome("Anything"))
        w, t = rec.calls[0]
        self.assertIsNone(t)
        self.assertIs(w["_browser_connected"], False)

    def test_non_chrome_windows_get_no_browser_key(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        self.report(r, 0, 1)
        r.w(1, code())
        self.assertNotIn("_browser_connected", rec.calls[0][0])

    def test_reports_older_than_ninety_seconds_are_ignored(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        self.report(r, 0, 1)
        r.w(89, chrome(self.PR[1]))
        self.assertIsNotNone(rec.calls[-1][1])
        r.w(91, chrome(self.PR[1]))
        w, t = rec.calls[-1]
        self.assertIsNone(t)
        self.assertIs(w["_browser_connected"], False)

    def test_focused_browser_window_is_preferred_when_titles_collide(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        wins = [browser_window(1, [tab(1, "https://a.example/inbox", "Inbox", active=True)]),
                browser_window(2, [tab(2, "https://b.example/inbox", "Inbox", active=True)])]
        r.b(0, wins, 2)
        r.w(1, chrome("Inbox"))
        self.assertEqual(rec.calls[-1][1]["url"], "https://b.example/inbox")
        r.b(2, wins, 1)
        r.w(3, chrome("Inbox"))
        self.assertEqual(rec.calls[-1][1]["url"], "https://a.example/inbox")

    def test_no_focused_browser_window_means_no_join(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        r.b(0, [browser_window(1, [tab(1, "https://a.example/x", "Inbox", active=True)])], None)
        r.w(1, chrome("Inbox"))
        self.assertIsNone(rec.calls[-1][1])

    def test_most_recent_report_wins_between_profiles(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        r.b(0, one_window([tab(1, "https://a.example/inbox", "Inbox", active=True)]), 1, instance="inst-a", label="A")
        r.b(5, one_window([tab(1, "https://b.example/inbox", "Inbox", active=True)]), 1, instance="inst-b", label="B")
        r.w(6, chrome("Inbox"))
        self.assertEqual(rec.calls[-1][1]["instance"], "inst-b")
        self.assertEqual(rec.calls[-1][1]["label"], "B")

    def test_incognito_tab_is_private_and_stores_nothing(self):
        r = self.rig()
        r.b(0, [browser_window(1, [tab(1, "https://secret.example/x", SECRET, active=True)], incognito=True)], 1)
        r.run(0.5, 10.5, 5, chrome(SECRET))
        row = r.rows("segments")[0]
        self.assertEqual((row["app"], row["title"]), ("private", None))
        for table in ("segments", "tab_spans"):
            for rw in r.rows(table):
                self.assertTrue(all("secret.example" not in str(v) and SECRET not in str(v) for v in rw.values()), table)

    def test_an_incognito_tab_never_inherits_the_classification_of_an_identical_normal_tab(self):
        r = self.rig()
        normal = [browser_window(1, [tab(1, "https://secret.example/x", "Dup", active=True)], focused=True)]
        private = [browser_window(1, [tab(1, "https://secret.example/x", "Dup", active=True)], focused=True, incognito=True)]
        r.b(0, normal, 1)
        r.w(1, chrome("Dup"), [chrome("Dup")])
        r.b(2, private, 1)  # same URL, same title, within the classification cache's lifetime
        r.w(3, chrome("Dup"), [chrome("Dup")])
        r.w(8, chrome("Dup"), [chrome("Dup")])
        segs = r.rows("segments")
        self.assertEqual([x["app"] for x in segs][-1], "private")
        for table in ("segments", "window_spans"):
            tail = r.rows(table)[-1]
            self.assertEqual(tail["app"], "private", table)
            self.assertNotIn("secret.example", " ".join(str(v) for v in tail.values()), table)

    def test_pwa_window_is_not_matched_as_a_browser_tab(self):
        rec = Recorder()
        r = self.rig(classify=rec)
        self.report(r, 0, 1)
        r.w(1, window(301, "Chat | Alice | Microsoft Teams", f"crx_{'ompifgpmddkgmclendfeacglnodjjndh'}", None, 5100))
        self.assertEqual(r.rows("segments")[0]["app"], "teams")

    # -- the browser report lags the title change that it describes
    def test_tab_switch_with_a_lagging_report_never_shows_unmatched(self):
        r = self.rig()
        self.report(r, 0, 1)
        r.run(0.1, 25, 5, chrome(self.PR[1]))
        r.w(25.2, chrome(self.DOCS[1]))  # GNOME knows first
        self.report(r, 26, 2)            # the extension reports a moment later
        r.run(30.2, 40.2, 5, chrome(self.DOCS[1]))
        segs = r.segs()
        self.assertEqual([s[3] for s in segs], ["chrome|domain=github.com", "chrome|domain=docs.python.org"])
        self.assertEqual(segs[0][1], 25.2)   # the new row starts when the title changed
        self.assertEqual(segs[1][0], 25.2)
        self.assertEqual(segs[1][1], 40.2)

    def test_unmatched_is_confirmed_back_dated_when_no_report_ever_arrives(self):
        r = self.rig()
        self.report(r, 0, 1)
        r.run(0.1, 25.1, 5, chrome(self.PR[1]))
        r.w(26, chrome("A tab nobody reported"))
        r.w(28, chrome("A tab nobody reported"))
        self.assertEqual(len(r.segs()), 1)  # still provisional
        r.w(29, chrome("A tab nobody reported"))
        segs = r.segs()
        self.assertEqual(segs, [(0.1, 26.0, "active", "chrome|domain=github.com"), (26.0, 29.0, "active", CHROME_UNMATCHED)])

    def test_provisional_state_is_abandoned_for_another_app_without_back_dating(self):
        r = self.rig()
        self.report(r, 0, 1)
        r.run(0.1, 25.1, 5, chrome(self.PR[1]))
        r.w(26, chrome("Mystery"))
        r.w(27, code())
        segs = r.segs()
        self.assertEqual(segs[0][:2], (0.1, 27.0))  # Chrome held until the user left it
        self.assertEqual(segs[1][:2], (27.0, 27.0))

    def test_report_arriving_before_the_title_is_matched_immediately(self):
        r = self.rig()
        self.report(r, 0, 1)
        r.run(0.1, 25.1, 5, chrome(self.PR[1]))
        self.report(r, 25.5, 2)
        r.w(26, chrome(self.DOCS[1]))
        r.w(31, chrome(self.DOCS[1]))
        self.assertEqual([s[3] for s in r.segs()], ["chrome|domain=github.com", "chrome|domain=docs.python.org"])

    def test_report_with_unchanged_active_tab_leaves_the_row_alone(self):
        r = self.rig()
        self.report(r, 0, 1)
        r.run(0.1, 20.1, 5, chrome(self.PR[1]))
        before = r.rows("segments")
        self.report(r, 21, 1)
        after = r.rows("segments")
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0]["id"], before[0]["id"])

    def test_report_while_another_app_is_focused_does_not_touch_the_foreground_row(self):
        r = self.rig()
        r.run(0, 20, 5, code())
        self.report(r, 21, 1)
        self.assertEqual(r.segs(), [(0.0, 20.0, "active", VSCODE)])

    def test_report_while_locked_does_not_revive_the_chrome_row(self):
        r = self.rig()
        self.report(r, 0, 1)
        r.run(0.1, 10.1, 5, chrome(self.PR[1]))
        r.w(15, chrome(self.PR[1]), locked=True)
        self.report(r, 16, 1)
        self.assertEqual(r.segs()[-1][2], "locked")

    def test_late_report_delivered_after_the_window_sample_gives_the_in_order_result(self):
        r = self.rig()
        self.report(r, 0, 1)
        r.run(0.1, 25.1, 5, chrome(self.PR[1]))
        r.w(30, chrome(self.DOCS[1]), at=30)
        self.report(r, 29, 2, at=31)  # queued by the collector, arrives two seconds late but is older than the sample
        r.w(35, chrome(self.DOCS[1]))
        segs = r.segs()
        self.assertEqual([s[3] for s in segs], ["chrome|domain=github.com", "chrome|domain=docs.python.org"])
        self.assertEqual(segs[0][1], 29.0)  # the report says the user switched tabs at 29, before GNOME's sample at 30
        self.assertEqual(r.s.stats["reordered"], 1)


class BrowserWindowCapTest(RigCase):
    """The ingest API accepts 300 browser windows, so the sessionizer must keep 300, and no clamp may drop the focused
    window (the browser join needs it)."""

    @staticmethod
    def many(n: int, flag: int | None = None) -> list[dict]:
        return [browser_window(i, [tab(i * 10, f"https://h{i}.example/", f"T{i}", active=True)],
                               focused=(i == flag)) for i in range(1, n + 1)]

    @staticmethod
    def sample(windows, focused_id=None) -> dict:
        return browser_sample(0.0, windows, focused_id)

    def test_caps_stay_equal_to_the_ingest_limits(self):
        from kiply import api  # not imported by the sessionizer (api -> app -> sessionizer): equal constants
        self.assertEqual(sz._MAX_BROWSER_WINDOWS, api.MAX_WINDOWS)
        self.assertEqual(sz._MAX_WINDOWS, api.MAX_WINDOWS)
        self.assertEqual(sz._MAX_TABS, api.MAX_TABS)

    def test_every_window_the_ingest_api_accepts_is_kept(self):
        s = sz.clean_browser_sample(self.sample(self.many(300), 150))
        self.assertEqual([w["id"] for w in s["windows"]], list(range(1, 301)))

    def test_focused_window_named_by_id_survives_a_clamp_and_order_is_kept(self):
        s = sz.clean_browser_sample(self.sample(self.many(450), 449))
        ids = [w["id"] for w in s["windows"]]
        self.assertEqual(len(ids), 300)
        self.assertIn(449, ids)
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(ids[:299], list(range(1, 300)))  # the rest is the first windows of the report

    def test_focused_window_flagged_in_the_report_survives_a_clamp(self):
        s = sz.clean_browser_sample(self.sample(self.many(450, flag=440), None))
        ids = [w["id"] for w in s["windows"]]
        self.assertEqual(len(ids), 300)
        self.assertIn(440, ids)

    def test_the_window_named_by_id_beats_flagged_windows_when_everything_is_flagged(self):
        wins = [browser_window(i, [], focused=True) for i in range(1, 401)]
        s = sz.clean_browser_sample(self.sample(wins, 400))
        ids = [w["id"] for w in s["windows"]]
        self.assertEqual(len(ids), 300)
        self.assertIn(400, ids)

    def test_junk_entries_do_not_evict_real_windows(self):
        wins = ["junk", None, {"id": "x"}, {"id": True}] * 100 + self.many(10)
        s = sz.clean_browser_sample(self.sample(wins, 10))
        self.assertEqual([w["id"] for w in s["windows"]], list(range(1, 11)))

    def test_a_short_report_is_untouched(self):
        s = sz.clean_browser_sample(self.sample(self.many(3), 2))
        self.assertEqual([w["id"] for w in s["windows"]], [1, 2, 3])
        self.assertEqual(s["focused_window_id"], 2)

    def test_the_join_finds_the_focused_window_in_a_120_window_report(self):
        r = self.rig()
        wins = [browser_window(i, [tab(i * 10, f"https://h{i}.example/", f"Page {i:04d}", active=True)]) for i in range(1, 121)]
        r.b(0, wins, 120)
        r.run(0.5, 10.5, 5, chrome("Page 0120"))
        self.assertEqual(r.segs(), [(0.5, 10.5, "active", "chrome|domain=h120.example")])

    def test_the_join_finds_the_focused_window_when_the_report_is_over_the_cap(self):
        r = self.rig()
        wins = [browser_window(i, [tab(i * 10, f"https://h{i}.example/", f"Page {i:04d}", active=True)]) for i in range(1, 401)]
        r.b(0, wins, 400)
        r.run(0.5, 10.5, 5, chrome("Page 0400"))
        self.assertEqual(r.segs(), [(0.5, 10.5, "active", "chrome|domain=h400.example")])


class BrowserReportTabCapTest(RigCase):
    """WIN-1: the 48-entry reordering journal keeps every report it applied (the cleaned report and a state snapshot with
    a span per tab, about 1.45 KB a tab). The 1 MiB request body lets one report carry about 7,800 tabs, which held about
    600 MB in the daemon and kept the sessionizer lock four times longer. A report is therefore cut to 3,000 tabs (about
    200 MB worst case); the focused window and every active, audible or pinned tab are never what gets cut."""

    CAP = 3000

    @staticmethod
    def heavy(windows: int = 300, per: int = 26, *, audible=(), pinned=()) -> list[dict]:
        """``windows`` windows of ``per`` tabs: the first tab of each is its active one; ``audible`` / ``pinned`` are
        ``(window id, position)`` pairs. Tab ids are unique across the report, urls and titles too."""
        out = []
        for w in range(1, windows + 1):
            tabs = [tab(w * 1000 + i, f"https://h{w}-{i}.example/p", f"T{w}-{i}", active=(i == 0), index=i,
                        audible=((w, i) in audible), pinned=((w, i) in pinned)) for i in range(per)]
            out.append(browser_window(w, tabs))
        return out

    @staticmethod
    def total(s: dict) -> int:
        return sum(len(w["tabs"]) for w in s["windows"])

    @staticmethod
    def ids(s: dict) -> set:
        return {(w["id"], t["id"]) for w in s["windows"] for t in w["tabs"]}

    def clean(self, wins, focused=None) -> dict:
        return sz.clean_browser_sample(browser_sample(0.0, wins, focused))

    def test_a_maximum_size_report_is_cut_to_the_tab_budget_and_keeps_every_window(self):
        s = self.clean(self.heavy(300, 26), 300)  # 7,800 tabs: the most a 1 MiB body can carry
        self.assertEqual(self.total(s), self.CAP)
        self.assertEqual([w["id"] for w in s["windows"]], list(range(1, 301)))

    def test_the_focused_window_and_every_active_audible_or_pinned_tab_are_kept(self):
        audible, pinned = {(17, 20), (260, 25)}, {(250, 25), (299, 24)}
        s = self.clean(self.heavy(300, 26, audible=audible, pinned=pinned), 300)
        kept = self.ids(s)
        self.assertEqual(self.total(s), self.CAP)
        for tab_id in range(26):
            self.assertIn((300, 300 * 1000 + tab_id), kept)           # the whole focused window
        for w in range(1, 301):
            self.assertIn((w, w * 1000), kept)                        # the active tab of every window
        for w, i in audible | pinned:
            self.assertIn((w, w * 1000 + i), kept)                    # audible and pinned tabs, wherever they are

    def test_what_is_cut_is_the_tail_of_the_background_inventory_in_report_order(self):
        s = self.clean(self.heavy(300, 26), 1)
        kept = self.ids(s)
        background = [(w, w * 1000 + i) for w in range(1, 301) for i in range(1, 26)]
        mine = [x for x in background if x in kept]
        self.assertEqual(mine, background[:len(mine)])                # a prefix: nothing from the middle is dropped
        self.assertEqual(len(kept), self.CAP)

    def test_window_and_tab_order_and_every_field_survive_the_cut(self):
        wins = self.heavy(300, 26)
        s = self.clean(wins, 5)
        for w in s["windows"]:
            ids = [t["id"] for t in w["tabs"]]
            self.assertEqual(ids, sorted(ids))
        first = s["windows"][0]["tabs"][1]
        self.assertEqual(first, {"id": 1001, "index": 1, "active": False, "pinned": False, "audible": False,
                                 "url": "https://h1-1.example/p", "title": "T1-1"})

    def test_a_report_at_the_budget_is_untouched_and_one_over_loses_exactly_one_tab(self):
        self.assertEqual(self.total(self.clean(self.heavy(30, 100), 1)), self.CAP)   # exactly 3,000 tabs
        wins = self.heavy(30, 100)
        wins.append(browser_window(99, [tab(9999999, "https://x.example/", "x")]))   # 3,001
        s = self.clean(wins, 1)
        self.assertEqual(self.total(s), self.CAP)
        self.assertNotIn((99, 9999999), self.ids(s))                                 # the last background tab is the one cut
        self.assertEqual(self.total(self.clean(self.heavy(10, 26), 1)), 260)         # a normal report is not touched

    def test_a_window_may_end_up_with_no_tabs_but_is_still_reported(self):
        wins = self.heavy(300, 26)
        s = self.clean(wins, 1)
        self.assertEqual(len(s["windows"]), 300)
        self.assertEqual({len(w["tabs"]) for w in s["windows"][-3:]}, {1})  # only the active tab of the last windows

    def test_the_tabs_a_report_stores_are_bounded_and_the_join_still_finds_the_focused_window(self):
        r = self.rig()
        wins = self.heavy(300, 26)
        wins[-1]["tabs"][0]["title"] = "Page 0300"
        r.b(0, wins, 300)
        r.run(0.5, 10.5, 5, chrome("Page 0300"))
        self.assertEqual(r.segs(), [(0.5, 10.5, "active", "chrome|domain=h300-0.example")])
        self.assertLessEqual(len(r.rows("tab_spans")), self.CAP)

    def test_the_journal_holds_a_bounded_number_of_tabs_whatever_the_report_size(self):
        r = self.rig(journal_depth=3)
        for i in range(6):
            r.b(i, self.heavy(300, 26), 300)
        held = sum(sum(len(w["tabs"]) for w in e.payload["windows"]) for e in r.s._journal)
        self.assertEqual(len(r.s._journal), 3)
        self.assertLessEqual(held, 3 * self.CAP)


class RecentRepoTest(RigCase):
    """A terminal whose working directory cannot be read may inherit a recent VS Code / terminal context."""

    @staticmethod
    def with_repo(rec: Recorder):
        def classify(window_, tab_, cfg):
            act = rec(window_, tab_, cfg)
            if act.app == "vscode":
                act.facets["repo_path"] = "/home/user/projects/atlas"
                act.facets["branch"] = "main"
            return act
        return classify

    def test_recent_context_is_passed_with_its_age(self):
        rec = Recorder()
        r = self.rig(classify=self.with_repo(rec))
        r.run(0, 10, 5, code())
        r.w(100, terminal("unparseable"))
        w = rec.calls[-1][0]
        self.assertEqual(w["_recent_repo"], {"repo_path": "/home/user/projects/atlas", "branch": "main", "age_s": 90.0})

    def test_context_older_than_ten_minutes_is_not_passed(self):
        rec = Recorder()
        r = self.rig(classify=self.with_repo(rec))
        r.run(0, 10, 5, code())
        r.w(610, terminal("unparseable"), at=610)
        self.assertIn("_recent_repo", rec.calls[-1][0])
        r.w(611, terminal("unparseable"))
        self.assertNotIn("_recent_repo", rec.calls[-1][0])

    def test_no_context_before_any_vscode_or_terminal_sample(self):
        rec = Recorder()
        r = self.rig(classify=self.with_repo(rec))
        r.w(0, terminal("unparseable"))
        self.assertNotIn("_recent_repo", rec.calls[-1][0])

    def test_a_terminal_with_a_known_cwd_becomes_the_recent_context(self):
        rec = Recorder()
        r = self.rig(classify=self.with_repo(rec))
        r.w(0, terminal("robin@localhost: /home/robin/projects/harbor"))
        r.w(5, terminal("unparseable"))
        self.assertEqual(rec.calls[-1][0]["_recent_repo"]["cwd"], "/home/robin/projects/harbor")

    def test_an_unknown_cwd_never_becomes_a_context(self):
        rec = Recorder()
        r = self.rig(classify=self.with_repo(rec))
        r.w(0, terminal("unparseable"))
        r.w(5, terminal("unparseable"))
        self.assertNotIn("_recent_repo", rec.calls[-1][0])

    def test_private_windows_never_become_a_context(self):
        rec = Recorder()
        r = self.rig(classify=self.with_repo(rec))
        r.w(0, vault())
        r.w(5, terminal("unparseable"))
        self.assertNotIn("_recent_repo", rec.calls[-1][0])

    def test_the_context_survives_an_out_of_order_replay(self):
        rec = Recorder()
        r = self.rig(classify=self.with_repo(rec))
        r.w(0, code())
        r.w(20, terminal("unparseable"))
        r.w(10, code(), at=21)  # late: the journal rewinds and replays the terminal sample
        self.assertEqual(rec.calls[-1][0]["_recent_repo"]["age_s"], 10.0)


# ------------------------------------------------------------------------------- 6. window_spans and tab_spans


class SpansTest(RigCase):
    def test_every_open_window_gets_a_span(self):
        r = self.rig()
        wins = [code(), chrome("A"), terminal("robin@localhost: /x")]
        r.run(0, 10, 5, code(), windows=wins)
        spans = r.rows("window_spans")
        self.assertEqual(len(spans), 3)
        self.assertEqual({(r.rel(s["start_ts"]), r.rel(s["end_ts"])) for s in spans}, {(0.0, 10.0)})
        self.assertEqual({s["window_id"] for s in spans}, {"1", "201", "401"})

    def test_a_window_that_closes_keeps_the_last_sample_as_its_end(self):
        r = self.rig()
        r.run(0, 10, 5, code(), windows=[code(), chrome("A")])
        r.run(15, 25, 5, code(), windows=[code()])
        spans = {s["window_id"]: s for s in r.rows("window_spans")}
        # the window was still there until the first sample that no longer lists it
        self.assertEqual(r.rel(spans["201"]["end_ts"]), 15.0)
        self.assertEqual(r.rel(spans["1"]["end_ts"]), 25.0)

    def test_a_window_that_opens_later_starts_at_its_first_sample(self):
        r = self.rig()
        r.run(0, 10, 5, code(), windows=[code()])
        r.run(15, 25, 5, code(), windows=[code(), chrome("A")])
        spans = {s["window_id"]: s for s in r.rows("window_spans")}
        self.assertEqual((r.rel(spans["201"]["start_ts"]), r.rel(spans["201"]["end_ts"])), (15.0, 25.0))

    def test_a_title_change_closes_the_span_and_opens_another(self):
        r = self.rig()
        r.run(0, 10, 1, code(), windows=lambda t: [code("a.c - atlas - atlas - Visual Studio Code")])
        r.run(11, 20, 1, code(), windows=lambda t: [code("b.c - atlas - atlas - Visual Studio Code")])
        spans = [s for s in r.rows("window_spans") if s["window_id"] == "1"]
        self.assertEqual(len(spans), 2)
        self.assertEqual([r.rel(s["start_ts"]) for s in spans], [0.0, 11.0])
        self.assertEqual(r.rel(spans[0]["end_ts"]), 11.0)  # contiguous: the new title's first sample ends the old span

    def test_span_carries_enrich_context_and_the_minimized_flag(self):
        r = self.rig()
        w = code()
        w["minimized"] = True
        r.w(0, None, [w])
        sp = r.rows("window_spans")[0]
        self.assertEqual((sp["ctx_key"], sp["app"], sp["minimized"]), (VSCODE, "vscode", 1))
        self.assertEqual(sp["label"], "VS Code · atlas")

    def test_gap_longer_than_max_gap_ends_all_spans(self):
        r = self.rig()
        r.run(0, 10, 5, code(), windows=[code()])
        r.run(100, 105, 5, code(), windows=[code()])
        spans = r.rows("window_spans")
        self.assertEqual([(r.rel(s["start_ts"]), r.rel(s["end_ts"])) for s in spans], [(0.0, 10.0), (100.0, 105.0)])

    def test_track_open_windows_off_stores_no_window_spans(self):
        r = self.rig(cfg={"tracking": {"track_open_windows": False}})
        r.run(0, 10, 5, code(), windows=[code(), chrome("A")])
        self.assertEqual(r.rows("window_spans"), [])
        self.assertEqual(len(r.segs()), 1)

    def test_window_spans_of_a_private_app_hold_no_title(self):
        r = self.rig()
        r.run(0, 10, 5, code(), windows=[code(), vault()])
        for s in r.rows("window_spans"):
            self.assertNotIn(SECRET, " ".join(str(v) for v in s.values()))

    def test_window_spans_split_at_midnight(self):
        r = self.rig(hour=23)
        r.run(3590, 3610, 5, code(), windows=[code()])
        spans = r.rows("window_spans")
        self.assertEqual([(s["day"], r.rel(s["start_ts"]), r.rel(s["end_ts"])) for s in spans],
                         [("2026-12-02", 3590.0, 3600.0), ("2026-12-03", 3600.0, 3610.0)])

    TABS = [tab(1, "https://github.com/o/r/pull/1", "PR One", active=True, index=0),
            tab(2, "https://docs.python.org/3/", "Python Docs", index=1),
            tab(3, "https://mail.example/inbox?token=abc", "Mail", index=2)]

    def test_every_tab_gets_a_span_and_only_the_active_one_keeps_url_and_title(self):
        r = self.rig()
        r.b(0, one_window(self.TABS), 1)
        r.b(30, one_window(self.TABS), 1)
        spans = {s["tab_id"]: s for s in r.rows("tab_spans")}
        self.assertEqual(set(spans), {1, 2, 3})
        self.assertEqual((r.rel(spans[1]["start_ts"]), r.rel(spans[1]["end_ts"])), (0.0, 30.0))
        self.assertIn("github.com/o/r/pull/1", spans[1]["url"])
        self.assertIsNone(spans[2]["url"])
        self.assertEqual(spans[2]["domain"], "docs.python.org")
        self.assertEqual((spans[1]["active"], spans[1]["window_focused"], spans[2]["active"]), (1, 1, 0))
        self.assertEqual(spans[1]["instance"], "7f6c1d0e-0000-4000-8000-000000000001")

    def test_tab_url_never_stores_a_query_string(self):
        r = self.rig()
        tabs = [tab(1, "https://mail.example/inbox?token=abc#frag", "Mail", active=True)]
        r.b(0, one_window(tabs), 1)
        for s in r.rows("tab_spans"):
            self.assertNotIn("token", " ".join(str(v) for v in s.values()))

    def test_switching_the_active_tab_changes_the_spans(self):
        r = self.rig()
        r.b(0, one_window(self.TABS), 1)
        r.b(10, one_window(self.TABS), 1)
        switched = [dict(t, active=(t["id"] == 2)) for t in self.TABS]
        r.b(20, one_window(switched), 1)
        r.b(30, one_window(switched), 1)
        by_tab: dict[int, list] = {}
        for s in r.rows("tab_spans"):
            by_tab.setdefault(s["tab_id"], []).append((r.rel(s["start_ts"]), r.rel(s["end_ts"]), s["active"]))
        self.assertEqual(by_tab[1], [(0.0, 20.0, 1), (20.0, 30.0, 0)])
        self.assertEqual(by_tab[2], [(0.0, 20.0, 0), (20.0, 30.0, 1)])
        self.assertEqual(by_tab[3], [(0.0, 30.0, 0)])

    def test_a_closed_tab_ends_at_the_first_report_without_it(self):
        r = self.rig()
        r.b(0, one_window(self.TABS), 1)
        r.b(10, one_window(self.TABS[:2]), 1)
        r.b(20, one_window(self.TABS[:2]), 1)
        spans = {s["tab_id"]: s for s in r.rows("tab_spans")}
        self.assertEqual(r.rel(spans[3]["end_ts"]), 10.0)
        self.assertEqual(r.rel(spans[1]["end_ts"]), 20.0)

    def test_tabs_with_missing_url_and_title_are_tolerated(self):
        r = self.rig()
        r.b(0, one_window([tab(1, None, None, active=True), tab(2, "chrome://newtab/", "New Tab")]), 1)
        self.assertEqual(len(r.rows("tab_spans")), 2)
        self.assertEqual(r.s.stats["errors"], 0)

    def test_track_tabs_off_stores_no_tab_spans_but_still_joins(self):
        rec = Recorder()
        r = self.rig(cfg={"tracking": {"track_tabs": False}}, classify=rec)
        r.b(0, one_window(self.TABS), 1)
        r.w(1, chrome("PR One"))
        self.assertEqual(r.rows("tab_spans"), [])
        self.assertIsNotNone(rec.calls[-1][1])

    def test_browser_source_expires_after_ninety_seconds_and_spans_stay_closed(self):
        r = self.rig()
        for t in (0, 30, 60):
            r.b(t, one_window(self.TABS), 1)
        r.tick(100)
        self.assertTrue(r.s.status()["browser_source"]["connected"])
        r.tick(151)
        self.assertFalse(r.s.status()["browser_source"]["connected"])
        r.b(200, one_window(self.TABS), 1)
        spans = [s for s in r.rows("tab_spans") if s["tab_id"] == 1]
        self.assertEqual([(r.rel(s["start_ts"]), r.rel(s["end_ts"])) for s in spans], [(0.0, 60.0), (200.0, 200.0)])

    def test_a_report_after_a_long_silence_does_not_bridge_the_gap(self):
        r = self.rig()
        r.b(0, one_window(self.TABS), 1)
        r.b(30, one_window(self.TABS), 1)
        r.b(500, one_window(self.TABS), 1)  # no tick in between: the arrival-time expiry has not run
        spans = [s for s in r.rows("tab_spans") if s["tab_id"] == 1]
        self.assertEqual([(r.rel(s["start_ts"]), r.rel(s["end_ts"])) for s in spans], [(0.0, 30.0), (500.0, 500.0)])

    def test_two_browser_profiles_keep_separate_spans(self):
        r = self.rig()
        r.b(0, one_window(self.TABS[:1]), 1, instance="a")
        r.b(0, one_window(self.TABS[:1]), 1, instance="b")
        r.b(10, one_window(self.TABS[:1]), 1, instance="a")
        spans = r.rows("tab_spans")
        self.assertEqual(sorted((s["instance"], r.rel(s["end_ts"])) for s in spans), [("a", 10.0), ("b", 0.0)])

    def test_tab_spans_split_at_midnight(self):
        r = self.rig(hour=23)
        r.b(3590, one_window(self.TABS[:1]), 1)
        r.b(3610, one_window(self.TABS[:1]), 1)
        spans = r.rows("tab_spans")
        self.assertEqual([(s["day"], r.rel(s["start_ts"]), r.rel(s["end_ts"])) for s in spans],
                         [("2026-12-02", 3590.0, 3600.0), ("2026-12-03", 3600.0, 3610.0)])

    def test_unknown_window_type_and_bounds_are_tolerated(self):
        r = self.rig()
        bw = browser_window(1, [tab(i, f"https://h{i}.example/", f"T{i}", active=i == 0) for i in range(150)], wtype="weird")
        r.b(0, [bw] * 2, 1)
        self.assertLessEqual(len(r.rows("tab_spans")), 100)
        self.assertEqual(r.s.stats["errors"], 0)


# ------------------------------------------------------------------------------------------------- 8. pause


class PauseTest(RigCase):
    def test_samples_are_ignored_while_paused_and_tracking_resumes_after(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        r.at(11)
        r.s.pause(r.ts(100))
        self.assertEqual(r.s.paused_until(), r.ts(100))
        r.run(15, 60, 5, code())
        self.assertEqual(r.segs(), [(0.0, 10.0, "active", VSCODE)])
        r.run(100, 105, 5, code())
        self.assertIsNone(r.s.paused_until())
        self.assertEqual(r.segs(), [(0.0, 10.0, "active", VSCODE), (100.0, 105.0, "active", VSCODE)])

    def test_pause_is_a_gap_not_attributed_time(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        r.at(12)
        r.s.pause(r.ts(30))
        r.run(31, 36, 5, code())
        self.assertEqual(r.segs(), [(0.0, 10.0, "active", VSCODE), (31.0, 36.0, "active", VSCODE)])

    def test_pause_is_persisted_in_the_meta_table_and_survives_a_restart(self):
        r = self.rig()
        r.at(0)
        r.s.pause(r.ts(500))
        meta = {x["key"]: x["value"] for x in r.rows("meta", "key")}
        self.assertEqual(float(meta["paused_until"]), r.ts(500))
        r.restart()
        self.assertEqual(r.s.paused_until(), r.ts(500))
        r.run(10, 20, 5, code())
        self.assertEqual(r.segs(), [])
        r.at(600)
        self.assertIsNone(r.s.paused_until())
        self.assertNotIn("paused_until", {x["key"] for x in r.rows("meta", "key")})

    def test_an_expired_pause_in_the_database_is_cleared_on_start(self):
        r = self.rig()
        r.at(0)
        r.s.pause(r.ts(50))
        r.s.close()
        r.at(100)
        r.s = r.open()
        self.assertIsNone(r.s.paused_until())
        r.w(100, code())
        self.assertEqual(len(r.segs()), 1)

    def test_resume_with_none_or_a_past_time(self):
        r = self.rig()
        r.at(0)
        r.s.pause(r.ts(500))
        r.s.pause(None)
        self.assertIsNone(r.s.paused_until())
        r.w(1, code())
        self.assertEqual(len(r.segs()), 1)
        r.s.pause(r.ts(500))
        r.at(2)
        r.s.pause(r.ts(1))
        self.assertIsNone(r.s.paused_until())
        for bad in (float("nan"), float("inf")):
            r.s.pause(bad)
            self.assertIsNone(r.s.paused_until())

    def test_pause_hides_the_current_activity_from_status(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        self.assertIsNotNone(r.s.status()["current"])
        r.s.pause(r.ts(200))
        self.assertIsNone(r.s.status()["current"])
        self.assertIsNone(r.s.status()["meeting"])

    def test_browser_and_signals_samples_are_ignored_while_paused(self):
        r = self.rig()
        r.at(0)
        r.s.pause(r.ts(100))
        r.b(5, one_window([tab(1, "https://a.example/", "A", active=True)]), 1)
        r.sig(5, mic=True, speaker=True)
        self.assertEqual(r.rows("tab_spans"), [])
        self.assertEqual(r.s.stats["errors"], 0)

    def test_no_outage_notification_while_paused(self):
        r = self.rig()
        r.at(0)
        r.s.pause(r.ts(10_000))
        for t in (400, 800, 1200):
            r.tick(t)
        self.assertEqual(r.notes, [])

    def test_pause_forgets_pending_state_so_tracking_restarts_cleanly(self):
        r = self.rig()
        r.run(0, 10, 1, code())
        r.w(11, code("b.c - atlas - atlas - Visual Studio Code"))  # candidate pending
        r.s.pause(r.ts(12.5))
        r.at(13)
        r.run(13, 20, 1, code("b.c - atlas - atlas - Visual Studio Code"))
        self.assertEqual([s[:2] for s in r.segs()], [(0.0, 11.0), (13.0, 20.0)])


# ----------------------------------------------------------------------------------------- 9. tick and outage


class TickTest(RigCase):
    def test_single_notification_per_outage(self):
        r = self.rig()
        r.w(0, code())
        for t in (100, 250, 299):
            r.tick(t)
        self.assertEqual(r.notes, [])
        for t in range(301, 1000, 40):
            r.tick(t)
        self.assertEqual(len(r.notes), 1)
        title, body = r.notes[0]
        self.assertEqual(title, "Kiply")
        self.assertIn("5 minutes", body)

    def test_notification_text_is_static_and_carries_no_titles(self):
        r = self.rig()
        r.w(0, code(SECRET + " - Visual Studio Code"))
        r.tick(400)
        self.assertEqual(len(r.notes), 1)
        self.assertNotIn(SECRET, " ".join(r.notes[0]))

    def test_a_new_sample_ends_the_outage_and_a_later_outage_notifies_again(self):
        r = self.rig()
        r.w(0, code())
        r.tick(400)
        self.assertEqual(len(r.notes), 1)
        r.w(500, code())
        r.tick(520)
        r.tick(700)
        self.assertEqual(len(r.notes), 1)
        r.tick(805)
        r.tick(900)
        self.assertEqual(len(r.notes), 2)

    def test_never_receiving_a_sample_also_notifies_once(self):
        r = self.rig()
        r.tick(100)
        self.assertEqual(r.notes, [])
        r.tick(301)
        r.tick(400)
        self.assertEqual(len(r.notes), 1)

    def test_no_notification_while_the_session_is_locked_then_one_when_it_is_not(self):
        r = self.rig()
        r.w(0, code())
        r.lock_state = True
        r.tick(400)
        r.tick(500)
        self.assertEqual(r.notes, [])
        r.lock_state = False
        r.tick(600)
        r.tick(700)
        self.assertEqual(len(r.notes), 1)

    def test_unknown_lock_state_does_not_notify(self):
        r = self.rig()
        r.lock_state = None
        r.w(0, code())
        r.tick(400)
        self.assertEqual(r.notes, [])

    def test_a_failing_notifier_never_raises_and_is_retried(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = FakeClock(1_000_000.0)
        calls = []

        def notifier(title, body):
            calls.append(1)
            if len(calls) == 1:
                raise OSError(SECRET)

        s = Sessionizer(Path(tmp.name) / "t.db", cfg_loader=lambda: config.DEFAULTS, clock=clock, enrich=FallbackEnrich,
                        notifier=notifier, lock_check=lambda: False)
        self.addCleanup(s.close)
        clock.now += 400
        with self.assertLogs("kiply.sessionizer", level="WARNING") as cm:
            s.tick()
        self.assertNotIn(SECRET, "\n".join(cm.output))
        clock.now += 2
        s.tick()
        s.tick()
        self.assertEqual(len(calls), 2)

    def test_notifier_runs_outside_the_lock(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = FakeClock(1_000_000.0)
        seen = []

        def notifier(title, body):
            out = []
            th = threading.Thread(target=lambda: out.append(s.status()))
            th.start()
            th.join(3)
            seen.append(not th.is_alive() and bool(out))

        s = Sessionizer(Path(tmp.name) / "t.db", cfg_loader=lambda: config.DEFAULTS, clock=clock, enrich=FallbackEnrich,
                        notifier=notifier, lock_check=lambda: False)
        self.addCleanup(s.close)
        clock.now += 400
        s.tick()
        self.assertEqual(seen, [True])

    def test_slow_notifier_does_not_cause_a_second_concurrent_notification(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = FakeClock(1_000_000.0)
        calls = []
        inner = []

        def notifier(title, body):
            calls.append(1)
            if not inner:
                inner.append(1)
                s.tick()  # re-entrant tick during the notification: must not notify again
                s.tick()

        s = Sessionizer(Path(tmp.name) / "t.db", cfg_loader=lambda: config.DEFAULTS, clock=clock, enrich=FallbackEnrich,
                        notifier=notifier, lock_check=lambda: False)
        self.addCleanup(s.close)
        clock.now += 400
        s.tick()
        s.tick()
        self.assertEqual(len(calls), 1)

    def test_tick_forgets_a_vanished_window_source(self):
        r = self.rig()
        r.run(0, 5, 5, code())
        r.tick(30)
        st = r.s.status()
        self.assertFalse(st["window_source"]["connected"])
        self.assertIsNone(st["current"])
        # a late sample (older than the outage) must not be glued to the forgotten row
        r.w(10, code(), at=31)
        self.assertEqual(r.segs(), [(0.0, 5.0, "active", VSCODE), (10.0, 10.0, "active", VSCODE)])

    def test_tick_does_not_forget_while_samples_keep_arriving(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        r.tick(12)
        r.w(15, code())
        self.assertEqual(r.segs(), [(0.0, 15.0, "active", VSCODE)])

    def test_tick_never_raises_even_without_a_database_connection(self):
        r = self.rig()
        r.w(0, code())
        r.sig(0, mic=True, speaker=True)
        r.s._conn.close()
        r.tick(5)
        r.tick(500)  # the notification path runs without a connection too
        self.assertEqual(len(r.notes), 1)

    def test_tick_on_a_closed_sessionizer_is_a_no_op(self):
        r = self.rig()
        r.s.close()
        r.s.tick()
        r.s.on_window_sample(window_sample(r.ts(0), code()))
        r.s.close()

    def test_tick_without_samples_writes_nothing(self):
        r = self.rig()
        for t in range(0, 100, 2):
            r.tick(t)
        for table in ("segments", "window_spans", "tab_spans", "meetings"):
            self.assertEqual(r.rows(table), [])


# ------------------------------------------------------------------------------------------------ 10. status


class StatusTest(RigCase):
    def test_shape_before_any_sample(self):
        r = self.rig()
        st = r.s.status()
        self.assertEqual(st["window_source"], {"connected": False, "last_sample_age_s": None})
        self.assertEqual(st["browser_source"], {"connected": False, "last_sample_age_s": None, "instances": []})
        self.assertEqual(st["mic"], {"active": False, "apps": []})
        self.assertEqual(st["camera"], {"active": False, "apps": []})
        self.assertIs(st["idle"], False)
        self.assertIs(st["locked"], False)
        self.assertIsNone(st["current"])
        self.assertIsNone(st["meeting"])

    def test_current_activity(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        r.at(12)
        st = r.s.status()
        self.assertEqual(st["window_source"], {"connected": True, "last_sample_age_s": 2.0})
        cur = st["current"]
        self.assertEqual((cur["label"], cur["app"], cur["ctx_key"]), ("VS Code · atlas", "vscode", VSCODE))
        self.assertEqual(cur["clause"], {"app": "vscode", "project": "atlas"})
        self.assertEqual(cur["since"], r.ts(0))
        self.assertIsNone(cur["assignment"])

    def test_since_is_the_start_of_the_context_not_of_the_latest_row(self):
        r = self.rig()
        r.run(0, 10, 1, code())
        r.run(11, 20, 1, code("b.c - atlas - atlas - Visual Studio Code"))
        self.assertEqual(len(r.segs()), 2)
        self.assertEqual(r.s.status()["current"]["since"], r.ts(0))
        r.run(21, 25, 1, chrome("x"))
        self.assertEqual(r.s.status()["current"]["since"], r.ts(21))

    def test_idle_and_locked_flags_and_no_clause(self):
        r = self.rig()
        r.w(0, code(), idle_ms=0)
        r.w(5, code(), idle_ms=400_000.0)
        st = r.s.status()
        self.assertTrue(st["idle"])
        self.assertIsNone(st["current"]["clause"])
        r.w(10, code(), locked=True)
        st = r.s.status()
        self.assertTrue(st["locked"])
        self.assertFalse(st["idle"])

    def test_status_after_the_source_went_quiet(self):
        r = self.rig()
        r.run(0, 5, 5, code())
        r.at(30)
        st = r.s.status()
        self.assertFalse(st["window_source"]["connected"])
        self.assertEqual(st["window_source"]["last_sample_age_s"], 25.0)
        self.assertIsNone(st["current"])

    def test_browser_source_lists_instances_with_labels_and_ages(self):
        r = self.rig()
        r.b(0, one_window([tab(1, "https://a.example/", "A", active=True)]), 1, instance="inst-a", label="Work")
        r.at(10)
        bs = r.s.status()["browser_source"]
        self.assertTrue(bs["connected"])
        self.assertEqual(bs["instances"], [{"instance": "inst-a", "label": "Work", "age_s": 10.0}])
        self.assertEqual(bs["last_sample_age_s"], 10.0)

    def test_mic_and_camera_follow_fresh_signals_and_go_stale(self):
        r = self.rig()
        r.sig(0, mic=True, camera=True, speaker=False)
        r.at(5)
        st = r.s.status()
        self.assertEqual(st["mic"], {"active": True, "apps": ["Google Chrome input"]})
        self.assertEqual(st["camera"], {"active": True, "apps": ["Google Chrome"]})
        r.at(30)  # the poller died: older than 20 s counts as no evidence
        st = r.s.status()
        self.assertEqual(st["mic"], {"active": False, "apps": []})

    def test_status_never_contains_window_titles(self):
        r = self.rig()
        r.run(0, 10, 5, code(SECRET + " - Visual Studio Code"))
        self.assertNotIn(SECRET, repr(r.s.status()))

    def test_status_is_json_serialisable(self):
        import json
        r = self.rig()
        r.run(0, 10, 5, code())
        r.b(5, one_window([tab(1, "https://a.example/", "A", active=True)]), 1)
        r.sig(5, mic=True, speaker=True)
        json.dumps(r.s.status())


# ----------------------------------------------------------------------------------------- 11. thread safety


class ThreadSafetyTest(RigCase):
    def test_concurrent_producers_readers_and_ticks_stay_consistent(self):
        r = self.rig()
        errors: list[BaseException] = []
        start = threading.Barrier(5)
        n = 120

        def guard(fn):
            def run():
                try:
                    start.wait(5)
                    fn()
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
            return run

        def windows():
            for i in range(n):
                r.clock.now = r.t0 + i * 0.5
                r.s.on_window_sample(window_sample(r.ts(i * 0.5), code() if i % 20 < 12 else chrome("A"), [code()]))

        def browser():
            for i in range(n // 4):
                r.s.on_browser_sample(browser_sample(r.ts(i * 2.0), one_window([tab(1, "https://a.example/", "A", active=True)]), 1))

        def signals():
            for i in range(n // 4):
                r.s.on_signals(signals_snapshot(r.ts(i * 2.0), mic=i % 2 == 0, speaker=i % 2 == 0))

        def readers():
            for _ in range(n):
                r.s.status()
                r.s.tick()
                r.s.paused_until()

        threads = [threading.Thread(target=guard(f)) for f in (windows, browser, signals, readers, readers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        self.assertEqual(r.s.stats["errors"], 0)
        segs = r.rows("segments")
        self.assertTrue(segs)
        for a, b in zip(segs, segs[1:]):
            self.assertLessEqual(a["end_ts"], b["start_ts"] + 1e-6)  # the timeline stays exclusive
        for s in segs:
            self.assertGreaterEqual(s["end_ts"], s["start_ts"])

    def test_close_while_other_threads_call_in_is_safe(self):
        r = self.rig()
        errors: list[BaseException] = []

        def feed():
            try:
                for i in range(200):
                    r.s.on_window_sample(window_sample(r.ts(i * 0.1), code()))
                    r.s.status()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        th = threading.Thread(target=feed)
        th.start()
        time.sleep(0.02)
        r.s.close()
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertEqual(errors, [])


# ----------------------------------------------------------------------------- errors, privacy of logs, strictness


class ErrorHandlingTest(RigCase):
    def test_a_database_failure_is_swallowed_counted_and_never_logs_text(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        real = r.s._store.advance

        def boom(*a, **k):
            raise sqlite3.OperationalError(f"disk I/O error {SECRET}")

        r.s._store.advance = boom
        with self.assertLogs("kiply.sessionizer", level="WARNING") as cm:
            r.w(15, code(SECRET + " - Visual Studio Code"))
        self.assertEqual(r.s.stats["errors"], 1)
        self.assertNotIn(SECRET, "\n".join(cm.output))
        self.assertIn("OperationalError", "\n".join(cm.output))
        r.s._store.advance = real
        # the failed event was rolled back; the next sample resumes from what the DB holds
        r.w(20, code())
        self.assertEqual(r.segs(), [(0.0, 20.0, "active", VSCODE)])

    def test_strict_mode_reraises(self):
        r = self.rig(strict=True)
        r.w(0, code())
        r.s._conn.close()
        with self.assertLogs("kiply.sessionizer", level="WARNING"):
            with self.assertRaises(Exception):
                r.w(5, code())

    def test_non_strict_mode_survives_a_closed_connection(self):
        r = self.rig()
        r.w(0, code())
        r.s._conn.close()
        with self.assertLogs("kiply.sessionizer", level="WARNING"):
            r.w(5, code())
            r.b(6, one_window([tab(1, "https://a.example/", "A", active=True)]), 1)
            r.sig(6, mic=True)
        self.assertEqual(r.s.stats["errors"], 3)

    def test_nothing_is_logged_at_info_or_above_during_normal_operation(self):
        r = self.rig()
        with self.assertNoLogs("kiply.sessionizer", level="INFO"):
            r.run(0, 20, 5, code(SECRET + " - Visual Studio Code"), windows=[vault()])
            r.b(5, one_window([tab(1, "https://secret.example/", SECRET, active=True)]), 1)
            r.sig(5, mic=True, speaker=True)
            r.tick(30)
            r.s.status()

    def test_raising_enrich_functions_degrade_per_function(self):
        class Bad:
            @staticmethod
            def classify(*a):
                raise ValueError(SECRET)

            @staticmethod
            def classify_tab(*a):
                raise ValueError(SECRET)

            @staticmethod
            def meeting_hint(*a):
                raise ValueError(SECRET)

            @staticmethod
            def title_key(*a):
                raise ValueError(SECRET)

            @staticmethod
            def context_clause(*a):
                raise ValueError(SECRET)

            @staticmethod
            def idle_activity():
                raise ValueError(SECRET)

        r = self.rig(enrich=Bad)
        with self.assertLogs("kiply.sessionizer", level="WARNING") as cm:
            r.run(0, 10, 5, code(), windows=[code()])
            r.b(2, one_window([tab(1, "https://a.example/", "A", active=True)]), 1)
            r.w(15, code(), idle_ms=400_000.0)
            r.s.status()
        self.assertEqual(r.s.stats["errors"], 0)
        self.assertNotIn(SECRET, "\n".join(cm.output))
        self.assertEqual(r.rows("segments")[-1]["kind"], "idle")

    def test_numbers_that_are_not_finite_do_not_crash(self):
        r = self.rig()
        r.s.on_window_sample({"ts": r.ts(0), "idle_ms": float("nan"), "focus": code(), "windows": None})
        r.s.on_window_sample({"ts": r.ts(1), "idle_ms": float("inf"), "focus": code(), "windows": None})
        r.s.on_window_sample({"ts": r.ts(2), "idle_ms": -5, "focus": code(), "windows": None})
        self.assertEqual(r.s.stats["errors"], 0)
        self.assertEqual(r.segs(), [(0.0, 2.0, "active", VSCODE)])


# --------------------------------------------------------------------------------------------------- plumbing


class PlumbingTest(RigCase):
    def test_flush_makes_a_plain_copy_of_the_database_file_current(self):
        import shutil
        r = self.rig()
        r.run(0, 10, 5, code())
        r.s.flush()
        copy_dir = tempfile.TemporaryDirectory()
        self.addCleanup(copy_dir.cleanup)
        dest = Path(copy_dir.name) / "copy.db"
        shutil.copy(r.path, dest)  # the main file only, without the -wal sidecar
        conn = sqlite3.connect(dest)
        try:
            rows = conn.execute("SELECT start_ts, end_ts FROM segments").fetchall()
        finally:
            conn.close()
        self.assertEqual([(r.rel(a), r.rel(b)) for a, b in rows], [(0.0, 10.0)])

    def test_flush_after_close_is_a_no_op(self):
        r = self.rig()
        r.s.close()
        r.s.flush()

    def test_context_manager_closes_the_connection(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with Sessionizer(Path(tmp.name) / "t.db", cfg_loader=lambda: config.DEFAULTS, clock=FakeClock(1e9),
                         enrich=FallbackEnrich) as s:
            s.on_window_sample(window_sample(1e9, code()))
        s.on_window_sample(window_sample(1e9 + 5, code()))  # closed: ignored, no exception
        with self.assertRaises(sqlite3.ProgrammingError):
            s._conn.execute("SELECT 1")

    def test_in_memory_database(self):
        s = Sessionizer(":memory:", cfg_loader=lambda: config.DEFAULTS, clock=FakeClock(1e9), enrich=FallbackEnrich)
        self.addCleanup(s.close)
        s.on_window_sample(window_sample(1e9, code()))
        s.on_window_sample(window_sample(1e9 + 5, code()))
        self.assertEqual(s._conn.execute("SELECT COUNT(*), MAX(end_ts) FROM segments").fetchone()[:], (1, 1e9 + 5))

    def test_defaults_use_the_configured_data_directory_and_the_cached_config(self):
        from unittest import mock
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"KIPLY_CONFIG_DIR": str(Path(tmp.name) / "cfg"), "KIPLY_DATA_DIR": str(Path(tmp.name) / "data")}

        def reset():
            config._tokens.clear()
            config._cache.update(key=None, cfg=None, warned=None)

        self.addCleanup(reset)
        with mock.patch.dict(os.environ, env):
            for var in ("KIPLY_PORT", "KIPLY_OP_API_KEY", "KIPLY_ALLOW_INSECURE_OP"):
                os.environ.pop(var, None)
            reset()
            s = Sessionizer(clock=FakeClock(1e9), enrich=FallbackEnrich)
            self.addCleanup(s.close)
            s.on_window_sample(window_sample(1e9, code()))
            self.assertTrue((Path(tmp.name) / "data" / "kiply.db").exists())
            self.assertEqual(os.stat(Path(tmp.name) / "data" / "kiply.db").st_mode & 0o777, 0o600)
            self.assertEqual(s._conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0], 1)

    def test_a_changed_configuration_takes_effect_on_the_next_sample(self):
        r = self.rig()
        r.w(0, code(), idle_ms=0)
        for t in range(10, 101, 10):  # the last input was at t=30; heartbeats stay within the sampling gap
            r.w(t, code(), idle_ms=max(0, t - 30) * 1000.0)
        self.assertEqual([x[2] for x in r.segs()], ["active"])  # 70 s is below the default 300 s threshold
        r.cfg = config.deep_merge(config.DEFAULTS, {"tracking": {"idle_threshold_s": 60}})
        r.w(105, code(), idle_ms=75_000.0)
        self.assertEqual([(x[0], x[1], x[2]) for x in r.segs()], [(0.0, 30.0, "active"), (30.0, 105.0, "idle")])

    def test_the_database_is_created_private_and_in_wal_mode(self):
        r = self.rig()
        r.w(0, code())
        self.assertEqual(os.stat(r.path).st_mode & 0o777, 0o600)
        self.assertEqual(r.s._conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(r.s._conn.execute("PRAGMA secure_delete").fetchone()[0], 1)
        self.assertEqual(r.s._conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_every_event_is_committed_before_the_call_returns(self):
        r = self.rig()
        r.w(0, code())
        other = sqlite3.connect(r.path)  # a second connection sees it at once: nothing is buffered in memory
        try:
            self.assertEqual(other.execute("SELECT COUNT(*) FROM segments").fetchone()[0], 1)
            self.assertFalse(r.s._conn.in_transaction)
        finally:
            other.close()

    def test_the_writer_never_holds_a_lock_a_reader_process_would_wait_for(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        reader = sqlite3.connect(r.path, timeout=0.2)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM segments").fetchone()  # an open read transaction (WAL)
            r.w(15, code())  # the sessionizer keeps writing
            self.assertEqual(r.segs()[-1][1], 15.0)
        finally:
            reader.execute("ROLLBACK")
            reader.close()


# ---------------------------------------------------------------------------------- out-of-order and journal


class OutOfOrderTest(RigCase):
    def _final(self, r: Rig) -> dict:
        out = {}
        for table in ("segments", "window_spans", "tab_spans", "meetings"):
            rows = r.rows(table, "start_ts, end_ts, ctx_key, id")
            for row in rows:
                row.pop("id", None)
            out[table] = rows
        return out

    def test_a_late_window_sample_is_placed_in_order(self):
        events = [(0, code()), (5, code()), (10, chrome("x")), (15, chrome("x")), (20, code())]
        ordered = self.rig()
        for t, f in events:
            ordered.w(t, f)
        late = self.rig()
        for t, f in events[:2] + events[3:]:
            late.w(t, f)
        late.w(10, events[2][1], at=21)
        self.assertEqual(late.segs(), ordered.segs())
        self.assertEqual(late.s.stats["reordered"], 1)

    def test_a_late_sample_that_fills_a_gap_removes_the_gap(self):
        r = self.rig()
        r.w(0, code())
        r.w(30, code())  # the sample at 15 is missing: a gap on both sides
        self.assertEqual(len(r.segs()), 2)
        r.w(15, code(), at=31)
        self.assertEqual(r.segs(), [(0.0, 30.0, "active", VSCODE)])

    def test_late_sample_older_than_the_journal_is_dropped_and_counted(self):
        r = self.rig(journal_depth=4)
        for i in range(10):
            r.w(i * 5.0, code())
        before = r.rows("segments")
        r.w(2, chrome("old"), at=60)
        self.assertEqual(r.s.stats["late_dropped"], 1)
        self.assertEqual(r.rows("segments"), before)

    def test_horizon_limits_how_far_back_a_late_sample_can_reach(self):
        r = self.rig()
        for i in range(21):
            r.w(i * 10.0, code())
        r.w(5, chrome("old"), at=201)
        self.assertEqual(r.s.stats["late_dropped"], 1)
        r.w(195, code(), at=202)
        self.assertEqual(r.s.stats["late_dropped"], 1)
        self.assertEqual(r.s.stats["reordered"], 1)

    def test_tick_that_changed_state_cannot_be_rewound(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        r.tick(40)  # forgets the window source: not an event, so the journal is reset
        r.w(7, code(), at=41)
        self.assertEqual(r.s.stats["late_dropped"], 1)

    def test_shuffled_delivery_gives_the_same_database_as_ordered_delivery(self):
        import day_simulator as ds
        day = "2026-12-02"
        events = [e for e in ds.build_events(day) if e.kind != "tick"]
        windows = [(ds._at(day, 8, 25), ds._at(day, 8, 52)), (ds._at(day, 10, 28), ds._at(day, 10, 40))]
        picked = [e for e in events if any(lo <= e.ts < hi for lo, hi in windows)]
        self.assertGreater(len(picked), 800)
        kinds = {e.kind for e in picked}
        self.assertEqual(kinds, {"w", "b", "s"})

        def deliver(sequence, tag):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            rig = Rig(tmp.name, day=day)
            self.addCleanup(rig.close)
            newest = 0.0
            for ev in sequence:
                newest = max(newest, ev.ts)
                rig.clock.now = newest + 0.05
                {"w": rig.s.on_window_sample, "b": rig.s.on_browser_sample, "s": rig.s.on_signals}[ev.kind](ev.payload)
            return rig

        ordered = deliver(picked, "ordered")
        shuffled_events = []
        rnd = random.Random(20261202)
        for lo, hi in windows:  # only ever reorder events that are close in time, as a collector's queue would
            part = [e for e in picked if lo <= e.ts < hi]
            for i in range(0, len(part), 6):
                group = part[i:i + 6]
                rnd.shuffle(group)
                shuffled_events += group
        shuffled = deliver(shuffled_events, "shuffled")
        self.assertGreater(shuffled.s.stats["reordered"], 100)
        self.assertEqual(shuffled.s.stats["late_dropped"], 0)
        self.assertEqual(ordered.s.stats["reordered"], 0)
        a, b = self._final(ordered), self._final(shuffled)
        for table in a:
            self.assertEqual(a[table], b[table], table)
        self.assertGreater(len(a["meetings"]), 0)

    def test_every_permutation_of_a_small_stream_gives_the_ordered_result(self):
        import itertools
        base = [("w", 0, code()), ("w", 5, chrome("PR One")), ("b", 5.5, None), ("w", 10, chrome("Docs")),
                ("b", 10.5, "docs")]
        tabs_pr = one_window([tab(1, "https://github.com/o/r/pull/1", "PR One", active=True),
                              tab(2, "https://docs.python.org/3/", "Docs", index=1)])
        tabs_docs = one_window([tab(1, "https://github.com/o/r/pull/1", "PR One", index=0),
                                tab(2, "https://docs.python.org/3/", "Docs", active=True, index=1)])

        def send(r: Rig, ev):
            kind, t, payload = ev
            if kind == "w":
                r.w(t, payload, at=10.5)
            else:
                r.b(t, tabs_docs if payload == "docs" else tabs_pr, 1, at=10.5)

        ref = self.rig()
        for ev in base:
            send(ref, ev)
        expected = self._final(ref)
        for perm in itertools.permutations(base):
            r = self.rig()
            for ev in perm:
                send(r, ev)
            self.assertEqual(self._final(r), expected, [(e[0], e[1]) for e in perm])


def plain(obj):
    """A comparable, fully materialised view of nested state (objects become dicts)."""
    if isinstance(obj, dict):
        return {k: plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [plain(v) for v in obj]
    if hasattr(obj, "__dict__") and not isinstance(obj, type):
        return {k: plain(v) for k, v in vars(obj).items()}
    return obj


class SnapshotTest(RigCase):
    """``_State.clone`` replaced ``copy.deepcopy`` for speed: pin it against deepcopy so that a new field, or a new
    in-place mutation, cannot make a late-sample rollback restore a corrupted state."""

    def busy(self) -> Rig:
        r = self.rig()
        tw = window(302, "Daily stand-up meeting | Microsoft Teams", "crx_ompifgpmddkgmclendfeacglnodjjndh", None, 5100)
        tabs = one_window([tab(1, "https://github.com/o/r/pull/1", "PR One", active=True),
                           tab(2, "https://docs.python.org/3/", "Docs", index=1)])
        for i in range(0, 40, 5):
            r.w(i, code(), [code(), chrome("PR One"), tw])
            r.b(i + 1, tabs, 1)
            r.sig(i + 2, mic=True, speaker=True)
        r.w(41, code("b.c - atlas - atlas - Visual Studio Code"), [code("b.c - atlas - atlas - Visual Studio Code"), tw])
        return r

    def test_clone_equals_deepcopy_and_survives_later_in_place_changes(self):
        r = self.busy()
        st = r.s._st
        self.assertIsNotNone(st.cur)
        self.assertTrue(st.wspans and st.tspans and st.browser)
        self.assertIsNotNone(st.cand)  # a pending title change
        self.assertIsNotNone(st.mt.cur)
        cloned, deep = st.clone(), copy.deepcopy(st)
        self.assertEqual(plain(cloned), plain(deep))
        for i in range(42, 120, 3):  # keep running: every in-place mutation hits the live state only
            r.w(i, code("c.c - atlas - atlas - Visual Studio Code" if i % 2 else CODE_TITLE), [code(), chrome("PR One")])
            r.sig(i + 1, mic=False, speaker=False)
        self.assertNotEqual(plain(r.s._st), plain(deep))
        self.assertEqual(plain(cloned), plain(deep))

    def test_clone_shares_nothing_mutable_except_the_declared_immutables(self):
        r = self.busy()
        st = r.s._st
        cloned = st.clone()
        for name, value in vars(st).items():
            if isinstance(value, (dict, list, set)) and name not in sz._State._SHARED:
                self.assertIsNot(getattr(cloned, name), value, name)
        for name in sz._State._SHARED:
            self.assertTrue(hasattr(st, name), name)
        for name in ("wspans", "tspans"):
            for ident, sp in getattr(st, name).items():
                self.assertIsNot(getattr(cloned, name)[ident]["row"], sp["row"])
        self.assertIsNot(cloned.cur, st.cur)
        self.assertIsNot(cloned.mt.cur, st.mt.cur)
        self.assertIsNot(cloned.mt.names, st.mt.names)
        self.assertIsNot(cloned.mt, st.mt)

    def test_a_fresh_state_clones(self):
        self.assertEqual(plain(sz._State().clone()), plain(copy.deepcopy(sz._State())))


# ------------------------------------------------------------------------------------------------------- fuzzing


class FuzzTest(RigCase):
    """Seeded random event streams: nothing may crash, the stored timeline must stay valid, and delivering the same
    events in a locally shuffled order must give the same database as delivering them in order."""

    TABS = [("https://github.com/o/r/pull/1", "PR One"), ("https://docs.python.org/3/", "Docs"),
            ("https://mail.example/inbox?token=1", "Inbox"), ("https://meet.google.com/abc-defg-hij", "Meet")]
    WINDOWS = ["code", "code2", "pr", "docs", "unreported", "term", "notes1", "notes2", "teams", "weekly", "vault", "none"]

    def win(self, name: str, rnd: random.Random) -> dict | None:
        return {"code": code(), "code2": code("b.c - atlas - atlas - Visual Studio Code"),
                "pr": chrome("PR One"), "docs": chrome("Docs"), "unreported": chrome("Not reported anywhere"),
                "term": terminal("robin@localhost: /home/robin/projects/atlas"), "notes1": notes("one"), "notes2": notes("two"),
                "teams": window(302, "Daily stand-up meeting | Microsoft Teams", "crx_ompifgpmddkgmclendfeacglnodjjndh", None, 5100),
                "weekly": window(303, "Weekly review | Microsoft Teams", "crx_ompifgpmddkgmclendfeacglnodjjndh", None, 5100),
                "vault": vault(), "none": None}[name]

    def events(self, seed: int, n: int = 260, *, with_control: bool = True) -> list[tuple]:
        """(kind, ts, payload-args). ts is relative; every kind except 'tick'/'pause'/'restart' carries its own ts."""
        rnd = random.Random(seed)
        out, t = [], 0.0
        for _ in range(n):
            t += rnd.choice([0.5, 1, 1, 2, 3, 5, 5, 5, 8, 12, 19, 25])
            roll = rnd.random()
            if roll < 0.55:
                focus = self.win(rnd.choice(self.WINDOWS), rnd)
                wins = None if rnd.random() < 0.6 else [w for w in (self.win(x, rnd) for x in rnd.sample(self.WINDOWS, 4)) if w]
                reason = rnd.choice(["heartbeat"] * 20 + ["focus", "title", "windows", "startup", "shutdown"])
                out.append(("w", t, dict(focus=focus, windows=wins, reason=reason, locked=rnd.random() < 0.06,
                                         idle_ms=rnd.choice([0, 500, 2000, 90_000, 400_000, None]))))
            elif roll < 0.8:
                insts = ["inst-a", "inst-b"] if rnd.random() < 0.3 else ["inst-a"]
                inst = rnd.choice(insts)
                act = rnd.randrange(len(self.TABS))
                tabs = [tab(i + 1, u, ttl, active=i == act, audible=rnd.random() < 0.1, index=i) for i, (u, ttl) in enumerate(self.TABS)]
                if rnd.random() < 0.3:
                    tabs = tabs[: rnd.randint(1, len(tabs))] or tabs
                out.append(("b", t, dict(windows=[browser_window(1, tabs, focused=True, incognito=rnd.random() < 0.05)],
                                         focused=rnd.choice([1, 1, 1, None]), instance=inst)))
            elif roll < 0.95:
                mode = rnd.random()
                if mode < 0.1:
                    out.append(("s", t, dict(unknown=True)))
                else:
                    out.append(("s", t, dict(mic=rnd.random() < 0.6, speaker=rnd.random() < 0.6, camera=rnd.random() < 0.2)))
            elif with_control:
                out.append((rnd.choice(["tick", "tick", "tick", "pause", "restart"]), t, {}))
        return out

    def deliver(self, r: Rig, events: list[tuple]) -> None:
        newest = 0.0
        for kind, t, kw in events:
            newest = max(newest, t)
            if kind == "w":
                r.w(t, kw["focus"], kw["windows"], at=newest, reason=kw["reason"], locked=kw["locked"], idle_ms=kw["idle_ms"])
            elif kind == "b":
                r.b(t, kw["windows"], kw["focused"], at=newest, instance=kw["instance"])
            elif kind == "s":
                r.sig(t, at=newest, **kw)
            elif kind == "tick":
                r.tick(newest + 1)
            elif kind == "pause":
                r.at(newest)
                r.s.pause(r.ts(newest + 30))
            elif kind == "restart":
                r.restart()
            if kind in ("w", "b", "s", "tick"):
                json_ok = r.s.status()
                self.assertIn("window_source", json_ok)

    def check_db(self, r: Rig) -> None:
        segs = r.rows("segments")
        for a, b in zip(segs, segs[1:]):
            self.assertLessEqual(a["end_ts"], b["start_ts"] + 1e-6, (a, b))
        for x in segs:
            self.assertGreaterEqual(x["end_ts"], x["start_ts"])
            self.assertEqual(x["day"], timeutil.local_day(x["start_ts"]))
            self.assertLessEqual(x["end_ts"], timeutil.day_bounds(x["day"])[1] + 1e-6)
            if x["kind"] != "active":
                self.assertIsNone(x["title"])
            if x["app"] == "private":
                self.assertIsNone(x["title"])
                self.assertNotIn(SECRET, " ".join(str(v) for v in x.values()))
        for table in ("window_spans", "tab_spans"):
            for x in r.rows(table):
                self.assertGreaterEqual(x["end_ts"], x["start_ts"], table)
                self.assertNotIn("token=", " ".join(str(v) for v in x.values()), table)
                self.assertNotIn(SECRET, " ".join(str(v) for v in x.values()), table)
        meetings = r.rows("meetings")
        self.assertLessEqual(sum(1 for m in meetings if m["closed"] == 0), 1)
        for a, b in zip(meetings, meetings[1:]):
            self.assertLessEqual(a["end_ts"], b["start_ts"] + 1e-6, (a, b))
        for m in meetings:
            self.assertGreaterEqual(m["end_ts"], m["start_ts"])

    def test_random_streams_never_crash_and_keep_the_database_valid(self):
        for seed in range(8):
            r = self.rig(cfg={"tracking": {"idle_threshold_s": 60}})
            self.deliver(r, self.events(seed))
            self.assertEqual(r.s.stats["errors"], 0, seed)
            self.check_db(r)
            self.assertGreater(len(r.rows("segments")), 3, seed)

    def test_random_streams_with_ticks_pauses_and_restarts_in_a_dst_zone(self):
        if not Path("/usr/share/zoneinfo/Europe/Madrid").exists():
            self.skipTest("no tz database")
        self.at_tz("Europe/Madrid")
        r = self.rig(day="2026-03-28", hour=23, cfg={"tracking": {"idle_threshold_s": 60}})
        self.deliver(r, self.events(99, n=400))
        self.assertEqual(r.s.stats["errors"], 0)
        self.check_db(r)

    def test_shuffled_random_streams_equal_ordered_delivery(self):
        for seed in range(6):
            events = self.events(seed, n=220, with_control=False)
            cfg = {"tracking": {"idle_threshold_s": 60}}
            ordered = self.rig(cfg=cfg)
            self.deliver(ordered, events)
            shuffled_events = []
            rnd = random.Random(seed * 7 + 1)
            for i in range(0, len(events), 4):
                group = events[i:i + 4]
                if group and group[-1][1] - group[0][1] > 60:  # keep reorderings inside the journal's reach
                    shuffled_events += group
                    continue
                rnd.shuffle(group)
                shuffled_events += group
            shuffled = self.rig(cfg=cfg)
            self.deliver(shuffled, shuffled_events)
            self.assertEqual(shuffled.s.stats["errors"], 0, seed)
            self.assertEqual(shuffled.s.stats["late_dropped"], 0, seed)
            for table in ("segments", "window_spans", "tab_spans", "meetings"):
                a = [{k: v for k, v in x.items() if k != "id"} for x in ordered.rows(table, "start_ts, end_ts, ctx_key, id")]
                b = [{k: v for k, v in x.items() if k != "id"} for x in shuffled.rows(table, "start_ts, end_ts, ctx_key, id")]
                self.assertEqual(a, b, (seed, table))


# ------------------------------------------------------------------ real enrich (skipped when the package is absent)


try:
    import kiply.enrich as real_enrich  # noqa: E402
except Exception:  # noqa: BLE001
    real_enrich = None


@unittest.skipIf(real_enrich is None, "kiply.enrich is not available")
class RealEnrichTest(RigCase):
    def setUp(self) -> None:
        real_enrich.reset_caches()

    def test_the_real_enrich_exposes_everything_the_sessionizer_uses(self):
        for name in sz._Enrich.NAMES:
            self.assertTrue(callable(getattr(real_enrich, name, None)), name)
        e = sz.resolve_enrich(None)
        self.assertIs(e.classify, real_enrich.classify)
        self.assertIs(e.idle_activity, real_enrich.idle_activity)

    def test_vscode_chrome_terminal_idle_and_locked_rows(self):
        r = self.rig(enrich=None, cfg={"tracking": {"idle_threshold_s": 3}})
        r.run(0, 10, 5, code())
        r.b(10, one_window([tab(1, "https://github.com/o/r/pull/1", "PR One", active=True)]), 1)
        r.run(11, 21, 5, chrome("PR One"))
        r.run(26, 36, 5, terminal("robin@localhost: /tmp"))
        r.w(41, code(), idle_ms=5_000.0)  # last input at 36
        r.w(46, code(), locked=True)
        segs = r.segs()
        self.assertEqual([s[2] for s in segs], ["active", "active", "active", "idle", "locked"])
        self.assertTrue(segs[0][3].startswith("vscode|"))
        self.assertEqual(segs[1][3], "chrome|domain=github.com")
        self.assertTrue(segs[2][3].startswith("terminal|"))
        self.assertEqual(segs[3][3:], ("idle",))
        self.assertEqual(segs[4][3:], ("locked",))

    def test_the_lagging_report_is_resolved_with_the_real_classifier(self):
        r = self.rig(enrich=None)
        tabs1 = one_window([tab(1, "https://github.com/o/r/pull/1", "PR One", active=True),
                            tab(2, "https://docs.python.org/3/", "Python Docs", index=1)])
        tabs2 = one_window([tab(1, "https://github.com/o/r/pull/1", "PR One", index=0),
                            tab(2, "https://docs.python.org/3/", "Python Docs", active=True, index=1)])
        r.b(0, tabs1, 1)
        r.run(0.1, 20.1, 5, chrome("PR One"))
        r.w(21, chrome("Python Docs"))
        r.b(22, tabs2, 1)
        r.run(26, 36, 5, chrome("Python Docs"))
        ctxs = [s[3] for s in r.segs()]
        self.assertEqual(ctxs, ["chrome|domain=github.com", "chrome|domain=docs.python.org"])

    # -- Teams / Outlook PWA windows: the desktop titles them with the app's name, so the page comes from the browser's app window

    TEAMS_PWA = "chrome-ompifgpmddkgmclendfeacglnodjjndh-Default"
    OUTLOOK_PWA = "chrome-faolnafnngnfdaknnbpnkhgohbobgegn-Default"

    def pwa_window(self, wid: int, title: str, wm: str) -> dict:
        return window(wid, title, wm, wm, 7000 + wid)

    def test_a_teams_pwa_window_is_joined_to_its_chat_through_the_browser_app_window(self):
        r = self.rig(enrich=None)
        teams = self.pwa_window(301, "Microsoft Teams (PWA)", self.TEAMS_PWA)
        pages = [browser_window(1, [tab(1, "https://www.example.org/", "Example", active=True)], wtype="normal"),
                 browser_window(2, [tab(2, "https://teams.microsoft.com/v2/", "Chat | Daniel K | Microsoft Teams", active=True)],
                                focused=True, wtype="app")]
        r.b(0, pages, 2)
        r.run(0.1, 20.1, 5, teams, windows=[teams])
        self.assertEqual([s[3] for s in r.segs()], ["teams|chat=Daniel K"])
        self.assertEqual([row["ctx_key"] for row in r.rows("window_spans")], ["teams|chat=Daniel K"], "the open window too")

    def test_a_call_in_the_teams_pwa_is_named_after_the_meeting_not_after_the_app_or_the_page(self):
        """Chrome titles the window ``Microsoft Teams (PWA) - <page>``: the app name never belongs to the meeting's name, and a
        section or chat page names no meeting at all."""
        for page, expected in (("Weekly sync | Microsoft Teams", "Weekly sync"),
                               ("Calendar | Microsoft Teams", "Call"),
                               ("(2) Calendar | Microsoft Teams", "Call"),
                               ("Chat | Daniel K | Microsoft Teams", "Call")):
            with self.subTest(page=page):
                r = self.rig(enrich=None)
                teams = self.pwa_window(301, "Microsoft Teams (PWA) - " + page, self.TEAMS_PWA)
                for t in range(0, 121, 10):
                    r.w(t, teams, [teams])
                    r.sig(t, mic=True, speaker=True, mic_binary="zoom", speaker_binary="zoom")
                self.assertEqual([m["title"] for m in r.meetings()], [expected])

    def teams_page(self, call, url="https://teams.cloud.microsoft/v2/", title="Calendar | Microsoft Teams"):
        """The Teams PWA's browser window while the user is in a call: the page keeps the title of the section it was in."""
        t = tab(2, url, title, active=True)
        if call is not None:
            t["call"] = call
        return [browser_window(2, [t], focused=True, wtype="app")]

    def teams_session(self, pages, cfg=None, title="Calendar | Microsoft Teams", audio=False):
        """``pages``: (from, to, call[, page title]) stretches; a browser report every 10 s, the window sampled just after it, and
        (with ``audio``) the microphone, camera and speaker of Chrome busy the whole time."""
        r = self.rig(enrich=None, cfg=cfg)
        teams = self.pwa_window(301, "Microsoft Teams (PWA)", self.TEAMS_PWA)
        for start, stop, call, *page_title in pages:
            for t in range(start, stop + 1, 10):
                if audio:
                    r.sig(t, mic=True, speaker=True, camera=True)
                r.b(t, self.teams_page(call, title=page_title[0] if page_title else title), 2)
                r.w(t + 0.1, teams, [teams])
        return r

    def test_a_teams_page_that_reports_a_call_is_a_meeting_named_after_the_page_with_no_audio_at_all(self):
        """The window keeps the title of the section the user was in, the microphone may be off: the page's own report is enough."""
        r = self.teams_session([(0, 120, {"name": "test"})])
        self.assertEqual([(m["app"], m["title"], m["label"]) for m in r.meetings()], [("teams", "test", "Meeting \u00b7 test")])

    def test_a_reported_call_without_a_name_is_a_call(self):
        r = self.teams_session([(0, 120, {"name": None})])
        self.assertEqual([m["title"] for m in r.meetings()], ["Call"])

    def test_a_call_whose_chat_was_never_open_is_named_by_the_title_the_page_has_while_the_meeting_is_on(self):
        """What the real page does (December 2026): the title is ``Calendar | <meeting> | Microsoft Teams`` all through the meeting."""
        r = self.teams_session([(0, 120, {"name": None})], title="(1) Calendar | test | Microsoft Teams")
        self.assertEqual([m["title"] for m in r.meetings()], ["test"])
        r = self.teams_session([(0, 120, {"name": "From the chat"})], title="(1) Calendar | test | Microsoft Teams")
        self.assertEqual([m["title"] for m in r.meetings()], ["From the chat"])

    def test_the_title_alone_is_no_proof_of_a_meeting(self):
        """No report of a call and no audio: the title only names a meeting that something else proves."""
        self.assertEqual(self.teams_session([(0, 120, None)], title="Calendar | test | Microsoft Teams").meetings(), [])

    def test_two_meetings_joined_one_after_the_other_are_two_meetings_even_with_the_microphone_on_all_along(self):
        """Back-to-back meetings ("Morning daily", then "Budget review", then "Planning sync") must not become one long
        meeting just because the microphone, the camera and the speaker never stop. The page reports each call with its own
        key."""
        r = self.teams_session([(0, 300, {"name": None, "key": "p1:1"}, "Calendar | Morning daily | Microsoft Teams"),
                                (310, 600, {"name": None, "key": "p1:2"}, "Calendar | Budget review | Microsoft Teams")], audio=True)
        got = [(m["title"], m["start"], m["end"], m["closed"]) for m in r.meetings()]
        self.assertEqual([g[0] for g in got], ["Morning daily", "Budget review"])
        self.assertLessEqual(got[0][2], 310.0, "the first ends when the page reports the next call (audio in between still counts for it)")
        self.assertGreaterEqual(got[1][1], 309.9, "the second starts with its own call")
        self.assertEqual(got[0][3], 1)

    def test_one_call_is_one_meeting_whatever_the_page_shows_during_it(self):
        r = self.teams_session([(0, 100, {"name": None, "key": "p1:1"}, "Calendar | Morning daily | Microsoft Teams"),
                                (110, 300, {"name": None, "key": "p1:1"}, "Chat | Somebody Else | Microsoft Teams")], audio=True)
        self.assertEqual([m["title"] for m in r.meetings()], ["Morning daily"])

    SPRINT_PAGE = "Calendar | Sprint review | Microsoft Teams"

    def background_call(self, keys, *, stop=1800, end=2100, speaker_off=(), focus_teams=(), cal=None):
        """The shape of a real call that was stored as ten rows (December 2026): the Teams PWA in its own app window, Chrome
        holding the microphone and the camera, the user sharing the screen and working in VS Code for most of it. ``keys``
        are ``(from, call key or None)`` steps of what the page reports; ``speaker_off`` and ``focus_teams`` are ``(from, to)``
        stretches. A browser report, a signals snapshot and a window sample every 5 s; the call ends at ``stop``."""
        r = self.rig(enrich=None, **({"calendar": cal} if cal else {}))
        teams = self.pwa_window(301, "Microsoft Teams (PWA) - " + self.SPRINT_PAGE, self.TEAMS_PWA)

        def inside(t, stretches):
            return any(a <= t < b for a, b in stretches)

        for t in range(0, end + 1, 5):
            in_call = t <= stop
            key = next((k for start, k in reversed(keys) if t >= start), None) if in_call else None
            speaker = in_call and not inside(t, speaker_off)
            focused = inside(t, focus_teams)
            page = tab(2, "https://teams.cloud.microsoft/v2/", self.SPRINT_PAGE, active=True, audible=speaker)
            if key is not None:
                page["call"] = {"name": None, "key": key, "title": self.SPRINT_PAGE}
            r.b(t, [browser_window(2, [page], focused=focused, wtype="app")], 2 if focused else None)
            r.sig(t + 0.1, mic=in_call, camera=in_call, speaker=speaker)
            r.w(t + 0.2, teams if focused else code(), [code(), teams])
        return r

    def test_a_teams_call_kept_in_the_background_is_one_meeting_however_the_page_reports_it(self):
        """Going back to the call (focus, the meeting stage) makes Teams re-render its call controls: the page stops reporting the
        call for a few seconds and then reports it under a new key. A quiet stretch silences the speaker, and for a minute the
        page reports no call at all while the call goes on (the microphone and the camera are still Chrome's). One meeting,
        which ends with the call."""
        r = self.background_call([(0, "pg1:1"), (600, None), (615, "pg1:2"), (1200, None), (1260, "pg1:3")],
                                 speaker_off=[(400, 520), (1200, 1260)], focus_teams=[(0, 300), (600, 700), (1500, 1510)])
        got = [(m["title"], m["start"], m["end"], m["closed"]) for m in r.meetings()]
        self.assertEqual(len(got), 1, got)
        title, start, end, closed = got[0]
        self.assertEqual((title, start, closed), ("Sprint review", 0.0, 1))
        self.assertTrue(1795 <= end <= 1806, end)
        self.assertEqual({s[3].split("|")[0] for s in r.segs()}, {"vscode", "teams"},
                         "the foreground went on as usual: VS Code, and Teams while it had the focus")

    def test_a_call_tab_in_the_background_of_a_browser_window_still_counts(self):
        """In the browser itself the call's tab is often not the active one (the user reads another tab of the same window). A
        Teams tab that reports a call counts wherever it is; a Meet tab keeps a running call going while Chrome still uses the
        microphone or the camera, and never starts one."""
        r = self.rig(enrich=None)
        other = tab(1, "https://www.example.org/", "Example", active=True)
        for t in range(0, 601, 10):
            call = tab(2, "https://teams.cloud.microsoft/v2/", self.SPRINT_PAGE, index=1)
            call["call"] = {"name": None, "key": "pg1:1", "title": self.SPRINT_PAGE}
            r.b(t, [browser_window(1, [other, call], focused=True)], 1)
            r.w(t + 0.2, chrome("Example"), [chrome("Example")])
        self.assertEqual([(m["title"], m["start"], m["end"]) for m in r.meetings()], [("Sprint review", 0.0, 600.2)])

        def meet(active):
            return [browser_window(1, [dict(other, active=not active),
                                       tab(2, "https://meet.google.com/abc-defg-hij", "Meet - abc-defg-hij", active=active, index=1)],
                                   focused=True)]

        r = self.rig(enrich=None)
        for t in range(0, 1201, 10):
            r.b(t, meet(active=t < 300), 1)
            r.sig(t + 0.1, mic=t <= 900, camera=t <= 900, speaker=t < 300)
            r.w(t + 0.2, chrome("Example"), [chrome("Example")])
        got = [(m["app"], m["start"], m["closed"]) for m in r.meetings()]
        self.assertEqual(got, [("meet", 0.1, 1)], "kept going while the tab was in the background")
        self.assertTrue(900 <= r.meetings()[0]["end"] <= 911, "... and ended with the call (the last snapshot stays fresh a while)")

        r = self.rig(enrich=None)
        for t in range(0, 1201, 10):    # a background Meet tab nobody hears while Chrome records something else
            r.b(t, meet(active=False), 1)
            r.sig(t + 0.1, mic=True, camera=True, speaker=True)
            r.w(t + 0.2, chrome("Example"), [chrome("Example")])
        self.assertEqual(r.meetings(), [])

    def test_a_1_to_1_call_is_named_after_the_chat_it_was_started_from(self):
        """A call with one person, started from the chat, is reported as "Call": it takes the name of that chat."""
        start = "Chat | Lucia Moreno | Microsoft Teams"
        r = self.teams_session([(0, 120, {"name": None, "key": "p1:1", "title": start}, "Chat | Lucia Moreno | Microsoft Teams"),
                                (130, 240, {"name": None, "key": "p1:1", "title": start}, "Chat | Pruebas de carga | Microsoft Teams")])
        self.assertEqual([m["title"] for m in r.meetings()], ["Lucia Moreno"], "the chat at the start, not the one visited later")

    def test_a_name_from_the_chat_it_started_in_gives_way_to_the_meeting_name(self):
        start = "Chat | Morning daily | Microsoft Teams"
        r = self.teams_session([(0, 60, {"name": None, "key": "p1:1", "title": start}),
                                (70, 200, {"name": "Morning daily (renamed)", "key": "p1:1", "title": start})])
        self.assertEqual([m["title"] for m in r.meetings()], ["Morning daily (renamed)"])

    def test_a_name_that_shows_up_later_names_the_running_meeting(self):
        r = self.teams_session([(0, 40, {"name": None}), (50, 120, {"name": "test"})])
        self.assertEqual([m["title"] for m in r.meetings()], ["test"], "one meeting, upgraded: not a call and then a second meeting")

    def test_the_meeting_ends_when_the_page_stops_reporting_the_call(self):
        r = self.teams_session([(0, 100, {"name": "test"}), (110, 300, None)])
        (m,) = r.meetings()
        self.assertEqual(m["title"], "test")
        self.assertEqual(m["closed"], 1)
        self.assertLessEqual(m["end"], 101, "it ends where the evidence ended, not when the grace ran out")

    def test_a_page_that_is_not_in_a_call_makes_no_meeting_and_neither_does_a_call_of_a_page_that_is_not_teams(self):
        self.assertEqual(self.teams_session([(0, 120, None)]).meetings(), [])
        r = self.rig(enrich=None)
        teams = self.pwa_window(301, "Microsoft Teams (PWA)", self.TEAMS_PWA)
        for t in range(0, 121, 10):  # the daemon looks at the host itself: a call report on another site is nothing
            r.b(t, self.teams_page({"name": "SECRET-NAME"}, url="https://www.example.org/"), 2)
            r.w(t + 0.1, teams, [teams])
        self.assertEqual(r.meetings(), [])

    def test_a_meeting_name_that_matches_a_redaction_pattern_is_not_kept(self):
        r = self.teams_session([(0, 120, {"name": "Salary review"})], cfg={"tracking": {"redact_title_globs": ["*salary*"]}})
        self.assertEqual([m["title"] for m in r.meetings()], ["Call"])
        for table in ("meetings", "segments", "window_spans", "tab_spans"):
            for row in r.rows(table):
                self.assertNotIn("Salary", " ".join(str(v) for v in row.values()))

    def test_the_title_a_call_started_with_is_never_stored_and_follows_the_redaction_patterns(self):
        start = "Chat | Salary talk with Ana | Microsoft Teams"
        r = self.teams_session([(0, 120, {"name": None, "key": "p1:1", "title": start}, "Calendar | Microsoft Teams")],
                               cfg={"tracking": {"redact_title_globs": ["*salary*"]}})
        self.assertEqual([m["title"] for m in r.meetings()], ["Call"])
        r = self.teams_session([(0, 120, {"name": None, "key": "p1:1", "title": start}, "Calendar | Microsoft Teams")])
        self.assertEqual([m["title"] for m in r.meetings()], ["Salary talk with Ana"], "named after the chat, as a chat is")
        for table in ("meetings", "segments", "window_spans", "tab_spans"):
            for row in r.rows(table):
                self.assertNotIn(start, " ".join(str(v) for v in row.values()), "%s keeps the raw title" % table)

    def test_the_pwa_join_needs_the_browser_focus_for_the_focused_window_and_the_right_app_page(self):
        r = self.rig(enrich=None)
        teams = self.pwa_window(301, "Microsoft Teams (PWA)", self.TEAMS_PWA)
        # the browser says another window has focus: the Teams window must not borrow its page
        elsewhere = [browser_window(1, [tab(1, "https://teams.microsoft.com/v2/", "Chat | Someone | Microsoft Teams", active=True)], wtype="app"),
                     browser_window(2, [tab(2, "https://www.example.org/", "Example", active=True)], focused=True)]
        r.b(0, elsewhere, 2)
        r.run(0.1, 10.1, 5, teams)
        self.assertEqual([s[3] for s in r.segs()], ["teams|section=other"])
        # an Outlook page in an app window is never the page of a Teams window
        r2 = self.rig(enrich=None)
        r2.b(0, [browser_window(2, [tab(2, "https://outlook.office.com/mail/inbox", "Inbox - me@x.org - Outlook", active=True)], focused=True, wtype="app")], 2)
        r2.run(0.1, 10.1, 5, teams)
        self.assertEqual([s[3] for s in r2.segs()], ["teams|section=other"])

    def test_an_outlook_pwa_window_is_joined_by_its_page_and_stores_only_the_section(self):
        r = self.rig(enrich=None)
        outlook = self.pwa_window(302, "Outlook (PWA)", self.OUTLOOK_PWA)
        r.b(0, [browser_window(3, [tab(3, "https://outlook.office.com/mail/inbox/id/AAMk", "RE: SECRET-SUBJECT-1 - me@x.org - Outlook", active=True)], focused=True, wtype="app")], 3)
        r.run(0.1, 10.1, 5, outlook, windows=[outlook])
        self.assertEqual([s[3] for s in r.segs()], ["outlook|section=mail"])
        for table in ("segments", "window_spans", "tab_spans"):
            for row in r.rows(table):
                self.assertNotIn("SECRET-SUBJECT", " ".join(str(v) for v in row.values()))

    def outlook_page(self, subject, to):
        t = tab(3, "https://outlook.office.com/mail/inbox/id/AAMk", "Mail - me@x.org - Outlook", active=True)
        t["mail"] = {"subject": subject, "to": to}
        return [browser_window(3, [t], focused=True, wtype="app")]

    def test_an_outlook_page_that_reports_its_message_gets_one_segment_per_message(self):
        import json
        r = self.rig(enrich=None)
        outlook = self.pwa_window(302, "Outlook (PWA)", self.OUTLOOK_PWA)
        r.b(0, self.outlook_page("First message", ["a@x.org"]), 3)
        r.run(0.1, 40.1, 5, outlook, windows=[outlook])
        r.b(41, self.outlook_page("Second message", ["b@x.org"]), 3)
        r.run(41.1, 90.1, 5, outlook, windows=[outlook])
        rows = r.rows("segments")
        self.assertEqual({row["ctx_key"] for row in rows}, {"outlook|section=mail"}, "one context, the messages are its detail nodes")
        seen = [(f.get("subject"), f.get("to")) for f in (json.loads(row["facets"]) for row in rows)]
        self.assertEqual(seen, [("First message", "a@x.org"), ("Second message", "b@x.org")])
        for row in rows:
            self.assertNotIn("me@x.org", row["facets"])
            self.assertIsNone(row["title"])
        for table in ("window_spans", "tab_spans"):  # the inventory keeps the section only
            for row in r.rows(table):
                blob = " ".join(str(v) for v in row.values())
                self.assertNotIn("First message", blob)
                self.assertNotIn("a@x.org", blob)

    def test_the_outlook_switch_off_keeps_the_message_out_of_every_table(self):
        r = self.rig(enrich=None, cfg={"tracking": {"mail_details": False}})
        outlook = self.pwa_window(302, "Outlook (PWA)", self.OUTLOOK_PWA)
        r.b(0, self.outlook_page("SECRET-SUBJECT-2", ["a@x.org"]), 3)
        r.run(0.1, 20.1, 5, outlook, windows=[outlook])
        self.assertEqual([s[3] for s in r.segs()], ["outlook|section=mail"])
        for table in ("segments", "window_spans", "tab_spans"):
            for row in r.rows(table):
                blob = " ".join(str(v) for v in row.values())
                self.assertNotIn("SECRET-SUBJECT", blob)
                self.assertNotIn("a@x.org", blob)

    def test_an_outlook_pwa_with_an_unlisted_id_is_found_by_its_launcher_name(self):
        r = self.rig(enrich=None)
        outlook = self.pwa_window(302, "Outlook (PWA)", "chrome-eoficlgicibekocmfdomjbfnjmehnhcd-Default")
        r.b(0, [browser_window(3, [tab(3, "https://outlook.office.com/calendar/view/week", "Calendar - me@x.org - Outlook", active=True)], focused=True, wtype="app")], 3)
        with mock.patch("kiply.enrich.browser.discover_pwas", return_value={"eoficlgicibekocmfdomjbfnjmehnhcd": "Outlook"}):
            r.run(0.1, 10.1, 5, outlook, windows=[outlook])
        self.assertEqual([s[3] for s in r.segs()], ["outlook|section=calendar"])

    def test_pwa_tab_match_is_none_outside_teams_and_outlook_pwas(self):
        cfg = config.defaults() if hasattr(config, "defaults") else {}
        page = {"url": "https://teams.microsoft.com/v2/", "title": "Chat | A | Microsoft Teams"}
        self.assertIsNone(real_enrich.pwa_tab_match(window(1, "x", "google-chrome", "google-chrome"), page, cfg))
        self.assertIsNone(real_enrich.pwa_tab_match(window(1, "x", "code", "code"), page, cfg))
        self.assertIsNone(real_enrich.pwa_tab_match("nope", page, cfg))
        self.assertIsNone(real_enrich.pwa_tab_match(window(1, "x", self.TEAMS_PWA, self.TEAMS_PWA), {"url": None, "title": None}, cfg))
        self.assertTrue(real_enrich.pwa_tab_match(window(1, "x", self.TEAMS_PWA, self.TEAMS_PWA), page, cfg))
        self.assertFalse(real_enrich.pwa_tab_match(window(1, "x", self.OUTLOOK_PWA, self.OUTLOOK_PWA), page, cfg))

    def test_animated_terminal_title_is_one_row_with_the_real_enrich(self):
        r = self.rig(enrich=None)
        spin = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        for i in range(90):
            r.w(float(i), terminal(f"{spin[i % len(spin)]} robin@localhost: /tmp"))
        self.assertEqual(len(r.rows("segments")), 1)

    def test_private_and_incognito_store_no_text_with_the_real_enrich(self):
        r = self.rig(enrich=None)
        r.run(0, 10, 5, vault(), windows=[vault()])
        for table in ("segments", "window_spans"):
            for row in r.rows(table):
                self.assertNotIn(SECRET, " ".join(str(v) for v in row.values()))

    def test_terminal_with_unknown_cwd_inherits_a_recent_vscode_context_for_ten_minutes(self):
        repo = tempfile.TemporaryDirectory()
        self.addCleanup(repo.cleanup)
        real = os.path.realpath(repo.name)

        def classify(window_, tab_, cfg):
            act = real_enrich.classify(window_, tab_, cfg)
            if act.app == "vscode":  # the repository on disk is a temp dir; enrich needs a path that exists
                act.facets["repo_path"] = real
                act.facets["branch"] = "main"
            return act

        r = self.rig(enrich=None, classify=classify)
        r.run(0, 10, 5, code())
        r.run(15, 700, 15, window(401, "some unparseable title", "org.gnome.Ptyxis", "org.gnome.Ptyxis", None))
        rows = r.rows("segments")
        self.assertEqual([x["ctx_key"] for x in rows], [VSCODE, f"terminal|cwd={real}", "terminal|cwd=(unknown)"])
        self.assertTrue(rows[1]["label"].endswith("(inferred)"))
        self.assertEqual(r.rel(rows[2]["start_ts"]), 615.0)  # the first sample more than 600 s after the last VS Code one


# ------------------------------------------------------------- scrub, storage and clock steps (core, round 1)


class ScrubUnderOpenRowsTest(RigCase):
    """SES-03 / PRV-003: a scrub rewrites and deletes rows the sessionizer still holds open in memory. Nothing it holds may
    be written back over the scrub (an undo, a title refresh, a midnight split), and a vanished row must not take the
    other open rows with it. Text that is STILL on screen is live data and is recorded again; that is not a leak."""

    def scrub(self, r: Rig, text: str, mode: str = "text") -> dict:
        conn = sqlite3.connect(r.path)
        conn.row_factory = sqlite3.Row
        try:
            return retention.scrub(conn, r.cfg, text, mode=mode)
        finally:
            conn.close()

    def leaked(self, r: Rig, text: str) -> list:
        low = text.lower()
        return [(t, row["id"]) for t in ("segments", "window_spans", "tab_spans", "meetings") for row in r.rows(t)
                if any(isinstance(v, str) and low in v.lower() for v in row.values())]

    def meeting_rig(self) -> Rig:
        """23:00: a call named SECRET that continues through midnight on audio from a native app alone."""
        r = self.rig(hour=23)
        tw = window(302, f"{SECRET} meeting | Microsoft Teams", "teams-for-linux", "teams-for-linux", 5100)
        for t in range(0, 301, 10):
            r.w(t, code(), [code(), tw])
            r.sig(t, mic=True, speaker=True, mic_binary="zoom", speaker_binary="zoom")
        for t in range(310, 401, 10):          # the Teams window is closed, the call goes on
            r.w(t, code(), [code()])
            r.sig(t, mic=True, speaker=True, mic_binary="zoom", speaker_binary="zoom")
        return r

    def carry_on(self, r: Rig, start: float, stop: float) -> None:
        for t in range(int(start), int(stop) + 1, 10):
            r.w(t, code(), None)
            r.sig(t, mic=True, speaker=True, mic_binary="zoom", speaker_binary="zoom")

    def test_a_late_sample_does_not_replay_a_window_the_scrub_removed(self):
        r = self.rig()
        r.run(0, 90, 10, code(), windows=[code()])
        r.w(100, code(), [code(), notes(SECRET + " draft")])
        self.assertTrue(self.leaked(r, SECRET))                # recorded as an open window
        self.scrub(r, SECRET)
        self.assertEqual(self.leaked(r, SECRET), [])
        r.w(95, code(), None, at=101)                          # a late sample: the journal would replay the sample at 100
        self.assertEqual(self.leaked(r, SECRET), [])
        self.assertEqual(r.s.stats["rows_gone"], 1)
        self.assertEqual(r.s.stats["errors"], 0)

    def test_a_late_sample_does_not_restore_a_scrubbed_title_onto_its_row(self):
        r = self.rig()
        r.w(0, notes(f"Draft {SECRET} 1"))
        r.w(5, notes(f"draft {SECRET} 1"))                     # same row, newest raw title kept
        r.w(10, notes(f"DRAFT {SECRET} 1"))
        self.scrub(r, SECRET)
        r.w(7, notes(f"draft {SECRET} 1"), at=11)              # late: undoing the title refresh would write the old title
        self.assertEqual([(x["app"], x["title"]) for x in r.rows("segments") if x["ctx_key"] == "private"],
                         [("private", None)])

    def test_a_title_refresh_never_writes_text_onto_a_scrubbed_row(self):
        r = self.rig()
        r.w(0, notes(f"Draft {SECRET} 1"))
        r.w(5, notes(f"Draft {SECRET} 1"))
        first = r.rows("segments")[0]["id"]
        self.scrub(r, SECRET)
        r.w(10, notes(f"draft {SECRET} 1"))                    # same title key as the open row: a plain refresh
        row = [x for x in r.rows("segments") if x["id"] == first][0]
        self.assertEqual((row["app"], row["ctx_key"], row["title"], row["label"]), ("private", "private", None, "Private"))
        self.assertEqual(r.s.stats["rows_gone"], 1)

    def test_a_scrubbed_meeting_is_not_resurrected_by_the_midnight_split(self):
        r = self.meeting_rig()
        self.assertEqual(len(r.meetings()), 1)
        self.assertIn(SECRET, r.meetings()[0]["title"])
        self.scrub(r, SECRET)
        self.assertEqual(self.leaked(r, SECRET), [])
        self.carry_on(r, 410, 3700)                            # through midnight (at 3600)
        self.assertEqual(self.leaked(r, SECRET), [])
        ms = r.meetings()
        self.assertEqual(len(ms), 2)                           # the day's row and its continuation after midnight
        self.assertEqual({m["ctx_key"] for m in ms}, {"meeting|private"})
        self.assertAlmostEqual(ms[-1]["end"], 3700.0, delta=1.0)
        self.assertEqual(r.s.stats["rows_gone"], 1)
        self.assertEqual(r.s.stats["errors"], 0)

    def test_forget_open_rows_is_the_explicit_hook_for_the_same_guarantee(self):
        r = self.meeting_rig()
        self.scrub(r, SECRET)
        r.s.forget_open_rows()
        self.carry_on(r, 410, 3700)
        self.assertEqual(self.leaked(r, SECRET), [])
        self.assertEqual(r.s.stats["rows_gone"], 0)            # nobody was surprised: the hook ran first
        self.assertEqual(len(r.meetings()), 2)

    def test_a_tick_after_a_scrub_recovers_without_counting_an_error(self):
        r = self.meeting_rig()
        self.scrub(r, SECRET)
        r.tick(405)                                            # the audio evidence extends the meeting row: it is gone
        self.assertEqual((r.s.stats["rows_gone"], r.s.stats["errors"]), (1, 0))
        self.carry_on(r, 410, 3700)
        self.assertEqual(self.leaked(r, SECRET), [])

    def test_the_other_open_windows_survive_a_scrub_without_a_new_window_list(self):
        r = self.rig()
        docs = window(701, "Design notes - Document", "gedit", "org.gnome.gedit", 77)
        wl = [code(), docs, notes(SECRET + " draft")]
        r.run(0, 60, 10, code(), windows=wl)
        self.scrub(r, SECRET)
        r.w(65, code(), None)                                  # unchanged list: nothing says the windows are open again
        r.w(75, code(), None)
        docs_rows = [x for x in r.rows("window_spans") if x["window_id"] == "701"]
        self.assertEqual([(r.rel(x["start_ts"]), r.rel(x["end_ts"])) for x in docs_rows], [(0.0, 75.0)])
        self.assertEqual(r.s.stats["rows_gone"], 1)

    def test_an_unscrubbed_day_never_raises_the_guard(self):
        r = self.rig(hour=23)
        r.run(0, 3700, 10, code(), windows=[code(), notes("Plain notes")])
        r.b(5, one_window([tab(1, "https://a.example/", "A", active=True)]), 1)
        r.sig(6, mic=True, speaker=True)
        self.assertEqual((r.s.stats["rows_gone"], r.s.stats["errors"]), (0, 0))


class StorageBusyTest(RigCase):
    """OPE-05: a locked database must reach the collector as a failure it re-sends, never as a swallowed sample."""

    def hold(self, r: Rig) -> sqlite3.Connection:
        ext = sqlite3.connect(r.path, isolation_level=None)
        ext.execute("BEGIN IMMEDIATE")
        self.addCleanup(ext.close)
        return ext

    def rig_fast(self) -> Rig:
        with mock.patch.object(sz, "BUSY_TIMEOUT_MS", 50):
            return self.rig()

    def test_the_default_wait_for_a_lock_is_short(self):
        r = self.rig()
        self.assertLessEqual(sz.BUSY_TIMEOUT_MS, 2000)
        self.assertLessEqual(r.s._conn.execute("PRAGMA busy_timeout").fetchone()[0], 2000)

    def test_a_window_sample_that_cannot_be_stored_raises_and_the_redelivery_is_stored(self):
        r = self.rig_fast()
        r.run(0, 10, 5, code())
        ext = self.hold(r)
        with self.assertLogs("kiply.sessionizer", level="WARNING"):
            with self.assertRaises(sz.StorageUnavailable):
                r.w(15, code())
        self.assertEqual(r.s.stats["storage_busy"], 1)
        self.assertEqual(r.s.stats["errors"], 0)
        ext.execute("ROLLBACK")
        r.w(15, code())                                        # the collector re-sends the same sample
        self.assertEqual(r.segs(), [(0.0, 15.0, "active", VSCODE)])

    def test_a_browser_report_that_cannot_be_stored_raises_too(self):
        r = self.rig_fast()
        r.run(0, 10, 5, code())
        tabs = one_window([tab(1, "https://a.example/", "A", active=True)])
        ext = self.hold(r)
        with self.assertLogs("kiply.sessionizer", level="WARNING"):
            with self.assertRaises(sz.StorageUnavailable):
                r.b(12, tabs, 1)
        ext.execute("ROLLBACK")
        r.b(12, tabs, 1)
        self.assertEqual(len(r.rows("tab_spans")), 1)

    def test_a_signals_snapshot_is_never_a_failure_for_the_poller(self):
        r = self.rig_fast()
        r.run(0, 10, 5, code())
        self.hold(r)
        with self.assertLogs("kiply.sessionizer", level="WARNING"):
            r.sig(12, mic=True, speaker=True)                  # the next poll carries the same state
        self.assertEqual(r.s.stats["storage_busy"], 1)

    def test_the_memory_follows_the_rolled_back_transaction(self):
        r = self.rig()
        r.run(0, 10, 5, code())
        real = r.s._store.insert

        def locked(*a, **k):
            raise sqlite3.OperationalError("database is locked")   # mid-transaction: the old row was closed in memory

        r.s._store.insert = locked
        with self.assertLogs("kiply.sessionizer", level="WARNING"):
            with self.assertRaises(sz.StorageUnavailable):
                r.w(15, chrome("x"))
        r.s._store.insert = real
        r.w(20, code())                                        # the stored row is continued, nothing was lost or doubled
        self.assertEqual(r.segs(), [(0.0, 20.0, "active", VSCODE)])

    def test_a_poisoned_sample_is_still_swallowed_not_retried_forever(self):
        r = self.rig()
        r.run(0, 10, 5, code())

        def boom(*a, **k):
            raise sqlite3.IntegrityError("UNIQUE constraint failed: segments.id")

        r.s._store.advance = boom
        with self.assertLogs("kiply.sessionizer", level="WARNING"):
            r.w(15, code())                                    # returns normally: a 500 would be retried forever
        self.assertEqual((r.s.stats["errors"], r.s.stats["storage_busy"]), (1, 0))


class ClockStepTest(RigCase):
    """SES-04 / OPE-03: the wall clock stepped back (NTP, manual change). Stored history stays as it was; the time that
    follows is recorded instead of being dropped as late, stale or in the past of the journal."""

    def setUp(self) -> None:
        handler = logging.NullHandler()      # the step warning is expected: keep it off stderr (asserted once below)
        logging.getLogger("kiply.sessionizer").addHandler(handler)
        self.addCleanup(logging.getLogger("kiply.sessionizer").removeHandler, handler)

    def beats(self, r: Rig, start: float, stop: float) -> None:
        r.run(start, stop, 10, code(), windows=[code()])

    def counters(self, r: Rig) -> tuple:
        st = r.s.stats
        return st["late_dropped"], st["stale_dropped"], st["clock_steps"], st["errors"]

    def test_a_backward_step_keeps_history_and_records_what_follows(self):
        for delta in (-60.0, -300.0, -3600.0):
            with self.subTest(step=delta):
                r = self.rig()
                self.beats(r, 0, 100)
                r.step_clock(delta)
                self.beats(r, 110, 200)
                self.assertEqual(sorted(r.segs()), sorted([(0.0, 100.0, "active", VSCODE),
                                                           (110.0 + delta, 200.0 + delta, "active", VSCODE)]))
                self.assertEqual(self.counters(r), (0, 0, 1, 0))

    def test_the_step_is_logged_once_without_any_user_text(self):
        r = self.rig()
        r.run(0, 100, 10, code(f"main.c - {SECRET} - {SECRET} - Visual Studio Code"))
        r.step_clock(-300.0)
        with self.assertLogs("kiply.sessionizer", level="WARNING") as cm:
            r.run(110, 200, 10, code(f"main.c - {SECRET} - {SECRET} - Visual Studio Code"))
        self.assertEqual(len(cm.output), 1)
        self.assertNotIn(SECRET, cm.output[0])

    def test_a_step_small_enough_to_be_noise_is_not_flagged(self):
        r = self.rig()
        self.beats(r, 0, 100)
        r.step_clock(-3.0)
        self.beats(r, 110, 200)
        self.assertEqual(r.s.stats["clock_steps"], 0)
        self.assertEqual(len(r.segs()), 1)

    def test_a_forward_step_is_a_plain_gap(self):
        r = self.rig()
        self.beats(r, 0, 100)
        r.step_clock(3600.0)
        self.beats(r, 110, 200)
        self.assertEqual(r.segs(), [(0.0, 100.0, "active", VSCODE), (3710.0, 3800.0, "active", VSCODE)])
        self.assertEqual(self.counters(r), (0, 0, 0, 0))

    def test_a_step_while_the_daemon_is_down_does_not_drop_the_new_samples_as_stale(self):
        r = self.rig()
        self.beats(r, 0, 100)
        r.step_clock(-300.0)
        r.restart()
        self.beats(r, 110, 200)
        self.assertEqual(sorted(r.segs()), [(-190.0, -100.0, "active", VSCODE), (0.0, 100.0, "active", VSCODE)])
        self.assertEqual((r.s.stats["stale_dropped"], r.s.stats["late_dropped"], r.s.stats["errors"]), (0, 0, 0))

    def test_after_a_step_the_late_sample_rules_work_again(self):
        r = self.rig()
        self.beats(r, 0, 100)
        r.step_clock(-300.0)
        self.beats(r, 110, 300)
        r.w(120, chrome("old"), at=301)                        # genuinely older than the journal: still dropped
        self.assertEqual(r.s.stats["late_dropped"], 1)
        r.w(290, chrome("new"), at=302)                        # a real out-of-order sample is placed in order
        self.assertEqual(r.s.stats["reordered"], 1)

    def test_two_steps_are_both_handled(self):
        r = self.rig()
        self.beats(r, 0, 100)
        r.step_clock(-600.0)
        self.beats(r, 110, 200)
        r.step_clock(-600.0)
        self.beats(r, 210, 300)
        self.assertEqual(r.s.stats["clock_steps"], 2)
        self.assertEqual(self.counters(r)[0:2], (0, 0))
        self.assertEqual(len(r.segs()), 3)


# ------------------------------------------------------------------ history of apps that became recognised


@unittest.skipIf(real_enrich is None, "kiply.enrich is not available")
class ReclassifyHistoryTest(RigCase):
    """``reclassify_unrecognised``: rows stored as ``other`` move to the app the classifier recognises today."""

    MS_CODE = "com.microsoft.VSCode"  # the window class of current VS Code builds on Wayland
    TITLE = "main.c - atlas - Visual Studio Code"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        (Path(tmp.name) / "User").mkdir()
        patcher = mock.patch.dict(os.environ, {"KIPLY_VSCODE_DIR": tmp.name})  # never the real VS Code data
        patcher.start()
        self.addCleanup(patcher.stop)
        real_enrich.reset_caches()
        self.addCleanup(real_enrich.reset_caches)

    def ms_code(self, title: str = TITLE, wid: int = 7) -> dict:
        return window(wid, title, self.MS_CODE, self.MS_CODE, 4242)

    def record_as_unknown(self, r: Rig, until: float = 20) -> None:
        """Record the way an earlier version did, when it did not know the window class."""
        from kiply.enrich import apps
        office = window(9, "Budget.ods - LibreOffice Calc", "libreoffice-calc", "org.libreoffice", 77)
        with mock.patch.object(apps, "_VSCODE_IDS", apps._VSCODE_IDS - {self.MS_CODE.lower()}):
            r.run(0, until, 5, self.ms_code(), [self.ms_code(), office])
            r.run(until + 5, until + 15, 5, office, [self.ms_code(), office])
            r.s.close()
        real_enrich.reset_caches()

    def reclassify(self, r: Rig) -> int:
        conn = db.connect(r.path)
        try:
            return sz.reclassify_unrecognised(conn, r.cfg, None)
        finally:
            conn.close()

    def test_the_microsoft_window_class_is_vs_code(self):
        r = self.rig(enrich=None)
        r.run(0, 10, 5, self.ms_code())
        self.assertEqual([s[3] for s in r.segs()], ["vscode|project=atlas"])

    def test_stored_rows_of_a_now_known_app_move_to_it_and_nothing_else_changes(self):
        r = self.rig(enrich=None)
        self.record_as_unknown(r)
        before = r.rows("segments")
        self.assertEqual([x["ctx_key"] for x in before],
                         ["other|wm=com.microsoft.VSCode", "other|wm=libreoffice-calc"])
        self.assertGreater(self.reclassify(r), 0)
        after = r.rows("segments")
        code_row, office_row = after
        self.assertEqual((code_row["app"], code_row["ctx_key"], code_row["label"]),
                         ("vscode", "vscode|project=atlas", "VS Code · atlas"))
        facets = json.loads(code_row["facets"])
        self.assertEqual((facets["app"], facets["project"], facets["file"]), ("vscode", "atlas", "main.c"))
        self.assertNotIn("pid", facets)  # a process id of the past may name another process now
        for col in ("start_ts", "end_ts", "kind", "window_id", "wm_class", "app_id", "pid", "day"):
            self.assertEqual(code_row[col], before[0][col], col)  # the times and the window identity are kept
        self.assertEqual(office_row, before[1])  # an app that is still unknown is not touched
        spans = {x["wm_class"]: x for x in r.rows("window_spans")}
        self.assertEqual(spans[self.MS_CODE]["ctx_key"], "vscode|project=atlas")
        self.assertEqual(spans["libreoffice-calc"]["ctx_key"], "other|wm=libreoffice-calc")
        self.assertEqual(self.reclassify(r), 0)  # idempotent

    def test_tracking_continues_the_reclassified_row_after_the_restart(self):
        """The rewritten row_key is the one tracking computes today, so the open row is continued, not duplicated."""
        r = self.rig(enrich=None)
        from kiply.enrich import apps
        with mock.patch.object(apps, "_VSCODE_IDS", apps._VSCODE_IDS - {self.MS_CODE.lower()}):
            r.run(0, 20, 5, self.ms_code(), [self.ms_code()])
            r.s.close()
        real_enrich.reset_caches()
        self.reclassify(r)
        r.s = r.open()
        r.run(25, 40, 5, self.ms_code(), [self.ms_code()])
        self.assertEqual(r.segs(), [(0.0, 40.0, "active", "vscode|project=atlas")])
        self.assertEqual(len(r.rows("window_spans")), 1)

    def test_a_row_that_would_now_be_private_is_left_alone(self):
        r = self.rig(enrich=None)
        from kiply.enrich import apps
        with mock.patch.object(apps, "_VSCODE_IDS", apps._VSCODE_IDS - {self.MS_CODE.lower()}):
            r.run(0, 10, 5, self.ms_code("payroll.ods - atlas - Visual Studio Code"))
            r.s.close()
        real_enrich.reset_caches()
        r.cfg = config.deep_merge(r.cfg, {"tracking": {"redact_title_globs": ["*payroll*"]}})
        self.assertEqual(self.reclassify(r), 0)
        self.assertEqual([s[3] for s in r.segs()], ["other|wm=com.microsoft.VSCode"])
        r.s = r.open()

    def test_a_database_without_unknown_apps_is_not_written(self):
        r = self.rig(enrich=None)
        r.run(0, 10, 5, self.ms_code())
        r.s.close()
        self.assertEqual(self.reclassify(r), 0)
        r.s = r.open()


if __name__ == "__main__":
    unittest.main()
