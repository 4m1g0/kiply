"""The daily digest (``notifications.daily_digest``, SPEC 5.6): off by default, once a day at its time, through the sessionizer's
notifier; skipped when nothing was tracked or on a day the tracking schedule does not include; postponed while the session is
locked. Driven with the tracker's injected clock and a captured notifier: nothing runs ``notify-send``.

Run: ``python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_digest.py'``
"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from serverkit import THU, TUE, WED, WP_A, Clock, Harness, at  # noqa: E402
from test_app import FakePoller, wait_for  # noqa: E402
from kiply import app, config, digest, resolver  # noqa: E402

ATLAS = {"app": "vscode", "project": "atlas"}
SAT = "2026-12-05"


class DigestCase(unittest.TestCase):
    """Thursday 2026-12-03: atlas 09:00-11:30 (assigned to APEX-17 for the day), harbor 12:00-13:00, two chrome sites."""

    background = False

    def setUp(self) -> None:
        self.notes: list[tuple[str, str]] = []
        self.locked: bool | None = False
        kwargs = {"sessionizer_kwargs": {"notifier": lambda title, body: self.notes.append((title, body)),
                                         "lock_check": lambda: self.locked}}
        if self.background:
            kwargs.update(poller_factory=FakePoller, tick_interval=0.01, supervise_interval=0.01)
        self.h = Harness(self, fake_op=True, clock=Clock(at(THU, 17, 0)), background=self.background, tracker_kwargs=kwargs)
        self.h.add_segment(at(THU, 9), at(THU, 11, 30))
        self.h.add_segment(at(THU, 12), at(THU, 13), project="harbor")
        self.h.add_segment(at(THU, 14), at(THU, 14, 20), app="chrome", facets={"domain": "github.com"},
                           ctx_key="chrome|domain=github.com", label="Chrome · github.com")
        self.h.add_segment(at(THU, 14, 20), at(THU, 14, 25), app="chrome", facets={"domain": "docs.acme.example"},
                           ctx_key="chrome|domain=docs.acme.example", label="Chrome · docs.acme.example")
        self.assign(THU)
        resolver.invalidate_caches()

    def assign(self, day: str) -> None:
        r = self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [dict(ATLAS)],
                                        "scope": {"from": day, "to": day}, "wp": {"id": WP_A}})
        self.assertEqual(r.status, 200, r.text[:300])

    def turn_on(self, at_time: str = "18:00", **extra) -> None:
        patch = {"notifications": {"daily_digest": True, "daily_digest_time": at_time}}
        patch.update(extra)
        self.assertEqual(self.h.request("PUT", "/api/settings", patch).status, 200)

    def run_at(self, day: str, hh: int, mm: int, ss: float = 0) -> str | None:
        self.h.clock.t = at(day, hh, mm, ss)
        return self.h.tracker.digest_once()


class TriggerTest(DigestCase):
    def test_off_by_default(self):
        self.assertEqual(config.DEFAULTS["notifications"], {"daily_digest": False, "daily_digest_time": "18:00"})
        self.assertIsNone(self.run_at(THU, 18, 30))
        self.assertEqual(self.notes, [])

    def test_once_a_day_at_its_time(self):
        self.turn_on("18:00")
        self.assertIsNone(self.run_at(THU, 17, 59, 59.9))
        self.assertEqual(self.notes, [])
        self.assertEqual(self.run_at(THU, 18, 0), "sent")
        self.assertEqual(len(self.notes), 1)
        for later in ((18, 1), (21, 0), (23, 59)):
            self.assertIsNone(self.run_at(THU, *later))
        self.assertEqual(len(self.notes), 1, "once a day")

    def test_a_restart_does_not_send_it_again(self):
        self.turn_on("18:00")
        self.assertEqual(self.run_at(THU, 18, 5), "sent")
        second = app.Tracker(clock=self.h.clock, background=False, db_path=self.h.tracker.db_path,
                             sessionizer_kwargs={"notifier": lambda t, b: self.notes.append((t, b)), "lock_check": lambda: False})
        second.start(self.h.port)
        self.addCleanup(second.stop)
        self.assertIsNone(second.digest_once())
        self.assertEqual(len(self.notes), 1)

    def test_nothing_tracked_is_skipped_and_stays_decided(self):
        self.turn_on("18:00")
        self.assertEqual(self.run_at(WED, 18, 0), "skipped")
        self.assertEqual(self.notes, [])
        self.h.add_segment(at(WED, 18, 10), at(WED, 18, 40))
        resolver.invalidate_caches()
        self.assertIsNone(self.run_at(WED, 19, 0), "the day was decided at 18:00")
        self.assertEqual(self.notes, [])

    def test_idle_time_alone_is_nothing_tracked(self):
        self.turn_on("18:00")
        self.h.add_segment(at(WED, 9), at(WED, 12), app="idle", kind="idle")
        resolver.invalidate_caches()
        self.assertEqual(self.run_at(WED, 18, 0), "skipped")

    def test_a_day_outside_the_tracking_schedule_is_skipped(self):
        self.turn_on("18:00", tracking={"schedule": {"enabled": True, "days": ["mon", "tue", "wed", "fri"]}})
        self.assertEqual(self.run_at(THU, 18, 0), "skipped", "Thursday is not a schedule day, even with time tracked")
        self.assertEqual(self.notes, [])
        self.turn_on("18:00", tracking={"schedule": {"enabled": True, "days": ["thu"], "start": "08:00", "end": "17:00"}})
        self.assertIsNone(self.run_at(THU, 18, 30), "already decided today")

    def test_a_schedule_day_still_gets_it_after_the_schedule_ended(self):
        self.turn_on("18:00", tracking={"schedule": {"enabled": True, "days": ["thu"], "start": "08:00", "end": "17:00"}})
        self.assertEqual(self.run_at(THU, 18, 0), "sent")

    def test_while_locked_it_waits_for_the_unlock(self):
        self.turn_on("18:00")
        self.locked = True
        self.assertEqual(self.run_at(THU, 18, 0), "locked")
        self.assertEqual(self.run_at(THU, 18, 1), "locked")
        self.assertEqual(self.notes, [])
        self.locked = None  # unknown: sent anyway (loginctl may be missing)
        self.assertEqual(self.run_at(THU, 18, 2), "sent")
        self.assertEqual(len(self.notes), 1)

    def test_a_bad_time_never_sends(self):
        cfg = config.deep_merge(config.DEFAULTS, {"notifications": {"daily_digest": True, "daily_digest_time": "25:00"}})
        self.assertIsNone(digest.due(cfg, at(THU, 23, 0)))
        r = self.h.request("PUT", "/api/settings", {"notifications": {"daily_digest_time": "6pm"}})
        self.assertEqual((r.status, r.error_code), (400, "bad_settings"))


class MessageTest(DigestCase):
    def test_what_it_says(self):
        self.turn_on("18:00")
        self.assertEqual(self.run_at(THU, 18, 0), "sent")
        ((title, body),) = self.notes
        self.assertEqual(title, "Kiply: your day")
        lines = body.split("\n")
        self.assertEqual(lines[0], "Tracked 3 h 55 min: 2 h 30 min assigned, 1 h 25 min unassigned.")
        self.assertEqual(lines[1], "Most time: VS Code · atlas 2 h 30 min; VS Code · harbor 1 h; Chrome · github.com 20 min.")
        self.assertEqual(lines[2], "Ready to push: 2 h 30 min assigned and not pushed yet.")
        self.assertNotIn("docs.acme.example", body, "only the top 3 contexts")

    def test_ready_to_push_counts_the_earlier_days_too(self):
        self.h.add_segment(at(TUE, 9), at(TUE, 10))
        self.assign(TUE)
        resolver.invalidate_caches()
        self.turn_on("18:00")
        self.run_at(THU, 18, 0)
        self.assertIn("Ready to push: 3 h 30 min assigned and not pushed yet over 2 days.", self.notes[0][1])

    def test_nothing_assigned(self):
        s = {"tracked_s": 600, "assigned_s": 0, "unassigned_s": 600, "ignored_s": 0, "top": [], "ready_s": 0, "ready_days": 0}
        self.assertEqual(digest.message(s)[1], "Tracked 10 min: 0 min assigned, 10 min unassigned.\nNothing is waiting to be pushed.")

    def test_long_labels_are_cut(self):
        long = "Chrome · " + "very-long-subdomain." * 5 + "acme.example"
        self.h.add_segment(at(THU, 15), at(THU, 18), app="chrome", facets={"domain": "x.acme.example"},
                           ctx_key="chrome|domain=x.acme.example", label=long)
        resolver.invalidate_caches()
        s = digest.summary(self.h.db(), config.load(), THU, enrich=self.h.tracker.enrich)
        self.assertEqual(len(s["top"][0]["label"]), digest.LABEL_MAX)
        self.assertTrue(s["top"][0]["label"].endswith("…"))

    def test_fmt(self):
        self.assertEqual([digest.fmt(x) for x in (0, 29, 31, 3600, 3660, 27900)], ["0 min", "0 min", "1 min", "1 h", "1 h 1 min", "7 h 45 min"])


class LoopTest(DigestCase):
    """The helper thread: the real loop with a short interval sends exactly one notification for the day."""

    background = True

    def setUp(self) -> None:
        FakePoller.instances = []
        p = mock.patch.object(app, "DIGEST_CHECK_S", 0.01)
        p.start()
        self.addCleanup(p.stop)
        super().setUp()

    def test_the_digest_thread_sends_once(self):
        self.assertIn("kiply-digest", {t.name for t in threading.enumerate()})
        self.h.clock.t = at(THU, 18, 30)
        self.turn_on("18:00")
        digests = lambda: [n for n in self.notes if n[0] == digest.TITLE]  # noqa: E731 (the outage notice uses the notifier too)
        self.assertTrue(wait_for(lambda: len(digests()) >= 1))
        self.h.clock.t = at(THU, 18, 31)
        threading.Event().wait(0.1)  # about ten more checks
        self.assertEqual(len(digests()), 1, self.notes)
        self.assertEqual(digest.last_day(self.h.db()), THU)


if __name__ == "__main__":
    unittest.main()
