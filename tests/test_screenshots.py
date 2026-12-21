"""Screenshots of the activity in front (SPEC 5.5): when the daemon asks for one, what it keeps, how it is bounded."""

from __future__ import annotations

import base64
import os
import stat
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from serverkit import Harness, at  # noqa: E402

from kiply import config, screenshots  # noqa: E402

DAY = "2026-12-03"


def fake_jpeg(width: int, height: int, pad: int = 64) -> bytes:
    """The markers a JPEG starts and ends with and a baseline frame header: all ``screenshots.jpeg_size`` reads."""
    sof = b"\xff\xc0\x00\x11\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x03" + b"\x01\x22\x00" * 3
    sos = b"\xff\xda\x00\x0c\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    return b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + sof + sos + b"\x55" * pad + b"\xff\xd9"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class JpegSizeTest(unittest.TestCase):
    def test_reads_the_frame_header(self):
        self.assertEqual(screenshots.jpeg_size(fake_jpeg(1280, 720)), (1280, 720))

    def test_refuses_what_is_not_a_jpeg(self):
        for data in (b"", b"\x89PNG\r\n\x1a\n" + b"0" * 40, fake_jpeg(10, 10)[:-2], b"\xff\xd8\xff\xda\x00\x02\xff\xd9",
                     b"\xff\xd8\xff\xc0\x00\x11\x08\x00\x00\x00\x00" + b"\x00" * 12 + b"\xff\xd9"):
            self.assertIsNone(screenshots.jpeg_size(data), data[:12])


class ShooterCase(unittest.TestCase):
    """The daemon's side over HTTP: the window samples of a GNOME extension, the answers, the uploads."""

    def setUp(self) -> None:
        self.h = Harness(self)
        self.h.clock.t = at(DAY, 10)
        config.update({"screenshots": {"enabled": True}})

    def sample(self, title="main.c - atlas - Visual Studio Code", wid=1, idle_ms=100, wm_class="code", **kw) -> dict:
        resp = self.h.post("/api/ingest/window", self.h.window_payload(title=title, wid=wid, idle_ms=idle_ms,
                                                                       wm_class=wm_class, **kw), token="ingest")
        self.assertEqual(resp.status, 200, resp.text[:300])
        return resp.json

    def run_for(self, seconds: float, step: float = 5, **kw) -> list[dict]:
        """Window samples every ``step`` seconds; the screenshot requests they were answered with."""
        asked = []
        end = self.h.clock() + seconds
        while self.h.clock() < end:
            self.h.clock.advance(step)
            answer = self.sample(**kw)
            if "screenshot" in answer:
                asked.append(answer["screenshot"])
        return asked

    def until_asked(self, limit: float = 30 * 60, step: float = 5, **kw) -> dict | None:
        """Window samples every ``step`` seconds until one is answered with a screenshot request (None after ``limit``)."""
        end = self.h.clock() + limit
        while self.h.clock() < end:
            self.h.clock.advance(step)
            answer = self.sample(**kw)
            if "screenshot" in answer:
                return answer["screenshot"]
        return None

    def upload(self, req: dict, *, image: bytes | None = None, fields: dict | None = None):
        body = {"id": req["id"], "window_id": req["window_id"], "full": b64(image or fake_jpeg(1280, 720)),
                "thumb": b64(fake_jpeg(320, 180))}
        body.update(fields or {})
        return self.h.post("/api/ingest/screenshot", body, token="ingest")

    def rows(self) -> list[dict]:
        conn = self.h.db()
        screenshots.ensure_schema(conn)
        return [dict(r) for r in conn.execute("SELECT * FROM kiply_screenshots ORDER BY ts")]

    @property
    def root(self) -> Path:
        return self.h.root / "data" / "screenshots"


class WhenTest(ShooterCase):
    def test_off_by_default_nothing_is_ever_asked(self):
        config.update({"screenshots": {"enabled": False}})
        self.assertEqual(self.run_for(600), [])
        self.assertIs(config.DEFAULTS["screenshots"]["enabled"], False)

    def test_asked_once_the_activity_has_been_in_front_for_a_while_then_every_interval(self):
        self.sample()
        first = self.run_for(25)
        self.assertEqual(first, [], "not at the moment of an Alt+Tab")
        (req,) = self.run_for(10)
        self.assertEqual(req["window_id"], "1")
        self.assertEqual((req["max_width"], req["thumb_width"]), (screenshots.MAX_WIDTH, screenshots.THUMB_WIDTH))
        self.assertEqual(self.upload(req).json, {"ok": True, "stored": True, "id": req["id"]})
        self.assertEqual(self.run_for(14 * 60), [], "the same activity: not before the interval")
        self.assertEqual(len(self.run_for(90)), 1, "15 minutes later, the next one")

    def test_a_new_activity_gets_its_own_but_never_two_within_the_minimum_gap(self):
        self.sample()
        (req,) = self.run_for(35)
        self.upload(req)
        other = {"title": "Pull request #482 - Google Chrome", "wid": 2, "wm_class": "google-chrome"}
        self.assertEqual(self.run_for(60, **other), [], "a new activity, but the last screenshot was a minute ago")
        self.assertEqual(len(self.run_for(65, **other)), 1)

    def test_never_private_time_idle_time_or_an_excluded_app(self):
        config.update({"tracking": {"ignore_apps": ["keepassxc"]}})
        self.sample(wm_class="keepassxc", title="Database - KeePassXC")
        self.assertEqual(self.run_for(120, wm_class="keepassxc", title="Database - KeePassXC"), [])
        self.assertEqual(self.run_for(120, idle_ms=90_000), [], "nobody at the keyboard")
        config.update({"screenshots": {"exclude_apps": ["code"]}})
        self.assertEqual(self.run_for(120), [])
        config.update({"screenshots": {"exclude_apps": ["vscode"]}})  # Kiply's own app name works too
        self.assertEqual(self.run_for(120), [])

    def test_never_while_paused_or_locked(self):
        self.sample()
        self.h.post("/api/pause", {"minutes": 30})
        self.assertEqual(self.run_for(300), [])
        self.h.post("/api/pause", {"resume": True})
        self.assertEqual(self.run_for(120, locked=True), [])

    def test_one_request_at_a_time_and_an_unanswered_one_is_not_repeated_every_sample(self):
        self.sample()
        (req,) = self.run_for(35)
        self.assertEqual(self.run_for(100), [], "nothing came back, the gap still holds")


class UploadTest(ShooterCase):
    def asked(self) -> dict:
        self.sample()
        (req,) = self.run_for(35)
        return req

    def test_stored_as_private_files_with_the_activity(self):
        req = self.asked()
        self.upload(req)
        (row,) = self.rows()
        self.assertEqual((row["id"], row["day"], row["app"], row["ctx_key"], row["width"], row["height"]),
                         (req["id"], DAY, "vscode", "vscode|project=atlas", 1280, 720))
        full, thumb = self.root / DAY / f"{req['id']}.jpg", self.root / DAY / f"{req['id']}.thumb.jpg"
        self.assertEqual(full.read_bytes(), fake_jpeg(1280, 720))
        self.assertEqual(thumb.read_bytes(), fake_jpeg(320, 180))
        for path, mode in ((self.root, 0o700), (self.root / DAY, 0o700), (full, 0o600), (thumb, 0o600)):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode, path)

    def test_an_upload_must_answer_the_open_request_once(self):
        req = self.asked()
        self.assertEqual(self.upload(dict(req, id="0" * 24)).error_code, "no_request")
        self.assertEqual(self.upload(req).status, 200)
        self.assertEqual(self.upload(req).error_code, "no_request", "single use")

    def test_an_expired_request_is_refused(self):
        req = self.asked()
        self.h.clock.advance(31)
        self.assertEqual(self.upload(req).error_code, "no_request")

    def test_malformed_images_are_refused(self):
        cases = [{"full": "not base64!"}, {"full": b64(b"\x89PNG\r\n\x1a\n" + b"0" * 60)},
                 {"full": b64(fake_jpeg(1920, 1080))}, {"thumb": b64(fake_jpeg(640, 360))},
                 {"window_id": "2"}, {"full": b64(b"\xff" * (screenshots.MAX_FULL_BYTES + 1))}]
        self.sample()
        for over in cases:
            with self.subTest(over=str(over)[:60]):
                req = self.until_asked()
                resp = self.upload(req, fields=over)
                self.assertEqual((resp.status, resp.error_code), (400, "bad_payload"), resp.text[:200])
        self.assertEqual(self.rows(), [])

    def test_nothing_is_kept_when_the_activity_changed_since_the_request(self):
        req = self.asked()
        self.h.clock.advance(1)
        self.sample(title="Inbox - Google Chrome", wid=2, wm_class="google-chrome")
        self.h.clock.advance(5)
        self.sample(title="Inbox - Google Chrome", wid=2, wm_class="google-chrome")
        self.assertEqual(self.upload(req).json, {"ok": True, "stored": False, "reason": "changed"})
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.root.exists())

    def test_turned_off_meanwhile_refuses_the_upload(self):
        req = self.asked()
        config.update({"screenshots": {"enabled": False}})
        self.assertEqual(self.upload(req).error_code, "screenshots_off")


class ReadAndDeleteTest(ShooterCase):
    def take(self, n: int, image: bytes | None = None) -> list[str]:
        ids = []
        self.sample()
        for _ in range(n):
            req = self.until_asked()
            self.assertEqual(self.upload(req, image=image).json["stored"], True)
            ids.append(req["id"])
        return ids

    def test_listed_by_day_and_served_to_the_ui_only(self):
        (sid,) = self.take(1)
        out = self.h.get(f"/api/screenshots?day={DAY}").json
        self.assertTrue(out["enabled"])
        self.assertEqual([(s["id"], s["label"], s["width"]) for s in out["screenshots"]], [(sid, "VS Code · atlas", 1280)])
        self.assertEqual(out["usage"]["count"], 1)
        img = self.h.get(f"/api/screenshots/{sid}?size=thumb")
        self.assertEqual((img.status, img.headers["content-type"]), (200, "image/jpeg"))
        self.assertEqual(img.body, fake_jpeg(320, 180))
        self.assertEqual(self.h.get(f"/api/screenshots/{sid}").body, fake_jpeg(1280, 720))
        self.assertEqual(self.h.get(f"/api/screenshots/{sid}", token="ingest").status, 401)
        self.assertEqual(self.h.get(f"/api/screenshots/{sid}", token=None).status, 401)
        self.assertEqual(self.h.get("/api/screenshots/" + "f" * 24).status, 404)
        self.assertEqual(self.h.get(f"/api/screenshots/{sid}?size=huge").status, 400)

    def test_the_page_may_show_blob_images(self):
        csp = self.h.get("/api/screenshots").headers["content-security-policy"]
        self.assertIn("img-src 'self' data: blob:", csp)

    def test_delete_before_a_day_and_all(self):
        self.take(1)
        out = self.h.post("/api/screenshots/delete", {"before": DAY}).json
        self.assertEqual(out["deleted"], 0, "the day itself stays")
        out = self.h.post("/api/screenshots/delete", {"before": "2026-12-04"}).json
        self.assertEqual((out["deleted"], out["usage"]["count"]), (1, 0))
        self.assertEqual(list((self.root).glob("*/*.jpg")), [])
        self.take(1)
        self.assertEqual(self.h.post("/api/screenshots/delete", {"all": True}).json["deleted"], 1)
        self.assertFalse(self.root.exists())
        self.assertEqual(self.h.post("/api/screenshots/delete", {}).status, 400)

    def test_the_size_cap_drops_the_oldest(self):
        config.update({"screenshots": {"max_total_mb": 20}})
        ids = self.take(20, image=fake_jpeg(1280, 720, pad=1_200_000))
        kept = [r["id"] for r in self.rows()]
        self.assertLess(sum(r["bytes"] + r["thumb_bytes"] for r in self.rows()), 20 * 1024 * 1024)
        self.assertEqual(kept, ids[-len(kept):], "the newest are kept")
        self.assertEqual(len(list(self.root.glob("*/*.thumb.jpg"))), len(kept))

    def test_a_shorter_retention_applies_as_soon_as_it_is_saved(self):
        self.take(1)
        self.h.clock.advance(3 * 86400)
        resp = self.h.request("PUT", "/api/settings", {"screenshots": {"retention_days": 2}})
        self.assertEqual(resp.status, 200, resp.text[:200])
        self.assertEqual(self.rows(), [])

    def test_a_scrub_deletes_the_screenshots_of_matching_activities(self):
        self.take(1)
        dry = self.h.post("/api/maintenance/scrub", {"match": "atlas", "dry_run": True}).json
        self.assertEqual(dry["counts"]["screenshots"], 1)
        self.assertEqual(len(self.rows()), 1)
        self.h.post("/api/maintenance/scrub", {"match": "atlas", "confirm": True})
        self.assertEqual(self.rows(), [])
        self.assertEqual(list(self.root.glob("*/*.jpg")), [])

    def test_a_scrub_deletes_the_screenshots_taken_while_a_matching_title_was_in_front(self):
        # the activity is "VS Code · atlas": only the window title had the file name, and the screenshot shows it
        (sid,) = self.take(1)
        notes = {"title": "notes.md - atlas - Visual Studio Code", "wid": 2}
        self.sample(**notes)
        req = self.until_asked(**notes)
        self.assertEqual(self.upload(req).json["stored"], True)
        other = req["id"]
        self.assertEqual([r["id"] for r in self.rows()], [sid, other])
        dry = self.h.post("/api/maintenance/scrub", {"match": "main.c", "dry_run": True}).json
        self.assertEqual(dry["counts"]["screenshots"], 1)
        out = self.h.post("/api/maintenance/scrub", {"match": "main.c", "confirm": True}).json
        self.assertEqual(out["counts"]["screenshots"], 1)
        self.assertEqual([r["id"] for r in self.rows()], [other], "the shot of another title stays")
        self.assertEqual(sorted(p.name for p in self.root.glob("*/*.jpg")), [f"{other}.jpg", f"{other}.thumb.jpg"])

    def test_a_purge_takes_the_screenshots_of_the_purged_days(self):
        self.take(1)
        self.h.clock.advance(3 * 86400)
        dry = self.h.post("/api/maintenance/purge", {"before": "2026-12-04"}).json
        self.assertEqual(dry["screenshots"], 1)
        self.h.post("/api/maintenance/purge", {"before": "2026-12-04", "confirm": True})
        self.assertEqual(self.rows(), [])

    def test_the_daily_maintenance_applies_the_retention(self):
        config.update({"screenshots": {"retention_days": 1}})
        self.take(1)
        self.h.tracker.maintenance_once(now=self.h.clock() + 2 * 86400)
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
