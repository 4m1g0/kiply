"""Meeting detection tests (SPEC 5.2 and 12.3): the pure ``evaluate`` decision table, the ``MeetingTracker`` state
machine against a real SQLite schema, and the sessionizer wiring (title hints from windows and tabs, signals, restart,
pause, tick). Injected clocks only; no ``pactl``, no sleeps.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from day_simulator import Rig, _at, browser_window, tab, window, window_sample  # noqa: E402
from kiply import config, db, meetings as M  # noqa: E402
from kiply.meetings import (  # noqa: E402
    NO_EVIDENCE, RANK_CALENDAR, RANK_CALL, RANK_STRONG, RANK_WEAK, UNKNOWN, Evidence, MeetingState, MeetingTracker,
)
from kiply.sessionizer import FallbackEnrich, RowStore  # noqa: E402

DAILY = "Daily stand-up meeting"


def snap(ts, *, mic=None, speaker=None, camera=None, mic_bin="chrome", spk_bin="chrome"):
    """A signals snapshot; ``None`` means unknown, ``True``/``False`` a definite state."""
    def part(active, binary):
        if active is None:
            return {"active": None, "apps": []}
        return {"active": active, "apps": [{"name": binary.title(), "binary": binary, "pid": 1}] if active else []}
    return {"ts": ts, "mic": part(mic, mic_bin), "camera": part(camera, "chrome"), "speaker": part(speaker, spk_bin)}


def hint(app="teams", title="Weekly review", strength="weak", focused=False):
    return {"app": app, "title": title, "strength": strength, "focused": focused}


# ---------------------------------------------------------------------------------------------------- evaluate


class EvaluateTest(unittest.TestCase):
    NOW = 1000.0

    def ev(self, hints=None, sig=None, **kw):
        return M.evaluate(hints, sig, now=self.NOW, **kw)

    def test_nothing_is_no_evidence(self):
        self.assertEqual(self.ev(), NO_EVIDENCE)
        self.assertEqual(self.ev([], None), NO_EVIDENCE)
        self.assertFalse(self.ev().hit)

    def test_strong_title_is_a_meeting_whatever_the_audio_says(self):
        e = self.ev([hint(strength="strong", title=DAILY)], snap(self.NOW, mic=False, speaker=False))
        self.assertEqual((e.hit, e.strong, e.app, e.title, e.title_rank, e.names),
                         (True, True, "teams", DAILY, RANK_STRONG, ("title",)))

    def test_strong_hint_without_a_title_ranks_as_a_plain_call(self):
        e = self.ev([hint(app="meet", title=None, strength="strong")])
        self.assertEqual((e.hit, e.app, e.title, e.title_rank), (True, "meet", None, RANK_CALL))

    def test_strong_hint_collects_relevant_audio_as_extra_evidence(self):
        s = snap(self.NOW, mic=True, speaker=True, camera=True)
        e = self.ev([hint(strength="strong")], s)
        self.assertEqual(e.names, ("title", "mic", "camera", "speaker"))

    def test_irrelevant_audio_is_not_evidence(self):
        s = snap(self.NOW, mic=True, speaker=True, mic_bin="mpv", spk_bin="mpv")
        e = self.ev([hint(strength="strong")], s)
        self.assertEqual(e.names, ("title",))

    def test_weak_title_alone_is_not_a_meeting(self):
        self.assertEqual(self.ev([hint()], snap(self.NOW, mic=False, speaker=False)), NO_EVIDENCE)
        self.assertEqual(self.ev([hint()]), NO_EVIDENCE)

    def test_weak_title_plus_browser_microphone_and_speaker_is_a_weak_meeting(self):
        e = self.ev([hint()], snap(self.NOW, mic=True, speaker=True))
        self.assertEqual((e.hit, e.strong, e.app, e.title, e.title_rank, e.names),
                         (True, False, "teams", "Weekly review", RANK_WEAK, ("mic", "speaker")))

    def test_weak_needs_both_microphone_and_speaker(self):
        self.assertFalse(self.ev([hint()], snap(self.NOW, mic=True, speaker=False)).hit)
        self.assertFalse(self.ev([hint()], snap(self.NOW, mic=False, speaker=True)).hit)

    def test_a_browser_microphone_without_a_conferencing_hint_is_not_a_meeting(self):
        # Chrome's single audio process cannot be tied to a tab: a call-less "mic check" must not start a meeting.
        self.assertEqual(self.ev([], snap(self.NOW, mic=True, speaker=True)), NO_EVIDENCE)

    def test_a_native_call_app_identifies_itself_without_any_window_hint(self):
        e = self.ev([], snap(self.NOW, mic=True, speaker=True, mic_bin="zoom", spk_bin="zoom"))
        self.assertEqual((e.hit, e.strong, e.app, e.title, e.title_rank, e.names), (True, False, "zoom", None, RANK_CALL, ("mic", "speaker")))

    def test_native_provider_without_a_meeting_app_name_maps_to_other(self):
        e = self.ev([], snap(self.NOW, mic=True, speaker=True, mic_bin="slack", spk_bin="slack"))
        self.assertEqual(e.app, "other")

    def test_unknown_microphone_or_speaker_state_is_unknown_not_no_evidence(self):
        self.assertIs(self.ev([], snap(self.NOW, mic=None, speaker=True)), UNKNOWN)
        self.assertIs(self.ev([], snap(self.NOW, mic=True, speaker=None)), UNKNOWN)
        self.assertIs(self.ev([], snap(self.NOW, mic=None, speaker=None)), UNKNOWN)

    def test_unknown_microphone_with_a_definitely_silent_speaker_is_no_evidence(self):
        self.assertEqual(self.ev([], snap(self.NOW, mic=None, speaker=False)), NO_EVIDENCE)
        self.assertEqual(self.ev([], snap(self.NOW, mic=False, speaker=None)), NO_EVIDENCE)

    def test_unknown_never_overrides_a_strong_title(self):
        e = self.ev([hint(strength="strong")], snap(self.NOW, mic=None, speaker=None))
        self.assertTrue(e.hit)

    def test_stale_snapshot_counts_as_no_audio_evidence(self):
        old = snap(self.NOW - 20.001, mic=True, speaker=True)
        self.assertEqual(self.ev([hint()], old), NO_EVIDENCE)
        self.assertEqual(self.ev([hint(strength="strong")], old).names, ("title",))
        fresh = snap(self.NOW - 20.0, mic=True, speaker=True)
        self.assertTrue(self.ev([hint()], fresh).hit)

    def test_stale_threshold_is_configurable(self):
        s = snap(self.NOW - 30, mic=True, speaker=True)
        self.assertTrue(self.ev([hint()], s, stale_s=60).hit)
        self.assertFalse(self.ev([hint()], s, stale_s=5).hit)

    def test_malformed_input_is_ignored_not_fatal(self):
        bad_hints = ["x", None, 5, {"strength": "medium"}, {"app": "teams"}, {}]
        self.assertEqual(self.ev(bad_hints, {"ts": "now", "mic": 5}), NO_EVIDENCE)
        s = {"ts": self.NOW, "mic": "bad", "speaker": {"active": "yes", "apps": "nope"}, "camera": None}
        self.assertEqual(self.ev([], s), UNKNOWN)
        s = {"ts": True, "mic": {"active": True}}
        self.assertEqual(self.ev([hint()], s), NO_EVIDENCE)

    def test_best_hint_prefers_a_title_then_the_focused_window(self):
        hints = [hint(title=None, strength="strong", app="zoom"), hint(title="Roadmap", strength="strong"),
                 hint(title="Other", strength="strong", focused=True)]
        e = self.ev(hints)
        self.assertEqual(e.title, "Other")
        hints = [hint(title=None, strength="strong", app="zoom", focused=True), hint(title="Roadmap", strength="strong")]
        self.assertEqual(self.ev(hints).title, "Roadmap")

    def test_an_open_call_window_with_the_call_apps_microphone_or_camera_sustains_a_call(self):
        """``sustain``: the call's window or tab is open (focused or not, a background tab too) and the browser or the call app
        still uses the microphone or the camera. It is no hit: it never starts a meeting (the tracker)."""
        teams = hint(strength="weak")
        bg = dict(room(title="Sprint review"), background=True)
        for hints, sig, want in (
                ([teams], snap(self.NOW, mic=True, speaker=False), True),     # silence: the weak rule needs the speaker too
                ([bg], snap(self.NOW, mic=True, speaker=True), True),         # a background tab is no hit even with both
                ([bg], snap(self.NOW, mic=False, speaker=False, camera=True), True),
                ([teams], snap(self.NOW, mic=True, speaker=False, mic_bin="zoom"), True),    # a native call app
                ([teams], snap(self.NOW, mic=True, speaker=False, mic_bin="obs"), False),    # a recorder is not the call
                ([teams], snap(self.NOW, mic=False, speaker=True), False),    # playback says nothing
                ([teams], snap(self.NOW - 100, mic=True, speaker=False, camera=True), False),  # a stale snapshot says nothing
                ([], snap(self.NOW, mic=True, speaker=False, camera=True), False)):          # no call window: nothing to go on with
            with self.subTest(hints=hints, sig=sig):
                e = self.ev(hints, sig)
                self.assertEqual(e.sustain, want)
                if hints and hints[0].get("background"):
                    self.assertFalse(e.hit, "a background tab never is a hit")
        e = self.ev([hint(strength="strong", title=DAILY)], snap(self.NOW, mic=True, speaker=False))
        self.assertEqual((e.hit, e.sustain), (True, True))
        self.assertEqual(self.ev([teams], snap(self.NOW, mic=True, speaker=False)).names, ("mic",))

    def test_the_names_in_sight_are_reported_for_telling_meetings_apart(self):
        named = dict(hint(strength="strong", title="Sprint review"), key="pg1:1")
        chat = dict(hint(strength="strong", title="Robin Lee"), weak_name=True)
        window_title = hint(strength="weak", title="Weekly sync")
        e = self.ev([named, chat, window_title, dict(hint(strength="strong", title="Old"), background=True)])
        self.assertEqual((e.key, e.titles, e.all_titles), ("pg1:1", ("Sprint review",), ("Sprint review", "Weekly sync")))
        self.assertEqual(M.norm_title("  Sprint   REVIEW "), "sprint review")

    def test_the_meeting_apps_are_defined_once(self):
        import re
        from kiply import enrich, model
        self.assertIs(enrich.MEETING_APPS, model.MEETING_APPS)
        self.assertFalse(hasattr(M, "MEETING_APPS"))
        self.assertEqual(model.DETECTED_MEETING_APPS, tuple(a for a in model.MEETING_APPS if a != "manual"))
        defined = sorted(p.name for p in (HERE.parent / "kiply").rglob("*.py")
                         if re.search(r"^\s*MEETING_APPS\s*[:=]", p.read_text(encoding="utf-8"), re.M))
        self.assertEqual(defined, ["model.py"])
        self.assertEqual(M.normalise_app("manual"), "other", "a detected call is never a block the user drew")

    def test_unknown_app_names_normalise_to_other(self):
        e = self.ev([hint(app="gather", strength="strong")])
        self.assertEqual(e.app, "other")
        self.assertEqual(M.normalise_app("Teams"), "teams")
        self.assertEqual(M.normalise_app(None), "other")
        self.assertEqual(M.normalise_app("webex"), "other")


# ---------------------------------------------------------------------------------------------------- tracker


def room(app="meet", title=None, audible=False, strength="strong", tab=True, **kw):
    """A hint from a browser room page. ``tab=True``: from a tab the extension reports (it carries the tab's audible flag);
    ``tab=False``: from a Chrome window title (no audio information)."""
    h = hint(app=app, title=title, strength=strength, **kw)
    h["room"] = True
    if tab:
        h["audible"] = audible
    return h


class RoomEvidenceTest(unittest.TestCase):
    """SES-01 / SES-02: a room page in a tab (lobby, post-call page, stale link) is evidence only while something
    corroborates it; a browser microphone plus any playback is not proof for a Teams tab nobody hears."""
    NOW = 1000.0

    def ev(self, hints, sig=None):
        return M.evaluate(hints, sig, now=self.NOW)

    def test_a_room_tab_alone_is_not_a_meeting(self):
        e = self.ev([room()])
        self.assertEqual((e.hit, e.corroborated), (True, False))
        self.assertEqual(self.ev([room()], snap(self.NOW, mic=False, speaker=False, camera=False)).corroborated, False)

    def test_a_microphone_a_camera_or_an_audible_tab_corroborate_it(self):
        self.assertTrue(self.ev([room()], snap(self.NOW, mic=True, speaker=False)).corroborated)
        self.assertTrue(self.ev([room()], snap(self.NOW, mic=False, speaker=False, camera=True)).corroborated)
        e = self.ev([room(audible=True)])  # a listen-only webinar: Chrome reports the tab as audible, no signals needed
        self.assertEqual((e.hit, e.strong, e.corroborated, e.names), (True, True, True, ("title",)))
        e = self.ev([room()], snap(self.NOW, mic=True, speaker=True))
        self.assertEqual((e.strong, e.corroborated, e.names), (True, True, ("title", "mic", "speaker")))

    def test_playback_alone_does_not_corroborate_a_tab_whose_own_audio_is_known(self):
        # a stale Meet tab while music plays in another tab: the speaker stream cannot be tied to a tab
        self.assertFalse(self.ev([room()], snap(self.NOW, mic=False, speaker=True)).corroborated)
        # ... and a window-title hint next to a reporting extension is judged the same way
        self.assertFalse(self.ev([room(tab=False), room()], snap(self.NOW, mic=False, speaker=True)).corroborated)
        # without any tab information (extension not connected) the speaker is all there is: listen-only calls count
        self.assertTrue(self.ev([room(tab=False)], snap(self.NOW, mic=False, speaker=True)).corroborated)

    def test_a_window_title_is_corroborated_by_an_audible_conferencing_tab(self):
        both = snap(self.NOW, mic=True, speaker=True)
        named = room(app="teams", title="Weekly", strength="weak", tab=False)
        e = self.ev([named, room(app="teams", title=None, strength="weak", audible=True)], both)
        self.assertEqual((e.corroborated, e.title), (True, "Weekly"))      # the window names it, the tab proves it
        e = self.ev([named, room(app="teams", title=None, strength="weak", audible=False)], both)
        self.assertFalse(e.corroborated)
        strong = room(title="Standup", tab=False)
        e = self.ev([strong, room(audible=True)])
        self.assertEqual((e.corroborated, e.title), (True, "Standup"))

    def test_stale_signals_corroborate_nothing(self):
        old = snap(self.NOW - 100, mic=True, speaker=True)
        self.assertFalse(self.ev([room()], old).corroborated)
        self.assertTrue(self.ev([room(audible=True)], old).corroborated)

    def test_a_native_app_window_is_corroborated_by_itself(self):
        e = self.ev([hint(app="zoom", title=None, strength="strong")])
        self.assertEqual((e.hit, e.strong, e.corroborated), (True, True, True))
        e = self.ev([room(), hint(app="zoom", title=None, strength="strong")])
        self.assertEqual((e.app, e.corroborated), ("zoom", True))

    def test_a_weak_teams_tab_nobody_hears_is_not_a_meeting_even_with_a_browser_microphone_and_playback(self):
        both = snap(self.NOW, mic=True, speaker=True)
        e = self.ev([room(app="teams", title="Chat", strength="weak")], both)
        self.assertEqual((e.hit, e.strong, e.corroborated), (True, False, False))
        e = self.ev([room(app="teams", title="Weekly", strength="weak", audible=True)], both)
        self.assertEqual((e.hit, e.corroborated), (True, True))
        # a window-title hint has no audio information: the old rule applies
        e = self.ev([room(app="teams", title="Weekly", strength="weak", tab=False)], both)
        self.assertEqual((e.hit, e.corroborated), (True, True))
        # a native call app names itself, whatever the tabs say
        e = self.ev([room(app="teams", title="Chat", strength="weak")], snap(self.NOW, mic=True, speaker=True,
                                                                              mic_bin="zoom", spk_bin="zoom"))
        self.assertEqual((e.hit, e.corroborated), (True, True))


class TrackerCase(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.store = RowStore(self.conn)
        self.cfg = config.deep_merge(config.DEFAULTS, {})
        self.cal = None
        self.t0 = _at("2026-12-02", 10, 0)
        self.reset()

    def reset(self):
        self.ms = MeetingState()
        self.tr = MeetingTracker(self.store, FallbackEnrich, lambda s, e: self.cal(s, e) if self.cal else None)

    def set(self, **meetings):
        self.cfg = config.deep_merge(config.DEFAULTS, {"meetings": meetings})

    # observations, in seconds relative to t0
    def strong(self, rel, title=DAILY, app="teams", names=("title",)):
        rank = RANK_STRONG if title else RANK_CALL
        self.tr.observe(self.ms, self.t0 + rel, Evidence(True, True, app, title, rank, names), self.cfg)

    def weak(self, rel, title="Weekly review", app="teams", names=("mic", "speaker")):
        rank = RANK_WEAK if title else RANK_CALL
        self.tr.observe(self.ms, self.t0 + rel, Evidence(True, False, app, title, rank, names), self.cfg)

    def none(self, rel):
        self.tr.observe(self.ms, self.t0 + rel, NO_EVIDENCE, self.cfg)

    def unknown(self, rel):
        self.tr.observe(self.ms, self.t0 + rel, UNKNOWN, self.cfg)

    def rows(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM meetings ORDER BY id")]

    def span(self, row):
        return (round(row["start_ts"] - self.t0, 3), round(row["end_ts"] - self.t0, 3))

    def feed(self, start, stop, step, fn):
        t = start
        while t <= stop + 1e-9:
            fn(t)
            t += step

    def event(self, start=-600, end=1800, title="  Sprint planning  ", uid="abc@example", **extra):
        """A calendar event with times relative to t0, as the daemon's calendar callback returns it (plus text it must drop)."""
        return {"uid": uid, "title": title, "start": self.t0 + start, "end": self.t0 + end,
                "description": "Dial-in 123456 PIN 9999", "attendees": ["a@example.com"], "location": "Room 4", **extra}

    def calendar_of(self, *events):
        """A callback over ``events`` that answers like the real one: what overlaps ``[start, end]``."""
        def cal(start, end):
            return [dict(e) for e in events if e["start"] <= end and e["end"] > start]
        return cal


class ProvisionalEvidenceTest(TrackerCase):
    def prov(self, rel, app="meet", title=None):
        rank = RANK_STRONG if title else RANK_CALL
        self.tr.observe(self.ms, self.t0 + rel, Evidence(True, True, app, title, rank, ("title",), corroborated=False),
                        self.cfg)

    def test_uncorroborated_evidence_never_starts_a_meeting(self):
        self.feed(0, 7200, 10, self.prov)
        self.assertEqual(self.rows(), [])
        self.assertIsNone(self.ms.first_seen)

    def test_uncorroborated_evidence_does_not_extend_a_meeting_and_lets_it_end_after_the_hold(self):
        self.feed(0, 100, 5, self.strong)
        self.feed(105, 3600, 5, self.prov)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["closed"], self.span(rows[0])), (1, (0.0, 100.0)))

    def test_it_keeps_a_running_meeting_open_for_the_hold_only(self):
        self.feed(0, 100, 5, self.strong)
        self.feed(105, 100 + M.PROVISIONAL_HOLD_S, 5, self.prov)
        self.assertEqual(self.rows()[0]["closed"], 0)
        self.feed(100 + M.PROVISIONAL_HOLD_S + 5, 100 + M.PROVISIONAL_HOLD_S + 20, 5, self.prov)
        self.assertEqual(self.rows()[0]["closed"], 1)

    def test_a_silent_stretch_inside_a_call_is_bridged_into_one_meeting(self):
        self.feed(0, 100, 5, self.strong)
        self.feed(105, 225, 5, self.prov)       # two silent minutes: nobody speaks, the tab is quiet
        self.feed(230, 300, 5, self.strong)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["closed"], self.span(rows[0])), (0, (0.0, 300.0)))


class SustainTest(TrackerCase):
    """A call whose window or tab is in the background (the screen shared, work in another app) goes on as one meeting."""

    def sustain(self, rel):
        self.tr.observe(self.ms, self.t0 + rel, Evidence(False, names=("mic",), sustain=True), self.cfg)

    def test_it_extends_a_running_meeting_as_long_as_the_call_goes_on(self):
        self.feed(0, 100, 5, self.strong)
        self.feed(105, 1000, 5, self.sustain)
        self.feed(1005, 1100, 5, self.none)
        (row,) = self.rows()
        self.assertEqual((row["closed"], self.span(row)), (1, (0.0, 1000.0)))
        self.assertEqual(json.loads(row["evidence"]), ["title", "mic"])

    def test_it_never_starts_a_meeting(self):
        self.feed(0, 3600, 5, self.sustain)
        self.assertEqual(self.rows(), [])
        self.assertIsNone(self.ms.first_seen)

    def test_it_cannot_revive_a_meeting_whose_grace_ran_out(self):
        self.feed(0, 100, 5, self.strong)
        self.feed(150, 600, 5, self.sustain)     # nothing observed for 50 s (a suspended laptop), then only the sustain
        (row,) = self.rows()
        self.assertEqual((row["closed"], self.span(row)), (1, (0.0, 100.0)))

    def test_it_ends_a_quiet_hold_on_a_stale_page_no_later_than_without_it(self):
        """Provisional evidence (a room page nobody vouches for) next to the sustain: still bounded by the call itself."""
        self.feed(0, 100, 5, self.strong)
        self.feed(105, 400, 5, self.sustain)
        self.feed(405, 400 + M.PROVISIONAL_HOLD_S + 60, 5, lambda rel: self.tr.observe(
            self.ms, self.t0 + rel, Evidence(True, True, "meet", None, RANK_CALL, ("title",), corroborated=False), self.cfg))
        (row,) = self.rows()
        self.assertEqual((row["closed"], self.span(row)), (1, (0.0, 400.0)))


class BackToBackTest(TrackerCase):
    """Another meeting right after the first (no gap long enough for the grace) is another row; one call is one row."""

    def call(self, rel, title=None, key=None, titles=None, all_titles=None, rank=RANK_STRONG):
        titles = (title,) if titles is None and title else titles or ()
        ev = Evidence(True, True, "teams", title, rank if title else RANK_CALL, ("title", "mic"), key=key, titles=titles,
                      all_titles=all_titles if all_titles is not None else titles)
        self.tr.observe(self.ms, self.t0 + rel, ev, self.cfg)

    def titles(self):
        return [(r["title"], self.span(r)) for r in self.rows()]

    def test_a_strong_name_the_run_never_had_is_another_meeting(self):
        self.feed(0, 600, 5, lambda t: self.call(t, "Daily standup"))
        self.feed(605, 1200, 5, lambda t: self.call(t, "Customer review"))
        self.assertEqual(self.titles(), [("Daily standup", (0.0, 600.0)), ("Customer review", (605.0, 1200.0))])
        self.assertEqual(self.rows()[0]["closed"], 1)

    def test_a_name_that_flickers_back_and_forth_does_not_split_one_call(self):
        """The page title of a call that is shown in two places, or the chat's name next to the meeting's."""
        def flicker(t):
            if int(t) % 20 == 0:
                self.call(t, "Weekly sync", titles=("Weekly sync",), all_titles=("Weekly sync", "Sprint review"))
            else:
                self.call(t, "Sprint review")
        self.feed(0, 1200, 5, flicker)
        self.assertEqual(len(self.rows()), 1)

    def test_the_same_call_key_is_the_same_call_whatever_its_name_does(self):
        self.feed(0, 300, 5, lambda t: self.call(t, "Daily standup", key="pg1:1"))
        self.feed(305, 900, 5, lambda t: self.call(t, "Daily standup (renamed)", key="pg1:1"))
        self.assertEqual(self.titles(), [("Daily standup", (0.0, 900.0))])

    def test_a_new_call_key_with_the_same_name_is_the_same_call(self):
        """Teams re-renders its call controls during a call and the page counts a new call: not a new meeting."""
        self.feed(0, 300, 5, lambda t: self.call(t, "Sprint review", key="pg1:1"))
        self.feed(305, 600, 5, lambda t: self.call(t, "Sprint review", key="pg1:2"))
        self.feed(605, 900, 5, lambda t: self.call(t, None, key="pg1:3"))   # and when it shows no name for a while
        self.assertEqual(self.titles(), [("Sprint review", (0.0, 900.0))])

    def test_a_new_call_key_with_another_name_is_another_meeting(self):
        self.feed(0, 300, 5, lambda t: self.call(t, "Sprint review", key="pg1:1"))
        self.feed(305, 600, 5, lambda t: self.call(t, "Weekly sync", key="pg1:2"))
        self.assertEqual(self.titles(), [("Sprint review", (0.0, 300.0)), ("Weekly sync", (305.0, 600.0))])

    def test_a_rename_while_the_calendar_event_is_still_on_is_the_same_meeting(self):
        self.cal = self.calendar_of(self.event(0, 3600, "Sprint review", "review@x"))
        self.feed(0, 300, 5, lambda t: self.call(t, "Sprint review"))
        self.feed(305, 900, 5, lambda t: self.call(t, "Sprint review - breakout"))
        self.assertEqual(self.titles(), [("Sprint review", (0.0, 900.0))])

    def test_after_a_break_the_next_calendar_event_is_another_meeting(self):
        """A call with no name of its own (the page shows none): back-to-back calendar events tell the meetings apart once the
        first event is over and the evidence had a break."""
        self.cal = self.calendar_of(self.event(0, 1800, "Daily standup", "daily@x"),
                                    self.event(1800, 3600, "Customer review", "customer@x"))
        self.feed(0, 1790, 5, lambda t: self.call(t))
        self.feed(1810, 2400, 5, lambda t: self.call(t))     # a 20 s break: the user hung up and joined the next one
        self.assertEqual(self.titles(), [("Daily standup", (0.0, 1790.0)), ("Customer review", (1810.0, 2400.0))])

    def test_a_break_while_the_event_is_on_or_without_a_next_event_is_the_same_meeting(self):
        self.cal = self.calendar_of(self.event(0, 1800, "Daily standup", "daily@x"))
        self.feed(0, 600, 5, lambda t: self.call(t))
        self.feed(620, 1790, 5, lambda t: self.call(t))      # a dropped connection in the middle of the event
        self.feed(1810, 2400, 5, lambda t: self.call(t))     # the meeting overruns: no other event starts
        self.assertEqual(self.titles(), [("Daily standup", (0.0, 2400.0))])

    def test_a_call_joined_early_is_not_split_from_the_event_it_merely_touched(self):
        self.cal = self.calendar_of(self.event(-3600, 120, "Weekly sync", "weekly@x"),
                                    self.event(120, 1800, "Sprint review", "review@x"))
        self.feed(0, 100, 5, lambda t: self.call(t, key="pg1:1"))
        self.feed(125, 1200, 5, lambda t: self.call(t, key="pg1:2"))   # a 25 s break, a new key, the next event starting
        self.assertEqual(self.titles(), [("Sprint review", (0.0, 1200.0))])


class TrackerStartTest(TrackerCase):
    def test_a_strong_meeting_starts_after_fifteen_seconds_back_dated_to_the_first_evidence(self):
        self.strong(0)
        self.strong(14.9)
        self.assertEqual(self.rows(), [])
        self.strong(15)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.span(rows[0]), (0.0, 15.0))
        self.assertEqual((rows[0]["app"], rows[0]["title"], rows[0]["closed"]), ("teams", DAILY, 0))
        self.assertEqual(json.loads(rows[0]["evidence"]), ["title"])
        self.assertEqual(rows[0]["label"], f"Meeting · {DAILY}")

    def test_a_weak_meeting_needs_twice_the_minimum_duration(self):
        self.feed(0, 119, 1, self.weak)
        self.assertEqual(self.rows(), [])
        self.weak(120)
        self.assertEqual(self.span(self.rows()[0]), (0.0, 120.0))

    def test_the_weak_threshold_follows_the_configured_minimum_duration(self):
        self.set(min_duration_s=10)
        self.feed(0, 19, 1, self.weak)
        self.assertEqual(self.rows(), [])
        self.weak(20)
        self.assertEqual(len(self.rows()), 1)  # max(15, 2 x 10)
        self.reset()
        self.conn.execute("DELETE FROM meetings")
        self.set(min_duration_s=5)
        self.feed(0, 14, 1, self.weak)
        self.assertEqual(self.rows(), [])
        self.weak(15)
        self.assertEqual(len(self.rows()), 1)  # never below the 15 s floor
        self.reset()
        self.conn.execute("DELETE FROM meetings")
        self.set(min_duration_s=30)
        self.feed(0, 59, 1, self.weak)
        self.assertEqual(self.rows(), [])
        self.weak(60)
        self.assertEqual(len(self.rows()), 1)

    def test_evidence_that_turns_strong_starts_the_meeting_at_once(self):
        self.feed(0, 30, 5, self.weak)
        self.assertEqual(self.rows(), [])
        self.strong(35)
        self.assertEqual(self.span(self.rows()[0]), (0.0, 35.0))

    def test_a_short_blip_of_evidence_leaves_no_row(self):
        self.feed(0, 10, 1, self.strong)
        self.none(60)
        self.strong(200)
        self.none(400)
        self.assertEqual(self.rows(), [])

    def test_a_blip_does_not_count_towards_the_next_run(self):
        self.feed(0, 10, 1, self.strong)
        self.none(60)  # the run is abandoned after the grace
        self.feed(100, 110, 1, self.strong)
        self.assertEqual(self.rows(), [])
        self.strong(115)
        self.assertEqual(self.span(self.rows()[0]), (100.0, 115.0))

    def test_disabled_meetings_create_nothing_and_close_an_open_one(self):
        self.feed(0, 100, 5, self.strong)
        self.assertEqual(len(self.rows()), 1)
        self.set(enabled=False)
        self.strong(105)
        row = self.rows()[0]
        self.assertEqual((row["closed"], self.span(row)), (1, (0.0, 100.0)))
        self.strong(200)
        self.assertEqual(len(self.rows()), 1)

    def test_label_ctx_key_and_facets_come_from_enrich(self):
        self.feed(0, 20, 5, self.strong)
        row = self.rows()[0]
        facets = json.loads(row["facets"])
        self.assertEqual(row["ctx_key"], f"meeting|teams|{DAILY}")
        self.assertEqual((facets["app"], facets["track"], facets["meeting_app"]), ("meeting", "meeting", "teams"))

    def test_a_broken_enrich_still_produces_a_meeting(self):
        class Bad:
            @staticmethod
            def meeting_activity(*a):
                raise RuntimeError("boom")
        self.tr = MeetingTracker(self.store, Bad)
        self.feed(0, 20, 5, self.strong)
        row = self.rows()[0]
        self.assertEqual(row["ctx_key"], f"meeting|teams|{DAILY}")

    def test_title_is_call_when_nothing_better_is_known(self):
        self.feed(0, 20, 5, lambda t: self.strong(t, title=None, app="zoom"))
        row = self.rows()[0]
        self.assertEqual((row["title"], row["app"], row["label"]), ("Call", "zoom", "Meeting · Call"))


class TrackerEndTest(TrackerCase):
    def test_meeting_ends_after_the_grace_with_end_ts_at_the_last_evidence(self):
        self.feed(0, 100, 5, self.strong)
        self.none(144.9)
        self.assertEqual(self.rows()[0]["closed"], 0)
        self.none(145)
        row = self.rows()[0]
        self.assertEqual((row["closed"], self.span(row)), (1, (0.0, 100.0)))

    def test_a_gap_shorter_than_the_grace_is_bridged(self):
        self.feed(0, 60, 5, self.strong)
        self.feed(65, 100, 5, self.none)
        self.strong(104.9)  # 44.9 s after the last evidence
        self.feed(110, 160, 5, self.strong)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.span(rows[0]), (0.0, 160.0))
        self.assertEqual(rows[0]["closed"], 0)

    def test_evidence_exactly_one_grace_after_the_last_is_a_new_meeting(self):
        self.feed(0, 60, 5, self.strong)
        self.strong(105)
        rows = self.rows()
        self.assertEqual([(self.span(r), r["closed"]) for r in rows], [((0.0, 60.0), 1)])
        self.feed(110, 125, 5, self.strong)
        self.assertEqual([self.span(r) for r in self.rows()], [(0.0, 60.0), (105.0, 125.0)])

    def test_a_gap_longer_than_the_grace_makes_two_meetings(self):
        self.feed(0, 100, 5, self.strong)
        self.feed(105, 160, 5, self.none)
        self.feed(200, 300, 5, self.strong)
        self.none(400)
        rows = self.rows()
        self.assertEqual([self.span(r) for r in rows], [(0.0, 100.0), (200.0, 300.0)])
        self.assertEqual([r["closed"] for r in rows], [1, 1])

    def test_the_grace_follows_the_configuration(self):
        self.set(end_grace_s=10)
        self.feed(0, 100, 5, self.strong)
        self.none(109)
        self.assertEqual(self.rows()[0]["closed"], 0)
        self.none(110)
        self.assertEqual(self.rows()[0]["closed"], 1)

    def test_a_meeting_shorter_than_the_minimum_is_discarded_when_it_ends(self):
        self.feed(0, 30, 5, self.strong)
        self.assertEqual(len(self.rows()), 1)
        self.none(76)
        self.assertEqual(self.rows(), [])

    def test_a_meeting_of_exactly_the_minimum_is_kept(self):
        self.feed(0, 60, 5, self.strong)
        self.none(110)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.span(self.rows()[0]), (0.0, 60.0))

    def test_there_is_never_more_than_one_open_meeting(self):
        for start in (0, 200, 400):
            self.feed(start, start + 80, 5, self.strong)
            self.assertLessEqual(sum(1 for r in self.rows() if r["closed"] == 0), 1)
        self.none(600)
        self.assertEqual(sum(1 for r in self.rows() if r["closed"] == 0), 0)

    def test_close_open_closes_at_the_last_evidence_and_resets(self):
        self.feed(0, 90, 5, self.strong)
        self.tr.close_open(self.ms, self.cfg)
        row = self.rows()[0]
        self.assertEqual((row["closed"], self.span(row)), (1, (0.0, 90.0)))
        self.assertIsNone(self.ms.cur)
        self.assertIsNone(self.ms.first_seen)

    def test_close_open_discards_a_too_short_meeting(self):
        self.feed(0, 20, 5, self.strong)
        self.tr.close_open(self.ms, self.cfg)
        self.assertEqual(self.rows(), [])

    def test_the_current_meeting_is_exposed(self):
        self.assertIsNone(self.tr.current(self.ms))
        self.feed(0, 20, 5, self.strong)
        self.assertEqual(self.tr.current(self.ms)["title"], DAILY)


class TrackerUnknownTest(TrackerCase):
    def test_unknown_is_neutral_for_sixty_seconds(self):
        self.feed(0, 100, 5, self.strong)
        self.unknown(110)
        self.unknown(170)  # exactly 60 s of unknown: still neutral
        self.assertEqual((self.rows()[0]["closed"], self.span(self.rows()[0])), (0, (0.0, 100.0)))
        self.strong(175)  # a definite answer again: the meeting simply continues
        self.assertEqual(self.span(self.rows()[0]), (0.0, 175.0))

    def test_unknown_for_longer_than_sixty_seconds_lets_the_meeting_end(self):
        self.feed(0, 100, 5, self.strong)
        self.unknown(110)
        self.unknown(171)
        row = self.rows()[0]
        self.assertEqual((row["closed"], self.span(row)), (1, (0.0, 100.0)))

    def test_unknown_can_neither_extend_nor_start_a_meeting(self):
        for t in range(0, 600, 5):
            self.unknown(t)
        self.assertEqual(self.rows(), [])

    def test_unknown_time_does_not_run_the_end_grace_clock(self):
        self.feed(0, 100, 5, self.strong)
        self.unknown(110)
        self.unknown(150)
        self.none(155)     # sound server back: no call. The unknown period (110..155) is credited to the grace clock
        self.none(189.9)
        self.assertEqual(self.rows()[0]["closed"], 0)
        self.none(190)
        row = self.rows()[0]
        self.assertEqual((row["closed"], self.span(row)), (1, (0.0, 100.0)))  # end_ts is still the last real evidence

    def test_a_definite_answer_resets_the_unknown_clock(self):
        self.feed(0, 100, 5, self.strong)
        self.unknown(110)
        self.strong(140)
        self.unknown(150)
        self.unknown(209)  # 59 s into the second unknown period
        self.assertEqual(self.rows()[0]["closed"], 0)


class TrackerTitleTest(TrackerCase):
    def test_title_only_ever_improves(self):
        self.feed(0, 20, 5, lambda t: self.strong(t, title=None, app="teams"))
        self.assertEqual(self.rows()[0]["title"], "Call")
        self.weak(25, title="Weekly review")
        self.assertEqual(self.rows()[0]["title"], "Weekly review")
        self.strong(30, title=None)
        self.assertEqual(self.rows()[0]["title"], "Weekly review")  # a title-less sample never downgrades it
        self.strong(35, title="Weekly review - Q4 planning meeting")
        row = self.rows()[0]
        self.assertEqual(row["title"], "Weekly review - Q4 planning meeting")
        self.assertEqual(row["label"], "Meeting · Weekly review - Q4 planning meeting")
        self.weak(40, title="Different weak title")
        self.assertEqual(self.rows()[0]["title"], "Weekly review - Q4 planning meeting")

    def test_a_weak_title_does_not_replace_an_equal_rank_one(self):
        self.feed(0, 20, 5, lambda t: self.strong(t, title="First meeting"))
        self.strong(25, title="Second meeting")
        self.assertEqual(self.rows()[0]["title"], "First meeting")

    def test_app_is_upgraded_from_other(self):
        self.feed(0, 20, 5, lambda t: self.strong(t, title=None, app="other"))
        self.assertEqual(self.rows()[0]["app"], "other")
        self.strong(25, title=None, app="zoom")
        self.assertEqual(self.rows()[0]["app"], "zoom")

    def test_evidence_names_accumulate_in_canonical_order(self):
        self.feed(0, 20, 5, lambda t: self.strong(t, names=("title",)))
        self.strong(25, names=("title", "speaker"))
        self.strong(30, names=("title", "mic", "camera"))
        self.assertEqual(json.loads(self.rows()[0]["evidence"]), ["title", "mic", "camera", "speaker"])


class TrackerCalendarTest(TrackerCase):
    def test_calendar_event_names_the_meeting_and_ranks_highest(self):
        self.cal = self.calendar_of(self.event())
        self.feed(0, 20, 5, self.strong)
        row = self.rows()[0]
        self.assertEqual(row["title"], "Sprint planning")
        self.assertIn("calendar", json.loads(row["evidence"]))
        self.assertEqual(self.ms.rank, RANK_CALENDAR)

    def test_only_uid_title_start_end_are_stored_never_attendees_or_notes(self):
        self.cal = self.calendar_of(self.event())
        self.feed(0, 20, 5, self.strong)
        kept = json.loads(self.rows()[0]["calendar_event"])
        self.assertEqual(set(kept), {"uid", "title", "start", "end"})
        blob = json.dumps(self.rows()[0])
        for leak in ("Dial-in", "9999", "a@example.com", "Room 4"):
            self.assertNotIn(leak, blob)

    def test_a_later_title_cannot_override_the_calendar_title(self):
        self.cal = self.calendar_of(self.event())
        self.feed(0, 20, 5, self.strong)
        self.strong(25, title="Some strong window title")
        self.assertEqual(self.rows()[0]["title"], "Sprint planning")

    def test_a_call_joined_early_takes_the_name_of_the_event_it_overlaps_most(self):
        """Joined five minutes before "Sprint review": first named after the event that is ending, renamed once the call
        overlaps its own event more (the name is no longer chosen once, when the row is created)."""
        self.cal = self.calendar_of(self.event(-3600, 300, "Weekly sync", "weekly@x"),
                                    self.event(300, 3900, "Sprint review", "review@x"))
        self.feed(0, 60, 5, self.strong)
        self.assertEqual(self.rows()[0]["title"], "Weekly sync", "only the ending event overlaps the call so far")
        self.feed(65, 1200, 5, self.strong)
        (row,) = self.rows()
        self.assertEqual((row["title"], json.loads(row["calendar_event"])["uid"]), ("Sprint review", "review@x"))
        self.assertEqual(self.span(row), (0.0, 1200.0), "renamed in place: one meeting")

    def test_free_transparent_and_all_day_events_never_name_a_call(self):
        for extra in ({"transparent": True}, {"busy": "FREE"}, {"busy": "free"}, {"all_day": True}):
            with self.subTest(extra=extra):
                self.reset()
                self.conn.execute("DELETE FROM meetings")
                self.cal = self.calendar_of(self.event(title="Lunch", **extra))
                self.feed(0, 60, 5, self.strong)
                (row,) = self.rows()
                self.assertEqual((row["title"], row["calendar_event"]), (DAILY, None))
        # a busy event beside a transparent one that overlaps more still names it
        self.reset()
        self.conn.execute("DELETE FROM meetings")
        self.cal = self.calendar_of(self.event(-600, 3600, "Focus", "focus@x", transparent=True),
                                    self.event(30, 900, "Sprint review", "review@x"))
        self.feed(0, 120, 5, self.strong)
        self.assertEqual(self.rows()[0]["title"], "Sprint review")

    def test_failing_or_blank_calendar_answers_are_ignored(self):
        for answer in (RuntimeError("calendar"), None, "str", {"title": ""}, {"title": "   "}, {"title": 5}, {},
                       [{"title": "No times"}], [{"title": "Backwards", "start": self.t0 + 10, "end": self.t0}]):
            self.reset()
            self.conn.execute("DELETE FROM meetings")

            def cal(start, end, answer=answer):
                if isinstance(answer, Exception):
                    raise answer
                return answer

            self.cal = cal
            self.feed(0, 20, 5, self.strong)
            row = self.rows()[0]
            self.assertEqual(row["title"], DAILY)
            self.assertIsNone(row["calendar_event"])

    def test_no_calendar_means_no_calendar_evidence(self):
        self.feed(0, 20, 5, self.strong)
        self.assertNotIn("calendar", json.loads(self.rows()[0]["evidence"]))


class TrackerMidnightTest(TrackerCase):
    def test_a_meeting_across_midnight_is_split_per_local_day(self):
        self.t0 = _at("2026-12-02", 23, 50)
        self.feed(0, 1200, 10, self.strong)
        rows = self.rows()
        self.assertEqual([(r["day"], self.span(r), r["closed"]) for r in rows],
                         [("2026-12-02", (0.0, 600.0), 1), ("2026-12-03", (600.0, 1200.0), 0)])
        self.assertEqual(rows[0]["title"], rows[1]["title"])
        self.assertEqual(sum(1 for r in rows if r["closed"] == 0), 1)

    def test_a_split_meeting_is_judged_by_its_whole_length_when_it_ends(self):
        self.t0 = _at("2026-12-02", 23, 59, 30)
        self.feed(0, 40, 5, self.strong)  # 40 s in total, 30 s before midnight: shorter than the minimum
        self.assertEqual(len(self.rows()), 2)
        self.none(200)
        self.assertEqual(self.rows(), [])

    def test_a_long_split_meeting_survives_the_end(self):
        self.t0 = _at("2026-12-02", 23, 59, 0)
        self.feed(0, 120, 5, self.strong)
        self.none(300)
        self.assertEqual([r["closed"] for r in self.rows()], [1, 1])


class MergeSplitMeetingsTest(TrackerCase):
    """The repair at daemon start: one call that an earlier version stored as several consecutive rows becomes one row."""

    def seed(self, start, end, *, closed=1, app="teams", ctx="meeting|teams|Sprint review", day="2026-12-02",
             evidence=("title",), calendar=None):
        return self.conn.execute(
            "INSERT INTO meetings(day,start_ts,end_ts,app,title,label,ctx_key,facets,evidence,calendar_event,closed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (day, self.t0 + start, self.t0 + end, app, "Sprint review", "Meeting · Sprint review", ctx, "{}",
             json.dumps(list(evidence)), calendar, closed)).lastrowid

    def spans(self):
        return [(r["id"], *self.span(r)) for r in self.rows()]

    def merge(self):
        return M.merge_split_meetings(self.conn, self.cfg)

    def test_consecutive_rows_of_one_call_become_the_first_row(self):
        """The shape found in real history: one call in rows split a fraction of a second apart, and some ~30 s apart."""
        cal = json.dumps({"uid": "review@x", "title": "Sprint review", "start": self.t0, "end": self.t0 + 3600})
        a = self.seed(0, 600.3, evidence=("title", "mic"))
        self.seed(600.5, 900, evidence=("title", "camera", "speaker"), calendar=cal)
        self.seed(930, 1500, evidence=("title", "mic", "odd"))
        self.assertEqual(self.merge(), 2)
        (row,) = self.rows()
        self.assertEqual((row["id"], *self.span(row)), (a, 0.0, 1500.0))
        self.assertEqual(json.loads(row["evidence"]), ["title", "mic", "camera", "speaker", "odd"])
        self.assertEqual(row["calendar_event"], cal)
        self.assertEqual(self.merge(), 0, "idempotent")
        self.assertEqual(self.spans(), [(a, 0.0, 1500.0)])

    def test_rows_of_other_meetings_open_rows_manual_blocks_days_and_long_gaps_are_kept(self):
        self.seed(0, 100)
        self.seed(100.2, 200, ctx="meeting|teams|Weekly sync")            # another meeting
        self.seed(200.1, 300)                                               # ... in between: no merge across it
        self.seed(1000, 1100)
        self.seed(1100 + 46, 1300)                                          # more than end_grace_s apart
        self.seed(2000, 2100, app="zoom")                                   # another app
        self.seed(2100.1, 2200, app="manual", ctx="meeting|teams|Sprint review")  # a block the user drew
        self.seed(2200.1, 2300, app="manual", ctx="meeting|teams|Sprint review")
        self.seed(3000, 3100)
        self.seed(3100.1, 3200, closed=0)                                   # still open: the sessionizer may continue it
        self.seed(3200.1, 3300)                                             # (a crash can leave rows in any state)
        self.seed(5000, 5100, day="2026-12-01")                             # (as if split at midnight)
        self.seed(5100.1, 5200)
        before = self.spans()
        self.assertEqual(self.merge(), 0)
        self.assertEqual(self.spans(), before)

    def test_the_grace_follows_the_configuration(self):
        self.seed(0, 100)
        self.seed(160, 300)
        self.assertEqual(self.merge(), 0)
        self.set(end_grace_s=90)
        self.assertEqual(self.merge(), 1)
        self.assertEqual([self.span(r) for r in self.rows()], [(0.0, 300.0)])

    def test_it_joins_the_caller_transaction_and_rolls_back_its_own_on_failure(self):
        self.seed(0, 100)
        self.seed(100.1, 200)
        self.conn.execute("BEGIN")
        self.assertEqual(self.merge(), 1)
        self.assertTrue(self.conn.in_transaction, "the caller's transaction is the caller's to commit")
        self.conn.execute("ROLLBACK")
        self.assertEqual(len(self.rows()), 2)

        class Failing:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def executemany(self, *a):
                raise sqlite3.OperationalError("disk I/O error")

        with self.assertRaises(sqlite3.OperationalError):
            M.merge_split_meetings(Failing(self.conn), self.cfg)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(len(self.rows()), 2)


class TrackerLoadTest(TrackerCase):
    def seed(self, start, end, *, closed=0, app="teams", title=DAILY, evidence=("title",), calendar=None):
        cur = self.conn.execute(
            "INSERT INTO meetings(day,start_ts,end_ts,app,title,label,ctx_key,facets,evidence,calendar_event,closed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-12-02", self.t0 + start, self.t0 + end, app, title, "L", "meeting|x", "{}", json.dumps(list(evidence)),
             calendar, closed))
        return cur.lastrowid

    def load(self, rel):
        self.reset()
        self.tr.load(self.ms, self.conn, self.t0 + rel, self.cfg)

    def test_nothing_to_load(self):
        self.load(0)
        self.assertIsNone(self.ms.cur)

    def test_the_newest_open_meeting_continues_within_grace_plus_gap(self):
        mid = self.seed(0, 100)
        self.load(130)
        self.assertEqual(self.ms.cur["id"], mid)
        self.assertEqual(self.ms.first_seen, self.t0)
        self.assertEqual(self.ms.last_ev, self.t0 + 100)
        self.assertTrue(self.ms.run_strong)
        self.strong(135)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.span(self.rows()[0]), (0.0, 135.0))

    def test_loading_late_but_inside_the_window_continues_only_if_evidence_returns_within_the_grace(self):
        mid = self.seed(0, 100)
        self.load(100 + 45 + 20)
        self.assertEqual(self.ms.cur["id"], mid)
        self.strong(170)  # 70 s after the last evidence: the old meeting ends, a new run begins
        self.assertEqual([(self.span(r), r["closed"]) for r in self.rows()], [((0.0, 100.0), 1)])
        self.feed(175, 190, 5, self.strong)
        self.assertEqual([self.span(r) for r in self.rows()], [(0.0, 100.0), (170.0, 190.0)])

    def test_a_stale_open_meeting_is_closed_not_continued(self):
        self.seed(0, 100)
        self.load(100 + 45 + 21)
        self.assertIsNone(self.ms.cur)
        self.assertEqual(self.rows()[0]["closed"], 1)

    def test_a_stale_too_short_meeting_is_discarded(self):
        self.seed(0, 30)
        self.load(500)
        self.assertEqual(self.rows(), [])

    def test_older_open_rows_left_by_a_crash_are_closed(self):
        a = self.seed(0, 100)
        b = self.seed(200, 400)
        self.load(410)
        self.assertEqual(self.ms.cur["id"], b)
        by = {r["id"]: r for r in self.rows()}
        self.assertEqual((by[a]["closed"], by[b]["closed"]), (1, 0))

    def test_manual_blocks_and_closed_meetings_are_never_adopted(self):
        self.seed(0, 100, app="manual")
        self.seed(0, 100, closed=1)
        self.load(110)
        self.assertIsNone(self.ms.cur)
        self.assertEqual([r["closed"] for r in self.rows()], [0, 1])

    def test_calendar_named_meeting_keeps_its_rank(self):
        self.seed(0, 100, calendar=json.dumps({"title": DAILY}))
        self.load(110)
        self.assertEqual(self.ms.rank, RANK_CALENDAR)

    def test_untitled_meeting_resumes_with_the_lowest_rank_so_a_title_can_still_arrive(self):
        self.seed(0, 100, title="Call", evidence=("mic", "speaker"))
        self.load(110)
        self.assertEqual(self.ms.rank, RANK_CALL)
        self.assertFalse(self.ms.run_strong)

    def test_corrupt_evidence_json_does_not_break_loading(self):
        mid = self.seed(0, 100)
        self.conn.execute("UPDATE meetings SET evidence = 'not json' WHERE id = ?", (mid,))
        self.load(110)
        self.assertEqual(self.ms.cur["id"], mid)
        self.assertEqual(self.ms.names, [])


class JsonTest(unittest.TestCase):
    def test_dumps_json_is_compact_sorted_and_keeps_unicode_readable(self):
        self.assertEqual(M.dumps_json({"b": 1, "a": "reunión"}), '{"a":"reunión","b":1}')
        self.assertEqual(M.dumps_json({"s": {1, 2}, "t": (1, 2)}), '{"s":[1,2],"t":[1,2]}')


# ------------------------------------------------------------------------------------- sessionizer integration


def teams_window(title: str, wid: int = 302) -> dict:
    return window(wid, title, "crx_ompifgpmddkgmclendfeacglnodjjndh", "chrome-ompifgpmddkgmclendfeacglnodjjndh-Default", 5100)


CODE = window(1, "main.c - atlas - atlas - Visual Studio Code", "code", "code", 4242)


class MeetingRigCase(unittest.TestCase):
    def setUp(self) -> None:
        handler = logging.NullHandler()      # a clock-step warning is expected in some tests: keep it off stderr
        logging.getLogger("kiply.sessionizer").addHandler(handler)
        self.addCleanup(logging.getLogger("kiply.sessionizer").removeHandler, handler)

    def rig(self, **kw) -> Rig:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r = Rig(tmp.name, **kw)
        self.addCleanup(r.close)
        return r

    def call(self, r: Rig, start: float, stop: float, *, windows=None, mic=True, speaker=True, focus=CODE, step=5.0,
             **kw) -> None:
        """Window heartbeats and signal snapshots every ``step`` seconds."""
        n = int(round((stop - start) / step))
        for i in range(n + 1):
            t = start + i * step
            r.w(t, focus, windows if windows is not None else [CODE])
            r.sig(t, mic=mic, speaker=speaker, **kw)


class SessionizerMeetingsTest(MeetingRigCase):
    def test_strong_background_window_makes_a_meeting_while_the_foreground_continues(self):
        r = self.rig()
        self.call(r, 0, 120, windows=[CODE, teams_window(f"{DAILY} | Microsoft Teams")])
        ms = r.meetings()
        self.assertEqual(len(ms), 1)
        self.assertEqual((ms[0]["app"], ms[0]["title"]), ("teams", DAILY))
        self.assertEqual(ms[0]["start"], 0.0)
        self.assertEqual(r.segs(), [(0.0, 120.0, "active", "vscode|project=atlas")])
        self.assertEqual(json.loads(ms[0]["evidence"]), ["title", "mic", "speaker"])

    def test_status_reports_the_open_meeting_and_clears_it_afterwards(self):
        r = self.rig()
        self.call(r, 0, 60, windows=[CODE, teams_window(f"{DAILY} | Microsoft Teams")])
        r.at(61)
        st = r.s.status()["meeting"]
        self.assertEqual(st, {"title": DAILY, "app": "teams", "since": r.ts(0)})
        self.assertEqual(r.s.status()["mic"]["active"], True)
        r.w(65, CODE, [CODE])
        r.sig(65.5, mic=False, speaker=False)
        for t in range(70, 140, 5):
            r.w(t, CODE, [CODE])
            r.sig(t + 0.5, mic=False, speaker=False)
        self.assertIsNone(r.s.status()["meeting"])
        self.assertEqual(r.meetings()[0]["closed"], 1)

    def test_meeting_ends_with_end_ts_at_the_last_evidence(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 100, windows=[CODE, tw])
        self.call(r, 105, 200, windows=[CODE])  # the Teams window closed
        ms = r.meetings()
        self.assertEqual(len(ms), 1)
        self.assertEqual((ms[0]["closed"], ms[0]["end"]), (1, 100.0))

    def test_weak_title_with_audio_becomes_a_meeting_only_after_two_minutes(self):
        r = self.rig()
        wk = teams_window("Weekly review | Microsoft Teams")
        self.call(r, 0, 110, windows=[CODE, wk])
        self.assertEqual(r.meetings(), [])
        self.call(r, 115, 125, windows=[CODE, wk])
        ms = r.meetings()
        self.assertEqual((len(ms), ms[0]["title"], ms[0]["start"]), (1, "Weekly review", 0.0))
        self.assertEqual(json.loads(ms[0]["evidence"]), ["mic", "speaker"])

    def test_weak_title_without_audio_is_not_a_meeting(self):
        r = self.rig()
        wk = teams_window("Weekly review | Microsoft Teams")
        self.call(r, 0, 300, windows=[CODE, wk], mic=False, speaker=False)
        self.assertEqual(r.meetings(), [])

    def test_a_dead_signal_poller_counts_as_no_audio_evidence(self):
        r = self.rig()
        wk = teams_window("Weekly review | Microsoft Teams")
        self.call(r, 0, 60, windows=[CODE, wk])  # audio fresh, no meeting yet (weak needs 120 s)
        for t in range(65, 300, 5):  # the poller stopped: windows keep arriving, the last snapshot goes stale
            r.w(t, CODE, [CODE, wk])
        self.assertEqual(r.meetings(), [])  # the evidence ended 20 s after the last snapshot, long before 120 s

    def test_a_strong_window_keeps_the_meeting_alive_without_any_signals(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        for t in range(0, 300, 5):
            r.w(t, CODE, [CODE, tw])
        ms = r.meetings()
        self.assertEqual((len(ms), ms[0]["end"], ms[0]["closed"]), (1, 295.0, 0))

    def test_native_zoom_call_without_a_title_is_a_call(self):
        r = self.rig()
        zoom = window(9, "Zoom Workplace", "zoom", "zoom", 9000)
        self.call(r, 0, 150, windows=[CODE, zoom], mic_binary="zoom", speaker_binary="zoom")
        # the Zoom window title is only weak; both streams belong to zoom so the weak rule applies after 120 s
        ms = r.meetings()
        self.assertEqual(len(ms), 1)
        self.assertEqual(ms[0]["app"], "zoom")

    def test_google_meet_tab_is_a_strong_hint_even_when_chrome_is_not_focused(self):
        r = self.rig()
        meet = [browser_window(1, [tab(1, "https://meet.google.com/abc-defg-hij", "Meet", active=True)], focused=True)]
        for t in range(0, 61, 5):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, 1)
            r.sig(t + 0.4, mic=True, speaker=True)   # the call itself: a room page is only a meeting while it is live
        ms = r.meetings()
        self.assertEqual((len(ms), ms[0]["app"]), (1, "meet"))
        self.assertEqual(r.segs(), [(0.0, 60.0, "active", "vscode|project=atlas")])

    def test_a_meet_tab_with_no_audio_at_all_is_not_a_meeting(self):
        r = self.rig()
        meet = [browser_window(1, [tab(1, "https://meet.google.com/abc-defg-hij", "Meet", active=True)], focused=True)]
        for t in range(0, 601, 5):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, 1)
        self.assertEqual(r.meetings(), [])

    def test_a_meet_tab_in_an_unfocused_window_without_any_audio_is_never_a_meeting(self):
        r = self.rig()
        meet = [browser_window(1, [tab(1, "https://meet.google.com/abc-defg-hij", "You left the meeting", active=True)],
                               focused=False)]
        for t in range(0, 3601, 10):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, None)
            r.sig(t + 0.4, mic=False, speaker=False)
        self.assertEqual(r.meetings(), [])
        self.assertEqual(r.segs(), [(0.0, 3600.0, "active", "vscode|project=atlas")])

    def test_a_call_with_audio_is_one_meeting_and_the_page_left_open_afterwards_does_not_extend_it(self):
        r = self.rig()
        meet = [browser_window(1, [tab(1, "https://meet.google.com/abc-defg-hij", "Meet", active=True)], focused=False)]
        for t in range(0, 1801, 10):             # a 30 minute call: Chrome microphone and speaker
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, None)
            r.sig(t + 0.4, mic=True, speaker=True)
        for t in range(1810, 7201, 10):          # two more hours of coding with the post-call page still open
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, None)
            r.sig(t + 0.4, mic=False, speaker=False)
        ms = r.meetings()
        self.assertEqual(len(ms), 1)
        self.assertEqual((ms[0]["app"], ms[0]["start"], ms[0]["closed"]), ("meet", 0.4, 1))   # the first audio sample
        # the end is the last corroborated evidence (the previous audio snapshot is still fresh for ~20 s), not the two
        # hours of post-call page that followed
        self.assertLessEqual(ms[0]["end"], 1811.0)
        self.assertGreaterEqual(ms[0]["end"], 1800.0)

    def test_a_silent_stretch_inside_a_real_call_does_not_split_it(self):
        r = self.rig()
        meet = [browser_window(1, [tab(1, "https://meet.google.com/abc-defg-hij", "Meet", active=True)], focused=False)]

        def beat(t, audio):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, None)
            r.sig(t + 0.4, mic=audio, speaker=audio)

        for t in range(0, 601, 10):
            beat(t, True)
        for t in range(610, 760, 10):             # 2.5 minutes of silence: everybody muted, a shared slide
            beat(t, False)
        for t in range(760, 1201, 10):
            beat(t, True)
        ms = r.meetings()
        self.assertEqual(len(ms), 1)
        self.assertEqual((ms[0]["start"], ms[0]["end"]), (0.4, 1200.4))

    def test_a_listen_only_call_with_an_audible_tab_and_no_signals_is_detected(self):
        r = self.rig()
        meet = [browser_window(1, [tab(1, "https://meet.google.com/abc-defg-hij", "Meet", active=True, audible=True)],
                               focused=False)]
        for t in range(0, 301, 10):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, None)
        self.assertEqual(len(r.meetings()), 1)

    def test_a_chrome_microphone_and_playback_with_an_idle_teams_tab_is_not_a_weak_meeting(self):
        r = self.rig()
        chat = [browser_window(1, [tab(1, "https://teams.microsoft.com/v2/", "Chat | Ana | Microsoft Teams",
                                       active=True)], focused=False, wtype="app")]
        for t in range(0, 1201, 10):              # voice typing in some other tab + a video: mic and speaker for 20 min
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, chat, None)
            r.sig(t + 0.4, mic=True, speaker=True)
        self.assertEqual(r.meetings(), [])

    def test_the_same_setup_with_an_audible_teams_tab_is_a_weak_meeting(self):
        r = self.rig()
        call = [browser_window(1, [tab(1, "https://teams.microsoft.com/v2/", "Weekly | Microsoft Teams",
                                       active=True, audible=True)], focused=False, wtype="app")]
        for t in range(0, 301, 10):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, call, None)
            r.sig(t + 0.4, mic=True, speaker=True)
        self.assertEqual(len(r.meetings()), 1)

    def test_incognito_meet_tab_is_ignored(self):
        r = self.rig()
        meet = [browser_window(1, [tab(1, "https://meet.google.com/abc-defg-hij", "Meet", active=True)], focused=True,
                               incognito=True)]
        for t in range(0, 61, 5):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, 1)
        self.assertEqual(r.meetings(), [])

    def test_a_background_meet_tab_that_is_not_active_nor_audible_is_ignored(self):
        r = self.rig()
        meet = [browser_window(1, [tab(1, "https://meet.google.com/abc-defg-hij", "Meet"),
                                   tab(2, "https://example.com/", "Other", active=True)], focused=True)]
        for t in range(0, 61, 5):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, 1)
        self.assertEqual(r.meetings(), [])

    def test_an_audible_background_meet_tab_counts(self):
        r = self.rig()
        meet = [browser_window(1, [tab(1, "https://meet.google.com/abc-defg-hij", "Meet", audible=True),
                                   tab(2, "https://example.com/", "Other", active=True)], focused=True)]
        for t in range(0, 61, 5):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, meet, 1)
        self.assertEqual(len(r.meetings()), 1)

    def test_window_hints_stop_counting_when_the_window_source_goes_quiet(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        for t in range(0, 61, 5):
            r.w(t, CODE, [CODE, tw])
        r.tick(120)  # the collector vanished: the Teams window is no longer evidence
        r.tick(130)
        ms = r.meetings()
        self.assertEqual((ms[0]["closed"], ms[0]["end"]), (1, 60.0))

    def test_meeting_continues_across_a_restart(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 100, windows=[CODE, tw])
        r.restart()
        self.call(r, 105, 160, windows=[CODE, tw])
        ms = r.meetings()
        self.assertEqual(len(ms), 1)
        self.assertEqual((ms[0]["start"], ms[0]["end"], ms[0]["closed"]), (0.0, 160.0, 0))

    def test_a_replayed_stale_first_sample_does_not_close_the_stored_meeting(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 100, windows=[CODE, tw])
        r.restart()
        r.clock.now = r.mono.now = r.t0 + 130
        r.s.on_window_sample(window_sample(r.ts(60), CODE, [CODE, tw]))  # the collector re-sends its queue: already stored
        self.assertEqual(r.s.stats["stale_dropped"], 1)
        self.call(r, 105, 160, windows=[CODE, tw])
        ms = r.meetings()
        self.assertEqual(len(ms), 1)
        self.assertEqual((ms[0]["start"], ms[0]["end"], ms[0]["closed"]), (0.0, 160.0, 0))

    def test_a_clock_step_back_ends_the_meeting_at_its_last_evidence_and_the_call_goes_on_as_a_new_one(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 100, windows=[CODE, tw])
        r.step_clock(-300.0)
        self.call(r, 110, 200, windows=[CODE, tw])
        rows = sorted((m["start"], m["end"], m["closed"]) for m in r.meetings())
        self.assertEqual(rows, [(-190.0, -100.0, 0), (0.0, 100.0, 1)])   # never a row that stays open into the "future"
        self.assertEqual(r.s.stats["clock_steps"], 1)

    def test_a_clock_step_back_while_the_daemon_is_down_closes_the_stored_meeting(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 100, windows=[CODE, tw])
        r.step_clock(-300.0)
        r.restart()
        self.call(r, 110, 200, windows=[CODE, tw])
        rows = sorted((m["start"], m["end"], m["closed"]) for m in r.meetings())
        self.assertEqual(rows, [(-190.0, -100.0, 0), (0.0, 100.0, 1)])

    def test_restart_after_a_long_outage_closes_the_old_meeting_and_starts_a_new_one(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 100, windows=[CODE, tw])
        r.restart()
        self.call(r, 400, 480, windows=[CODE, tw])
        ms = r.meetings()
        self.assertEqual([(m["start"], m["end"], m["closed"]) for m in ms], [(0.0, 100.0, 1), (400.0, 480.0, 0)])

    def test_pause_ends_the_meeting_at_its_last_evidence(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 100, windows=[CODE, tw])
        r.at(101)
        r.s.pause(r.ts(400))
        ms = r.meetings()
        self.assertEqual((ms[0]["closed"], ms[0]["end"]), (1, 100.0))
        self.assertIsNone(r.s.status()["meeting"])

    def test_disabled_meetings_ignore_everything(self):
        r = self.rig(cfg={"meetings": {"enabled": False}})
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 120, windows=[CODE, tw])
        self.assertEqual(r.meetings(), [])

    def test_tick_runs_the_grace_timer_without_any_new_sample(self):
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 100, windows=[CODE, tw], mic=False, speaker=False)
        r.w(105, CODE, [CODE])  # the Teams window closed: no more evidence from here on
        self.assertEqual(r.meetings()[0]["closed"], 0)
        r.sig(110, mic=False, speaker=False)
        r.tick(120)
        self.assertEqual(r.meetings()[0]["closed"], 0)
        r.tick(146)
        self.assertEqual((r.meetings()[0]["closed"], r.meetings()[0]["end"]), (1, 100.0))

    def test_unknown_signals_for_a_long_time_do_not_keep_a_meeting_alive(self):
        r = self.rig()
        wk = teams_window("Weekly review | Microsoft Teams")
        self.call(r, 0, 130, windows=[CODE, wk])
        self.assertEqual(len(r.meetings()), 1)
        for t in range(135, 400, 5):
            r.w(t, CODE, [CODE, wk])
            r.sig(t + 0.5, unknown=True)
        ms = r.meetings()
        self.assertEqual((ms[0]["closed"], ms[0]["end"] <= 135.0), (1, True))

    def test_meeting_rows_hold_no_window_titles_other_than_the_meeting_name(self):
        r = self.rig()
        secret = "SECRET-DOC-TITLE"
        win = window(1, secret + " - Visual Studio Code", "code", "code", 1)
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 60, windows=[win, tw], focus=win)
        blob = json.dumps(r.rows("meetings"))
        self.assertNotIn(secret, blob)

    def test_signals_before_any_window_sample_are_remembered(self):
        r = self.rig()
        r.sig(0, mic=True, speaker=True)
        r.at(1)
        self.assertEqual(r.s.status()["mic"]["active"], True)
        self.assertEqual(r.meetings(), [])

    def test_a_meeting_across_midnight_is_split_by_the_sessionizer(self):
        r = self.rig(hour=23)
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 3300, 3900, windows=[CODE, tw], step=20)
        self.assertEqual([m["day"] for m in r.meetings()], ["2026-12-02", "2026-12-03"])


# ---------------------------------------------------------------------- real enrich (skipped when absent)


try:
    import kiply.enrich as real_enrich  # noqa: E402
except Exception:  # noqa: BLE001
    real_enrich = None


@unittest.skipIf(real_enrich is None, "kiply.enrich is not available")
class RealEnrichMeetingsTest(MeetingRigCase):
    def rig(self, **kw) -> Rig:
        kw.setdefault("enrich", None)
        return super().rig(**kw)

    def test_the_real_enrich_names_the_teams_standup_and_builds_the_meeting_entity(self):
        real_enrich.reset_caches()
        r = self.rig()
        tw = teams_window(f"{DAILY} | Microsoft Teams")
        self.call(r, 0, 60, windows=[CODE, tw])
        self.assertEqual(r.meetings(), [])  # the real enrich rates a Teams title as weak: audio and 2 minutes are needed
        self.call(r, 65, 130, windows=[CODE, tw])
        ms = r.meetings()
        self.assertEqual(len(ms), 1)
        m = ms[0]
        self.assertEqual((m["app"], m["title"], m["start"]), ("teams", DAILY, 0.0))
        self.assertEqual(json.loads(m["evidence"]), ["mic", "speaker"])
        act = real_enrich.meeting_activity("teams", DAILY, r.cfg)
        self.assertEqual((m["label"], m["ctx_key"]), (act.label, act.ctx_key))
        self.assertEqual(json.loads(m["facets"])["track"], "meeting")

    def test_a_meet_window_title_without_the_extension_needs_audio(self):
        real_enrich.reset_caches()
        meet_win = window(7, "Meet - abc-defg-hij - Google Chrome", "google-chrome", "google-chrome", 5100)
        quiet, loud = self.rig(), self.rig()
        for t in range(0, 301, 10):
            quiet.w(t, CODE, [CODE, meet_win])
            quiet.sig(t + 0.4, mic=False, speaker=False)
            loud.w(t, CODE, [CODE, meet_win])
            loud.sig(t + 0.4, mic=True, speaker=True)
        self.assertEqual(quiet.meetings(), [])
        self.assertEqual(len(loud.meetings()), 1)

    def test_a_zoom_launcher_page_and_a_left_meeting_page_left_open_are_not_meetings(self):
        real_enrich.reset_caches()
        r = self.rig()
        tabs = [browser_window(1, [tab(1, "https://zoom.us/j/81234567890", "Launching...", active=True)], focused=False),
                browser_window(2, [tab(2, "https://meet.google.com/abc-defg-hij", "You left the meeting", active=True)],
                               focused=False)]
        for t in range(0, 1801, 10):
            r.w(t, CODE, [CODE])
            r.b(t + 0.2, tabs, None)
        self.assertEqual(r.meetings(), [])

    def test_the_real_enrich_hint_for_meet_and_zoom(self):
        real_enrich.reset_caches()
        h = real_enrich.meeting_hint({"id": 1, "wm_class": "zoom", "app_id": "zoom", "title": "Zoom Meeting"}, None, config.DEFAULTS)
        self.assertIsInstance(h, dict)
        self.assertIn(h.get("strength"), ("strong", "weak"))


if __name__ == "__main__":
    unittest.main()
