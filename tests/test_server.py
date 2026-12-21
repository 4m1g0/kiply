"""Every endpoint of the HTTP API over real HTTP (docs/SPEC.md section 7 and docs/CONTRACT-ingest.md).

An in-process ``KiplyServer`` on an ephemeral loopback port, a real ``Tracker`` and sessionizer on a temp SQLite
file, and the fake OpenProject of ``tests/fake_op_server.py``. The security matrix of SPEC 6 lives in
``test_security_http.py``; this file covers behaviour: shapes, validation, the assign/undo/push flows and the way
failures of OpenProject surface.

Run: ``python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_server*.py'``
"""

import contextlib
import csv
import datetime as dt
import errno
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

from serverkit import (ACT_ENG, MON, THU, TUE, WED, WP_A, WP_B, WP_OTHER_SCOPE, Clock, Harness, at,  # noqa: E402
                       weekdays_before_today)
from kiply import config, openproject, pushplan, resolver, rules, timeutil  # noqa: E402
from kiply.sessionizer import Sessionizer  # noqa: E402

ATLAS = {"app": "vscode", "project": "atlas"}


def assign_body(**kw) -> dict:
    body = {"action": "assign", "persist": True, "clauses": [dict(ATLAS)], "wp": {"id": WP_A}}
    body.update(kw)
    return body


class ServerCase(unittest.TestCase):
    fake_op = False

    def setUp(self) -> None:
        self.h = Harness(self, fake_op=self.fake_op)

    def ok(self, resp, status: int = 200):
        self.assertEqual(resp.status, status, resp.text[:300])
        return resp.json

    def err(self, resp, status: int, code: str):
        self.assertEqual((resp.status, resp.error_code), (status, code), resp.text[:300])
        body = resp.json["error"]
        self.assertEqual(set(body), {"code", "message", "details"})
        return body


class OpCase(ServerCase):
    fake_op = True


# --------------------------------------------------------------------------- ingest


class IngestTests(ServerCase):
    def test_window_sample_is_recorded(self):
        out = self.ok(self.h.post("/api/ingest/window", self.h.window_payload(), token="ingest"))
        self.assertEqual(out, {"ok": True, "server_ts": self.h.clock(), "paused_until": None, "pause_reason": None})
        st = self.ok(self.h.get("/api/status"))
        self.assertTrue(st["tracker"]["window_source"]["connected"])
        self.assertEqual(st["tracker"]["current"]["app"], "vscode")
        self.assertEqual(st["tracker"]["current"]["ctx_key"], "vscode|project=atlas")

    def test_a_failed_store_is_a_503_the_collector_retries_not_a_200(self):
        """SEC-01: with the process out of file descriptors the sample was lost and the answer was still 200."""
        stats = self.h.tracker.sessionizer.stats

        def failures() -> int:  # a busy database is counted apart from other failures: the sum is what must grow
            return stats["errors"] + stats.get("storage_busy", 0)

        before = failures()
        for path, payload in (("/api/ingest/window", self.h.window_payload()),
                              ("/api/ingest/browser", self.h.browser_payload())):
            for exc in (OSError(errno.EMFILE, "Too many open files"), sqlite3.OperationalError("database is locked")):
                with mock.patch.object(Sessionizer, "_place", side_effect=exc):
                    r = self.h.post(path, payload, token="ingest")
                self.err(r, 503, "unavailable")
                self.assertEqual(r.headers.get("retry-after"), "2")
        self.assertEqual(failures(), before + 4)
        # the same samples are accepted once the failure is over: the tracker was resynchronised, not wedged
        self.ok(self.h.post("/api/ingest/window", self.h.window_payload(), token="ingest"))
        self.assertEqual(self.ok(self.h.get("/api/status"))["tracker"]["current"]["app"], "vscode")

    def test_a_poisoned_sample_is_still_acknowledged_and_counted(self):
        """A sample that can never be stored must not become a 5xx that the collector retries for ten minutes."""
        before = self.h.tracker.sessionizer.stats["errors"]
        for exc in (ValueError("never storable"), sqlite3.IntegrityError("NOT NULL constraint failed")):
            with mock.patch.object(Sessionizer, "_place", side_effect=exc):
                self.ok(self.h.post("/api/ingest/window", self.h.window_payload(), token="ingest"))
        self.assertEqual(self.h.tracker.sessionizer.stats["errors"], before + 2)

    def test_window_ts_bounds(self):
        now = self.h.clock()
        for ts in (now - 601, now + 6, 0, now - 86400 * 365):
            self.err(self.h.post("/api/ingest/window", self.h.window_payload(ts=ts), token="ingest"), 400, "bad_ts")
        for ts in (now - 599, now + 4):
            self.ok(self.h.post("/api/ingest/window", self.h.window_payload(ts=ts), token="ingest"))

    def test_window_ts_must_be_a_number(self):
        for ts in ("1796306400", None, True, [1], {"a": 1}):
            body = self.h.window_payload()
            body["ts"] = ts
            self.err(self.h.post("/api/ingest/window", body, token="ingest"), 400, "bad_payload")
        body = self.h.window_payload()
        del body["ts"]
        self.err(self.h.post("/api/ingest/window", body, token="ingest"), 400, "bad_payload")

    def test_window_idle_ms_bounds(self):
        for idle in (-1, 7 * 86400 * 1000 + 1, "5", True, [0]):
            self.err(self.h.post("/api/ingest/window", self.h.window_payload(idle_ms=idle), token="ingest"), 400,
                     "bad_payload")
        for idle in (None, 0, 7 * 86400 * 1000):
            self.ok(self.h.post("/api/ingest/window", self.h.window_payload(idle_ms=idle), token="ingest"))

    def test_window_list_limits(self):
        body = self.h.window_payload()
        body["windows"] = [body["focus"]] * 301
        self.err(self.h.post("/api/ingest/window", body, token="ingest"), 400, "bad_payload")
        body["windows"] = [body["focus"]] * 300
        self.ok(self.h.post("/api/ingest/window", body, token="ingest"))
        body["windows"] = "nope"
        self.err(self.h.post("/api/ingest/window", body, token="ingest"), 400, "bad_payload")
        body["windows"] = ["nope"]
        self.err(self.h.post("/api/ingest/window", body, token="ingest"), 400, "bad_payload")
        body["windows"] = None  # "could not enumerate": allowed
        self.ok(self.h.post("/api/ingest/window", body, token="ingest"))

    def test_window_locked_and_long_strings(self):
        body = self.h.window_payload(locked=True, title="t" * 5000)
        body["focus"]["wm_class"] = "c" * 5000
        self.ok(self.h.post("/api/ingest/window", body, token="ingest"))
        self.assertTrue(self.ok(self.h.get("/api/status"))["tracker"]["locked"])

    def test_long_titles_and_urls_are_cut_to_the_contract_limits_before_storage(self):
        h = self.h
        for back in (30, 20, 10, 0):
            h.post("/api/ingest/window", h.window_payload(ts=h.clock() - back, wm_class="mystery", title="t" * 5000,
                                                          reason="r" * 5000), token="ingest")
            h.post("/api/ingest/browser", h.browser_payload(ts=h.clock() - back, url="https://example.com/" + "a" * 5000,
                                                            title="x" * 5000), token="ingest")
        conn = h.db()
        self.assertEqual(conn.execute("SELECT MAX(LENGTH(title)) FROM segments WHERE app = 'other'").fetchone()[0], 512)
        self.assertEqual(conn.execute("SELECT MAX(LENGTH(title)) FROM tab_spans").fetchone()[0], 512)
        self.assertLessEqual(conn.execute("SELECT MAX(LENGTH(url)) FROM tab_spans").fetchone()[0], 2048)

    def test_window_sample_in_the_past_is_stored_as_a_segment(self):
        clock = self.h.clock
        for back in (30, 20, 10, 0):
            self.ok(self.h.post("/api/ingest/window", self.h.window_payload(ts=clock() - back), token="ingest"))
        self.h.tracker.sessionizer.flush()
        conn = self.h.db()
        rows = conn.execute("SELECT app, kind, end_ts - start_ts FROM segments").fetchall()
        self.assertEqual([(r[0], r[1]) for r in rows], [("vscode", "active")])
        self.assertAlmostEqual(rows[0][2], 30, delta=1)

    def test_browser_sample(self):
        out = self.ok(self.h.post("/api/ingest/browser", self.h.browser_payload(), token="ingest"))
        self.assertEqual(out["ok"], True)
        st = self.ok(self.h.get("/api/status"))
        self.assertTrue(st["tracker"]["browser_source"]["connected"])
        self.assertEqual(len(st["tracker"]["browser_source"]["instances"]), 1)
        snap = self.ok(self.h.get("/api/open"))
        items = [i for g in snap["groups"] for i in g["items"]]
        self.assertEqual([i["domain"] for i in items], ["github.com"])
        self.assertTrue(items[0]["id"].startswith("t:"))

    OUTLOOK_URL, OUTLOOK_TITLE = "https://outlook.office.com/mail/inbox/id/AAMk", "Mail - alice@corp.example - Outlook"

    def outlook_traffic(self, mail):
        """Four heartbeats of Chrome showing an Outlook tab (with ``mail`` when given) while the Chrome window has focus."""
        h = self.h
        out = None
        for back in (30, 20, 10, 0):
            body = h.browser_payload(ts=h.clock() - back, url=self.OUTLOOK_URL, title=self.OUTLOOK_TITLE)
            if mail is not None:
                body["windows"][0]["tabs"][0]["mail"] = mail
            out = self.ok(h.post("/api/ingest/browser", body, token="ingest"))
            self.ok(h.post("/api/ingest/window", h.window_payload(ts=h.clock() - back, wm_class="google-chrome",
                                                                  title=self.OUTLOOK_TITLE + " - Google Chrome"), token="ingest"))
        h.tracker.sessionizer.flush()
        return out

    def stored_outlook(self):
        conn = self.h.db()
        return [json.loads(r[0]) for r in conn.execute("SELECT facets FROM segments WHERE app = 'outlook'")]

    def test_outlook_message_is_stored_and_the_extension_is_told_it_may_send_it(self):
        out = self.outlook_traffic({"subject": "Quarterly numbers", "to": ["bob@example.net"], "from": "x@y.org", "body": "SECRET-BODY"})
        self.assertIs(out["mail_details"], True)
        facets = self.stored_outlook()
        self.assertEqual([(f["section"], f["subject"], f["to"]) for f in facets], [("mail", "Quarterly numbers", "bob@example.net")])
        self.assertNotIn("SECRET-BODY", json.dumps(facets), "unknown fields of the message are ignored")
        self.assertNotIn("alice@corp.example", json.dumps(facets))

    def test_outlook_message_switch_off_drops_it_at_the_door(self):
        self.ok(self.h.request("PUT", "/api/settings", {"tracking": {"mail_details": False}}))
        out = self.outlook_traffic({"subject": "SECRET-SUBJECT-3", "to": ["bob@example.net"]})
        self.assertIs(out["mail_details"], False)
        facets = self.stored_outlook()
        self.assertEqual([f["section"] for f in facets], ["mail"])
        self.assertNotIn("SECRET-SUBJECT", json.dumps(facets))
        self.assertNotIn("bob@example.net", json.dumps(facets))

    TEAMS_URL, TEAMS_TITLE = "https://teams.cloud.microsoft/v2/", "Calendar | Microsoft Teams"

    def teams_traffic(self, call):
        """Four heartbeats of the Teams PWA's browser window (with ``call`` when given), no microphone, no speaker."""
        h = self.h
        out = None
        for back in (30, 20, 10, 0):
            body = h.browser_payload(ts=h.clock() - back, url=self.TEAMS_URL, title=self.TEAMS_TITLE)
            if call is not None:
                body["windows"][0]["tabs"][0]["call"] = call
            out = self.ok(h.post("/api/ingest/browser", body, token="ingest"))
        return out

    def stored_calls(self):
        """What a reported call left in the sessionizer's view of the browser (the hint that starts a meeting)."""
        st = self.h.tracker.sessionizer
        return [tab.get("call") for rep in st._st.browser.values() for bw in rep["windows"] for tab in bw["tabs"]]

    def test_a_teams_call_is_accepted_and_the_extension_is_told_it_may_send_it(self):
        out = self.teams_traffic({"name": "test", "chat": "SECRET-CHAT", "people": ["x"]})
        self.assertIs(out["teams_call"], True)
        self.assertEqual(self.stored_calls(), [{"name": "test", "key": None, "title": None}], "only what is known is kept, whatever else the page says")

    def test_a_teams_call_is_dropped_at_the_door_when_meetings_are_off(self):
        self.ok(self.h.request("PUT", "/api/settings", {"meetings": {"enabled": False}}))
        out = self.teams_traffic({"name": "SECRET-NAME"})
        self.assertIs(out["teams_call"], False)
        self.assertEqual(self.stored_calls(), [None])

    def test_a_teams_call_that_is_junk_is_ignored_not_rejected(self):
        for junk in ("text", 5, ["a"], True):
            out = self.teams_traffic(junk)
            self.assertIs(out["ok"], True)
            self.assertEqual(self.stored_calls(), [None])

    def test_outlook_message_junk_is_ignored_not_rejected(self):
        for junk in ("text", 5, ["a"], {"subject": {"x": 1}, "to": "x"}, {"to": [1, None, {}]}):
            out = self.outlook_traffic(junk)
            self.assertIs(out["ok"], True)
        self.assertTrue(all("subject" not in f and "to" not in f for f in self.stored_outlook()))

    def test_browser_validation(self):
        for instance in ("", "a b", "x" * 65, "ü", None, 7, "../etc"):
            self.err(self.h.post("/api/ingest/browser", self.h.browser_payload(instance=instance), token="ingest"),
                     400, "bad_payload")
        body = self.h.browser_payload()
        body["windows"][0]["tabs"] = [{"id": i, "url": "https://example.com/", "title": "x"} for i in range(101)]
        self.err(self.h.post("/api/ingest/browser", body, token="ingest"), 400, "bad_payload")
        body["windows"][0]["tabs"] = "x"
        self.err(self.h.post("/api/ingest/browser", body, token="ingest"), 400, "bad_payload")
        body["windows"] = [{"tabs": [1]}]
        self.err(self.h.post("/api/ingest/browser", body, token="ingest"), 400, "bad_payload")
        body["windows"] = [dict(body["windows"][0]) for _ in range(301)]
        self.err(self.h.post("/api/ingest/browser", body, token="ingest"), 400, "bad_payload")
        self.err(self.h.post("/api/ingest/browser", self.h.browser_payload(ts=self.h.clock() - 700), token="ingest"),
                 400, "bad_ts")

    def test_browser_long_url_and_title_are_truncated_not_rejected(self):
        payload = self.h.browser_payload(url="https://example.com/" + "a" * 5000, title="t" * 5000)
        self.ok(self.h.post("/api/ingest/browser", payload, token="ingest"))

    def test_pause_via_ingest(self):
        now = self.h.clock()
        out = self.ok(self.h.post("/api/ingest/pause", {"action": "pause", "minutes": 5}, token="ingest"))
        self.assertEqual(out, {"ok": True, "paused_until": now + 300, "pause_reason": "manual"})
        self.assertEqual(self.ok(self.h.get("/api/status"))["paused_until"], now + 300)
        sample = self.ok(self.h.post("/api/ingest/window", self.h.window_payload(), token="ingest"))
        self.assertEqual(sample["paused_until"], now + 300)  # the collectors learn about the pause from every answer
        out = self.ok(self.h.post("/api/ingest/pause", {"action": "resume"}, token="ingest"))
        self.assertEqual(out, {"ok": True, "paused_until": None, "pause_reason": None})
        out = self.ok(self.h.post("/api/ingest/pause", {"action": "pause", "until": "tomorrow"}, token="ingest"))
        self.assertEqual(out["paused_until"], timeutil.next_midnight(now))

    def test_pause_via_ingest_validation(self):
        for body in ({}, {"action": "stop"}, {"action": "pause"}, {"action": "pause", "minutes": 0},
                     {"action": "pause", "minutes": 1441}, {"action": "pause", "minutes": "5"},
                     {"action": "pause", "minutes": True}, {"action": "pause", "minutes": 1.5},
                     {"action": "pause", "until": "next week"}):
            self.err(self.h.post("/api/ingest/pause", body, token="ingest"), 400,
                     "bad_payload" if body.get("action") not in ("pause",) else "bad_request")

    def test_health(self):
        out = self.ok(self.h.get("/api/health", token=None))
        self.assertEqual(set(out), {"ok", "version"})
        self.assertTrue(out["ok"])
        out = self.ok(self.h.get("/api/health", token="ingest"))
        self.assertEqual(out["authenticated"], True)
        self.err(self.h.get("/api/health", token=None, headers={"X-Kiply-Token": "wrong"}), 401, "bad_token")
        # the UI token is not an ingest token
        self.err(self.h.get("/api/health", token=None, headers={"X-Kiply-Token": self.h.ui_token}), 401,
                 "bad_token")

    def test_ingest_answers_401_only_for_a_bad_token(self):
        """The collectors retry on every status except 401, which they treat as 're-read the token'."""
        self.err(self.h.post("/api/ingest/window", self.h.window_payload(), token=None), 401, "bad_token")
        bad = self.h.request("POST", "/api/ingest/window", self.h.window_payload(), token=None,
                             headers={"X-Kiply-Token": "0" * 64})
        self.assertEqual(bad.status, 401)
        for resp in (self.h.post("/api/ingest/window", {"ts": "x"}, token="ingest"),
                     self.h.post("/api/ingest/window", None, token="ingest", raw_body=b"{not json"),
                     self.h.post("/api/ingest/window", self.h.window_payload(ts=0), token="ingest")):
            self.assertNotEqual(resp.status, 401)
            self.assertEqual(resp.status, 400)


# --------------------------------------------------------------------------- session, status, read views


class SessionTests(ServerCase):
    def test_nonce_is_exchanged_once(self):
        nonce = config.create_open_nonce()
        out = self.ok(self.h.post("/api/session", {"nonce": nonce}, token=None))
        self.assertEqual(out, {"token": self.h.ui_token})
        self.err(self.h.post("/api/session", {"nonce": nonce}, token=None), 401, "bad_nonce")

    def test_a_wrong_guess_does_not_burn_the_pending_nonce(self):
        """SEC-02: a local process looping POST /api/session with random nonces must not lock the user out."""
        nonce = config.create_open_nonce()
        for i in range(20):
            self.err(self.h.post("/api/session", {"nonce": ("g%02d" % i) * 8}, token=None), 401, "bad_nonce")
        self.assertEqual(self.ok(self.h.post("/api/session", {"nonce": nonce}, token=None)), {"token": self.h.ui_token})
        self.err(self.h.post("/api/session", {"nonce": nonce}, token=None), 401, "bad_nonce")  # still single use

    def test_nonce_validation(self):
        for body in ({}, {"nonce": ""}, {"nonce": "short"}, {"nonce": 12345678}, {"nonce": "a b c d e f g h"},
                     {"nonce": "x" * 129}, {"nonce": None}):
            self.err(self.h.post("/api/session", body, token=None), 400, "bad_request")

    def test_session_needs_no_token_but_still_a_local_origin(self):
        nonce = config.create_open_nonce()
        self.err(self.h.post("/api/session", {"nonce": nonce}, token=None,
                             headers={"Origin": "https://evil.example"}), 403, "bad_origin")
        self.ok(self.h.post("/api/session", {"nonce": nonce}, token=None,
                            headers={"Origin": f"http://127.0.0.1:{self.h.port}", "Sec-Fetch-Site": "same-origin"}))


class StatusTests(ServerCase):
    def test_shape(self):
        st = self.ok(self.h.get("/api/status"))
        for key in ("version", "now", "uptime_s", "paused_until", "tracker", "openproject", "setup", "paths", "warnings"):
            self.assertIn(key, st)
        self.assertEqual(st["now"], self.h.clock())
        self.assertEqual([r["id"] for r in st["setup"]],
                         ["daemon", "window_source", "browser_source", "openproject", "git_roots", "calendar", "vscode"])
        rows = {r["id"]: r for r in st["setup"]}
        self.assertEqual(rows["daemon"]["state"], "ok")
        self.assertEqual(rows["window_source"]["state"], "todo")
        self.assertEqual(rows["browser_source"]["state"], "optional")
        self.assertEqual(rows["openproject"]["state"], "todo")
        self.assertEqual(st["openproject"]["configured"], False)
        self.assertEqual(st["openproject"]["api_key_source"], None)
        self.assertEqual(st["tracker"]["current"], None)
        self.assertEqual(st["paths"]["db"], self.h.tracker.db_path)
        self.assertIsInstance(st["warnings"], list)

    VSCODE_ACTION = "Settings → Integrations → Set up VS Code"

    def vscode_row(self) -> dict:
        self.h.tracker.forget_vscode_setup()  # the card caches the row for a few seconds
        return {r["id"]: r for r in self.ok(self.h.get("/api/status"))["setup"]}["vscode"]

    def vscode_settings(self, text: str | None) -> Path:
        user = self.h.root / "vscode" / "User"
        user.mkdir(parents=True, exist_ok=True)
        path = user / "settings.json"
        if text is not None:
            path.write_text(text, encoding="utf-8")
        return path

    def test_the_vscode_row_is_optional_until_the_opt_in_is_applied_and_ok_after(self):
        """G2: the Finish-setup card never listed the VS Code opt-in (only ``kiply doctor`` did), so an untitled
        workspace was lumped as 'VS Code · Untitled' without the user ever being told where the fix is."""
        self.vscode_settings('{\n  "editor.fontSize": 14\n}\n')
        row = self.vscode_row()
        self.assertEqual((row["id"], row["state"], row["action"]), ("vscode", "optional", self.VSCODE_ACTION))
        self.assertEqual(set(row), {"id", "state", "detail", "action"})
        self.assertIn("window.title is not set", row["detail"])
        applied = self.ok(self.h.post("/api/integrations/vscode/apply", {"confirm": True}))
        self.assertTrue(applied["applied"])
        row = self.ok(self.h.get("/api/status"))["setup"][-1]  # no cache reset: applying makes the card flip at once
        self.assertEqual((row["id"], row["state"], row["action"]), ("vscode", "ok", None))
        self.assertEqual(row["detail"], "window.title is set")

    def test_the_vscode_row_is_ok_when_window_title_was_already_set(self):
        self.vscode_settings('{"window.title": "${dirty}${activeEditorShort}${separator}${rootName}"}')
        row = self.vscode_row()
        self.assertEqual((row["state"], row["action"]), ("ok", None))

    def test_the_vscode_row_stays_optional_and_offers_nothing_when_the_settings_cannot_be_used(self):
        """Not found, unparsable, not a JSON object or not a regular file: never ``ok``, never an error, and no action. The
        row used to point at 'Set up VS Code' for all of them, and the apply answered 409 vscode_not_applied."""
        self.assertFalse((self.h.root / "vscode" / "User").exists())
        row = self.vscode_row()  # no VS Code user directory at all: a machine without VS Code
        self.assertEqual((row["state"], row["action"]), ("optional", None))
        self.assertIn("not found", row["detail"])
        self.err(self.h.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")
        for text in ("{not json", "[1, 2]", "\x00\x01"):
            with self.subTest(text=text):
                self.vscode_settings(text)
                row = self.vscode_row()
                self.assertEqual((row["state"], row["action"]), ("optional", None))
                self.assertTrue(row["detail"])
                self.err(self.h.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")
        path = self.vscode_settings(None) / ".." / "settings.json"
        os.remove(path.resolve())
        path.resolve().mkdir()  # settings.json is a directory
        row = self.vscode_row()
        self.assertEqual((row["state"], row["action"]), ("optional", None))
        self.assertIn("regular file", row["detail"])
        self.err(self.h.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")

    def test_the_vscode_row_keeps_its_action_exactly_when_the_apply_can_be_done(self):
        self.vscode_settings("")  # an empty settings.json: the key can be added
        for text in ("", "{}", '{"editor.fontSize": 14}'):
            self.vscode_settings(text)
            row = self.vscode_row()
            self.assertEqual((row["state"], row["action"]), ("optional", self.VSCODE_ACTION), text)
            self.assertIn("window.title is not set", row["detail"])

    def test_a_window_title_that_does_not_name_the_workspace_is_not_done(self):
        """V-G2: any ``window.title`` counted as done ('window.title is set') although ``${activeEditorShort}`` alone never
        names the project, so the card said Done while the time stayed lumped. Done means the title holds ``${rootName}``,
        ``${folderName}`` or ``${folderPath}``. A title that is set is never changed by the apply, so no action is offered."""
        for text in ('{"window.title": "${activeEditorShort}"}', '{"window.title": "${dirty}${activeEditorShort}${separator}${appName}"}',
                     '{"window.title": "mine"}', '{"window.title": ""}', '{"window.title": 5}', '{"window.title": null}',
                     '{"window.title": "${rootNameShort}"}'):
            with self.subTest(text=text):
                self.vscode_settings(text)
                row = self.vscode_row()
                self.assertEqual((row["state"], row["action"]), ("optional", None))
                self.assertEqual(row["detail"], "window.title does not name the workspace folder")
                info = self.ok(self.h.get("/api/integrations/vscode"))
                self.assertEqual((info["has_window_title"], info["names_workspace"]), (True, False))
                self.err(self.h.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")
        for text in ('{"window.title": "${rootName}"}', '{"window.title": "${folderName}"}', '{"window.title": "x ${folderPath}"}',
                     '// mine\n{"window.title": "${activeEditorShort} - ${folderName} - ${appName}",}'):
            with self.subTest(text=text):
                self.vscode_settings(text)
                row = self.vscode_row()
                self.assertEqual((row["state"], row["action"], row["detail"]), ("ok", None, "window.title is set"))
                info = self.ok(self.h.get("/api/integrations/vscode"))
                self.assertEqual((info["has_window_title"], info["names_workspace"]), (True, True))
        self.vscode_settings("{}")
        info = self.ok(self.h.get("/api/integrations/vscode"))
        self.assertEqual((info["has_window_title"], info["names_workspace"]), (False, False))

    def test_the_vscode_row_copies_nothing_from_the_settings_file(self):
        marker = "secret-marker-0123"
        self.vscode_settings('{"some.extension.token": "%s", "editor.fontSize": 14}' % marker)
        row = self.vscode_row()
        self.assertNotIn(marker, json.dumps(row))
        self.assertNotIn(marker, self.h.get("/api/status").text)
        self.assertNotIn(str(self.h.root), json.dumps(row))

    def test_the_status_does_not_reread_the_vscode_settings_on_every_poll(self):
        self.vscode_settings("{}")
        self.vscode_row()
        with mock.patch.object(self.h.tracker.enrich, "vscode_setup_preview",
                               side_effect=AssertionError("re-read")) as preview:
            for _ in range(3):
                self.ok(self.h.get("/api/status"))
        preview.assert_not_called()

    def test_a_failing_vscode_check_cannot_break_the_status(self):
        self.h.tracker.forget_vscode_setup()
        with mock.patch.object(self.h.tracker.enrich, "vscode_setup_preview", side_effect=RuntimeError("boom")):
            row = {r["id"]: r for r in self.ok(self.h.get("/api/status"))["setup"]}["vscode"]
        self.assertEqual((row["state"], row["action"]), ("optional", self.VSCODE_ACTION))

    def test_setup_rows_follow_the_sources(self):
        self.ok(self.h.post("/api/ingest/window", self.h.window_payload(), token="ingest"))
        self.ok(self.h.post("/api/ingest/browser", self.h.browser_payload(), token="ingest"))
        rows = {r["id"]: r for r in self.ok(self.h.get("/api/status"))["setup"]}
        self.assertEqual(rows["window_source"]["state"], "ok")
        self.assertEqual(rows["browser_source"]["state"], "ok")
        self.assertIn("1 browser profile", rows["browser_source"]["detail"])

    def test_current_assignment_is_live(self):
        h = self.h
        for back in (40, 30, 20, 10, 0):
            self.ok(h.post("/api/ingest/window", h.window_payload(ts=h.clock() - back), token="ingest"))
        self.assertIsNone(self.ok(h.get("/api/status"))["tracker"]["current"]["assignment"])
        out = self.ok(h.post("/api/assign", {"action": "ignore", "persist": True, "clauses": [dict(ATLAS)]}))
        self.assertTrue(out["rule"]["id"])
        h.tracker._assignment_cache = None
        cur = self.ok(h.get("/api/status"))["tracker"]["current"]
        self.assertEqual(cur["assignment"]["action"], "ignore")

    def test_openproject_block_never_carries_the_key(self):
        h = Harness(self, fake_op=True)
        st = h.get("/api/status")
        self.assertNotIn(h.fake.api_key, st.text)
        self.assertEqual(st.json["openproject"]["configured"], True)
        self.assertEqual(st.json["openproject"]["api_key_source"], "secrets")
        self.assertEqual(st.json["openproject"]["user"], None)  # /api/status never calls OpenProject
        self.assertEqual(h.fake.requests, [])

    def test_a_good_call_teaches_the_status_who_the_user_is(self):
        h = Harness(self, fake_op=True)
        self.ok(h.get("/api/op/work-packages/4217"))
        st = self.ok(h.get("/api/status"))
        self.assertEqual(st["openproject"]["user"]["name"], "Jane Doe")
        rows = {r["id"]: r for r in st["setup"]}
        self.assertEqual(rows["openproject"], {"id": "openproject", "state": "ok", "detail": "Connected as Jane Doe",
                                               "action": None})

    def test_rejected_key_turns_the_row_into_an_error(self):
        h = Harness(self, fake_op=True)
        h.fake.inject("status", method="GET", path=r"/work_packages", times=None, code=401)
        self.err(h.get("/api/op/work-packages/4217"), 502, "op_auth")
        rows = {r["id"]: r for r in self.ok(h.get("/api/status"))["setup"]}
        self.assertEqual(rows["openproject"]["state"], "error")

    def test_config_error_is_reported_as_a_warning(self):
        config.config_file().write_text("{not json", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):  # load_cached() prints a one-line notice
            st = self.ok(self.h.get("/api/status"))
        self.assertTrue(any("config.json is invalid" in w for w in st["warnings"]))


class DayViewTests(ServerCase):
    def test_day_days_activities(self):
        self.h.add_segment(at(TUE, 9), at(TUE, 11))
        day = self.ok(self.h.get(f"/api/day?date={TUE}"))
        self.assertEqual(day["date"], TUE)
        self.assertEqual(day["totals"]["tracked_s"], 7200)
        self.assertEqual(day["slices"][0]["label"], "VS Code · atlas")
        days = self.ok(self.h.get(f"/api/days?from={MON}&to={THU}"))["days"]
        self.assertEqual([d["date"] for d in days], [MON, TUE, WED, THU])
        self.assertEqual(days[1]["tracked_s"], 7200)
        tree = self.ok(self.h.get(f"/api/activities?from={MON}&to={THU}"))
        self.assertEqual(tree["groups"][0]["nodes"][0]["ctx_key"], "vscode|project=atlas")

    def test_activities_of_a_time_window(self):
        """The Day view asks for what a selected range contains: the same tree, cut to start..end (epoch seconds)."""
        self.h.add_segment(at(TUE, 9), at(TUE, 11))
        whole = self.ok(self.h.get(f"/api/activities?from={TUE}&to={TUE}"))["groups"][0]["nodes"][0]
        self.assertEqual(whole["seconds"], 7200)
        part = self.ok(self.h.get(f"/api/activities?from={TUE}&to={TUE}&start={at(TUE, 9) + 600}&end={at(TUE, 9) + 1800}"))
        self.assertEqual(part["groups"][0]["nodes"][0]["seconds"], 1200)
        empty = self.ok(self.h.get(f"/api/activities?from={TUE}&to={TUE}&start={at(TUE, 12)}&end={at(TUE, 13)}"))
        self.assertEqual(empty["groups"], [])
        base = f"/api/activities?from={TUE}&to={TUE}"
        for q in ("&start=1", "&end=1", "&start=x&end=2", f"&start=5&end=5", "&start=9&end=3", "&start=nan&end=5", "&start=0&end=inf"):
            self.err(self.h.get(base + q), 400, "bad_request")

    def test_range_validation(self):
        bad = ("", "x", "2026-13-01", "2026-02-30", "26-12-01", "2026-12-1", "1999-12-31", "2101-01-01",
               "2026-12-01T00:00", "２０２６-12-01")
        for value in bad:
            self.err(self.h.get("/api/day?date=" + quote(value, safe="")), 400, "bad_range")
        self.err(self.h.get("/api/day"), 400, "bad_range")
        self.err(self.h.get(f"/api/days?from={THU}&to={MON}"), 400, "bad_range")
        self.err(self.h.get("/api/days?from=2025-01-01&to=2026-12-03"), 400, "bad_range")  # more than 400 days
        self.err(self.h.get("/api/activities?from=2000-01-01&to=2100-12-31"), 400, "bad_range")
        self.err(self.h.get("/api/days?from=2026-12-01"), 400, "bad_range")
        self.ok(self.h.get("/api/days?from=2025-11-04&to=2026-12-08"))  # exactly 400 days

    def test_dismiss(self):
        self.h.add_segment(at(TUE, 9), at(TUE, 10))
        self.assertEqual(self.ok(self.h.post(f"/api/days/{TUE}/dismiss", {"dismissed": True})),
                         {"date": TUE, "dismissed": True})
        self.assertTrue(self.ok(self.h.get(f"/api/day?date={TUE}"))["dismissed"])
        self.assertTrue(self.ok(self.h.get(f"/api/days?from={TUE}&to={TUE}"))["days"][0]["dismissed"])
        self.ok(self.h.post(f"/api/days/{TUE}/dismiss", {"dismissed": False}))
        self.assertFalse(self.ok(self.h.get(f"/api/day?date={TUE}"))["dismissed"])

    def test_dismiss_validation(self):
        for body in ({}, {"dismissed": "yes"}, {"dismissed": 1}, {"dismissed": "true"}, {"dismissed": None}):
            self.err(self.h.post(f"/api/days/{TUE}/dismiss", body), 400, "bad_request")
        self.err(self.h.post("/api/days/2026-02-30/dismiss", {"dismissed": True}), 400, "bad_range")

    def test_open_snapshot(self):
        self.ok(self.h.post("/api/ingest/window", self.h.window_payload(), token="ingest"))
        snap = self.ok(self.h.get("/api/open"))
        self.assertEqual(snap["groups"][0]["items"][0]["id"], "w:1")
        past = self.ok(self.h.get(f"/api/open?ts={self.h.clock() - 3600}"))
        self.assertEqual(past["groups"], [])
        for bad in ("abc", "nan", "inf", "-inf", "1e999"):
            self.err(self.h.get("/api/open?ts=" + bad), 400, "bad_request")

    def test_titles_diagnostics(self):
        self.assertEqual(self.ok(self.h.get("/api/diagnostics/titles")), {"titles": []})
        for back in (30, 20, 10, 0):
            body = self.h.window_payload(ts=self.h.clock() - back, wm_class="teams-for-linux", title="Qwerty zxcv unusual")
            self.ok(self.h.post("/api/ingest/window", body, token="ingest"))
        titles = self.ok(self.h.get("/api/diagnostics/titles"))["titles"]
        self.assertEqual(len(titles), 1)
        self.assertEqual({k: titles[0][k] for k in ("app", "title", "classified_as")},
                         {"app": "teams", "title": "Qwerty zxcv unusual", "classified_as": "other"})
        self.assertGreaterEqual(titles[0]["count"], 1)
        self.assertIsInstance(titles[0]["last_ts"], float)
        # an in-memory ring: raw Teams titles are never written to the database
        conn = self.h.db()
        for table, column in (("segments", "title"), ("segments", "facets"), ("window_spans", "facets")):
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} LIKE '%Qwerty%'").fetchone()[0], 0,
                             (table, column))


# --------------------------------------------------------------------------- assigning


class AssignTests(OpCase):
    def setUp(self) -> None:
        super().setUp()
        self.h.add_segment(at(TUE, 9), at(TUE, 11))

    def test_persistent_rule_resolves_the_work_package_server_side(self):
        evil = {"id": WP_A, "key": "EVIL-1", "subject": "<script>alert(1)</script>", "project_id": 1,
                "project_name": "Hacked", "in_scope": True}
        out = self.ok(self.h.post("/api/assign", assign_body(wp=evil, activity_id=ACT_ENG, comment="note")))
        rule = out["rule"]
        self.assertEqual(rule["wp"], {"id": WP_A, "key": "APEX-17", "subject": "Add CSV export to reports",
                                      "project_id": 320, "project_name": "Apex Platform"})
        self.assertEqual(rule["activity_id"], ACT_ENG)
        self.assertEqual(rule["comment"], "note")
        self.assertEqual(rule["origin"], "manual")
        self.assertEqual(out["created_rule_ids"], [rule["id"]])
        self.assertEqual(out["impact"]["days"], {TUE: 7200})
        self.assertEqual(out["affected_s"], 7200)
        self.assertEqual(out["warnings"], [])
        self.assertFalse(out["noop"])
        self.assertNotIn("EVIL", self.h.get("/api/rules").text)
        day = self.ok(self.h.get(f"/api/day?date={TUE}"))
        self.assertEqual(day["slices"][0]["assignment"]["wp_key"], "APEX-17")
        self.assertEqual(day["totals"]["assigned_s"], 7200)

    def test_out_of_scope_work_package_is_allowed_with_a_warning(self):
        out = self.ok(self.h.post("/api/assign", assign_body(wp={"id": WP_OTHER_SCOPE})))
        self.assertEqual(out["warnings"], ["out_of_scope"])
        self.assertEqual(out["rule"]["wp"]["key"], "OTH-1")

    def test_unknown_work_package(self):
        self.err(self.h.post("/api/assign", assign_body(wp={"id": 999999})), 404, "wp_not_found")
        self.assertEqual(self.ok(self.h.get("/api/rules"))["rules"], [])

    def test_wp_field_validation(self):
        for wp in (None, "4217", 4217, {}, {"id": "4217"}, {"id": True}, {"id": 0}, {"id": -3}, {"id": 1.5},
                   {"key": "APEX-17"}, [4217]):
            self.err(self.h.post("/api/assign", assign_body(wp=wp)), 400, "bad_request")

    def test_openproject_not_configured(self):
        h = Harness(self)  # no key
        h.add_segment(at(TUE, 9), at(TUE, 11))
        self.err(h.post("/api/assign", assign_body()), 400, "op_not_configured")
        # ignoring needs no work package and therefore no OpenProject at all
        self.ok(h.post("/api/assign", {"action": "ignore", "persist": True, "clauses": [dict(ATLAS)]}))

    def test_openproject_down(self):
        self.h.fake.inject("drop", method="GET", path=r"/work_packages/4217", times=None)
        self.err(self.h.post("/api/assign", assign_body()), 502, "op_unreachable")
        self.h.fake.clear_injections()
        self.h.fake.inject("status", method="GET", path=r"/work_packages/4217", times=None, code=403)
        self.err(self.h.post("/api/assign", assign_body()), 502, "op_auth")

    def test_ignore_rule(self):
        out = self.ok(self.h.post("/api/assign", {"action": "ignore", "persist": True, "clauses": [dict(ATLAS)],
                                                  "wp": {"id": WP_A}, "activity_id": 5, "comment": "x"}))
        self.assertEqual(out["rule"]["action"], "ignore")
        self.assertIsNone(out["rule"]["wp"])
        self.assertIsNone(out["rule"]["activity_id"])
        day = self.ok(self.h.get(f"/api/day?date={TUE}"))
        self.assertEqual(day["totals"]["ignored_s"], 7200)
        self.assertEqual(self.h.fake.requests, [])  # nothing was asked of OpenProject

    def test_reassigning_the_same_clauses_replaces_the_rule_and_can_be_undone(self):
        first = self.ok(self.h.post("/api/assign", assign_body()))
        second = self.ok(self.h.post("/api/assign", assign_body(wp={"id": WP_B})))
        self.assertEqual(second["replaced_rule_ids"], [first["rule"]["id"]])
        self.assertEqual(len(second["replaced"]), 1)
        active = {r["id"]: r["wp"]["id"] for r in self.ok(self.h.get("/api/rules"))["rules"] if r["enabled"]}
        self.assertEqual(active, {second["rule"]["id"]: WP_B})  # the old rule stays, switched off
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["slices"][0]["assignment"]["wp_id"], WP_B)
        undone = self.ok(self.h.post("/api/assign/undo", {k: second[k] for k in (
            "created_rule_ids", "created_manual_ids", "replaced")}))
        self.assertTrue(undone["ok"])
        self.assertEqual((undone["deleted_rules"], undone["restored"]), (1, 1))
        rules = self.ok(self.h.get("/api/rules"))["rules"]
        self.assertEqual([(r["id"], r["wp"]["id"], r["enabled"]) for r in rules], [(first["rule"]["id"], WP_A, True)])

    def test_identical_assign_is_a_noop(self):
        self.ok(self.h.post("/api/assign", assign_body()))
        again = self.ok(self.h.post("/api/assign", assign_body()))
        self.assertTrue(again["noop"])
        self.assertEqual(len(self.ok(self.h.get("/api/rules"))["rules"]), 1)

    def test_manual_ranges_and_unassign(self):
        rng = {"start": at(TUE, 9), "end": at(TUE, 9, 30)}
        out = self.ok(self.h.post("/api/assign", {"action": "assign", "ranges": [rng], "wp": {"id": WP_A}}))
        self.assertIsNone(out["rule"])
        self.assertEqual(out["manual_count"], 1)
        self.assertEqual(out["affected_s"], 1800)
        day = self.ok(self.h.get(f"/api/day?date={TUE}"))
        self.assertEqual(day["totals"]["assigned_s"], 1800)
        removed = self.ok(self.h.post("/api/unassign", {"ranges": [rng]}))
        self.assertEqual(removed, {"removed": 1})
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 0)

    def test_matching_time_without_a_rule(self):
        out = self.ok(self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [dict(ATLAS)],
                                                  "scope": {"from": MON, "to": WED}, "wp": {"id": WP_A}}))
        self.assertIsNone(out["rule"])
        self.assertEqual(out["manual_count"], 1)
        self.assertEqual(out["affected_s"], 7200)
        self.assertEqual(self.ok(self.h.get("/api/rules"))["rules"], [])

    def test_window_assigns_only_the_matching_time_inside_it(self):
        """A window cuts what the clauses select: 9:30-10:00 of the 2 h atlas session, and no rule."""
        win = {"start": at(TUE, 9, 30), "end": at(TUE, 10)}
        out = self.ok(self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [dict(ATLAS)],
                                                  "window": win, "wp": {"id": WP_A}}))
        self.assertIsNone(out["rule"])
        self.assertEqual((out["manual_count"], out["affected_s"]), (1, 1800))
        self.assertEqual(self.ok(self.h.get("/api/rules"))["rules"], [])
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 1800)

    def test_window_other_clauses_get_nothing(self):
        win = {"start": at(TUE, 9), "end": at(TUE, 11)}
        out = self.ok(self.h.post("/api/assign", {"action": "ignore", "persist": False, "window": win,
                                                  "clauses": [{"app": "vscode", "project": "elsewhere"}]}))
        self.assertEqual((out["manual_count"], out["affected_s"]), (0, 0))

    def test_window_with_a_rule_assigns_the_window_exactly_and_remembers_the_rule(self):
        win = {"start": at(TUE, 9), "end": at(TUE, 9, 20)}
        out = self.ok(self.h.post("/api/assign", assign_body(window=win, applies_from=WED)))
        self.assertIsNotNone(out["rule"])  # the rule starts the day after, so only the window is assigned today
        self.assertEqual((out["manual_count"], out["affected_s"]), (1, 1200))
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 1200)

    def test_window_assign_can_be_undone(self):
        win = {"start": at(TUE, 10), "end": at(TUE, 10, 30)}
        out = self.ok(self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [dict(ATLAS)],
                                                  "window": win, "wp": {"id": WP_A}}))
        self.ok(self.h.post("/api/assign/undo", {k: out[k] for k in ("created_rule_ids", "created_manual_ids", "replaced")}))
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 0)

    def test_window_validation(self):
        good = {"start": at(TUE, 9), "end": at(TUE, 10)}
        base = {"action": "ignore", "persist": False, "clauses": [dict(ATLAS)]}
        cases = [
            (dict(base, window="x"), "bad_range"),
            (dict(base, window={"start": 5, "end": 5}), "bad_range"),
            (dict(base, window={"start": good["end"], "end": good["start"]}), "bad_range"),
            (dict(base, window={"start": "a", "end": 5}), "bad_range"),
            (dict(base, window={"start": 100, "end": 200}), "bad_range"),  # before the retention window
            (dict(base, window=dict(good), ranges=[dict(good)]), "bad_request"),  # a window cuts clauses, not ranges
            ({"action": "ignore", "persist": False, "window": dict(good)}, "bad_request"),  # no clauses
        ]
        for body, code in cases:
            with self.subTest(body=body):
                self.err(self.h.post("/api/assign", body), 400, code)
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["ignored_s"], 0)

    def test_assign_validation(self):
        h = self.h
        rng = [{"start": at(TUE, 9), "end": at(TUE, 10)}]
        cases = [
            ({"action": "delete", "persist": True, "clauses": [ATLAS]}, "bad_request"),
            ({"persist": True, "clauses": [ATLAS]}, "bad_request"),
            ({"action": "ignore", "persist": "yes", "clauses": [ATLAS]}, "bad_request"),
            ({"action": "ignore", "persist": 1, "clauses": [ATLAS]}, "bad_request"),
            ({"action": "ignore", "persist": True}, "bad_request"),
            ({"action": "ignore", "persist": True, "clauses": [], "ranges": []}, "bad_request"),
            ({"action": "ignore", "persist": True, "clauses": "x"}, "bad_clauses"),
            ({"action": "ignore", "persist": True, "clauses": [{"app": "vscode", "evil": "x"}]}, "bad_clauses"),
            ({"action": "ignore", "persist": True, "clauses": [{}]}, "bad_clauses"),
            ({"action": "ignore", "persist": False, "clauses": [ATLAS]}, "bad_range"),  # no scope
            ({"action": "ignore", "persist": False, "clauses": [ATLAS], "scope": {"from": MON}}, "bad_range"),
            ({"action": "ignore", "persist": True, "clauses": [ATLAS], "applies_from": "yesterday"}, "bad_range"),
            ({"action": "ignore", "persist": True, "clauses": [ATLAS], "name": 5}, "bad_request"),
            ({"action": "ignore", "ranges": rng * 1001}, "bad_range"),
            ({"action": "ignore", "ranges": [{"start": 5, "end": 5}]}, "bad_range"),
            ({"action": "ignore", "ranges": [{"start": 9, "end": 5}]}, "bad_range"),
            ({"action": "ignore", "ranges": [{"start": "a", "end": 5}]}, "bad_range"),
            ({"action": "ignore", "ranges": [{"start": True, "end": 5}]}, "bad_range"),
            ({"action": "ignore", "ranges": [{"start": at(TUE, 9), "end": at(TUE, 10), "track": "x"}]}, "bad_range"),
            ({"action": "ignore", "ranges": [{"start": 100, "end": 200}]}, "bad_range"),  # before the retention window
            ({"action": "ignore", "ranges": [{"start": at(THU, 9), "end": h.clock() + 3 * 86400}]}, "bad_range"),
            ({"action": "ignore", "ranges": "x"}, "bad_range"),
            ({"action": "ignore", "ranges": ["x"]}, "bad_range"),
            ({"action": "assign", "persist": True, "clauses": [ATLAS], "wp": {"id": WP_A}, "activity_id": "116"},
             "bad_request"),
            ({"action": "assign", "persist": True, "clauses": [ATLAS], "wp": {"id": WP_A}, "activity_id": 0},
             "bad_request"),
            ({"action": "assign", "persist": True, "clauses": [ATLAS], "wp": {"id": WP_A}, "comment": 5},
             "bad_request"),
        ]
        for body, code in cases:
            with self.subTest(body=body):
                self.err(h.post("/api/assign", body), 400, code)
        self.assertEqual(self.ok(h.get("/api/rules"))["rules"], [])

    def test_assign_clause_limit_is_one_limit_and_one_error_code(self):
        """CL: ``need_clauses`` allowed 50 and ``rules.upsert`` then refused more than ``rules.MAX_CLAUSES`` (20) with
        ``bad_rule``, so 21-50 clauses answered 400 bad_rule and 51 answered 400 bad_clauses.  One assign call carries at
        most 20 clauses and every excess is ``bad_clauses`` with the same message."""
        limit = rules.MAX_CLAUSES
        self.assertEqual(limit, 20)

        def clauses(n: int) -> list:
            return [{"app": "vscode", "project": f"proj{i}"} for i in range(n)]

        out = self.ok(self.h.post("/api/assign", assign_body(clauses=clauses(limit))))
        self.assertEqual(len(out["rule"]["clauses"]), limit)
        before = self.ok(self.h.get("/api/rules"))["rules"]
        messages = set()
        for n in (limit + 1, 30, 50, 51, 500):
            with self.subTest(clauses=n):
                body = self.err(self.h.post("/api/assign", assign_body(clauses=clauses(n), wp={"id": WP_B})), 400,
                                "bad_clauses")
                messages.add(body["message"])
        self.assertEqual(messages, {"at most 20 clauses per request"})
        # the same limit for a non-persistent assignment of the matching time
        self.err(self.h.post("/api/assign", {"action": "ignore", "persist": False, "clauses": clauses(limit + 1),
                                             "scope": {"from": MON, "to": WED}}), 400, "bad_clauses")
        self.assertEqual(self.ok(self.h.get("/api/rules"))["rules"], before)  # the refusals changed nothing

    def test_a_stored_rule_may_still_have_up_to_50_clauses(self):
        """CL must not narrow the cap of a stored rule: create, edit and preview keep accepting 50 clauses."""
        many = [{"app": "vscode", "project": f"proj{i}"} for i in range(rules.MAX_CLAUSES_APPENDED)]
        made = self.ok(self.h.post("/api/rules", {"clauses": many, "action": "ignore"}), 201)["rule"]
        self.assertEqual(len(made["clauses"]), 50)
        self.ok(self.h.post("/api/rules/preview", {"clauses": many, "action": "ignore", "from": MON, "to": WED}))
        self.err(self.h.post("/api/rules", {"clauses": many + [{"app": "vscode", "project": "one-more"}],
                                            "action": "ignore"}), 400, "bad_clauses")

    def test_unassign_validation(self):
        self.err(self.h.post("/api/unassign", {}), 400, "bad_range")
        self.err(self.h.post("/api/unassign", {"ranges": [{"start": 1, "end": 2}]}), 400, "bad_range")

    def test_undo_validation(self):
        for body in ({"created_rule_ids": "x"}, {"created_rule_ids": [0]}, {"created_rule_ids": [True]},
                     {"created_manual_ids": [-1]}, {"created_manual_ids": list(range(1, 1002))},
                     {"replaced": "x"}):
            self.err(self.h.post("/api/assign/undo", body), 400, "bad_request")
        self.assertTrue(self.ok(self.h.post("/api/assign/undo", {}))["ok"])

    def test_undo_removes_what_the_assign_created(self):
        rng = {"start": at(TUE, 9), "end": at(TUE, 9, 30)}
        out = self.ok(self.h.post("/api/assign", assign_body(ranges=[rng])))
        self.assertEqual(out["manual_count"], 1)
        self.ok(self.h.post("/api/assign/undo", {k: out[k] for k in (
            "created_rule_ids", "created_manual_ids", "replaced")}))
        self.assertEqual(self.ok(self.h.get("/api/rules"))["rules"], [])
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 0)


# --------------------------------------------------------------------------- blocks and meetings


class BlockTests(OpCase):
    def test_manual_block_with_work_package(self):
        out = self.ok(self.h.post("/api/blocks", {"start": at(TUE, 14), "end": at(TUE, 15), "title": "Design review",
                                                  "wp": {"id": WP_A}}), 201)
        self.assertEqual(len(out["meetings"]), 1)
        meeting = out["meeting"]
        self.assertEqual((meeting["title"], meeting["app"], meeting["seconds"]), ("Design review", "manual", 3600))
        day = self.ok(self.h.get(f"/api/day?date={TUE}"))
        self.assertEqual([m["title"] for m in day["meetings"]], ["Design review"])
        self.assertEqual(day["totals"]["meeting_s"], 3600)
        self.assertEqual(day["totals"]["assigned_s"], 3600)

    def test_block_without_work_package(self):
        out = self.ok(self.h.post("/api/blocks", {"start": at(TUE, 14), "end": at(TUE, 15), "title": "Phone call"}), 201)
        self.assertEqual(out["warnings"], [])
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 0)
        self.assertEqual(self.h.fake.requests, [])

    def test_block_over_midnight_is_split(self):
        out = self.ok(self.h.post("/api/blocks", {"start": at(TUE, 23), "end": at(WED, 1), "title": "Night deploy",
                                                  "wp": {"id": WP_A}}), 201)
        self.assertEqual([m["seconds"] for m in out["meetings"]], [3600, 3600])
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["meeting_s"], 3600)
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={WED}"))["totals"]["meeting_s"], 3600)

    def test_block_validation(self):
        ok = {"start": at(TUE, 14), "end": at(TUE, 15), "title": "x"}
        cases = [dict(ok, title=None), dict(ok, title=""), dict(ok, title="   "), dict(ok, title="t" * 201),
                 dict(ok, title=5), dict(ok, start=ok["end"]), dict(ok, start="a"), dict(ok, end=None),
                 dict(ok, end=ok["start"] + 25 * 3600), dict(ok, start=1, end=2), dict(ok, wp="x"),
                 dict(ok, wp={"id": "1"})]
        for body in cases:
            self.assertEqual(self.h.post("/api/blocks", body).status, 400, body)
        self.err(self.h.post("/api/blocks", dict(ok, wp={"id": 424242})), 404, "wp_not_found")

    def test_control_characters_in_a_title_are_flattened(self):
        out = self.ok(self.h.post("/api/blocks", {"start": at(TUE, 14), "end": at(TUE, 15),
                                                  "title": "a\nb\x00c‮d"}), 201)
        self.assertNotRegex(out["meeting"]["title"], r"[\x00-\x1f‮]")

    def test_patch_and_delete_a_closed_meeting(self):
        mid = self.h.add_meeting(at(TUE, 10), at(TUE, 11), "Weekly sync")
        out = self.ok(self.h.request("PATCH", f"/api/meetings/{mid}", {"title": "Planning", "end": at(TUE, 11, 30)}))
        self.assertEqual((out["meeting"]["title"], out["meeting"]["seconds"]), ("Planning", 5400))
        day = self.ok(self.h.get(f"/api/day?date={TUE}"))
        self.assertEqual([m["title"] for m in day["meetings"]], ["Planning"])
        self.assertEqual(self.ok(self.h.request("DELETE", f"/api/meetings/{mid}")), {"deleted": mid})
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["meetings"], [])

    def test_deleting_a_manual_block_removes_its_assignment(self):
        out = self.ok(self.h.post("/api/blocks", {"start": at(TUE, 14), "end": at(TUE, 15), "title": "x",
                                                  "wp": {"id": WP_A}}), 201)
        self.ok(self.h.request("DELETE", f"/api/meetings/{out['meeting']['id']}"))
        conn = self.h.db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM manual_assignments").fetchone()[0], 0)

    def test_meeting_errors(self):
        self.err(self.h.request("PATCH", "/api/meetings/999", {"title": "x"}), 404, "not_found")
        self.err(self.h.request("DELETE", "/api/meetings/999"), 404, "not_found")
        open_id = self.h.add_meeting(at(TUE, 10), at(TUE, 11), closed=0)
        self.err(self.h.request("PATCH", f"/api/meetings/{open_id}", {"title": "x"}), 409, "meeting_open")
        self.err(self.h.request("DELETE", f"/api/meetings/{open_id}"), 409, "meeting_open")
        mid = self.h.add_meeting(at(TUE, 12), at(TUE, 13))
        for body in ({"title": ""}, {"title": 5}, {"start": at(TUE, 13), "end": at(TUE, 12)},
                     {"end": at(WED, 2)}, {"start": "x"}):
            self.assertEqual(self.h.request("PATCH", f"/api/meetings/{mid}", body).status, 400, body)

    def test_meeting_overlapping_a_push_cannot_change(self):
        mid = self.h.add_meeting(at(TUE, 10), at(TUE, 11), "Weekly sync")
        conn = self.h.db()
        from kiply import pushplan
        pushplan.ensure_schema(conn)
        cur = conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status)"
                           " VALUES('b', 1, ?, ?, 1.0, 3600, 'created')", (TUE, WP_A))
        conn.execute("INSERT INTO pushed_intervals(push_id, track, start_ts, end_ts) VALUES(?,?,?,?)",
                     (cur.lastrowid, "meeting", at(TUE, 10), at(TUE, 11)))
        self.err(self.h.request("PATCH", f"/api/meetings/{mid}", {"title": "x"}), 409, "meeting_pushed")
        self.err(self.h.request("DELETE", f"/api/meetings/{mid}"), 409, "meeting_pushed")


# --------------------------------------------------------------------------- pause


class PauseTests(ServerCase):
    def test_ui_pause_and_resume(self):
        now = self.h.clock()
        self.assertEqual(self.ok(self.h.post("/api/pause", {"minutes": 15})), {"paused_until": now + 900, "pause_reason": "manual"})
        self.assertEqual(self.ok(self.h.get("/api/status"))["paused_until"], now + 900)
        self.assertEqual(self.ok(self.h.post("/api/pause", {"resume": True})), {"paused_until": None, "pause_reason": None})
        self.assertEqual(self.ok(self.h.post("/api/pause", {"until": "tomorrow"})),
                         {"paused_until": timeutil.next_midnight(now), "pause_reason": "manual"})

    def test_validation(self):
        for body in ({}, {"minutes": 0}, {"minutes": 1441}, {"minutes": "5"}, {"minutes": True}, {"minutes": 2.5},
                     {"until": "friday"}, {"resume": "yes"}, {"resume": False}):
            self.err(self.h.post("/api/pause", body), 400, "bad_request")

    def test_paused_time_is_not_tracked(self):
        self.ok(self.h.post("/api/pause", {"minutes": 60}))
        for back in (30, 20, 10, 0):
            self.ok(self.h.post("/api/ingest/window", self.h.window_payload(ts=self.h.clock() - back), token="ingest"))
        self.h.tracker.sessionizer.flush()
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM segments WHERE kind = 'active'").fetchone()[0], 0)


# --------------------------------------------------------------------------- rules


class RuleTests(OpCase):
    def setUp(self) -> None:
        super().setUp()
        self.h.add_segment(at(TUE, 9), at(TUE, 11))
        self.h.add_segment(at(WED, 9), at(WED, 10))

    def create(self, **kw) -> dict:
        body = {"clauses": [dict(ATLAS)], "action": "assign", "wp": {"id": WP_A}}
        body.update(kw)
        return self.ok(self.h.post("/api/rules", body), 201)["rule"]

    def test_crud(self):
        rule = self.create(name="atlas work", activity_id=ACT_ENG)
        self.assertEqual(rule["wp"]["key"], "APEX-17")
        self.assertEqual(rule["name"], "atlas work")
        listed = self.ok(self.h.get("/api/rules"))["rules"]
        self.assertEqual([r["id"] for r in listed], [rule["id"]])
        self.assertIn("warnings", listed[0])
        renamed = self.ok(self.h.request("PUT", f"/api/rules/{rule['id']}", {"name": "renamed"}))["rule"]
        self.assertEqual((renamed["id"], renamed["name"], renamed["wp"]["key"]), (rule["id"], "renamed", "APEX-17"))
        self.assertIsNone(renamed["closed_rule_id"])
        moved = self.ok(self.h.request("PUT", f"/api/rules/{rule['id']}", {"wp": {"id": WP_B}}))["rule"]
        self.assertNotEqual(moved["id"], rule["id"])  # a change of target starts a new rule from today on
        self.assertEqual((moved["closed_rule_id"], moved["wp"]["key"]), (rule["id"], "APEX-18"))
        self.assertEqual(self.ok(self.h.request("DELETE", f"/api/rules/{moved['id']}")), {"deleted": moved["id"]})
        self.assertEqual([r["id"] for r in self.ok(self.h.get("/api/rules"))["rules"]], [rule["id"]])

    def test_wp_is_always_resolved_from_openproject(self):
        rule = self.create(wp={"id": WP_A, "key": "X-1", "subject": "forged"})
        self.assertEqual(rule["wp"]["subject"], "Add CSV export to reports")
        upd = self.ok(self.h.request("PUT", f"/api/rules/{rule['id']}", {"wp": {"id": WP_B, "subject": "forged"}}))
        self.assertEqual(upd["rule"]["wp"]["subject"], "Fix reconnect handling")
        before = len(self.h.fake.requests)
        self.ok(self.h.request("PUT", f"/api/rules/{upd['rule']['id']}", {"wp": {"id": WP_B}, "name": "again"}))
        self.assertEqual(len(self.h.fake.requests), before)  # an unchanged work package is not looked up again

    def test_create_validation(self):
        base = {"clauses": [dict(ATLAS)], "action": "assign", "wp": {"id": WP_A}}
        cases = [
            (dict(base, evil=1), "bad_rule"), (dict(base, clauses="x"), "bad_clauses"),
            (dict(base, clauses=[{"app": "vscode", "bogus": 1}]), "bad_clauses"),
            (dict(base, action="nuke"), "bad_rule"), ({"clauses": base["clauses"], "action": "assign"}, "bad_rule"),
            (dict(base, priority="high"), "bad_rule"), (dict(base, name=5), "bad_rule"),
            (dict(base, applies_from="2026-02-30"), "bad_rule"), (dict(base, enabled="yes"), "bad_rule"),
        ]
        for body, code in cases:
            with self.subTest(body=body):
                self.err(self.h.post("/api/rules", body), 400, code)
        self.err(self.h.post("/api/rules", dict(base, wp={"id": "7"})), 400, "bad_request")

    def test_update_and_delete_unknown_rule(self):
        self.err(self.h.request("PUT", "/api/rules/777", {"name": "x"}), 404, "not_found")
        self.err(self.h.request("DELETE", "/api/rules/777"), 404, "not_found")
        self.err(self.h.get(f"/api/rules/777/preview?from={MON}&to={THU}"), 404, "not_found")

    def test_from_day_closes_the_old_rule_and_opens_a_new_one(self):
        rule = self.create()
        out = self.ok(self.h.request("PUT", f"/api/rules/{rule['id']}", {"wp": {"id": WP_B}, "from_day": WED}))["rule"]
        self.assertNotEqual(out["id"], rule["id"])
        self.assertEqual(out["applies_from"], WED)
        self.assertEqual(out["closed_rule_id"], rule["id"])
        rules = {r["id"]: r for r in self.ok(self.h.get("/api/rules"))["rules"]}
        self.assertEqual(rules[rule["id"]]["applies_until"], TUE)
        # history keeps the old target, the future gets the new one
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["slices"][0]["assignment"]["wp_key"], "APEX-17")
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={WED}"))["slices"][0]["assignment"]["wp_key"], "APEX-18")

    def test_from_day_null_edits_in_place_and_bad_from_day_is_refused(self):
        rule = self.create()
        out = self.ok(self.h.request("PUT", f"/api/rules/{rule['id']}", {"name": "n", "from_day": None}))["rule"]
        self.assertEqual(out["id"], rule["id"])
        self.assertIsNone(out["closed_rule_id"])
        for bad in ("yesterday", "2026-13-01", 5, True):
            self.err(self.h.request("PUT", f"/api/rules/{rule['id']}", {"name": "n", "from_day": bad}), 400,
                     "bad_range")

    def test_preview_of_a_saved_rule(self):
        rule = self.create()
        out = self.ok(self.h.get(f"/api/rules/{rule['id']}/preview?from={MON}&to={THU}"))
        self.assertEqual(out["seconds"], 10800)
        self.assertEqual(out["days"], {TUE: 7200, WED: 3600})
        for q in ("", f"?from={MON}", f"?from={THU}&to={MON}", "?from=2020-01-01&to=2026-12-03"):
            self.err(self.h.get(f"/api/rules/{rule['id']}/preview{q}"), 400, "bad_range")

    def test_preview_of_an_unsaved_rule(self):
        out = self.ok(self.h.post("/api/rules/preview", {"clauses": [dict(ATLAS)], "from": MON, "to": THU}))
        self.assertEqual(out["seconds"], 10800)
        out = self.ok(self.h.post("/api/rules/preview", {"clauses": [dict(ATLAS)], "from": MON, "to": THU,
                                                         "applies_from": WED}))
        self.assertEqual(out["seconds"], 3600)
        out = self.ok(self.h.post("/api/rules/preview", {"clauses": [dict(ATLAS)], "from": MON, "to": THU,
                                                         "action": "ignore", "applies_until": TUE}))
        self.assertEqual(out["seconds"], 7200)
        self.assertEqual(self.h.fake.requests, [])  # a preview never touches OpenProject
        for body in ({"from": MON, "to": THU}, {"clauses": [dict(ATLAS)]}, {"clauses": [dict(ATLAS)], "from": MON,
                     "to": THU, "action": "x"}, {"clauses": [dict(ATLAS)], "from": MON, "to": THU, "id": "1"}):
            self.assertEqual(self.h.post("/api/rules/preview", body).status, 400, body)

    def test_preview_excluding_a_rule_being_edited(self):
        rule = self.create()
        out = self.ok(self.h.post("/api/rules/preview", {"clauses": [dict(ATLAS)], "from": MON, "to": THU,
                                                         "id": rule["id"]}))
        self.assertEqual(out["seconds"], 10800)

    def test_suggestions(self):
        out = self.ok(self.h.get(f"/api/suggestions?from={MON}&to={THU}"))
        self.assertIsInstance(out["suggestions"], list)
        for q in ("", f"?from={THU}&to={MON}", "?from=x&to=y"):
            self.err(self.h.get("/api/suggestions" + q), 400, "bad_range")



BRANCH = "task/apex-17-export"


class RuleFeatureTests(OpCase):
    """Suggest-only rules, "Link this branch" rules and rule health (SPEC 7.6, 7.7)."""

    def setUp(self) -> None:
        super().setUp()
        self.h.add_segment(at(TUE, 9), at(TUE, 11))

    def git(self, cwd, *args) -> str:
        env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="me@example.com", GIT_COMMITTER_NAME="T",
                   GIT_COMMITTER_EMAIL="me@example.com", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, LC_ALL="C")
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()

    def repo_with_branch(self) -> tuple[str, str]:
        repo = self.h.root / "repos" / "atlas"
        repo.mkdir()
        self.git(repo, "init", "-q", "-b", "main")
        (repo / "f.txt").write_text("a")
        self.git(repo, "add", "f.txt")
        self.git(repo, "commit", "-q", "-m", "init")
        self.git(repo, "checkout", "-q", "-b", BRANCH)
        (repo / "f.txt").write_text("b")
        self.git(repo, "commit", "-q", "-am", "APEX-17 export")
        tip = self.git(repo, "rev-parse", "HEAD")
        self.git(repo, "checkout", "-q", "main")
        return os.path.realpath(repo), tip

    def test_a_suggest_rule_leaves_its_time_unassigned_and_is_accepted_with_its_ranges(self):
        err = self.err(self.h.post("/api/rules", {"clauses": [dict(ATLAS)], "action": "suggest"}), 400, "bad_rule")
        self.assertIn("'suggest' needs a work package", err["message"])
        rule = self.ok(self.h.post("/api/rules", {"clauses": [dict(ATLAS)], "action": "suggest", "wp": {"id": WP_A},
                                                  "name": "atlas"}), 201)["rule"]
        self.assertEqual((rule["action"], rule["wp"]["key"]), ("suggest", "APEX-17"))
        tree = self.ok(self.h.get(f"/api/activities?from={TUE}&to={TUE}"))
        self.assertEqual((tree["groups"][0]["assigned_s"], tree["groups"][0]["unassigned_s"]), (0, 7200))
        prev = self.ok(self.h.post("/api/rules/preview", {"clauses": [dict(ATLAS)], "action": "suggest", "from": TUE, "to": TUE}))
        self.assertEqual(prev["seconds"], 7200)
        items = [s for s in self.ok(self.h.get(f"/api/suggestions?from={TUE}&to={TUE}"))["suggestions"] if s["kind"] == "rule"]
        self.assertEqual(len(items), 1, items)
        it = items[0]
        self.assertEqual((it["rule_id"], it["seconds"], it["candidates"][0]["wp_id"]), (rule["id"], 7200, WP_A))
        self.assertEqual(it["ranges"], [{"start": at(TUE, 9), "end": at(TUE, 11), "track": "foreground"}])
        # one click: exactly that time, as a day assignment (no rule is made)
        out = self.ok(self.h.post("/api/assign", {"action": "assign", "wp": {"id": WP_A}, "persist": False, "ranges": it["ranges"]}))
        self.assertEqual(out["created_rule_ids"], [])
        tree = self.ok(self.h.get(f"/api/activities?from={TUE}&to={TUE}"))
        self.assertEqual(tree["groups"][0]["assigned_s"], 7200)
        self.assertEqual([s for s in self.ok(self.h.get(f"/api/suggestions?from={TUE}&to={TUE}"))["suggestions"]
                          if s["kind"] == "rule"], [])
        # an assign rule can become suggest-only (a change of target: a new rule from the given day)
        plain = self.ok(self.h.post("/api/rules", {"clauses": [{"app": "vscode", "project": "harbor"}], "action": "assign",
                                                   "wp": {"id": WP_B}}), 201)["rule"]
        moved = self.ok(self.h.request("PUT", f"/api/rules/{plain['id']}", {"action": "suggest", "from_day": None}))["rule"]
        self.assertEqual((moved["action"], moved["wp"]["id"]), ("suggest", WP_B))

    def test_link_a_branch_makes_a_rule_for_that_branch_in_any_app_with_where_the_branch_stands(self):
        repo, tip = self.repo_with_branch()
        rule = self.ok(self.h.post("/api/rules", {"action": "assign", "wp": {"id": WP_A},
                                                  "until_branch": {"repo_path": repo + "/", "branch": BRANCH}}), 201)["rule"]
        self.assertEqual(rule["clauses"], [{"repo_path": repo, "branch": BRANCH}])
        self.assertEqual(rule["origin"], "branch")
        ub = rule["until_branch"]
        self.assertEqual((ub["repo_path"], ub["branch"], ub["base_tip"], ub["base_merged"], ub["ended_at"]),
                         (repo, BRANCH, tip, False, None))
        self.assertEqual(self.git(repo, "config", "--list", "--local").count("kiply"), 0)  # nothing written to the repo
        # time on that branch, in a terminal as in the editor
        self.h.add_segment(at(WED, 9), at(WED, 10), app="terminal", facets={"cwd": repo, "repo_path": repo, "branch": BRANCH})
        self.h.add_segment(at(WED, 10), at(WED, 11), facets={"repo_path": repo, "branch": BRANCH})
        self.h.add_segment(at(WED, 11), at(WED, 12), facets={"repo_path": repo, "branch": "task/other"})
        tree = self.ok(self.h.get(f"/api/activities?from={WED}&to={WED}"))
        by_app = {g["app"]: g for g in tree["groups"]}
        self.assertEqual((by_app["terminal"]["assigned_s"], by_app["vscode"]["assigned_s"], by_app["vscode"]["unassigned_s"]),
                         (3600, 3600, 3600))
        self.assertEqual(self.ok(self.h.get("/api/rules"))["rules"][0]["until_branch"]["branch"], BRANCH)
        # refused: a default branch, a relative path, an unknown key
        for bad, text in (({"repo_path": repo, "branch": "main"}, "default branch"), ({"repo_path": "atlas", "branch": BRANCH}, "absolute"),
                          ({"repo_path": repo, "branch": BRANCH, "x": 1}, "unexpected")):
            with self.subTest(bad=bad):
                err = self.err(self.h.post("/api/rules", {"action": "assign", "wp": {"id": WP_A}, "until_branch": bad}), 400, "bad_rule")
                self.assertIn(text, err["message"])
        # outside the git roots: created, but nothing is read (no baseline)
        other = self.ok(self.h.post("/api/rules", {"action": "assign", "wp": {"id": WP_A},
                                                   "until_branch": {"repo_path": "/home/u/projects/harbor", "branch": BRANCH}}), 201)["rule"]
        self.assertIsNone(other["until_branch"]["base_tip"])

    def test_rule_health_answers_lazily_with_problems_and_a_summary(self):
        good = self.ok(self.h.post("/api/rules", {"clauses": [dict(ATLAS)], "action": "assign", "wp": {"id": WP_A}}), 201)["rule"]
        typo = self.ok(self.h.post("/api/rules", {"clauses": [{"app": "vscode", "project": "atlsa"}], "action": "assign",
                                                  "wp": {"id": WP_A}}), 201)["rule"]
        closed = self.ok(self.h.post("/api/rules", {"clauses": [{"app": "terminal"}], "action": "assign", "wp": {"id": 4219}}), 201)["rule"]
        outside = self.ok(self.h.post("/api/rules", {"clauses": [{"app": "chrome"}], "action": "assign",
                                                     "wp": {"id": WP_OTHER_SCOPE}}), 201)["rule"]
        out = self.ok(self.h.get("/api/rules/health"))
        self.assertEqual(set(out), {"from", "to", "days", "summary", "rules"})
        by = {h["id"]: h for h in out["rules"]}
        self.assertEqual((by[good["id"]]["status"], by[good["id"]]["matched_s"], by[good["id"]]["last_matched_day"]), ("ok", 7200, TUE))
        codes = {rid: {p["code"] for p in h["problems"]} for rid, h in by.items()}
        self.assertEqual(codes[typo["id"]], {"never_matched"})
        self.assertIn("wp_closed", codes[closed["id"]])
        self.assertIn("wp_out_of_scope", codes[outside["id"]])
        self.assertEqual(out["summary"]["attention"], 3)
        # work packages the cache no longer holds are read fresh, in ONE batched call
        self.h.db().execute("DELETE FROM wp_cache")
        before = len(self.h.fake.requests_to("GET", r"/api/v3/work_packages$"))
        again = {h["id"]: {p["code"] for p in h["problems"]} for h in self.ok(self.h.get("/api/rules/health"))["rules"]}
        self.assertEqual(again, codes)
        self.assertEqual(len(self.h.fake.requests_to("GET", r"/api/v3/work_packages$")) - before, 1)
        self.ok(self.h.get("/api/rules/health?refresh=1"))
        self.assertEqual(len(self.h.fake.requests_to("GET", r"/api/v3/work_packages$")) - before, 2)
        self.err(self.h.get("/api/rules/health?refresh=yes"), 400, "bad_request")
        # OpenProject down: the health still answers from what the cache knows
        self.h.fake.stop()
        self.assertEqual(self.h.get("/api/rules/health?refresh=1").status, 200)


# --------------------------------------------------------------------------- OpenProject helpers


class OpHelperTests(OpCase):
    def test_work_package_search(self):
        out = self.ok(self.h.get("/api/op/work-packages?scope=mine"))["work_packages"]
        keys = {w["key"] for w in out}
        self.assertTrue({"APEX-17", "APEX-18"} <= keys)
        self.assertTrue(all(w["id"] and w["subject"] for w in out))
        found = self.ok(self.h.get("/api/op/work-packages?scope=all&q=reconnect"))["work_packages"]
        self.assertEqual([w["key"] for w in found], ["APEX-18"])
        conn = self.h.db()
        self.assertGreaterEqual(conn.execute("SELECT COUNT(*) FROM wp_cache").fetchone()[0], 2)

    def test_work_package_search_validation(self):
        self.err(self.h.get("/api/op/work-packages?scope=everything"), 400, "bad_request")
        self.err(self.h.get("/api/op/work-packages?q=" + "x" * 201), 400, "bad_request")
        self.err(self.h.get("/api/op/work-packages?limit=abc"), 400, "bad_request")
        self.assertEqual(len(self.ok(self.h.get("/api/op/work-packages?scope=all&limit=1"))["work_packages"]), 1)
        self.ok(self.h.get("/api/op/work-packages?scope=all&limit=100000"))  # clamped, not an error

    def test_work_package_by_id_and_key(self):
        a = self.ok(self.h.get("/api/op/work-packages/4217"))["work_package"]
        b = self.ok(self.h.get("/api/op/work-packages/APEX-17"))["work_package"]
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(a["key"], "APEX-17")
        self.err(self.h.get("/api/op/work-packages/424242"), 404, "wp_not_found")
        self.err(self.h.get("/api/op/work-packages/NOPE-1"), 404, "wp_not_found")
        self.err(self.h.get("/api/op/work-packages/justletters"), 400, "bad_request")
        self.err(self.h.get("/api/op/work-packages/1-2-3"), 400, "bad_request")
        self.assertEqual(self.h.get("/api/op/work-packages/..%2f..%2fetc").status, 404)

    def test_activities(self):
        acts = self.ok(self.h.get(f"/api/op/activities?wp_id={WP_A}"))["activities"]
        self.assertIn(ACT_ENG, [a["id"] for a in acts])
        for q in ("?wp_id=", "?wp_id=abc", "?wp_id=0", "?wp_id=-1", "?wp_id=1234567890"):
            self.err(self.h.get("/api/op/activities" + q), 400, "bad_request")
        # without a work package: every activity enabled somewhere (Settings offers it as the default activity)
        every = self.ok(self.h.get("/api/op/activities"))["activities"]
        self.assertIn(ACT_ENG, [a["id"] for a in every])
        self.assertEqual(set(every[0]), {"id", "name"})
        self.assertNotIn("Holiday", [a["name"] for a in every])

    def test_not_configured(self):
        h = Harness(self)
        for path in ("/api/op/work-packages", "/api/op/work-packages/4217", f"/api/op/activities?wp_id={WP_A}"):
            self.err(h.get(path), 400, "op_not_configured")
        self.err(h.post("/api/push/preview", {"from": MON, "to": WED}), 400, "op_not_configured")

    def test_op_failures_are_mapped(self):
        fake = self.h.fake
        fake.inject("drop", method="GET", path=r"/work_packages", times=None)
        r = self.h.get("/api/op/work-packages")
        self.err(r, 502, "op_unreachable")
        self.assertNotIn(fake.api_key, r.text)
        self.assertNotIn(fake.base_url, r.text)
        fake.clear_injections()
        fake.inject("status", method="GET", path=r"/work_packages", times=None, code=401)
        self.err(self.h.get("/api/op/work-packages"), 502, "op_auth")

    def test_connection_test_with_the_saved_key(self):
        out = self.ok(self.h.post("/api/op/test", {}))
        self.assertEqual(out, {"ok": True, "user": {"id": 42, "name": "Jane Doe", "login": "jane.doe@example.com"}})
        self.assertNotIn(self.h.fake.api_key, json.dumps(out))
        self.assertEqual(self.ok(self.h.get("/api/status"))["openproject"]["user"]["name"], "Jane Doe")

    def test_connection_test_not_configured(self):
        h = Harness(self)
        out = self.ok(h.post("/api/op/test", {}))
        self.assertEqual((out["ok"], out["code"]), (False, "not_configured"))

    def test_connection_test_without_a_url_asks_for_the_url_first(self):
        h = Harness(self)  # nothing is preconfigured: no URL, no trusted host, no scope
        for body in ({"api_key": "candidate-key-0123456789"}, {"api_key": "candidate-key-0123456789", "base_url": ""},
                     {"api_key": "candidate-key-0123456789", "base_url": "  "}):
            out = self.ok(h.post("/api/op/test", body))
            self.assertEqual(out, {"ok": False, "code": "not_configured", "message": "Enter the OpenProject URL first"})
        config.set_api_key("saved-key-0123456789")  # a saved key without a saved URL is not enough either
        out = self.ok(h.post("/api/op/test", {}))
        self.assertEqual((out["ok"], out["code"]), (False, "not_configured"))
        self.assertNotIn("saved-key", json.dumps(out))

    def test_connection_test_with_a_candidate_key_stores_nothing(self):
        fake = self.h.fake
        out = self.ok(self.h.post("/api/op/test", {"api_key": "a-wrong-key-0123456789", "base_url": fake.base_url}))
        self.assertEqual(out["ok"], False)
        self.assertEqual(out["code"], "auth")
        out = self.ok(self.h.post("/api/op/test", {"api_key": fake.api_key, "base_url": fake.base_url}))
        self.assertTrue(out["ok"])
        self.assertEqual(config.get_api_key()[0], fake.api_key)  # the saved key is still the saved one
        self.assertNotIn("a-wrong-key", json.dumps(self.ok(self.h.get("/api/settings"))))

    def test_connection_test_refuses_to_send_a_key_to_an_untrusted_host(self):
        fake = self.h.fake
        before = len(fake.requests)
        out = self.ok(self.h.post("/api/op/test", {"api_key": "k" * 24, "base_url": "https://evil.example.com"}))
        self.assertEqual((out["ok"], out["code"]), (False, "untrusted_host"))
        out = self.ok(self.h.post("/api/op/test", {"api_key": "k" * 24, "base_url": "http://user:pw@127.0.0.1:1/"}))
        self.assertEqual((out["ok"], out["code"]), (False, "untrusted_host"))
        out = self.ok(self.h.post("/api/op/test", {"api_key": "bad key with spaces"}))
        self.assertEqual((out["ok"], out["code"]), (False, "auth"))
        self.assertEqual(len(fake.requests), before)

    def test_connection_test_validation(self):
        self.err(self.h.post("/api/op/test", {"base_url": "https://x.example"}), 400, "bad_request")  # url without key
        self.err(self.h.post("/api/op/test", {"base_url": "https://x.example", "api_key": "  "}), 400, "bad_request")
        self.err(self.h.post("/api/op/test", {"api_key": 5}), 400, "bad_request")
        self.err(self.h.post("/api/op/test", {"base_url": 5, "api_key": "k"}), 400, "bad_request")
        self.err(self.h.post("/api/op/test", {"extra": 1}), 400, "bad_request")


# --------------------------------------------------------------------------- push


class PushFlowTests(OpCase):
    """The whole path of SPEC 8: rule, preview, execute, ledger, verify, resolve. Only the fake OpenProject is written to."""

    def setUp(self) -> None:
        super().setUp()
        self.h.add_segment(at(TUE, 9), at(TUE, 11))
        self.ok(self.h.post("/api/assign", assign_body(activity_id=ACT_ENG)))

    def preview(self, **kw) -> dict:
        return self.ok(self.h.post("/api/push/preview", dict({"from": MON, "to": WED}, **kw)))

    def request_for(self, plan: dict, **top) -> dict:
        body = {"plan_id": plan["plan_id"], "confirm": True, "confirm_days": [],
                "entries": [{"id": e["id"], "include": e["include"], "minutes": e["minutes"], "comment": e["comment"],
                             "activity_id": e["activity"]["id"] if e["activity"] else None, "overrides": [],
                             "ack_language": False} for e in plan["entries"]]}
        body.update(top)
        return body

    def test_preview_execute_and_ledger(self):
        plan = self.preview()
        self.assertEqual(len(plan["entries"]), 1)
        entry = plan["entries"][0]
        self.assertEqual((entry["date"], entry["minutes"], entry["wp"]["key"]), (TUE, 120, "APEX-17"))
        self.assertEqual(plan["blocking_errors"], [])
        self.assertEqual(self.h.fake.posts, [])  # a preview writes nothing
        res = self.ok(self.h.post("/api/push/execute", self.request_for(plan)))
        self.assertEqual((res["created"], res["failed"], res["unknown"]), (1, 0, 0))
        self.assertEqual(res["results"][0]["status"], "created")
        self.assertEqual(len(self.h.fake.posts), 1)
        post = self.h.fake.posts[0]
        self.assertEqual((post["spentOn"], post["hours"]), (TUE, "PT2H"))
        self.assertTrue(post["_links"]["entity"]["href"].endswith(f"/work_packages/{WP_A}"))
        pushes = self.ok(self.h.get("/api/pushes"))["pushes"]
        self.assertEqual([(p["status"], p["wp_id"], p["minutes"]) for p in pushes], [("created", WP_A, 120)])
        self.assertTrue(pushes[0]["entry_link"].endswith(f"/time_entries/{pushes[0]['op_time_entry_id']}"))
        day = self.ok(self.h.get(f"/api/day?date={TUE}"))
        self.assertEqual(day["totals"]["pushed_s"], 7200)
        self.assertEqual(self.ok(self.h.get(f"/api/days?from={TUE}&to={TUE}"))["days"][0]["pushable_s"], 0)
        again = self.preview()
        self.assertEqual(again["entries"], [])  # pushed time is not offered a second time

    def test_executing_twice_replays_and_never_writes_twice(self):
        plan = self.preview()
        body = self.request_for(plan)
        first = self.ok(self.h.post("/api/push/execute", body))
        second = self.ok(self.h.post("/api/push/execute", body))
        self.assertEqual(first, second)
        self.assertEqual(len(self.h.fake.posts), 1)

    def test_execute_needs_exactly_true(self):
        plan = self.preview()
        for confirm in (False, None, "true", 1, "yes", [True]):
            body = self.request_for(plan, confirm=confirm)
            self.err(self.h.post("/api/push/execute", body), 400, "confirm_required")
        body = self.request_for(plan)
        del body["confirm"]
        self.err(self.h.post("/api/push/execute", body), 400, "confirm_required")
        self.assertEqual(self.h.fake.posts, [])
        self.ok(self.h.post("/api/push/execute", self.request_for(plan)))  # the plan was not consumed by the refusals

    def test_execute_with_a_bad_plan_id(self):
        for plan_id in (None, "", 5, ["x"]):
            self.err(self.h.post("/api/push/execute", {"plan_id": plan_id, "confirm": True}), 400, "bad_request")
        self.err(self.h.post("/api/push/execute", {"plan_id": "p_unknown", "confirm": True}), 409, "plan_expired")
        self.assertEqual(self.h.fake.posts, [])

    def test_preview_validation(self):
        for body in ({}, {"from": MON}, {"from": WED, "to": MON}, {"from": "2026-01-01", "to": "2026-12-03"},
                     {"from": MON, "to": WED, "include_today": "yes"}, {"from": MON, "to": WED, "include_today": 1},
                     {"from": MON, "to": WED, "comment_detail": "everything"}):
            self.assertEqual(self.h.post("/api/push/preview", body).status, 400, body)
        self.assertEqual(self.preview(comment_detail="none")["settings"]["comment_detail"], "none")
        self.assertEqual(self.preview(include_today=True)["settings"]["round_minutes"], 15)

    def test_weekend_time_is_blocked(self):
        sat = "2026-11-28"
        self.h.add_segment(at(sat, 9), at(sat, 10))
        plan = self.ok(self.h.post("/api/push/preview", {"from": sat, "to": MON}))
        entry = plan["entries"][0]
        self.assertEqual((entry["date"], entry["include"], entry["error_codes"]), (sat, False, ["weekend"]))
        self.assertEqual(entry["allowed_overrides"], ["cap", "weekend"])

    def test_openproject_failure_during_preview(self):
        self.h.fake.inject("drop", method="GET", path=r"/time_entries", times=None)
        r = self.h.post("/api/push/preview", {"from": MON, "to": WED})
        self.assertIn(r.status, (200, 502))
        self.assertEqual(self.h.fake.posts, [])

    def test_failed_execution_is_reported_without_secrets(self):
        plan = self.preview()
        self.h.fake.inject("status", method="POST", path=r"/time_entries", times=None, code=422)
        res = self.ok(self.h.post("/api/push/execute", self.request_for(plan)))
        self.assertEqual((res["created"], res["failed"]), (0, 1))
        self.assertNotIn(self.h.fake.api_key, json.dumps(res))

    def test_verify_resolve_and_release(self):
        res = self.ok(self.h.post("/api/push/execute", self.request_for(self.preview())))
        push_id = res["results"][0]["push_id"]
        ver = self.ok(self.h.post("/api/pushes/verify", {"from": MON, "to": WED}))
        self.assertEqual((ver["checked"], ver["missing_in_op"], ver["needs_resolution"]), (1, [], []))
        # releasing a push that still exists in OpenProject is refused
        self.err(self.h.post(f"/api/pushes/{push_id}/resolve", {"action": "release"}), 409, "entry_still_exists")
        # the user deletes the entry in OpenProject (here: in the fake), then verify flags it and release frees the time
        self.h.fake.delete_time_entry(res["results"][0]["op_time_entry_id"])
        ver = self.ok(self.h.post("/api/pushes/verify", {"from": MON, "to": WED}))
        self.assertEqual(ver["missing_in_op"], [push_id])
        row = self.ok(self.h.post(f"/api/pushes/{push_id}/resolve", {"action": "release"}))
        self.assertEqual(row["status"], "released")
        self.assertEqual(self.preview()["entries"][0]["minutes"], 120)  # the time can be pushed again
        self.assertEqual(self.ok(self.h.get("/api/day?date=" + TUE))["totals"]["pushed_s"], 0)

    def test_resolve_validation(self):
        res = self.ok(self.h.post("/api/push/execute", self.request_for(self.preview())))
        pid = res["results"][0]["push_id"]
        self.err(self.h.post(f"/api/pushes/{pid}/resolve", {"action": "delete"}), 400, "bad_request")
        self.err(self.h.post(f"/api/pushes/{pid}/resolve", {}), 400, "bad_request")
        self.err(self.h.post("/api/pushes/9999/resolve", {"action": "release", "confirm": True}), 404, "not_found")
        self.err(self.h.post(f"/api/pushes/{pid}/resolve", {"action": "confirm", "confirm": True,
                                                            "op_time_entry_id": 1}), 409, "invalid_state")

    def test_verify_validation(self):
        for body in ({}, {"from": MON}, {"from": WED, "to": MON}, {"from": "2020-01-01", "to": "2026-12-03"}):
            self.err(self.h.post("/api/pushes/verify", body), 400, "bad_range")

    def test_verify_covers_the_history_view_range_not_the_previews_31_days(self):
        """G3: the History view audits from its oldest created push (up to 400 days back); past week 5 the 31-day limit of
        the preview answered 400 every time and 'missing in OpenProject' detection stopped.  Verify accepts
        ``pushplan.VERIFY_MAX_RANGE_DAYS`` days (a range of 400 days inclusive) and refuses one more, the preview keeps 31."""
        day = timeutil.parse_day(THU)

        def ago(n: int) -> str:
            return (day - dt.timedelta(days=n)).strftime("%Y-%m-%d")

        for span in (32, 40, pushplan.VERIFY_MAX_RANGE_DAYS):  # inclusive days: today-(span-1) .. today
            out = self.ok(self.h.post("/api/pushes/verify", {"from": ago(span - 1), "to": THU}))
            self.assertEqual((out["from"], out["to"], out["checked"]), (ago(span - 1), THU, 0), span)
        too_long = self.err(self.h.post("/api/pushes/verify", {"from": ago(pushplan.VERIFY_MAX_RANGE_DAYS), "to": THU}),
                            400, "bad_range")
        self.assertIn(str(pushplan.VERIFY_MAX_RANGE_DAYS), too_long["message"])
        self.err(self.h.post("/api/pushes/verify", {"from": ago(900), "to": THU}), 400, "bad_range")
        # the preview is a different limit and stays at 31 days
        self.err(self.h.post("/api/push/preview", {"from": ago(31), "to": THU}), 400, "bad_range")

    def test_verify_audits_a_push_older_than_31_days(self):
        """G3 end to end: an old created push is still looked up (and flagged when its entry is gone)."""
        old_day = "2026-10-05"  # 59 days before THU
        pid = int(self.h.db().execute(
            "INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, activity_id, status, op_time_entry_id)"
            " VALUES('b', 1.0, ?, ?, 1.0, 3600, ?, 'created', 424242)", (old_day, WP_A, ACT_ENG)).lastrowid)
        out = self.ok(self.h.post("/api/pushes/verify", {"from": old_day, "to": THU}))
        self.assertEqual((out["checked"], out["missing_in_op"]), (1, [pid]))

    def test_pushes_limit(self):
        self.ok(self.h.get("/api/pushes?limit=5"))
        self.err(self.h.get("/api/pushes?limit=x"), 400, "bad_request")
        self.assertEqual(self.ok(self.h.get("/api/pushes?limit=0"))["pushes"], [])

    def test_a_manual_block_is_pushed_and_then_locked(self):
        out = self.ok(self.h.post("/api/blocks", {"start": at(WED, 14), "end": at(WED, 15), "title": "Customer call",
                                                  "wp": {"id": WP_B}}), 201)
        plan = self.ok(self.h.post("/api/push/preview", {"from": WED, "to": WED}))
        self.assertEqual([(e["date"], e["wp"]["key"], e["minutes"]) for e in plan["entries"]],
                         [(WED, "APEX-18", 60)])
        self.ok(self.h.post("/api/push/execute", self.request_for(plan)))
        mid = out["meeting"]["id"]
        self.err(self.h.request("DELETE", f"/api/meetings/{mid}"), 409, "meeting_pushed")
        self.err(self.h.request("PATCH", f"/api/meetings/{mid}", {"title": "x"}), 409, "meeting_pushed")


class PushLiveClockTests(OpCase):
    """Dates relative to the real today still work: the plan uses the daemon's clock, which here is the real one."""

    def test_recent_weekdays_with_the_real_clock(self):
        import time
        h = Harness(self, fake_op=True, clock=Clock(time.time()))
        days = weekdays_before_today(2)
        for d in days:
            h.add_segment(at(d, 9), at(d, 10))
        self.ok(h.post("/api/assign", assign_body()))
        plan = self.ok(h.post("/api/push/preview", {"from": days[0], "to": days[-1]}))
        self.assertEqual(sorted(e["date"] for e in plan["entries"]), days)


# --------------------------------------------------------------------------- settings


class SettingsTests(OpCase):
    def test_get_never_returns_the_key(self):
        r = self.h.get("/api/settings")
        self.assertNotIn(self.h.fake.api_key, r.text)
        op = r.json["openproject"]
        self.assertEqual((op["api_key_set"], op["api_key_source"]), (True, "secrets"))
        self.assertNotIn("api_key", op)
        self.assertNotIn("api_key", {**op})

    def test_connection_info(self):
        out = self.ok(self.h.get("/api/settings/connection-info"))
        self.assertEqual(out, {"url": f"http://127.0.0.1:{self.h.port}", "token": self.h.ingest_token})
        self.err(self.h.get("/api/settings/connection-info", token="ingest"), 401, "unauthorized")
        self.err(self.h.get("/api/settings/connection-info", token=None), 401, "unauthorized")

    def test_put_applies_and_returns_the_new_view(self):
        out = self.ok(self.h.request("PUT", "/api/settings", {"push": {"round_minutes": 30},
                                                             "ui": {"theme": "dark"}}))
        self.assertEqual(out["push"]["round_minutes"], 30)
        self.assertEqual(out["ui"]["theme"], "dark")
        self.assertEqual(out["restart_required"], False)
        self.assertEqual(self.ok(self.h.get("/api/settings"))["push"]["round_minutes"], 30)

    def test_put_rejects_unknown_and_protected_keys(self):
        for patch in ({"server": {"port": 9999}}, {"openproject": {"trusted_hosts": ["evil.example"]}},
                      {"integrations": {"chrome_extension_dir": "/tmp/x"}}, {"nonsense": 1},
                      {"push": {"round_minutes": "fast"}}, {"push": {"round_mode": "sideways"}},
                      {"tracking": {"ignore_apps": "bitwarden"}}, {"push": {"nope": 1}},
                      {"openproject": {"base_url": "https://evil.example.com"}},
                      {"openproject": {"base_url": "http://openproject.acme.example"}}):
            with self.subTest(patch=patch):
                self.err(self.h.request("PUT", "/api/settings", patch), 400, "bad_settings")

    def test_put_with_a_dotted_key_is_a_400_never_a_500_and_never_a_dead_stored_key(self):
        """D4: ``{"openproject.base_url": ...}`` answered 500 internal_error; ``{"push.round_minutes": 30}``,
        ``{"ui.theme": "dark"}`` and ``{"meetings.min_duration_s": 70}`` answered 200, changed nothing and left a dead
        dotted key in config.json."""
        before = config.config_file().read_text() if config.config_file().exists() else None
        for patch in ({"openproject.base_url": "https://openproject.acme.example"}, {"push.round_minutes": 30},
                      {"ui.theme": "dark"}, {"meetings.min_duration_s": 70}, {"push": {"round_mode": "up"}, "ui.theme": "dark"}):
            with self.subTest(patch=patch):
                body = self.err(self.h.request("PUT", "/api/settings", patch), 400, "bad_settings")
                self.assertIn("nested", body["message"])
        after = config.config_file().read_text() if config.config_file().exists() else None
        self.assertEqual(after, before, "a refused patch must change nothing, not even the valid keys beside it")
        got = self.ok(self.h.get("/api/settings"))
        self.assertEqual((got["push"]["round_minutes"], got["push"]["round_mode"], got["ui"]["theme"]),
                         (15, config.DEFAULTS["push"]["round_mode"], "auto"))

    def test_safety_changes_need_confirmation_that_is_exactly_true(self):
        for patch in ({"push": {"allow_weekends": True}}, {"push": {"max_hours_per_day": 12}},
                      {"openproject": {"allowed_project_ids": [100]}}):
            self.err(self.h.request("PUT", "/api/settings", patch), 400, "bad_settings")
            for confirm in ("true", 1, "yes", [True], None):
                self.err(self.h.request("PUT", "/api/settings", dict(patch, confirm_safety_change=confirm)), 400,
                         "bad_settings")
        self.assertFalse(self.ok(self.h.get("/api/settings"))["push"]["allow_weekends"])
        out = self.ok(self.h.request("PUT", "/api/settings", {"push": {"allow_weekends": True, "max_hours_per_day": 12},
                                                             "confirm_safety_change": True}))
        self.assertTrue(out["push"]["allow_weekends"])
        self.assertEqual(out["push"]["max_hours_per_day"], 12)
        self.assertNotIn("confirm_safety_change", out)

    # ------------------------------------------------------------------ G6: Teams / Outlook title patterns
    TEAMS_KEY, OUTLOOK_KEY = "teams_title_patterns", "outlook_title_patterns"
    CHAT_PATTERN = "^Conversaci(?:\u00f3|o)n con (?P<chat>[^|]+?) *[|] *Microsoft Teams$"

    def put_meetings(self, **lists):
        return self.h.request("PUT", "/api/settings", {"meetings": lists})

    def test_the_title_patterns_are_readable_and_writable_settings(self):
        """G6: PUT {meetings:{teams_title_patterns: []}} answered 400 'unknown or cannot be changed through the API'."""
        got = self.ok(self.h.get("/api/settings"))["meetings"]
        self.assertEqual((got[self.TEAMS_KEY], got[self.OUTLOOK_KEY]), ([], []))
        out = self.ok(self.put_meetings(teams_title_patterns=[], outlook_title_patterns=[]))
        self.assertEqual(out["restart_required"], False)
        entries = [{"kind": "chat", "pattern": self.CHAT_PATTERN, "strength": "weak"},
                   {"kind": "meeting", "pattern": "^Reuni\u00f3n: (?P<meeting>.+)$"}]
        out = self.ok(self.put_meetings(teams_title_patterns=entries,
                                        outlook_title_patterns=[{"kind": "section", "pattern": "^(?P<section>Correo) - Outlook$"}]))
        self.assertEqual(out["meetings"][self.TEAMS_KEY],
                         [entries[0], dict(entries[1], strength="")])  # canonical: strength always present
        again = self.ok(self.h.get("/api/settings"))["meetings"]
        self.assertEqual(again[self.TEAMS_KEY], out["meetings"][self.TEAMS_KEY])
        self.assertEqual(again[self.OUTLOOK_KEY][0]["pattern"], "^(?P<section>Correo) - Outlook$")
        stored = json.loads(config.config_file().read_text())["meetings"]  # only overrides are stored, never the defaults
        self.assertEqual(set(stored), {self.TEAMS_KEY, self.OUTLOOK_KEY})

    def test_a_refused_title_pattern_answers_400_bad_settings_and_changes_nothing(self):
        good = [{"kind": "chat", "pattern": self.CHAT_PATTERN}]
        self.ok(self.put_meetings(teams_title_patterns=good))
        before = config.config_file().read_text()
        bad = [None, "x", {}, [5], [{}], [{"kind": "nope", "pattern": "a"}], [{"kind": "chat", "pattern": ""}],
               [{"kind": "chat", "pattern": "a", "strength": "Strong"}], [{"kind": "chat", "pattern": "a", "extra": 1}],
               [{"kind": "chat", "pattern": "(a+)+$"}], [{"kind": "chat", "pattern": "(a|aa){1,300}$"}],
               [{"kind": "chat", "pattern": "^(.*)\\1$"}], [{"kind": "chat", "pattern": "(?=a)b"}],
               [{"kind": "chat", "pattern": "a{99999999999}"}], [{"kind": "chat", "pattern": "x" * 301}],
               [{"kind": "chat", "pattern": "a"}] * 21, [{"kind": "chat", "pattern": "(?P<evil>a)"}]]
        for value in bad:
            for key in (self.TEAMS_KEY, self.OUTLOOK_KEY):
                with self.subTest(key=key, value=repr(value)[:50]):
                    r = self.put_meetings(**{key: value})
                    body = self.err(r, 400, "bad_settings")
                    self.assertIn(key, body["message"])
                    self.assertLessEqual(len(body["message"]), 300)
        self.assertEqual(config.config_file().read_text(), before)
        self.assertEqual(self.ok(self.h.get("/api/settings"))["meetings"][self.TEAMS_KEY],
                         [dict(good[0], strength="")])
        # a refusal also keeps the rest of the same request out
        self.err(self.h.request("PUT", "/api/settings", {"push": {"round_minutes": 30},
                                                        "meetings": {self.TEAMS_KEY: [{"kind": "x", "pattern": "a"}]}}),
                 400, "bad_settings")
        self.assertEqual(self.ok(self.h.get("/api/settings"))["push"]["round_minutes"], 15)

    def test_a_hostile_or_overlong_body_for_the_patterns_is_a_400_not_a_500(self):
        before = config.config_file().read_text()
        for value in ("(" * 5000, [{"kind": "chat", "pattern": "(" * 5000}], [{"kind": "chat", "pattern": "a" * 100000}],
                      [{"kind": "chat", "pattern": "\x00"}], [[[[[[]]]]]], [{"kind": {"a": 1}, "pattern": ["x"]}], 1e308,
                      [{"kind": "chat", "pattern": "(?P<chat>" + "a" * 290 + ")" * 2}]):
            with self.subTest(value=repr(value)[:40]):
                self.err(self.put_meetings(teams_title_patterns=value), 400, "bad_settings")
        self.assertEqual(config.config_file().read_text(), before)

    def test_a_saved_pattern_changes_how_the_next_window_is_classified(self):
        """The repro of G6: a Teams title the built-ins read as a meeting becomes a chat with the person's name once the
        user saves a pattern for it through the API; the label follows on the next sample."""
        h = self.h
        title = "Conversaci\u00f3n con Ana Torres | Microsoft Teams"

        def current() -> dict:
            h.clock.advance(1)
            self.ok(h.post("/api/ingest/window", h.window_payload(wm_class="teams-for-linux", title=title), token="ingest"))
            return self.ok(h.get("/api/status"))["tracker"]["current"]

        self.assertEqual(current()["ctx_key"], "teams|section=meeting")  # built-in: 'X | Microsoft Teams' is a meeting subject
        self.ok(self.put_meetings(teams_title_patterns=[{"kind": "chat", "pattern": self.CHAT_PATTERN}]))
        now = current()
        self.assertEqual((now["ctx_key"], now["label"]), ("teams|chat=Ana Torres", "Teams \u00b7 Ana Torres"))
        self.ok(self.put_meetings(teams_title_patterns=[]))
        self.assertEqual(current()["ctx_key"], "teams|section=meeting")

    def test_a_pattern_that_would_hang_the_matcher_is_refused(self):
        from kiply import config as cfgmod
        slow = "^" + ".*;" * cfgmod._MAX_WILD + "(?P<chat>z)$"  # noqa: SLF001 - allowed by the grammar, tens of ms on 300 ';'
        before = config.config_file().read_text()
        with mock.patch.object(cfgmod, "_PROBE_MATCH_BUDGET_S", 0.001):
            r = self.put_meetings(teams_title_patterns=[{"kind": "chat", "pattern": slow}])
        body = self.err(r, 400, "bad_settings")
        self.assertIn("too slow", body["message"])
        self.assertEqual(config.config_file().read_text(), before)

    def test_the_patterns_that_froze_the_daemon_are_refused_and_the_daemon_keeps_answering(self):
        """D1 / DEF-1: each of these was saved (200) and then stopped the whole daemon on ONE Teams window whose title held the
        pattern's own literals (``re`` holds the GIL: /api/health, /api/status and every ingest timed out)."""
        h = self.h
        freezers = ["^Chat: " + ".*" * 5 + "!$", "^Chat: " + r"\w*" * 4 + "!$", "^Chat: " + ".*" * 10 + "!$",
                    "^.*;.*;.*;.*;.*;(?P<chat>z)$", "^" + ".*;" * 6 + "(?P<chat>z)$"]
        before = config.config_file().read_text() if config.config_file().exists() else None
        for pattern in freezers:
            with self.subTest(pattern=pattern):
                body = self.err(self.put_meetings(teams_title_patterns=[{"kind": "chat", "pattern": pattern}]), 400, "bad_settings")
                self.assertIn(self.TEAMS_KEY, body["message"])
        after = config.config_file().read_text() if config.config_file().exists() else None
        self.assertEqual(after, before, "a refused pattern must change nothing")
        pwa = "ompifgpmddkgmclendfeacglnodjjndh"
        for title in ("Chat: " + "a" * 290, ";" * 298 + "!"):
            h.clock.advance(1)
            payload = h.window_payload(wm_class=f"crx_{pwa}", title=title)
            payload["focus"]["app_id"] = payload["windows"][0]["app_id"] = f"chrome-{pwa}-Default"
            started = time.monotonic()
            self.ok(h.post("/api/ingest/window", payload, token="ingest"))
            self.ok(h.get("/api/health", token=None))
            self.assertLess(time.monotonic() - started, 3)

    def test_diagnostics_titles_feed_the_editor_with_the_text_a_pattern_is_matched_against(self):
        """Each unclassified title says which list it belongs to (``app``), what to write the pattern for
        (``match_text``: the browser suffix of a window title is removed before matching) and holds no secret."""
        h = self.h
        for title in ("Qwerty zxcv unusual - Google Chrome", "Zxcvb plain app title"):
            for back in (20, 10, 0):
                self.ok(h.post("/api/ingest/window", h.window_payload(ts=h.clock() - back, wm_class="teams-for-linux",
                                                                       title=title), token="ingest"))
        titles = {t["title"]: t for t in self.ok(h.get("/api/diagnostics/titles"))["titles"]}
        suffixed = titles["Qwerty zxcv unusual - Google Chrome"]
        self.assertEqual((suffixed["app"], suffixed["match_text"], suffixed["classified_as"]),
                         ("teams", "Qwerty zxcv unusual", "other"))
        self.assertEqual(titles["Zxcvb plain app title"]["match_text"], "Zxcvb plain app title")
        for t in titles.values():
            self.assertEqual(set(t), {"app", "title", "count", "last_ts", "classified_as", "match_text"})
            self.assertLessEqual(len(t["title"]), 200)
        blob = json.dumps(titles)
        for secret in (h.ingest_token, h.ui_token):
            self.assertNotIn(secret, blob)
        # the loop the editor closes: a pattern written for match_text recognises the title that was shown
        self.ok(self.put_meetings(teams_title_patterns=[{"kind": "chat", "pattern": "^(?P<chat>Qwerty zxcv unusual)$"}]))
        h.clock.advance(1)
        self.ok(h.post("/api/ingest/window", h.window_payload(wm_class="teams-for-linux",
                                                               title="Qwerty zxcv unusual - Google Chrome"), token="ingest"))
        self.assertEqual(self.ok(h.get("/api/status"))["tracker"]["current"]["ctx_key"], "teams|chat=Qwerty zxcv unusual")

    def test_lowering_safety_values_needs_no_confirmation(self):
        out = self.ok(self.h.request("PUT", "/api/settings", {"push": {"max_hours_per_day": 6}}))
        self.assertEqual(out["push"]["max_hours_per_day"], 6)

    def test_saving_a_key_is_write_only(self):
        h = Harness(self)
        secret = "sk-test-0123456789abcdef-NOT-REAL"
        out = self.ok(h.request("PUT", "/api/settings", {"openproject": {"api_key": secret}}))
        self.assertNotIn(secret, json.dumps(out))
        self.assertTrue(out["openproject"]["api_key_set"])
        for path in ("/api/settings", "/api/status", "/api/settings/connection-info"):
            self.assertNotIn(secret, h.get(path).text)
        self.assertNotIn(secret, config.config_file().read_text())
        self.assertEqual(config.get_api_key()[0], secret)
        self.assertEqual(oct(config.secrets_file().stat().st_mode & 0o777), "0o600")
        self.assertNotIn(secret, h.logs.text)
        out = self.ok(h.request("PUT", "/api/settings", {"openproject": {"api_key": ""}}))  # an empty key clears it
        self.assertFalse(out["openproject"]["api_key_set"])
        self.assertEqual(self.ok(h.get("/api/status"))["openproject"]["configured"], False)

    def test_invalid_key_formats_are_refused_without_echo(self):
        h = Harness(self)
        for bad in ("has space inside", "tab\tinside", "x" * 300, "ñandú-key", 12345, ["k"]):
            r = h.request("PUT", "/api/settings", {"openproject": {"api_key": bad}})
            self.err(r, 400, "bad_settings")
            if isinstance(bad, str):
                self.assertNotIn(bad, r.text)

    def test_changing_the_url_drops_the_saved_key_and_the_client(self):
        self.ok(self.h.get("/api/op/work-packages/4217"))
        self.assertIsNotNone(self.h.tracker._op)
        self.ok(self.h.request("PUT", "/api/settings", {"push": {"round_minutes": 30}}))
        self.assertIsNone(self.h.tracker._op)  # rebuilt on the next use with the then-current settings
        self.ok(self.h.get("/api/op/work-packages/4217"))
        self.assertIsNotNone(self.h.tracker._op)


# --------------------------------------------------------------------------- maintenance, export, integrations


class MaintenanceTests(ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.h.add_segment(at(MON, 9), at(MON, 10), title="Secret project plan")
        self.h.add_segment(at(TUE, 9), at(TUE, 10))

    def test_purge_is_a_dry_run_unless_confirmed(self):
        out = self.ok(self.h.post("/api/maintenance/purge", {"before": TUE}))
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["counts"]["segments"], 1)
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM segments").fetchone()[0], 2)
        out = self.ok(self.h.post("/api/maintenance/purge", {"before": TUE, "confirm": False}))
        self.assertTrue(out["dry_run"])
        out = self.ok(self.h.post("/api/maintenance/purge", {"before": TUE, "confirm": True}))
        self.assertFalse(out["dry_run"])
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM segments").fetchone()[0], 1)

    def test_purge_validation(self):
        for body in ({}, {"before": "yesterday"}, {"before": 5}, {"before": "2026-12-03"}, {"before": "2030-01-01"}):
            self.assertEqual(self.h.post("/api/maintenance/purge", body).status, 400, body)
        self.err(self.h.post("/api/maintenance/purge", {"before": TUE, "confirm": "true"}), 400, "bad_request")
        self.err(self.h.post("/api/maintenance/purge", {"before": TUE, "confirm": 1}), 400, "bad_request")
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM segments").fetchone()[0], 2)

    def test_purge_reports_assigned_but_unpushed_time_it_would_destroy(self):
        ok = Harness(self, fake_op=True)
        ok.add_segment(at(MON, 9), at(MON, 11))
        self.ok(ok.post("/api/assign", assign_body()))
        out = self.ok(ok.post("/api/maintenance/purge", {"before": TUE}))
        self.assertEqual(out["unpushed_assigned_s"], 7200)

    def test_scrub(self):
        for body in ({"match": "Secret"}, {"match": "Secret", "confirm": "true"}, {"match": "Secret", "confirm": 1},
                     {"confirm": True}, {"match": 5, "confirm": True}, {"match": "x", "confirm": True},
                     {"match": "y" * 201, "confirm": True}):
            self.assertEqual(self.h.post("/api/maintenance/scrub", body).status, 400, body)
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM segments WHERE title IS NOT NULL").fetchone()[0], 1)
        r = self.h.post("/api/maintenance/scrub", {"match": "Secret project", "confirm": True})
        out = self.ok(r)
        self.assertEqual((out["neutralised"], out["deleted"]), (1, 0))
        self.assertNotIn("Secret project", r.text)  # the match text is not echoed
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM segments WHERE title IS NOT NULL").fetchone()[0], 0)

    def totals(self, day: str) -> dict:
        return self.ok(self.h.get(f"/api/day?date={day}"))["totals"]

    def test_scrub_removes_the_text_but_keeps_every_total(self):
        """PRV-002: the dialogs say 'time totals stay; only the text is removed'. Scrub used to delete the rows."""
        self.h.add_meeting(at(MON, 11), at(MON, 12), "Secret project sync")
        before = {d: self.totals(d) for d in (MON, TUE)}
        out = self.ok(self.h.post("/api/maintenance/scrub", {"match": "Secret project", "confirm": True}))
        self.assertEqual(out["counts"]["segments"], 1)
        self.assertEqual(out["counts"]["meetings"], 1)
        self.assertEqual(out["neutralised_s"], 3600 + 3600)
        self.assertEqual({d: self.totals(d) for d in (MON, TUE)}, before)
        day = self.ok(self.h.get(f"/api/day?date={MON}"))
        self.assertNotIn("Secret project", json.dumps(day))
        days = self.ok(self.h.get(f"/api/days?from={MON}&to={TUE}"))["days"]
        self.assertEqual([d["tracked_s"] for d in days], [7200, 3600])

    def test_a_scrub_dry_run_reports_and_changes_nothing(self):
        before = self.totals(MON)
        out = self.ok(self.h.post("/api/maintenance/scrub", {"match": "Secret project", "dry_run": True}))
        self.assertEqual((out["dry_run"], out["counts"]["segments"], out["neutralised_s"]), (True, 1, 3600))
        self.assertIsNone(out["wal_truncated"])
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM segments WHERE title IS NOT NULL").fetchone()[0], 1)
        self.assertEqual(self.totals(MON), before)
        self.err(self.h.post("/api/maintenance/scrub", {"match": "Secret project", "dry_run": "yes"}), 400, "bad_request")
        self.err(self.h.post("/api/maintenance/scrub", {"match": "Secret project"}), 400, "confirm_required")
        self.err(self.h.post("/api/maintenance/scrub", {"match": "Secret project", "confirm": True, "mode": "all"}),
                 400, "bad_request")

    def test_a_real_scrub_makes_the_tracker_forget_its_open_rows_and_a_dry_run_does_not(self):
        with mock.patch.object(self.h.tracker.sessionizer, "forget_open_rows") as forget:
            self.ok(self.h.post("/api/maintenance/scrub", {"match": "Secret project", "dry_run": True}))
            forget.assert_not_called()
            self.ok(self.h.post("/api/maintenance/scrub", {"match": "Secret project", "confirm": True}))
            forget.assert_called_once_with()

    def test_titles_mode_keeps_the_context_and_the_assignment(self):
        """no_title_domains keeps the domain as the context: scrubbing it as text would turn billable, assigned time into
        unassigned 'Private' time."""
        ok = Harness(self, fake_op=True)
        ok.add_segment(at(MON, 9), at(MON, 11), title="Pull request 5 - topsecret")
        self.ok(ok.post("/api/assign", assign_body()))
        before = ok.get(f"/api/day?date={MON}").json["totals"]
        self.assertEqual(before["assigned_s"], 7200)
        out = self.ok(ok.post("/api/maintenance/scrub", {"match": "atlas", "confirm": True, "mode": "titles"}))
        self.assertEqual(out["mode"], "titles")
        self.assertEqual(ok.get(f"/api/day?date={MON}").json["totals"], before)
        row = ok.db().execute("SELECT title, ctx_key FROM segments").fetchone()
        self.assertEqual((row["title"], row["ctx_key"]), (None, "vscode|project=atlas"))

    def test_scrub_reports_the_user_data_that_still_holds_the_text_and_covers_the_cache(self):
        ok = Harness(self, fake_op=True)
        ok.add_segment(at(MON, 9), at(MON, 10), title="Plan for topsecretproject")
        self.ok(ok.post("/api/assign", assign_body(name="Rule for topsecretproject")))
        conn = ok.db()
        conn.execute("INSERT INTO cache(key,value,fetched_at) VALUES('gh:pr:https://github.com/a/topsecretproject/pull/5','{}',?)",
                     (ok.clock(),))
        out = self.ok(ok.post("/api/maintenance/scrub", {"match": "topsecretproject", "confirm": True}))
        self.assertEqual(out["counts"]["cache"], 1)
        rule_ids = [r["id"] for r in self.ok(ok.get("/api/rules"))["rules"]]
        self.assertEqual(out["matched_not_removed"]["rules"], rule_ids)
        self.assertNotIn("topsecretproject", json.dumps(out))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0], 0)

    def test_time_keeps_accruing_on_an_activity_that_is_open_while_it_is_scrubbed(self):
        """The tracker holds the open row in memory: a delete made it UPDATE a row that no longer existed (the time on the
        scrubbed site was lost until the context changed), and a neutralised row must never get its text written back."""
        h = self.h
        t0 = at(THU, 13, 0)

        def work(frm: int, to: int) -> None:
            for i in range(frm, to):
                h.clock.t = t0 + i
                self.ok(h.post("/api/ingest/window", h.window_payload(ts=t0 + i, title="a.c - atlas - Visual Studio Code"),
                               token="ingest"))

        work(0, 61)
        self.assertEqual(self.totals(THU)["tracked_s"], 60)
        out = self.ok(h.post("/api/maintenance/scrub", {"match": "atlas", "confirm": True}))
        self.assertGreaterEqual(out["neutralised"], 1)
        self.assertEqual(self.totals(THU)["tracked_s"], 60)
        work(61, 121)
        self.assertAlmostEqual(self.totals(THU)["tracked_s"], 120, delta=1.01)  # at most the one second between two samples
        old = h.db().execute("SELECT title, label, ctx_key FROM segments ORDER BY id LIMIT 1").fetchone()
        self.assertEqual((old["title"], old["label"], old["ctx_key"]), (None, "Private", "private"))


class ExportTests(ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.h.add_segment(at(TUE, 9), at(TUE, 10))
        self.h.add_segment(at(TUE, 10), at(TUE, 11), app="firefox", ctx_key="firefox|domain=evil.example",
                           label="=HYPERLINK(\"http://evil.example\",\"x\")")
        self.h.add_segment(at(TUE, 11), at(TUE, 12), app="firefox", ctx_key="firefox|domain=plus",
                           label="+SUM(1+1)")
        self.h.add_segment(at(TUE, 12), at(TUE, 13), app="firefox", ctx_key="firefox|domain=at", label="@cmd")
        self.h.add_segment(at(TUE, 13), at(TUE, 14), app="firefox", ctx_key="firefox|domain=dash", label="-2+3")

    def test_csv(self):
        r = self.h.get(f"/api/export?from={MON}&to={THU}")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["content-type"], "text/csv; charset=utf-8")
        self.assertEqual(r.headers["content-disposition"], f'attachment; filename="kiply-{MON}_{THU}.csv"')
        rows = list(csv.reader(io.StringIO(r.text)))
        self.assertEqual(rows[0][:4], ["date", "start", "end", "seconds"])
        contexts = {row[rows[0].index("context")] for row in rows[1:]}
        self.assertEqual(contexts, {"VS Code · atlas", "'=HYPERLINK(\"http://evil.example\",\"x\")", "'+SUM(1+1)",
                                    "'@cmd", "'-2+3"})
        self.assertFalse(any(c[:1] in "=+-@\t\r" for row in rows[1:] for c in row if c))

    def test_json(self):
        r = self.h.get(f"/api/export?from={MON}&to={THU}&format=json")
        self.assertEqual(r.headers["content-type"], "application/json; charset=utf-8")
        data = r.json
        self.assertEqual((data["from"], data["to"]), (MON, THU))
        self.assertEqual(len(data["rows"]), 5)
        self.assertEqual(set(data["rows"][0]), {"date", "start", "end", "seconds", "kind", "track", "app", "context",
                                                "wp_id", "wp_key", "wp_subject", "source", "pushed"})

    def test_adjacent_slices_of_one_context_are_merged(self):
        self.h.add_segment(at(WED, 9), at(WED, 10))
        self.h.add_segment(at(WED, 10), at(WED, 11))
        rows = self.ok(self.h.get(f"/api/export?from={WED}&to={WED}&format=json"))["rows"]
        self.assertEqual([r["seconds"] for r in rows], [7200])

    def test_validation(self):
        self.err(self.h.get(f"/api/export?from={MON}&to={THU}&format=xlsx"), 400, "bad_request")
        self.err(self.h.get("/api/export"), 400, "bad_range")
        self.err(self.h.get("/api/export?from=2000-01-01&to=2100-01-01"), 400, "bad_range")

    def test_filename_cannot_be_influenced(self):
        r = self.h.get(f"/api/export?from={MON}&to={THU}&format=csv")
        self.assertRegex(r.headers["content-disposition"], r'^attachment; filename="kiply-[0-9_-]+\.csv"$')
        self.err(self.h.get(f"/api/export?from={MON}%0d%0aX-Evil:1&to={THU}"), 400, "bad_range")


class IntegrationTests(ServerCase):
    def vscode_dir(self) -> Path:
        user = self.h.root / "vscode" / "User"
        user.mkdir(parents=True, exist_ok=True)
        return user

    def test_vscode_without_a_user_directory(self):
        out = self.ok(self.h.get("/api/integrations/vscode"))
        self.assertEqual((out["configured"], out["has_window_title"], out["can_apply"]), (False, False, False))
        self.assertIn("window.title", out["proposed"])
        self.err(self.h.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")
        self.assertEqual(list((self.h.root / "vscode").iterdir()), [])

    def test_vscode_apply_inserts_only_the_missing_key_and_keeps_the_rest(self):
        settings = self.vscode_dir() / "settings.json"
        original = '{\n  // my editor\n  "editor.fontSize": 14, /* keep */\n  "files.autoSave": "afterDelay",\n}\n'
        settings.write_text(original)
        out = self.ok(self.h.get("/api/integrations/vscode"))
        self.assertEqual((out["configured"], out["has_window_title"], out["can_apply"]), (False, False, True))
        self.assertTrue(out["diff_preview"])
        self.assertEqual(settings.read_text(), original)  # a preview changes nothing
        for body in ({}, {"confirm": "true"}, {"confirm": 1}):
            self.err(self.h.post("/api/integrations/vscode/apply", body), 400, "confirm_required")
        self.assertEqual(settings.read_text(), original)
        res = self.ok(self.h.post("/api/integrations/vscode/apply", {"confirm": True}))
        self.assertTrue(res["applied"])
        text = settings.read_text()
        self.assertIn("// my editor", text)
        self.assertIn("/* keep */", text)
        self.assertIn('"window.title"', text)
        backups = [p for p in settings.parent.iterdir() if p.name != "settings.json"]
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), original)
        self.assertEqual(self.ok(self.h.get("/api/integrations/vscode"))["has_window_title"], True)

    def test_vscode_never_overwrites_an_existing_window_title(self):
        settings = self.vscode_dir() / "settings.json"
        original = '{"window.title": "mine ${rootName}"}\n'
        settings.write_text(original)
        out = self.ok(self.h.get("/api/integrations/vscode"))
        self.assertEqual(out["has_window_title"], True)
        self.err(self.h.post("/api/integrations/vscode/apply", {"confirm": True}), 409, "vscode_not_applied")
        self.assertEqual(settings.read_text(), original)

    def test_nothing_outside_the_temp_tree_is_written_by_the_integration(self):
        self.vscode_dir()
        self.h.post("/api/integrations/vscode/apply", {"confirm": True})
        for path in (self.h.root / "vscode").rglob("*"):
            self.assertTrue(str(path).startswith(str(self.h.root)))

    def test_static_ui_is_served_with_security_headers(self):
        r = self.h.get("/", token=None)
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/html"))
        self.assertIn(b"<html", r.body[:400].lower())
        self.assertIn("default-src 'self'", r.headers["content-security-policy"])
        self.assertEqual(self.h.get("/index.html", token=None).body, r.body)
        self.assertEqual(self.h.get("/app.js", token=None).status, 200)


# --------------------------------------------------------------------------- RES-10 / D1: blocks over locked time


class _BlockOverLockedBase(OpCase):
    """A block drawn over time the screen was locked (a meeting in person, work away from the computer)."""

    def setUp(self) -> None:
        super().setUp()
        self.h.add_segment(at(TUE, 9), at(TUE, 10))
        self.h.add_segment(at(TUE, 10), at(TUE, 11), kind="locked", app="locked", ctx_key="locked", label="Locked",
                           facets={"app": "locked"})

    def day(self) -> dict:
        return self.ok(self.h.get(f"/api/day?date={TUE}"))

    def block(self, start, end, **kw):
        return self.ok(self.h.post("/api/blocks", dict({"start": start, "end": end, "title": "Customer call",
                                                        "wp": {"id": WP_A}}, **kw)), 201)


class BlockOverLockedTests(_BlockOverLockedBase):
    """The default: a block the user adds counts as tracked time also over locked time, and nothing warns about it."""

    def test_a_block_over_locked_time_counts_as_tracked_meeting_and_assigned_time(self):
        out = self.block(at(TUE, 10), at(TUE, 11))
        self.assertEqual((out["warnings"], out["locked_s"]), ([], 0))
        totals = self.day()["totals"]
        self.assertEqual((totals["locked_s"], totals["meeting_s"], totals["assigned_s"]), (0, 3600, 3600))
        self.assertEqual(totals["tracked_s"], 7200)
        plan = self.ok(self.h.post("/api/push/preview", {"from": TUE, "to": TUE}))
        self.assertEqual(sum(e["seconds"] for e in plan["entries"]), 3600)  # only the block has a work package

    def test_an_unassigned_block_over_locked_time_is_unassigned_meeting_time(self):
        out = self.ok(self.h.post("/api/blocks", {"start": at(TUE, 10), "end": at(TUE, 11), "title": "In person"}), 201)
        self.assertEqual((out["warnings"], out["locked_s"]), ([], 0))
        totals = self.day()["totals"]
        self.assertEqual((totals["meeting_s"], totals["locked_s"], totals["unassigned_s"]), (3600, 0, 7200))

    def test_a_partly_locked_block_counts_in_full(self):
        out = self.block(at(TUE, 9, 30), at(TUE, 10, 30))
        totals = self.day()["totals"]
        self.assertEqual((totals["meeting_s"], totals["locked_s"], out["locked_s"]), (3600, 1800, 0))

    def test_a_detected_meeting_over_locked_time_still_does_not_count(self):
        self.h.add_meeting(at(TUE, 10), at(TUE, 11), "Weekly sync")
        totals = self.day()["totals"]
        self.assertEqual((totals["locked_s"], totals["meeting_s"]), (3600, 0))


class BlockOverLockedSwitchedOffTests(_BlockOverLockedBase):
    """``resolver.MANUAL_BLOCKS_OVERRIDE_LOCKED = False`` (locked time is never billable): the API must say so instead of
    answering 201 with ``warnings: []`` and a block that is listed as an hour of meeting while contributing nothing."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(resolver, "MANUAL_BLOCKS_OVERRIDE_LOCKED", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_block_over_locked_time_warns_and_every_view_agrees_that_it_does_not_count(self):
        out = self.block(at(TUE, 10), at(TUE, 11))
        self.assertIn("block_overlaps_locked", out["warnings"])
        self.assertEqual(out["locked_s"], 3600)
        totals = self.day()["totals"]
        self.assertEqual((totals["locked_s"], totals["meeting_s"], totals["assigned_s"]), (3600, 0, 0))
        tree = self.ok(self.h.get(f"/api/activities?from={TUE}&to={TUE}"))
        self.assertEqual(sum(n["assigned_s"] for g in tree["groups"] for n in g["nodes"]), 0)
        plan = self.ok(self.h.post("/api/push/preview", {"from": TUE, "to": TUE}))
        self.assertEqual(plan["entries"], [])

    def test_a_partly_locked_block_reports_exactly_the_seconds_that_do_not_count(self):
        out = self.block(at(TUE, 9, 30), at(TUE, 10, 30))
        totals = self.day()["totals"]
        self.assertEqual(totals["meeting_s"], 1800)
        self.assertEqual(out["locked_s"], out["meeting"]["seconds"] - totals["meeting_s"])
        self.assertEqual(out["warnings"], ["block_overlaps_locked"])
        self.assertEqual(totals["assigned_s"], 1800)

    def test_a_block_that_does_not_touch_locked_time_has_no_warning(self):
        out = self.block(at(TUE, 14), at(TUE, 15))
        self.assertEqual((out["warnings"], out["locked_s"]), ([], 0))

    def test_a_block_over_midnight_adds_up_the_locked_seconds_of_both_days(self):
        for start, end in ((at(TUE, 23), at(WED, 0)), (at(WED, 0), at(WED, 0, 30))):
            self.h.add_segment(start, end, kind="locked", app="locked", ctx_key="locked", label="Locked",
                               facets={"app": "locked"})
        out = self.block(at(TUE, 22, 30), at(WED, 1))
        self.assertEqual(out["locked_s"], 3600 + 1800)

    def test_no_warning_when_locked_time_counts_by_configuration_or_by_the_resolver_switch(self):
        config.update({"meetings": {"count_while_locked": True}})
        out = self.block(at(TUE, 10), at(TUE, 11))
        self.assertEqual((out["warnings"], out["locked_s"]), ([], 0))
        self.assertEqual(self.day()["totals"]["meeting_s"], 3600)
        config.update({"meetings": {"count_while_locked": False}})
        with mock.patch.object(resolver, "MANUAL_BLOCKS_OVERRIDE_LOCKED", True):
            other = self.block(at(TUE, 10), at(TUE, 11), title="Second")
        self.assertEqual((other["warnings"], other["locked_s"]), ([], 0))

    def test_moving_a_block_onto_locked_time_warns_and_moving_it_away_does_not(self):
        out = self.block(at(TUE, 14), at(TUE, 15))
        mid = out["meeting"]["id"]
        moved = self.ok(self.h.request("PATCH", f"/api/meetings/{mid}", {"start": at(TUE, 10, 30), "end": at(TUE, 11, 30)}))
        self.assertEqual((moved["warnings"], moved["locked_s"]), (["block_overlaps_locked"], 1800))
        self.assertEqual(self.day()["totals"]["meeting_s"], 1800)
        back = self.ok(self.h.request("PATCH", f"/api/meetings/{mid}", {"start": at(TUE, 14), "end": at(TUE, 15)}))
        self.assertEqual((back["warnings"], back["locked_s"]), ([], 0))
        renamed = self.ok(self.h.request("PATCH", f"/api/meetings/{mid}", {"title": "Renamed"}))
        self.assertEqual(renamed["warnings"], [])


# --------------------------------------------------------------------------- RES-12: huge numbers are a 400


class HugeNumberTests(OpCase):
    HUGE = 2 ** 63

    def setUp(self) -> None:
        super().setUp()
        self.h.add_segment(at(THU, 9), at(THU, 10))

    def stored(self) -> tuple:
        conn = self.h.db()
        return tuple(conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in ("rules", "manual_assignments"))

    def test_ids_beyond_the_integer_range_are_refused_before_they_reach_sql(self):
        cl = [dict(ATLAS)]
        rng = [{"start": at(THU, 9), "end": at(THU, 9, 30)}]
        cases = [
            ("POST", "/api/assign", assign_body(activity_id=self.HUGE)),
            ("POST", "/api/assign", assign_body(activity_id=-2 ** 70)),
            ("POST", "/api/assign", assign_body(activity_id=2 ** 31)),  # the first value past the 32-bit ids OpenProject has
            ("POST", "/api/assign", {"action": "assign", "persist": False, "ranges": rng, "wp": {"id": WP_A},
                                     "activity_id": self.HUGE}),
            ("POST", "/api/assign", assign_body(wp={"id": self.HUGE})),
            ("POST", "/api/rules", {"action": "assign", "wp": {"id": WP_A}, "clauses": cl, "activity_id": -2 ** 70}),
            ("POST", "/api/rules", {"action": "assign", "wp": {"id": WP_A}, "clauses": cl, "activity_id": 2 ** 70}),
            ("POST", "/api/assign/undo", {"replaced": [{"rule_id": self.HUGE}]}),
            ("POST", "/api/assign/undo", {"replaced": [{"rule_id": True}]}),
            ("POST", "/api/assign/undo", {"created_rule_ids": [self.HUGE]}),
            ("POST", "/api/assign/undo", {"created_manual_ids": [self.HUGE]}),
            ("POST", "/api/rules/preview", {"from": THU, "to": THU, "clauses": cl, "id": self.HUGE}),
            ("POST", "/api/pushes/1/resolve", {"action": "confirm", "confirm": True, "op_time_entry_id": self.HUGE}),
        ]
        before = self.stored()
        for method, path, body in cases:
            r = self.h.request(method, path, body)
            self.assertEqual(r.status, 400, (path, str(body)[:80], r.text[:120]))
            self.assertIn(r.error_code, ("bad_request", "bad_rule"), (path, r.text[:120]))
        self.assertEqual(self.stored(), before, "a refused request writes nothing")

    def test_the_largest_valid_ids_are_still_accepted(self):
        out = self.ok(self.h.post("/api/assign/undo", {"created_rule_ids": [2 ** 31 - 1], "created_manual_ids": [2 ** 31 - 1]}))
        self.assertEqual(out["deleted_rules"], 1)  # bound by the integer range, nothing was deleted: the count is of ids offered
        self.assertEqual(self.ok(self.h.post("/api/assign", assign_body(activity_id=2 ** 31 - 1)))["warnings"], [])

    def test_open_snapshot_timestamps_outside_the_calendar_are_a_400(self):
        for ts in ("1e308", "-1e308", "1e12", "253402300799", "-62135596800", "1e15", "nan", "inf", "-0"):
            r = self.h.get("/api/open?ts=" + ts)
            self.assertEqual(r.status, 400, (ts, r.text[:100]))
            self.assertEqual(r.error_code, "bad_request")
        for ts in (str(at(THU, 9, 30)), "1e9"):
            self.assertEqual(self.h.get("/api/open?ts=" + ts).status, 200, ts)


# --------------------------------------------------------------------------- LED-2 / LED-4: ledger durability, recheck


class LedgerSafetyTests(OpCase):
    def pending(self, status="pending", created_at=1.0, day=TUE, wp=WP_A, minutes=60) -> int:
        conn = self.h.db()
        pushplan.ensure_schema(conn)
        cur = conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, activity_id, status)"
                           " VALUES('b', ?, ?, ?, ?, ?, ?, ?)", (created_at, day, wp, minutes / 60, minutes * 60, ACT_ENG, status))
        return int(cur.lastrowid)

    def state(self, pid: int) -> tuple:
        row = self.h.db().execute("SELECT status, op_time_entry_id FROM pushes WHERE id = ?", (pid,)).fetchone()
        return row[0], row[1]

    # ------------------------------------------------------------------ LED-2
    def test_the_claim_is_synced_to_disk_before_the_post_leaves_the_machine(self):
        """Crash safety of SPEC 8.8 ('COMMIT - and only then POST'): under ``synchronous=NORMAL`` in WAL mode a
        power cut can roll back the pending row after the entry exists in OpenProject, and the time is offered again.
        A unit test cannot cut the power, so it checks the proxy: FULL (2) on the connection that commits the claim, and the
        row visible to another connection at the moment the request is sent."""
        self.h.add_segment(at(TUE, 9), at(TUE, 11))
        self.ok(self.h.post("/api/assign", assign_body(activity_id=ACT_ENG)))
        plan = self.ok(self.h.post("/api/push/preview", {"from": MON, "to": WED}))
        body = {"plan_id": plan["plan_id"], "confirm": True, "confirm_days": [],
                "entries": [{"id": e["id"], "include": True, "minutes": e["minutes"], "comment": e["comment"],
                             "activity_id": e["activity"]["id"], "overrides": [], "ack_language": False}
                            for e in plan["entries"]]}
        seen: dict = {}
        real_claim, real_create = pushplan._claim, openproject.OpenProjectClient.create_time_entry

        def spy_claim(conn, *a, **kw):
            seen["conn"] = conn
            return real_claim(conn, *a, **kw)

        def spy_create(client, *a, **kw):
            seen["synchronous"] = seen["conn"].execute("PRAGMA synchronous").fetchone()[0]
            other = sqlite3.connect(self.h.tracker.db_path)
            try:
                seen["pending_visible"] = other.execute("SELECT COUNT(*) FROM pushes WHERE status = 'pending'").fetchone()[0]
            finally:
                other.close()
            return real_create(client, *a, **kw)

        with mock.patch.object(pushplan, "_claim", spy_claim), \
                mock.patch.object(openproject.OpenProjectClient, "create_time_entry", spy_create):
            res = self.ok(self.h.post("/api/push/execute", body))
        self.assertEqual(res["created"], 1)
        self.assertEqual(seen["synchronous"], 2)
        self.assertEqual(seen["pending_visible"], 1)

    # ------------------------------------------------------------------ LED-4
    def test_recheck_settles_a_pending_row_whose_entry_exists(self):
        eid = self.h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG, comment="x")
        pid = self.pending()
        out = self.ok(self.h.post(f"/api/pushes/{pid}/recheck", {}))
        self.assertEqual(out["outcome"], "created")
        self.assertEqual((out["push"]["id"], out["push"]["status"], out["push"]["op_time_entry_id"]), (pid, "created", eid))
        self.assertEqual(self.state(pid), ("created", eid))
        self.assertEqual(self.h.fake.posts, [])  # a recheck only reads

    def test_recheck_also_settles_an_unknown_row(self):
        eid = self.h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        pid = self.pending("unknown")
        self.assertEqual(self.ok(self.h.post(f"/api/pushes/{pid}/recheck", {}))["outcome"], "created")
        self.assertEqual(self.state(pid), ("created", eid))

    def test_recheck_with_no_matching_entry_says_so_and_changes_nothing(self):
        pid = self.pending()
        out = self.ok(self.h.post(f"/api/pushes/{pid}/recheck", {}))
        self.assertEqual(out["outcome"], "not_found")
        self.assertEqual(out["push"]["status"], "pending")
        self.assertEqual(self.state(pid), ("pending", None))  # never released on its own

    def test_recheck_with_two_candidates_does_not_guess(self):
        self.h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        self.h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        pid = self.pending("unknown")
        self.assertEqual(self.ok(self.h.post(f"/api/pushes/{pid}/recheck", {}))["outcome"], "ambiguous")
        self.assertEqual(self.state(pid), ("unknown", None))

    def test_recheck_tells_an_unreachable_openproject_from_no_match(self):
        pid = self.pending()
        self.h.fake.inject("drop", method="GET", path=r"/time_entries", times=None)
        self.err(self.h.post(f"/api/pushes/{pid}/recheck", {}), 502, "op_unreachable")
        self.assertEqual(self.state(pid), ("pending", None))

    def test_recheck_reports_a_refused_key_as_such(self):
        pid = self.pending()
        self.h.fake.inject("status", method="GET", path=r"/", times=None, code=401)
        self.err(self.h.post(f"/api/pushes/{pid}/recheck", {}), 502, "op_auth")
        self.assertEqual(self.state(pid), ("pending", None))

    def test_recheck_refuses_rows_that_are_settled_missing_or_still_being_sent(self):
        for status in ("created", "failed", "released"):
            pid = self.pending(status)
            self.err(self.h.post(f"/api/pushes/{pid}/recheck", {}), 409, "invalid_state")
        self.err(self.h.post("/api/pushes/9999/recheck", {}), 404, "not_found")
        young = self.pending(created_at=self.h.clock())  # claimed a moment ago: its POST may be on the wire
        self.err(self.h.post(f"/api/pushes/{young}/recheck", {}), 409, "push_in_progress")
        self.assertEqual(self.h.fake.requests_to("GET", r"/time_entries"), [])

    def test_recheck_without_an_api_key(self):
        pid = self.pending()
        config.clear_api_key()
        self.h.tracker.drop_op_client()
        self.err(self.h.post(f"/api/pushes/{pid}/recheck", {}), 400, "op_not_configured")

    # ------------------------------------------------------------------ G5: the unknown-push recovery path over HTTP
    def resolve(self, pid: int, **body):
        return self.h.post(f"/api/pushes/{pid}/resolve", body)

    def test_release_with_a_lookalike_entry_is_refused_and_lifted_only_by_the_flag_true(self):
        """G5: the API dropped ``acknowledge_duplicate_risk``, so the 409 ``entry_may_exist`` of ``pushplan`` could not be
        lifted over HTTP.  The flag counts only as exact JSON ``true``; the refusal names the candidates."""
        eid = self.h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        pid = self.pending("unknown")
        refused = self.err(self.resolve(pid, action="release", confirm=True), 409, "entry_may_exist")
        self.assertEqual(refused["details"], {"candidate_ids": [eid]})
        for flag in ("true", "True", 1, None, [True], {"a": True}, False, 0, ""):
            with self.subTest(flag=flag):
                self.err(self.resolve(pid, action="release", confirm=True, acknowledge_duplicate_risk=flag), 409,
                         "entry_may_exist")
        self.err(self.resolve(pid, action="release", confirm=True, acknowledge_mismatch=True), 409,
                 "entry_may_exist")  # the other flag does not lift this check
        self.assertEqual(self.state(pid), ("unknown", None))
        row = self.ok(self.resolve(pid, action="release", confirm=True, acknowledge_duplicate_risk=True))
        self.assertEqual((row["id"], row["status"]), (pid, "released"))
        self.assertIn(f"#{eid}", row["error"])  # the risk the user accepted stays on the row
        self.assertEqual(self.state(pid)[0], "released")
        self.assertEqual(self.h.fake.posts, [])  # a release never writes to OpenProject

    def test_the_acknowledge_flag_never_replaces_confirm(self):
        self.h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        pid = self.pending("unknown")
        for confirm in (None, False, "true", 1):
            self.err(self.resolve(pid, action="release", confirm=confirm, acknowledge_duplicate_risk=True), 400,
                     "confirm_required")
        self.assertEqual(self.state(pid), ("unknown", None))

    def test_release_without_a_lookalike_needs_no_flag(self):
        pid = self.pending("unknown")
        self.assertEqual(self.ok(self.resolve(pid, action="release", confirm=True))["status"], "released")

    def test_confirm_with_a_mismatching_entry_is_refused_and_lifted_only_by_the_flag_true(self):
        """G5: ``acknowledge_mismatch`` was dropped as well; a confirm that points at an entry of another day, work
        package, size or owner is a 409 ``entry_mismatch`` until the flag is exactly ``true``."""
        wrong_day = self.h.fake.add_time_entry(WED, 60, WP_A, activity=ACT_ENG)
        pid = self.pending("unknown")
        refused = self.err(self.resolve(pid, action="confirm", confirm=True, op_time_entry_id=wrong_day), 409,
                           "entry_mismatch")
        self.assertEqual(refused["details"], {"mismatch": ["day"]})
        for flag in ("true", 1, None, [True], False, 0):
            with self.subTest(flag=flag):
                self.err(self.resolve(pid, action="confirm", confirm=True, op_time_entry_id=wrong_day,
                                      acknowledge_mismatch=flag), 409, "entry_mismatch")
        self.err(self.resolve(pid, action="confirm", confirm=True, op_time_entry_id=wrong_day,
                              acknowledge_duplicate_risk=True), 409, "entry_mismatch")  # the other flag does not lift it
        self.assertEqual(self.state(pid), ("unknown", None))
        row = self.ok(self.resolve(pid, action="confirm", confirm=True, op_time_entry_id=wrong_day,
                                   acknowledge_mismatch=True))
        self.assertEqual((row["status"], row["op_time_entry_id"]), ("created", wrong_day))
        self.assertIn("differs", row["error"])
        self.assertEqual(self.state(pid), ("created", wrong_day))

    def test_confirm_with_the_candidate_the_refusal_named_needs_no_flag(self):
        """The usual way out of ``entry_may_exist``: mark the push as created with the id the refusal listed."""
        eid = self.h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        pid = self.pending("unknown")
        ids = self.err(self.resolve(pid, action="release", confirm=True), 409, "entry_may_exist")["details"]["candidate_ids"]
        row = self.ok(self.resolve(pid, action="confirm", confirm=True, op_time_entry_id=ids[0]))
        self.assertEqual((row["status"], row["op_time_entry_id"]), ("created", eid))
        self.assertIsNone(row["error"])

    def test_recheck_settles_the_row_a_refused_release_pointed_at(self):
        """The other way out, over HTTP: release is refused with the look-alike, recheck links it, nothing is released."""
        eid = self.h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        pid = self.pending("unknown")
        self.err(self.resolve(pid, action="release", confirm=True), 409, "entry_may_exist")
        out = self.ok(self.h.post(f"/api/pushes/{pid}/recheck", {}))
        self.assertEqual((out["outcome"], out["push"]["status"], out["push"]["op_time_entry_id"]), ("created", "created", eid))

    def test_a_row_being_sent_cannot_be_settled_and_says_so(self):
        """``push_in_flight``: 409 for both actions whatever the flags say, and the ledger row reports ``in_flight``."""
        eid = self.h.fake.add_time_entry(TUE, 60, WP_A, activity=ACT_ENG)
        pid = self.pending("unknown")
        with pushplan._INFLIGHT_LOCK:
            pushplan._INFLIGHT.add(pid)
        try:
            for body in ({"action": "release", "confirm": True},
                         {"action": "release", "confirm": True, "acknowledge_duplicate_risk": True},
                         {"action": "confirm", "confirm": True, "op_time_entry_id": eid},
                         {"action": "confirm", "confirm": True, "op_time_entry_id": eid, "acknowledge_mismatch": True}):
                with self.subTest(body=body):
                    self.err(self.resolve(pid, **body), 409, "push_in_flight")
            rows = {p["id"]: p for p in self.ok(self.h.get("/api/pushes"))["pushes"]}
            self.assertTrue(rows[pid]["in_flight"])
            self.err(self.h.post(f"/api/pushes/{pid}/recheck", {}), 409, "push_in_progress")
        finally:
            with pushplan._INFLIGHT_LOCK:
                pushplan._INFLIGHT.discard(pid)
        self.assertEqual(self.state(pid), ("unknown", None))
        self.assertFalse({p["id"]: p for p in self.ok(self.h.get("/api/pushes"))["pushes"]}[pid]["in_flight"])


if __name__ == "__main__":
    unittest.main()
