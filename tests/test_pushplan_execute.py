"""``execute_plan``: the only code path that writes to OpenProject.

Every test talks to the fake OpenProject (loopback).  The suite checks what is sent, what is recorded, and above all
what is NOT sent: a request that fails validation, a stale plan, a second execution, a crash or an unknown outcome
must never produce a second or an unchecked POST."""

import json
import logging
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pushplan_support import (  # noqa: E402
    ACT_ENG, ACT_MEET, API_KEY, Env, MON, SAT, TUE, UNSET, WP_A, WP_B, WP_CS, WP_OTHER_SCOPE, WP_VIEW, at, run_threads)
from kiply import pushplan  # noqa: E402
from kiply.openproject import OPAuthError, OPNetworkError  # noqa: E402
from kiply.pushplan import PushError  # noqa: E402


class Crash(BaseException):
    """Simulates the process dying: not an Exception, so no ``except Exception`` can swallow it."""


class HookedOP:
    """Delegates to the real client; ``hooks[name](real_callable, *args, **kw)`` can wrap or replace a method."""

    def __init__(self, inner):
        self._inner = inner
        self.hooks = {}
        self.calls = []

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args, **kw):
            self.calls.append(name)
            hook = self.hooks.get(name)
            return hook(attr, *args, **kw) if hook else attr(*args, **kw)
        return call


class LogCatcher(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def text(self):
        return "\n".join(self.lines)


class ExecBase(Env):
    def setUp(self):
        super().setUp()
        self.logs = LogCatcher()
        root = logging.getLogger()
        self._old_level = root.level
        root.addHandler(self.logs)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, self._old_level)
        self.addCleanup(root.removeHandler, self.logs)

    def posts(self):
        return self.fake.requests_to("POST", r"/time_entries$")

    def plan_state(self, plan):
        return self.store.get(plan["plan_id"]).state

    def one_day(self, minutes=120, wp=WP_A, day=MON):
        self.work(day, wp, minutes)
        return self.preview(day, day)

    def single(self, **kw):
        plan = self.one_day(**kw)
        self.assertEqual(len(plan["entries"]), 1)
        return plan

    def hooked(self):
        return HookedOP(self.op)

    def assert_nothing_sent(self):
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.ledger(), [])
        self.assertEqual(self.consumed_seconds(), 0)


class HappyPathTests(ExecBase):
    def test_one_entry_is_created_and_recorded(self):
        plan = self.single(minutes=127)
        res = self.execute(plan)
        self.assertEqual(set(res), {"batch_id", "results", "created", "failed", "unknown"})
        self.assertEqual((res["created"], res["failed"], res["unknown"]), (1, 0, 0))
        r = res["results"][0]
        self.assertEqual((r["id"], r["status"], r["minutes"], r["error"]), ("e1", "created", 120, None))
        self.assertIsInstance(r["op_time_entry_id"], int)
        # what was sent
        self.assertEqual(len(self.fake.posts), 1)
        body = self.fake.posts[0]
        self.assertEqual(body["spentOn"], MON)
        self.assertEqual(body["hours"], "PT2H")
        self.assertEqual(body["comment"]["format"], "plain")
        self.assertEqual(body["_links"]["entity"]["href"], f"/api/v3/work_packages/{WP_A}")
        self.assertEqual(body["_links"]["activity"]["href"], f"/api/v3/time_entries/activities/{ACT_ENG}")
        self.assertEqual(body["_links"]["user"]["href"], f"/api/v3/users/{self.fake.me_id}")
        self.assertEqual(self.fake.entries[r["op_time_entry_id"]]["wp"], WP_A)
        # what was recorded
        rows = self.ledger()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["status"], row["op_time_entry_id"], row["spent_on"], row["wp_id"], row["hours"]),
                         ("created", r["op_time_entry_id"], MON, WP_A, 2.0))
        self.assertEqual(row["batch_id"], res["batch_id"])
        self.assertEqual(row["seconds"], 7200)
        self.assertEqual(row["activity_id"], ACT_ENG)
        self.assertEqual(row["wp_key"], "APEX-17")
        # the EARLIEST 7200 s of the 7620 s were consumed; the 7 minutes remain available
        ivs = self.conn.execute("SELECT start_ts, end_ts FROM pushed_intervals ORDER BY start_ts").fetchall()
        self.assertEqual(len(ivs), 1)
        self.assertAlmostEqual(ivs[0][0], at(MON, 9), places=3)
        self.assertAlmostEqual(ivs[0][1], at(MON, 11), places=3)
        left = self.resolver(self.conn, self.cfg, MON, MON)
        self.assertEqual(len(left), 1)
        self.assertAlmostEqual(left[0].seconds, 420, places=3)
        self.assertEqual(self.plan_state(plan), "done")

    def test_audit_row_and_no_plan_id_anywhere(self):
        plan = self.single()
        self.execute(plan)
        audit = self.conn.execute("SELECT * FROM kiply_push_audit").fetchall()
        self.assertEqual(len(audit), 1)
        a = audit[0]
        self.assertEqual((a["entry_id"], a["wp_id"], a["spent_on"], a["minutes"]), ("e1", WP_A, MON, 120))
        self.assertEqual(json.loads(a["overrides_requested"]), [])
        self.assertEqual((a["ack_language"], a["comment_edited"], a["day_confirmed"]), (0, 0, 0))
        self.assertEqual(a["push_id"], self.ledger()[0]["id"])
        # the plan id is a capability: it is never stored in clear
        for table in ("pushes", "kiply_push_audit", "meta", "cache"):
            for row in self.conn.execute(f"SELECT * FROM {table}"):
                self.assertNotIn(plan["plan_id"], " ".join(str(v) for v in tuple(row)))
        self.assertNotIn(plan["plan_id"], self.logs.text())

    def test_logs_never_contain_secrets_titles_or_urls(self):
        self.work(MON, WP_A, 120, comment="Secret customer ticket 4711", source="rule", rule_id=1,
                  label="Super secret window title")
        plan = self.preview(MON, MON)
        self.execute(plan)
        text = self.logs.text()
        for banned in (API_KEY, "Secret customer", "secret window", self.fake.base_url, "127.0.0.1", plan["plan_id"]):
            self.assertNotIn(banned, text)

    def test_several_entries_are_created_in_plan_order(self):
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 60, start=(12, 0))
        self.work(TUE, WP_CS, 90)
        plan = self.preview(MON, TUE)
        res = self.execute(plan)
        self.assertEqual(res["created"], 3)
        self.assertEqual([r["id"] for r in res["results"]], [e["id"] for e in plan["entries"]])
        self.assertEqual(len(self.fake.posts), 3)
        self.assertEqual([p["spentOn"] for p in self.fake.posts], [e["date"] for e in plan["entries"]])
        self.assertEqual(sorted(r["status"] for r in self.ledger()), ["created"] * 3)
        self.assertEqual(self.consumed_seconds(), 120 * 60 + 60 * 60 + 90 * 60)
        self.assertEqual(len({r["op_time_entry_id"] for r in res["results"]}), 3)

    def test_unticked_entries_are_skipped_and_consume_nothing(self):
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 60, start=(12, 0))
        plan = self.preview(MON, MON)
        res = self.execute(plan, request=self.request(plan, e2={"include": False}))
        self.assertEqual([r["status"] for r in res["results"]], ["created", "skipped"])
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(self.consumed_seconds(), 7200)
        self.assertEqual(len(self.ledger()), 1)

    def test_nothing_ticked_is_a_valid_no_op(self):
        plan = self.single()
        res = self.execute(plan, request=self.request(plan, e1={"include": False}))
        self.assertEqual((res["created"], res["failed"], res["unknown"]), (0, 0, 0))
        self.assert_nothing_sent()
        self.assertEqual(self.plan_state(plan), "done")

    def test_edited_minutes_comment_and_activity_are_honoured(self):
        plan = self.single(minutes=120)
        req = self.request(plan, e1={"minutes": 97, "comment": "Fixed the reconnect\nloop  bug", "activity_id": ACT_MEET})
        res = self.execute(plan, request=req)
        self.assertEqual(res["results"][0]["minutes"], 97)
        body = self.fake.posts[0]
        self.assertEqual(body["hours"], "PT1H37M")
        self.assertEqual(body["comment"]["raw"], "Fixed the reconnect loop bug")  # single line
        self.assertEqual(body["_links"]["activity"]["href"], f"/api/v3/time_entries/activities/{ACT_MEET}")
        row = self.ledger()[0]
        self.assertEqual((row["hours"], row["seconds"], row["comment"], row["activity_id"]),
                         (97 / 60, 97 * 60, "Fixed the reconnect loop bug", ACT_MEET))
        self.assertEqual(self.conn.execute("SELECT comment_edited FROM kiply_push_audit").fetchone()[0], 1)

    def test_minutes_beyond_the_tracked_time_consume_only_what_exists(self):
        plan = self.single(minutes=60)
        res = self.execute(plan, request=self.request(plan, e1={"minutes": 90}))
        self.assertEqual(res["results"][0]["minutes"], 90)
        self.assertEqual(self.ledger()[0]["seconds"], 3600)
        self.assertEqual(self.consumed_seconds(), 3600)
        self.assertEqual(self.resolver(self.conn, self.cfg, MON, MON), [])

    def test_a_second_preview_after_a_push_only_offers_the_remainder(self):
        self.work(MON, WP_A, 127)
        self.execute(self.preview(MON, MON))
        again = self.preview(MON, MON)
        self.assertEqual(again["entries"], [])  # 7 minutes < the 15 minute minimum: carried over
        self.assertEqual(again["unplanned"]["small_s"], 420)
        self.resolver.add(MON, (14, 0), 8 * 60, WP_A)  # 8 more minutes later the same day
        third = self.preview(MON, MON)
        self.assertEqual([e["minutes"] for e in third["entries"]], [15])
        self.assertEqual(third["entries"][0]["seconds"], 15 * 60)

    def test_the_response_of_a_finished_plan_is_replayed(self):
        plan = self.single()
        first = self.execute(plan)
        again = self.execute(plan)
        self.assertEqual(first, again)
        self.assertEqual(len(self.fake.posts), 1)
        again["results"][0]["status"] = "tampered"
        self.assertEqual(self.execute(plan)["results"][0]["status"], "created")
        # the replay ignores a different body: it can never push again
        other = self.execute(plan, request={"anything": 1})
        self.assertEqual(other, first)
        self.assertEqual(len(self.fake.posts), 1)

    def test_comments_of_a_generated_plan_use_only_the_allowlist(self):
        self.work(MON, WP_A, 120, facets={"app": "vscode", "project": "atlas", "title": "TOPSECRET"})
        plan = self.preview(MON, MON, comment_detail="contexts")
        self.execute(plan)
        self.assertEqual(self.fake.posts[0]["comment"]["raw"], "VS Code: atlas")

    def test_non_english_rule_comment_needs_the_tick(self):
        self.work(MON, WP_A, 120, comment="Reunión semanal de equipo", source="rule", rule_id=3)
        plan = self.preview(MON, MON)
        with self.assertRaises(PushError) as cm:
            self.execute(plan)
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "validation_failed"))
        self.assertEqual(cm.exception.details["errors"][0]["code"], "language_ack")
        self.assert_nothing_sent()
        self.assertEqual(self.plan_state(plan), "open")
        res = self.execute(plan, request=self.request(plan, e1={"ack_language": True}))
        self.assertEqual(res["created"], 1)
        self.assertEqual(self.conn.execute("SELECT ack_language FROM kiply_push_audit").fetchone()[0], 1)

    def test_edited_non_english_comment_needs_the_tick_but_edited_english_does_not(self):
        plan = self.single()
        with self.assertRaises(PushError) as cm:
            self.execute(plan, request=self.request(plan, e1={"comment": "revision de la tarea"}))
        self.assertEqual(cm.exception.details["errors"][0]["code"], "language_ack")
        res = self.execute(plan, request=self.request(plan, e1={"comment": "Reviewed the task"}))
        self.assertEqual(res["created"], 1)


class RequestValidationTests(ExecBase):
    """Anything malformed is a 400 ``bad_request`` BEFORE any network call that could write; the plan stays open."""

    MUTATIONS = {
        "request is a list": lambda r: [r],
        "unknown top-level key": lambda r: {**r, "extra": 1},
        "plan id of another plan": lambda r: {**r, "plan_id": "p_other"},
        "confirm missing": lambda r: {k: v for k, v in r.items() if k != "confirm"},
        "confirm is the string true": lambda r: {**r, "confirm": "true"},
        "confirm is 1": lambda r: {**r, "confirm": 1},
        "confirm is false": lambda r: {**r, "confirm": False},
        "entries is a dict": lambda r: {**r, "entries": {"e1": {}}},
        "entries empty (missing id)": lambda r: {**r, "entries": []},
        "entry is not an object": lambda r: {**r, "entries": ["e1"]},
        "unknown entry id": lambda r: {**r, "entries": [{**r["entries"][0], "id": "e99"}]},
        "entry id not a string": lambda r: {**r, "entries": [{**r["entries"][0], "id": 1}]},
        "duplicate entry id": lambda r: {**r, "entries": r["entries"] * 2},
        "forbidden entry key wp_id": lambda r: {**r, "entries": [{**r["entries"][0], "wp_id": 1}]},
        "forbidden entry key date": lambda r: {**r, "entries": [{**r["entries"][0], "date": MON}]},
        "forbidden entry key intervals": lambda r: {**r, "entries": [{**r["entries"][0], "intervals": []}]},
        "include is a string": lambda r: {**r, "entries": [{**r["entries"][0], "include": "yes"}]},
        "include is 1": lambda r: {**r, "entries": [{**r["entries"][0], "include": 1}]},
        "minutes is a float": lambda r: {**r, "entries": [{**r["entries"][0], "minutes": 60.0}]},
        "minutes is a bool": lambda r: {**r, "entries": [{**r["entries"][0], "minutes": True}]},
        "minutes is a string": lambda r: {**r, "entries": [{**r["entries"][0], "minutes": "60"}]},
        "minutes is None": lambda r: {**r, "entries": [{**r["entries"][0], "minutes": None}]},
        "minutes zero": lambda r: {**r, "entries": [{**r["entries"][0], "minutes": 0}]},
        "minutes negative": lambda r: {**r, "entries": [{**r["entries"][0], "minutes": -5}]},
        "minutes 1441": lambda r: {**r, "entries": [{**r["entries"][0], "minutes": 1441}]},
        "comment is a number": lambda r: {**r, "entries": [{**r["entries"][0], "comment": 5}]},
        "comment too long": lambda r: {**r, "entries": [{**r["entries"][0], "comment": "x" * 2001}]},
        "activity is a string": lambda r: {**r, "entries": [{**r["entries"][0], "activity_id": "116"}]},
        "activity is a bool": lambda r: {**r, "entries": [{**r["entries"][0], "activity_id": True}]},
        "activity is negative": lambda r: {**r, "entries": [{**r["entries"][0], "activity_id": -1}]},
        "overrides is a string": lambda r: {**r, "entries": [{**r["entries"][0], "overrides": "cap"}]},
        "overrides unknown name": lambda r: {**r, "entries": [{**r["entries"][0], "overrides": ["everything"]}]},
        "overrides item not a string": lambda r: {**r, "entries": [{**r["entries"][0], "overrides": [1]}]},
        "ack is a string": lambda r: {**r, "entries": [{**r["entries"][0], "ack_language": "true"}]},
        "confirm_days is a string": lambda r: {**r, "confirm_days": MON},
        "confirm_days not in the plan": lambda r: {**r, "confirm_days": ["2026-01-01"]},
        "confirm_days malformed": lambda r: {**r, "confirm_days": ["20261130"]},
        "confirm_days duplicate": lambda r: {**r, "confirm_days": [MON, MON]},
        "confirm_days item not a string": lambda r: {**r, "confirm_days": [5]},
    }

    def test_every_malformed_request_is_rejected_without_side_effects(self):
        plan = self.single()
        good = self.request(plan)
        for name, mutate in self.MUTATIONS.items():
            with self.subTest(name):
                with self.assertRaises(PushError) as cm:
                    self.execute(plan, request=mutate(json.loads(json.dumps(good))))
                self.assertEqual(cm.exception.status, 400, name)
                self.assertIn(cm.exception.code, ("bad_request", "confirm_required"), name)
                self.assertEqual(self.posts(), [], name)
                self.assertEqual(self.ledger(), [], name)
                self.assertEqual(self.plan_state(plan), "open", name)
        # after all of that the plan is still usable
        self.assertEqual(self.execute(plan, request=good)["created"], 1)

    def test_missing_entry_is_rejected(self):
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 60, start=(12, 0))
        plan = self.preview(MON, MON)
        req = self.request(plan)
        req["entries"] = req["entries"][:1]
        with self.assertRaises(PushError) as cm:
            self.execute(plan, request=req)
        self.assertEqual(cm.exception.code, "bad_request")
        self.assertIn("e2", str(cm.exception))
        self.assert_nothing_sent()

    def test_unknown_expired_and_junk_plan_ids(self):
        plan = self.single()
        for junk in ("p_nope", "", None, 5, ["x"]):
            with self.assertRaises(PushError) as cm:
                pushplan.execute_plan(self.conn, self.cfg, self.op, junk, self.request(plan), store=self.store,
                                      clock=self.clock, assigned_intervals=self.resolver)
            self.assertEqual((cm.exception.status, cm.exception.code), (409, "plan_expired"))
        self.mono.advance(2 * 3600 + 1)
        with self.assertRaises(PushError) as cm:
            self.execute(plan)
        self.assertEqual(cm.exception.code, "plan_expired")
        self.assert_nothing_sent()

    def test_a_plan_of_another_store_is_unknown(self):
        plan = self.single()
        other = pushplan.PlanStore(clock=self.mono)
        with self.assertRaises(PushError) as cm:
            self.execute(plan, store=other)
        self.assertEqual(cm.exception.code, "plan_expired")

    def test_override_not_offered_by_the_preview_is_rejected(self):
        plan = self.single()
        self.assertEqual(self.entry(plan, MON)["allowed_overrides"], ["cap"])
        for name in ("scope", "weekend"):
            with self.assertRaises(PushError) as cm:
                self.execute(plan, request=self.request(plan, e1={"overrides": [name]}))
            self.assertEqual(cm.exception.code, "override_not_allowed")
        with self.assertRaises(PushError):
            self.execute(plan, request=self.request(plan, e1={"overrides": ["cap", "cap"]}))
        self.assert_nothing_sent()

    def test_invalid_json_types_never_crash(self):
        plan = self.single()
        for body in (None, 5, "x", [], {}):
            with self.assertRaises(PushError):
                self.execute(plan, request=body)
        self.assert_nothing_sent()


class ValidationTests(ExecBase):
    """400 ``validation_failed``: the request is well formed but a rule is not met on the EDITED values."""

    def fails(self, plan, request, code):
        with self.assertRaises(PushError) as cm:
            self.execute(plan, request=request)
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "validation_failed"))
        codes = [e["code"] for e in cm.exception.details["errors"]]
        self.assertIn(code, codes)
        self.assert_nothing_sent()
        self.assertEqual(self.plan_state(plan), "open")
        return cm.exception.details["errors"]

    def test_over_the_cap_needs_the_override(self):
        self.fake.add_time_entry(MON, 120, WP_B)
        plan = self.single(minutes=420)  # 120 + 420 > 510
        self.assertIn("over_cap", self.entry(plan, MON)["error_codes"])
        self.fails(plan, self.request(plan), "over_cap")
        res = self.execute(plan, request=self.request(plan, e1={"overrides": ["cap"]}))
        self.assertEqual(res["created"], 1)
        audit = self.conn.execute("SELECT * FROM kiply_push_audit").fetchone()
        self.assertEqual(json.loads(audit["overrides_requested"]), ["cap"])
        self.assertEqual(json.loads(audit["overrides_used"]), ["cap"])

    def test_raising_minutes_over_the_cap_after_the_preview_is_offered_the_override(self):
        plan = self.single(minutes=120)
        self.assertIn("cap", self.entry(plan, MON)["allowed_overrides"])
        req = self.request(plan, e1={"minutes": 600})
        self.fails(plan, req, "over_cap")
        req = self.request(plan, e1={"minutes": 600, "overrides": ["cap"]})
        self.assertEqual(self.execute(plan, request=req)["created"], 1)
        self.assertEqual(self.fake.posts[0]["hours"], "PT10H")

    def test_an_unused_cap_override_is_requested_but_not_used(self):
        plan = self.single()
        self.execute(plan, request=self.request(plan, e1={"overrides": ["cap"]}))
        audit = self.conn.execute("SELECT * FROM kiply_push_audit").fetchone()
        self.assertEqual(json.loads(audit["overrides_requested"]), ["cap"])
        self.assertEqual(json.loads(audit["overrides_used"]), [])

    def test_cap_is_checked_on_the_edited_total_of_the_day(self):
        self.work(MON, WP_A, 240)
        self.work(MON, WP_B, 240, start=(14, 0))
        plan = self.preview(MON, MON)
        self.assertEqual(plan["days"][0]["over_cap_by_minutes"], 0)
        req = self.request(plan, e1={"minutes": 300}, e2={"minutes": 300})  # 600 > 510
        self.fails(plan, req, "over_cap")
        req = self.request(plan, e1={"minutes": 300}, e2={"minutes": 240})  # 540 > 510 still
        self.fails(plan, req, "over_cap")
        req = self.request(plan, e1={"minutes": 270}, e2={"minutes": 240})  # exactly 510
        self.assertEqual(self.execute(plan, request=req)["created"], 2)

    def test_unticked_entries_do_not_count_towards_the_cap_or_block(self):
        self.work(MON, WP_A, 300)
        self.work(MON, WP_OTHER_SCOPE, 300, start=(15, 0))
        plan = self.preview(MON, MON)
        other = self.entry(plan, wp=WP_OTHER_SCOPE)
        self.assertIn("out_of_scope", other["error_codes"])
        res = self.execute(plan, request=self.request(plan, **{other["id"]: {"include": False}}))
        self.assertEqual((res["created"], {r["id"]: r["status"] for r in res["results"]}[other["id"]]), (1, "skipped"))

    def test_weekend_entries_need_the_override(self):
        self.work(SAT, WP_A, 120)
        plan = self.preview(SAT, SAT)
        self.assertFalse(plan["entries"][0]["include"])
        self.fails(plan, self.request(plan, e1={"include": True}), "weekend")
        res = self.execute(plan, request=self.request(plan, e1={"include": True, "overrides": ["weekend"]}))
        self.assertEqual(res["created"], 1)
        self.assertEqual(self.fake.posts[0]["spentOn"], SAT)

    def test_weekend_entry_stays_unticked_by_default(self):
        self.work(SAT, WP_A, 120)
        plan = self.preview(SAT, SAT)
        res = self.execute(plan)  # the unedited plan: include false
        self.assertEqual(res["results"][0]["status"], "skipped")
        self.assert_nothing_sent()

    def test_allow_weekends_removes_the_need(self):
        self.cfg["push"]["allow_weekends"] = True
        self.work(SAT, WP_A, 120)
        plan = self.preview(SAT, SAT)
        self.assertEqual(self.execute(plan)["created"], 1)

    def test_safety_settings_are_read_again_at_execute(self):
        self.cfg["push"]["allow_weekends"] = True
        self.work(SAT, WP_A, 120)
        plan = self.preview(SAT, SAT)
        self.cfg["push"]["allow_weekends"] = False  # tightened after the preview
        self.fails(plan, self.request(plan), "weekend")

    def test_minimum_entry(self):
        plan = self.single()
        self.fails(plan, self.request(plan, e1={"minutes": 10}), "min_entry")
        self.assertEqual(self.execute(plan, request=self.request(plan, e1={"minutes": 15}))["created"], 1)

    def test_activity_required_and_invalid(self):
        self.cfg["openproject"]["default_activity_id"] = None
        self.fake.activities[116]["projects"].clear()
        self.fake.activities[122]["projects"].clear()
        self.op.clear_caches()
        plan = self.single()
        self.assertTrue(plan["entries"][0]["activity_required"])
        self.fails(plan, self.request(plan), "activity_required")
        self.fails(plan, self.request(plan, e1={"activity_id": 24}), "activity_invalid")  # Holiday
        self.fails(plan, self.request(plan, e1={"activity_id": 99999}), "activity_invalid")
        res = self.execute(plan, request=self.request(plan, e1={"activity_id": 121}))
        self.assertEqual(res["created"], 1)
        self.assertEqual(self.fake.posts[0]["_links"]["activity"]["href"], "/api/v3/time_entries/activities/121")

    def test_out_of_scope_needs_the_override_and_is_audited(self):
        self.work(MON, WP_OTHER_SCOPE, 120)
        plan = self.preview(MON, MON)
        self.fails(plan, self.request(plan), "out_of_scope")
        res = self.execute(plan, request=self.request(plan, e1={"overrides": ["scope"]}))
        self.assertEqual(res["created"], 1)
        audit = self.conn.execute("SELECT * FROM kiply_push_audit").fetchone()
        self.assertEqual(json.loads(audit["overrides_used"]), ["scope"])
        self.assertEqual(self.fake.entries[res["results"][0]["op_time_entry_id"]]["project"], 700)

    def test_no_allowed_projects_cannot_be_overridden_at_execute(self):
        self.work(MON, WP_OTHER_SCOPE, 120)
        plan = self.preview(MON, MON)
        self.cfg["openproject"]["allowed_project_ids"] = []  # emptied in config.json between preview and send
        self.fails(plan, self.request(plan, e1={"overrides": ["scope"]}), "scope_not_set")

    def test_a_definite_no_permission_can_never_be_overridden(self):
        self.work(MON, WP_VIEW, 120)
        plan = self.preview(MON, MON)
        e = plan["entries"][0]
        self.assertNotIn("scope", e["allowed_overrides"])
        with self.assertRaises(PushError) as cm:
            self.execute(plan, request=self.request(plan, e1={"overrides": ["scope"]}))
        self.assertEqual(cm.exception.code, "override_not_allowed")
        errors = self.fails(plan, self.request(plan), "cannot_log_time")
        self.assertIn("out_of_scope", [x["code"] for x in errors])

    def test_flagged_days_need_a_per_day_confirmation(self):
        self.fake.holidays[MON] = "Company closure"
        plan = self.single()
        self.assertTrue(plan["days"][0]["flagged"])
        self.fails(plan, self.request(plan), "day_unconfirmed")
        res = self.execute(plan, request=self.request(plan, _top={"confirm_days": [MON]}))
        self.assertEqual(res["created"], 1)
        self.assertEqual(self.conn.execute("SELECT day_confirmed FROM kiply_push_audit").fetchone()[0], 1)

    def test_a_low_hours_weekday_is_flagged(self):
        plan = self.single(minutes=40)
        self.assertTrue(plan["days"][0]["flagged"])
        self.fails(plan, self.request(plan, e1={"minutes": 45}), "day_unconfirmed")

    def test_hours_that_cannot_be_verified_block_even_with_the_cap_override(self):
        plan = self.single()
        self.fake.inject("status", method="GET", path=r"/time_entries$", times=None, code=500)
        req = self.request(plan, e1={"overrides": ["cap"]})
        self.fails(plan, req, "cannot_verify_hours")

    def test_all_problems_are_reported_together(self):
        self.work(SAT, WP_OTHER_SCOPE, 120)
        plan = self.preview(SAT, SAT)
        errors = self.fails(plan, self.request(plan, e1={"include": True, "minutes": 10}), "weekend")
        codes = {e["code"] for e in errors}
        self.assertTrue({"weekend", "out_of_scope", "min_entry"} <= codes, codes)
        self.assertTrue(all(e["entry_id"] == "e1" for e in errors))

    def test_authentication_failure_at_execute_sends_nothing(self):
        plan = self.single()
        self.fake.api_key = "revoked-key-000000"
        with self.assertRaises(OPAuthError):
            self.execute(plan)
        self.assert_nothing_sent()
        self.assertEqual(self.plan_state(plan), "open")

    def test_first_push_guard(self):
        self.cfg["push"]["first_push_single_entry"] = True
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 60, start=(12, 0))
        plan = self.preview(MON, MON)
        with self.assertRaises(PushError) as cm:
            self.execute(plan)
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "first_push_single_entry"))
        self.assert_nothing_sent()
        res = self.execute(plan, request=self.request(plan, e2={"include": False}))
        self.assertEqual(res["created"], 1)
        # something was created: the next push may carry several entries
        self.work(TUE, WP_A, 60)
        self.work(TUE, WP_B, 60, start=(12, 0))
        plan2 = self.preview(TUE, TUE)
        self.assertEqual(self.execute(plan2)["created"], 2)

    def test_first_push_guard_ignores_unticked_entries_and_failed_attempts(self):
        self.cfg["push"]["first_push_single_entry"] = True
        self.work(MON, WP_A, 120)
        plan = self.preview(MON, MON)
        self.fake.inject("status", method="POST", path=r"/time_entries$", times=1, code=422)
        self.assertEqual(self.execute(plan)["failed"], 1)  # a failed attempt is not a verified entry
        self.work(TUE, WP_A, 60)
        self.work(TUE, WP_B, 60, start=(12, 0))
        plan2 = self.preview(MON, TUE)
        with self.assertRaises(PushError) as cm:
            self.execute(plan2)
        self.assertEqual(cm.exception.code, "first_push_single_entry")


class MismatchTests(ExecBase):
    """OPS-04: an entry that OpenProject stored with other values than the ones sent is not a verified entry.  It stops
    the batch and it does not lift the first-push guard; only an entry that came back as sent does."""

    def skew_hours(self):
        """OpenProject answers every POST with 7 minutes (below the smallest entry Kiply sends) instead of what was
        sent; returns the undo."""
        real = self.fake._entry_json

        def skewed(e):
            data = real(e)
            data["hours"] = "PT7M"
            return data
        self.fake._entry_json = skewed
        return lambda: setattr(self.fake, "_entry_json", real)

    def mismatch_rows(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM kiply_push_mismatch ORDER BY push_id")]

    def test_a_mismatch_stops_the_rest_of_the_batch(self):
        self.work(MON, WP_A, 60)
        self.work(MON, WP_B, 60, start=(12, 0))
        self.work(TUE, WP_A, 60)
        plan = self.preview(MON, TUE)
        self.assertEqual(len(plan["entries"]), 3)
        self.skew_hours()
        res = self.execute(plan)
        self.assertEqual((res["created"], res["failed"], res["unknown"]), (1, 0, 0))
        statuses = [r["status"] for r in res["results"]]
        self.assertEqual(statuses, ["created", "skipped", "skipped"])
        self.assertIn("different values", res["results"][0]["error"])
        for skipped in res["results"][1:]:
            self.assertIn("not sent", skipped["error"])
            self.assertIn("different values", skipped["error"])
            self.assertIsNone(skipped["push_id"])
        self.assertEqual(len(self.posts()), 1)  # nothing after the first entry left the machine
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(self.consumed_seconds(), 3600)  # the unsent time is still free

    def test_a_matching_entry_does_not_stop_the_batch_or_leave_a_mismatch_record(self):
        self.work(MON, WP_A, 60)
        self.work(MON, WP_B, 60, start=(12, 0))
        plan = self.preview(MON, MON)
        res = self.execute(plan)
        self.assertEqual((res["created"], len(self.posts())), (2, 2))
        self.assertEqual(self.mismatch_rows(), [])

    def test_a_first_entry_that_came_back_different_does_not_lift_the_guard(self):
        self.cfg["push"]["first_push_single_entry"] = True
        self.work(MON, WP_A, 120)
        plan = self.preview(MON, MON)
        undo = self.skew_hours()
        res = self.execute(plan)
        self.assertEqual(res["created"], 1)
        row = self.ledger()[0]
        self.assertEqual((row["status"], row["op_time_entry_id"] is not None), ("created", True))
        undo()  # OpenProject behaves from now on
        self.work(TUE, WP_A, 60)
        self.work(TUE, WP_B, 60, start=(12, 0))
        plan2 = self.preview(MON, TUE)
        self.assertTrue(plan2["first_push"])
        self.assertEqual(len(plan2["notices"]), 1)
        self.assertIn("different values", plan2["notices"][0])
        with self.assertRaises(PushError) as cm:
            self.execute(plan2)
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "first_push_single_entry"))
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual([(m["push_id"], m["fields"]) for m in self.mismatch_rows()], [(row["id"], "hours")])
        # one entry that comes back exactly as sent is what lifts the guard
        res = self.execute(plan2, request=self.request(plan2, e2={"include": False}))
        self.assertEqual(res["created"], 1)
        self.assertEqual(len(self.mismatch_rows()), 1)
        self.work(TUE, WP_B, 60, start=(15, 0))
        plan3 = self.preview(MON, TUE)
        self.assertFalse(plan3["first_push"])
        self.assertEqual(plan3["notices"], [])

    def test_the_plain_first_push_notice_is_unchanged_when_nothing_mismatched(self):
        self.cfg["push"]["first_push_single_entry"] = True
        self.work(MON, WP_A, 60)
        plan = self.preview(MON, MON)
        self.assertTrue(plan["first_push"])
        self.assertNotIn("different values", " ".join(plan["notices"]))

    def test_the_mismatch_survives_a_release_that_slips_in_while_sending(self):
        self.cfg["push"]["first_push_single_entry"] = True
        plan = self.single(minutes=60)
        self.skew_hours()
        op = self.hooked()

        def release_meanwhile(real, *a, **kw):  # bypasses the in-flight guard of resolve_push on purpose
            pid = self.ledger()[0]["id"]
            pushplan._settle_row(self.conn, pid, ("pending",), "released", None, None, True, float(self.clock()))
            return real(*a, **kw)
        op.hooks["create_time_entry"] = release_meanwhile
        res = self.execute(plan, op=op)
        self.assertEqual(res["created"], 1)
        row = self.ledger()[0]
        self.assertEqual(row["status"], "created")  # restored: the entry exists
        self.assertEqual([m["push_id"] for m in self.mismatch_rows()], [row["id"]])
        self.assertTrue(pushplan._first_push(self.conn))

    def test_finish_row_records_the_mismatch_only_with_the_row_it_settles(self):
        pushplan.ensure_schema(self.conn)
        ids = []
        for status in ("pending", "released"):
            cur = self.conn.execute(
                "INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, comment, status) "
                "VALUES('b_x', 1, ?, ?, 1.0, 3600, 'c', ?)", (MON, WP_A, status))
            ids.append(cur.lastrowid)
        self.assertIs(pushplan._finish_row(self.conn, ids[0], "created", 91, "note", mismatch=["hours", "spentOn"]), True)
        self.assertIs(pushplan._finish_row(self.conn, ids[1], "created", 92, "note", mismatch=["hours"]), False)
        self.assertEqual([(m["push_id"], m["fields"]) for m in self.mismatch_rows()], [(ids[0], "hours,spentOn")])
        self.assertTrue(pushplan._first_push(self.conn))  # the only created row did not match what was sent

    def test_a_failure_to_record_the_mismatch_leaves_the_row_pending(self):
        plan = self.single(minutes=60)
        self.skew_hours()
        pushplan.ensure_schema(self.conn)
        self.conn.execute("CREATE TRIGGER no_mismatch BEFORE INSERT ON kiply_push_mismatch "
                          "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        res = self.execute(plan)
        self.assertEqual(res["created"], 1)  # the entry exists in OpenProject: say so
        self.assertIn("ledger", res["results"][0]["error"])
        self.assertEqual(self.ledger()[0]["status"], "pending")  # never a created row that looks verified
        self.assertTrue(pushplan._first_push(self.conn))


class StaleTests(ExecBase):
    """409 ``plan_stale``: what the preview showed no longer holds.  Nothing is sent and the plan stays open."""

    def stale(self, plan, request=UNSET):
        before = len(self.posts())
        with self.assertRaises(PushError) as cm:
            self.execute(plan, request=request)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "plan_stale"))
        self.assertEqual(len(self.posts()), before)  # nothing was sent
        self.assertEqual(self.plan_state(plan), "open")
        return [r["code"] for r in cm.exception.details["stale_reasons"]]

    def test_frozen_intervals_pushed_by_another_plan(self):
        self.work(MON, WP_A, 120)
        first = self.preview(MON, MON)
        second = self.preview(MON, MON)
        self.assertEqual(self.execute(first)["created"], 1)
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(self.stale(second), ["interval_pushed"])
        self.assertEqual(len(self.fake.posts), 1)  # exactly one POST for the same seconds
        self.assertEqual(self.consumed_seconds(), 7200)

    def test_pending_and_unknown_pushes_also_make_a_plan_stale_but_failed_and_released_do_not(self):
        self.work(MON, WP_A, 120)
        plan = self.preview(MON, MON)
        s, e = at(MON, 10), at(MON, 10, 30)
        for status, stale in (("pending", True), ("unknown", True), ("created", True), ("failed", False),
                              ("released", False)):
            self.conn.execute("DELETE FROM pushes")
            cur = self.conn.execute("INSERT INTO pushes(batch_id, created_at, spent_on, wp_id, hours, seconds, status) "
                                    "VALUES('x', 1, ?, ?, 0.5, 1800, ?)", (MON, WP_A, status))
            self.conn.execute("INSERT INTO pushed_intervals(push_id, start_ts, end_ts) VALUES(?, ?, ?)",
                              (cur.lastrowid, s, e))
            if stale:
                self.assertEqual(self.stale(plan), ["interval_pushed"], status)
            else:
                self.conn.execute("DELETE FROM pushed_intervals")  # their rows are not part of the ledger state
                self.assertEqual(self.execute(plan)["created"], 1, status)
                break

    def test_resolution_changed(self):
        self.work(MON, WP_A, 120)
        plan = self.preview(MON, MON)
        self.resolver.replace_wp(WP_A, WP_B)
        self.assertEqual(self.stale(plan), ["resolution_changed"])
        self.resolver.replace_wp(WP_B, WP_A)
        self.assertEqual(self.execute(plan)["created"], 1)  # restored: the same plan is fine again

    def test_unassigned_since_the_preview(self):
        self.work(MON, WP_A, 120)
        plan = self.preview(MON, MON)
        self.resolver.clear()
        self.assertEqual(self.stale(plan), ["resolution_changed"])

    def test_growth_of_the_open_tail_is_ignored(self):
        self.work(MON, WP_A, 120)
        plan = self.preview(MON, MON)
        self.resolver.add(MON, (11, 0), 1800, WP_A)  # more time right after the frozen interval
        self.resolver.add(MON, (16, 0), 600, WP_A)
        res = self.execute(plan)
        self.assertEqual(res["created"], 1)
        self.assertEqual(self.ledger()[0]["seconds"], 7200)

    def test_work_package_left_the_scope(self):
        plan = self.single()
        self.fake.work_packages[WP_A]["project"] = 700  # a loggable project outside the allowed roots
        self.op.clear_caches()
        self.assertEqual(self.stale(plan), ["wp_changed"])

    def test_permission_lost_since_the_preview(self):
        plan = self.single()
        self.fake.loggable.discard(320)
        self.op.clear_caches()
        self.assertEqual(self.stale(plan), ["wp_changed"])

    def test_work_package_disappeared(self):
        plan = self.single()
        del self.fake.work_packages[WP_A]
        self.op.clear_caches()
        self.assertEqual(self.stale(plan), ["wp_changed"])

    def test_work_package_moved_to_another_valid_project_is_pushed_there(self):
        plan = self.single()
        self.fake.work_packages[WP_A]["project"] = 120  # DP: in scope, loggable, activities enabled
        self.op.clear_caches()
        res = self.execute(plan)
        self.assertEqual(res["created"], 1)
        self.assertEqual(self.fake.entries[res["results"][0]["op_time_entry_id"]]["project"], 120)
        self.assertEqual(self.ledger()[0]["project_id"], 120)

    def test_the_day_total_grew_since_the_preview(self):
        self.work(MON, WP_A, 480)
        plan = self.preview(MON, MON)
        self.assertEqual(plan["days"][0]["over_cap_by_minutes"], 0)
        self.fake.add_time_entry(MON, 90, WP_B)  # someone logged time elsewhere
        self.assertEqual(self.stale(plan), ["day_total_changed"])

    def test_the_day_total_grew_but_the_cap_override_was_ticked(self):
        self.work(MON, WP_A, 480)
        plan = self.preview(MON, MON)
        self.fake.add_time_entry(MON, 90, WP_B)
        res = self.execute(plan, request=self.request(plan, e1={"overrides": ["cap"]}))
        self.assertEqual(res["created"], 1)

    def test_stale_is_reported_before_validation_errors(self):
        self.work(MON, WP_A, 120)
        plan = self.preview(MON, MON)
        self.resolver.replace_wp(WP_A, WP_B)
        req = self.request(plan, e1={"minutes": 5})  # would also fail validation
        self.assertEqual(self.stale(plan, req), ["resolution_changed"])


class CapDuringExecutionTests(ExecBase):
    def test_the_day_total_is_read_again_before_every_post(self):
        self.work(MON, WP_A, 240)
        self.work(MON, WP_B, 240, start=(14, 0))
        plan = self.preview(MON, MON)
        op = self.hooked()
        added = []

        def create(real, *a, **kw):
            res = real(*a, **kw)
            if not added:  # right after the first entry another client logs 90 minutes on the same day
                added.append(self.fake.add_time_entry(MON, 90, WP_CS))
            return res
        op.hooks["create_time_entry"] = create
        res = self.execute(plan, op=op)
        statuses = [r["status"] for r in res["results"]]
        self.assertEqual(statuses, ["created", "skipped"])
        self.assertIn("cap", res["results"][1]["error"])
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(self.consumed_seconds(), 240 * 60)  # the skipped entry consumed nothing
        self.assertEqual(self.op.logged_minutes_by_day(MON, MON)[MON], 240 + 90)

    def test_cap_override_skips_the_in_flight_check_for_that_entry_only(self):
        self.work(MON, WP_A, 240)
        self.work(MON, WP_B, 240, start=(14, 0))
        plan = self.preview(MON, MON)
        op = self.hooked()
        done = []

        def create(real, *a, **kw):
            res = real(*a, **kw)
            if not done:
                done.append(self.fake.add_time_entry(MON, 90, WP_CS))
            return res
        op.hooks["create_time_entry"] = create
        res = self.execute(plan, op=op, request=self.request(plan, e2={"overrides": ["cap"]}))
        self.assertEqual([r["status"] for r in res["results"]], ["created", "created"])

    def test_a_failed_day_total_read_skips_the_entry_and_the_rest_of_the_day(self):
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 60, start=(14, 0))
        self.work(TUE, WP_A, 60)
        plan = self.preview(MON, TUE)
        op = self.hooked()

        def total(real, day_from, day_to, **kw):
            if day_from == day_to == MON:  # the per-entry read of Monday (the validation read spans Mon-Tue)
                raise OPNetworkError("down")
            return real(day_from, day_to, **kw)
        op.hooks["logged_minutes_by_day"] = total
        res = self.execute(plan, op=op, request=self.request(plan, e1={"overrides": ["cap"]}))
        statuses = {r["id"]: r["status"] for r in res["results"]}
        self.assertEqual(statuses, {"e1": "skipped", "e2": "skipped", "e3": "created"})  # cap never bypasses this
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(self.fake.posts[0]["spentOn"], TUE)
        self.assertIn("cannot verify", res["results"][0]["error"])


class OutcomeTests(ExecBase):
    def post_fault(self, action="status", *, times=1, phase="before", **params):
        self.fake.inject(action, method="POST", path=r"/time_entries$", times=times, phase=phase, **params)

    def test_definitive_failures_release_the_intervals(self):
        for code in (400, 401, 403, 404, 409, 422):
            with self.subTest(code):
                self.reset_world()
                before = len(self.posts())
                plan = self.single(minutes=120)
                self.post_fault(code=code)
                res = self.execute(plan)
                self.assertEqual((res["created"], res["failed"], res["unknown"]), (0, 1, 0))
                r = res["results"][0]
                self.assertEqual(r["status"], "failed")
                self.assertIn(str(code), r["error"])
                self.assertEqual(len(self.posts()), before + 1)  # exactly one attempt, no retry
                row = self.ledger()[0]
                self.assertEqual((row["status"], row["op_time_entry_id"]), ("failed", None))
                self.assertIn(str(code), row["error"])
                self.assertEqual(self.consumed_seconds(), 0)
                self.assertEqual(len(self.resolver(self.conn, self.cfg, MON, MON)), 1)  # available again

    def test_a_real_422_from_the_server(self):
        plan = self.single()
        self.fake.activities[ACT_ENG]["projects"].discard(320)  # the client's 24 h cache does not know yet
        res = self.execute(plan)
        r = res["results"][0]
        self.assertEqual(r["status"], "failed")
        self.assertIn("activity", r["error"])
        self.assertEqual(self.consumed_seconds(), 0)
        self.assertEqual(self.fake.posts, [])

    def test_an_authentication_failure_stops_the_remaining_entries(self):
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 60, start=(12, 0))
        self.work(TUE, WP_A, 60)
        plan = self.preview(MON, TUE)
        self.post_fault(code=401)
        res = self.execute(plan)
        self.assertEqual([r["status"] for r in res["results"]], ["failed", "skipped", "skipped"])
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.consumed_seconds(), 0)
        self.assertEqual(len(self.ledger()), 1)

    def test_other_definitive_failures_do_not_stop_the_next_entries(self):
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 60, start=(12, 0))
        plan = self.preview(MON, MON)
        self.post_fault(code=422)
        res = self.execute(plan)
        self.assertEqual([r["status"] for r in res["results"]], ["failed", "created"])
        self.assertEqual(self.consumed_seconds(), 3600)

    def test_ambiguous_status_codes_become_unknown_and_are_never_retried(self):
        for code in (500, 502, 503, 504, 429, 408, 302, 307):
            with self.subTest(code):
                self.reset_world()
                before = len(self.posts())
                plan = self.single(minutes=120)
                self.post_fault(code=code)
                res = self.execute(plan)
                self.assertEqual((res["created"], res["failed"], res["unknown"]), (0, 0, 1), code)
                r = res["results"][0]
                self.assertEqual(r["status"], "unknown")
                self.assertIn("may or may not exist", r["error"])
                self.assertEqual(len(self.posts()), before + 1)
                row = self.ledger()[0]
                self.assertEqual(row["status"], "unknown")
                self.assertEqual(self.consumed_seconds(), 7200)  # still consumed: nothing is pushed twice
                self.assertEqual(self.resolver(self.conn, self.cfg, MON, MON), [])

    def test_connection_dropped_before_the_server_processed_it(self):
        plan = self.single()
        self.post_fault("drop")
        res = self.execute(plan)
        self.assertEqual(res["results"][0]["status"], "unknown")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.ledger()[0]["status"], "unknown")
        self.assertEqual(self.consumed_seconds(), 7200)

    def test_crash_after_accept_is_found_by_the_immediate_reconcile(self):
        plan = self.single()
        self.post_fault("drop", phase="after")  # the entry exists, the answer never arrives
        res = self.execute(plan)
        r = res["results"][0]
        self.assertEqual(r["status"], "created")
        self.assertEqual(len(self.fake.posts), 1)  # still a single POST
        self.assertEqual(r["op_time_entry_id"], max(self.fake.entries))
        row = self.ledger()[0]
        self.assertEqual((row["status"], row["op_time_entry_id"]), ("created", r["op_time_entry_id"]))
        self.assertEqual(self.consumed_seconds(), 7200)

    def test_every_unprovable_reply_after_the_server_accepted_is_reconciled(self):
        for action, params in (("malformed", {}), ("created_without_id", {}), ("empty201", {}), ("truncate", {}),
                               ("status", {"code": 502}), ("status", {"code": 504})):
            with self.subTest(action=action, params=params):
                self.reset_world()
                plan = self.single()
                self.post_fault(action, phase="after", **params)
                res = self.execute(plan)
                self.assertEqual(res["results"][0]["status"], "created", (action, res))
                self.assertEqual(self.ledger()[0]["op_time_entry_id"], max(self.fake.entries))

    def test_timeout_after_send_is_unknown_and_then_reconciled(self):
        op = self.make_client(timeout=0.15)
        plan = self.single()
        self.post_fault("sleep", phase="after", seconds=0.3)  # the entry exists; the reply comes too late
        res = self.execute(plan, op=op)
        self.assertEqual(res["results"][0]["status"], "created")
        self.assertEqual(len(self.fake.posts), 1)

    def test_timeout_before_processing_stays_unknown(self):
        op = self.make_client(timeout=0.15)
        plan = self.single()
        self.post_fault("sleep", phase="before", seconds=0.3, times=1)
        res = self.execute(plan, op=op)
        self.assertEqual(res["results"][0]["status"], "unknown")
        self.assertEqual(self.consumed_seconds(), 7200)  # the intervals stay consumed
        # the dreaded case: the server finishes the request AFTER the client gave up; a later reconcile finds it
        for _ in range(40):
            if self.fake.posts:
                break
            time.sleep(0.01)
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(pushplan.reconcile_pending(self.conn, self.cfg, self.op, include_unknown=True), 1)
        row = self.ledger()[0]
        self.assertEqual((row["status"], row["op_time_entry_id"]), ("created", max(self.fake.entries)))
        self.assertEqual(len(self.fake.posts), 1)  # never re-sent

    def test_two_look_alike_entries_keep_the_push_unknown(self):
        plan = self.single()
        self.post_fault("drop", phase="after")
        # an identical entry made by hand at about the same moment: the lookup cannot tell them apart
        self.fake.add_time_entry(MON, 120, WP_A, activity=ACT_ENG, created_at=self.clock())
        res = self.execute(plan)
        self.assertEqual(res["results"][0]["status"], "unknown")
        self.assertEqual(self.ledger()[0]["status"], "unknown")

    def test_entries_created_long_before_the_push_are_not_candidates(self):
        plan = self.single()
        self.fake.add_time_entry(MON, 120, WP_A, activity=ACT_ENG, created_at=self.clock() - 600)
        self.post_fault("status", code=503)  # nothing was created by this push
        res = self.execute(plan)
        self.assertEqual(res["results"][0]["status"], "unknown")

    def test_an_entry_linked_to_another_push_is_not_a_candidate(self):
        # two identical 60 minute entries on different activities of the same day and work package
        self.work(MON, WP_A, 60, activity_id=ACT_ENG)
        self.work(MON, WP_A, 60, start=(12, 0), activity_id=ACT_MEET)
        plan = self.preview(MON, MON)
        self.assertEqual(len(plan["entries"]), 2)
        self.fake.inject("drop", method="POST", path=r"/time_entries$", times=2, phase="after")
        res = self.execute(plan)
        self.assertEqual([r["status"] for r in res["results"]], ["created", "created"])
        ids = [r["op_time_entry_id"] for r in res["results"]]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(self.fake.entries[ids[0]]["activity"], ACT_ENG)
        self.assertEqual(self.fake.entries[ids[1]]["activity"], ACT_MEET)

    def test_a_failing_lookup_leaves_the_push_unknown(self):
        plan = self.single()
        self.post_fault("drop", phase="after")
        op = self.hooked()

        def create(real, *a, **kw):
            try:
                return real(*a, **kw)
            finally:  # from now on every read fails: the day total was read before, the lookup comes after
                self.fake.inject("status", method="GET", path=r"/time_entries$", times=None, code=500)
        op.hooks["create_time_entry"] = create
        res = self.execute(plan, op=op)
        self.assertEqual(res["results"][0]["status"], "unknown")
        self.assertEqual(self.ledger()[0]["status"], "unknown")
        self.fake.clear_injections()  # later the lookup works again and settles it
        self.assertEqual(pushplan.reconcile_pending(self.conn, self.cfg, self.op, include_unknown=True), 1)
        self.assertEqual(self.ledger()[0]["status"], "created")

    def test_response_mismatch_is_noted_not_hidden(self):
        plan = self.single()
        real_entry_json = self.fake._entry_json

        def skewed(e):
            data = real_entry_json(e)
            data["hours"] = "PT1H"
            return data
        self.fake._entry_json = skewed
        res = self.execute(plan)
        self.assertEqual(res["results"][0]["status"], "created")
        self.assertIn("different values", res["results"][0]["error"])
        self.assertIn("different values", self.ledger()[0]["error"])

    def test_the_ledger_update_failing_after_a_created_entry_is_reconciled_later(self):
        plan = self.single()
        self.conn.execute("CREATE TRIGGER block_created BEFORE UPDATE ON pushes WHEN NEW.status = 'created' "
                          "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        res = self.execute(plan)
        r = res["results"][0]
        self.assertEqual(r["status"], "created")  # the entry exists in OpenProject: say so
        self.assertIn("ledger", r["error"])
        self.assertEqual(self.ledger()[0]["status"], "pending")
        self.assertEqual(self.consumed_seconds(), 7200)
        self.conn.execute("DROP TRIGGER block_created")
        self.assertEqual(pushplan.reconcile_pending(self.conn, self.cfg, self.op), 1)
        row = self.ledger()[0]
        self.assertEqual((row["status"], row["op_time_entry_id"]), ("created", r["op_time_entry_id"]))

    def test_a_failure_to_record_a_definitive_refusal_leaves_a_pending_row(self):
        plan = self.single()
        self.post_fault(code=422)
        self.conn.execute("CREATE TRIGGER block_failed BEFORE UPDATE ON pushes WHEN NEW.status = 'failed' "
                          "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        res = self.execute(plan)
        self.assertEqual(res["results"][0]["status"], "failed")
        self.assertEqual(self.ledger()[0]["status"], "pending")
        self.conn.execute("DROP TRIGGER block_failed")
        pushplan.reconcile_pending(self.conn, self.cfg, self.op)
        self.assertEqual(self.ledger()[0]["status"], "unknown")  # pessimistic: the user decides

    def test_ledger_commit_failure_sends_nothing(self):
        plan = self.single()
        self.conn.execute("CREATE TRIGGER block_audit BEFORE INSERT ON kiply_push_audit "
                          "BEGIN SELECT RAISE(ABORT, 'no'); END")
        res = self.execute(plan)
        self.assertEqual(res["results"][0]["status"], "skipped")
        self.assertIn("nothing was sent", res["results"][0]["error"])
        self.assert_nothing_sent()  # the whole claim transaction was rolled back, pending row included
        self.assertFalse(self.conn.in_transaction)


class CrashTests(ExecBase):
    def test_crash_before_the_post_leaves_a_pending_row_that_reconcile_settles(self):
        plan = self.single()
        op = self.hooked()

        def die(real, *a, **kw):
            raise Crash()
        op.hooks["create_time_entry"] = die
        with self.assertRaises(Crash):
            self.execute(plan, op=op)
        row = self.ledger()[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(self.consumed_seconds(), 7200)  # committed BEFORE the POST
        self.assertEqual(self.fake.posts, [])
        # the plan is consumed: it cannot be run again
        with self.assertRaises(PushError) as cm:
            self.execute(plan)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "plan_consumed"))
        # a fresh preview does not offer the consumed time again
        self.assertEqual(self.preview(MON, MON)["entries"], [])
        # restart: nothing in OpenProject -> unknown (never silently released)
        self.assertEqual(pushplan.reconcile_pending(self.conn, self.cfg, self.op), 1)
        self.assertEqual(self.ledger()[0]["status"], "unknown")
        self.assertEqual(self.consumed_seconds(), 7200)
        self.assertEqual(self.preview(MON, MON)["entries"], [])
        self.assertEqual(pushplan.reconcile_pending(self.conn, self.cfg, self.op), 0)  # nothing pending any more

    def test_crash_after_the_post_was_accepted_is_found_at_restart(self):
        plan = self.single()
        op = self.hooked()

        def die_after(real, *a, **kw):
            real(*a, **kw)
            raise Crash()
        op.hooks["create_time_entry"] = die_after
        with self.assertRaises(Crash):
            self.execute(plan, op=op)
        self.assertEqual(self.ledger()[0]["status"], "pending")
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(pushplan.reconcile_pending(self.conn, self.cfg, self.op), 1)
        row = self.ledger()[0]
        self.assertEqual((row["status"], row["op_time_entry_id"]), ("created", max(self.fake.entries)))
        self.assertEqual(len(self.fake.posts), 1)  # reconcile never POSTs

    def test_crash_in_the_middle_of_a_batch(self):
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 60, start=(12, 0))
        self.work(TUE, WP_A, 60)
        plan = self.preview(MON, TUE)
        op = self.hooked()
        count = []

        def maybe_die(real, *a, **kw):
            count.append(1)
            if len(count) == 2:
                raise Crash()
            return real(*a, **kw)
        op.hooks["create_time_entry"] = maybe_die
        with self.assertRaises(Crash):
            self.execute(plan, op=op)
        self.assertEqual([r["status"] for r in self.ledger()], ["created", "pending"])
        self.assertEqual(self.consumed_seconds(), 120 * 60 + 60 * 60)  # the third entry was never touched
        self.assertEqual(len(self.fake.posts), 1)

    def test_unexpected_error_while_sending_is_unknown_not_lost(self):
        plan = self.single()
        op = self.hooked()

        def boom(real, *a, **kw):
            raise RuntimeError("bug")
        op.hooks["create_time_entry"] = boom
        res = self.execute(plan, op=op)
        self.assertEqual(res["results"][0]["status"], "unknown")
        self.assertEqual(self.ledger()[0]["status"], "unknown")
        self.assertEqual(self.consumed_seconds(), 7200)
        self.assertEqual(self.fake.posts, [])

    def test_an_exception_between_validation_and_the_first_claim_leaves_the_plan_open(self):
        plan = self.single()
        op = self.hooked()

        def boom(real, *a, **kw):
            raise RuntimeError("bug")
        op.hooks["logged_minutes_by_day"] = lambda real, a, b, **k: real(a, b) if a != b else boom(real)
        with self.assertRaises(RuntimeError):
            self.execute(plan, op=op)
        self.assert_nothing_sent()
        self.assertEqual(self.plan_state(plan), "open")
        self.assertEqual(self.execute(plan)["created"], 1)


class PlanStateTests(ExecBase):
    def test_a_second_execute_while_the_first_runs_is_rejected(self):
        plan = self.single()
        op = self.hooked()
        inside, release = threading.Event(), threading.Event()

        def slow(real, *a, **kw):
            inside.set()
            self.assertTrue(release.wait(10))
            return real(*a, **kw)
        op.hooks["create_time_entry"] = slow
        box = {}

        def first():
            box["res"] = self.threaded(lambda conn: self.execute(plan, conn=conn, op=op))()
        t = threading.Thread(target=first, daemon=True)
        t.start()
        self.assertTrue(inside.wait(10))
        with self.assertRaises(PushError) as cm:
            self.execute(plan)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "plan_in_progress"))
        release.set()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(box["res"]["created"], 1)
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(self.execute(plan), box["res"])  # now it replays

    def test_executing_plans_survive_the_ttl(self):
        plan = self.single()
        op = self.hooked()
        inside, release = threading.Event(), threading.Event()

        def slow(real, *a, **kw):
            inside.set()
            self.assertTrue(release.wait(10))
            return real(*a, **kw)
        op.hooks["create_time_entry"] = slow
        t = threading.Thread(target=self.threaded(lambda conn: self.execute(plan, conn=conn, op=op)), daemon=True)
        t.start()
        self.assertTrue(inside.wait(10))
        self.mono.advance(10 * 3600)
        self.assertIsNotNone(self.store.get(plan["plan_id"]))
        release.set()
        t.join(10)
        self.assertEqual(len(self.fake.posts), 1)


class ConcurrencyTests(ExecBase):
    def test_the_same_plan_from_many_threads_posts_each_entry_once(self):
        self.work(MON, WP_A, 120)
        self.work(MON, WP_B, 60, start=(12, 0))
        self.work(TUE, WP_A, 90)
        plan = self.preview(MON, TUE)
        results = run_threads([self.threaded(lambda conn: self.execute(plan, conn=conn)) for _ in range(8)])
        oks = [r[1] for r in results if r[0] == "ok"]
        errs = [r[1] for r in results if r[0] == "err"]
        self.assertGreaterEqual(len(oks), 1)
        for e in errs:
            self.assertIsInstance(e, PushError, repr(e))
            self.assertEqual(e.code, "plan_in_progress")
        for ok in oks:  # late arrivals replay the very same response
            self.assertEqual(ok, oks[0])
        self.assertEqual(len(self.fake.posts), 3)
        self.assertEqual(len(self.ledger()), 3)
        self.assertEqual(self.consumed_seconds(), (120 + 60 + 90) * 60)

    def test_two_plans_over_the_same_time_cannot_both_push_it(self):
        self.work(MON, WP_A, 120)
        a = self.preview(MON, MON)
        b = self.preview(MON, MON)
        results = run_threads([self.threaded(lambda conn: self.execute(a, conn=conn)),
                               self.threaded(lambda conn: self.execute(b, conn=conn))])
        self.assertEqual(len(self.fake.posts), 1)
        kinds = sorted("stale" if r[0] == "err" and getattr(r[1], "code", "") == "plan_stale"
                       else "skipped" if r[0] == "ok" and r[1]["created"] == 0 else "created" if r[0] == "ok"
                       else repr(r[1]) for r in results)
        self.assertIn("created", kinds)
        self.assertEqual(len(kinds), 2)
        self.assertEqual(self.consumed_seconds(), 7200)
        self.assertEqual(len(self.ledger()), 1)

    def test_two_plans_for_the_same_day_cannot_exceed_the_cap_together(self):
        self.work(MON, WP_A, 300, start=(5, 0))
        self.work(MON, WP_B, 300, start=(12, 0))
        a = self.preview(MON, MON)  # each preview is valid on its own: 300 <= 510 once the other entry is unticked
        b = self.preview(MON, MON)
        req_a = self.request(a, e2={"include": False})
        req_b = self.request(b, e1={"include": False})
        results = run_threads([self.threaded(lambda conn: self.execute(a, conn=conn, request=req_a)),
                               self.threaded(lambda conn: self.execute(b, conn=conn, request=req_b))])
        self.assertLessEqual(self.op.logged_minutes_by_day(MON, MON)[MON], 510)
        self.assertEqual(len(self.fake.posts), 1)
        for kind, value in results:
            if kind == "err":
                self.assertIsInstance(value, PushError)
                self.assertIn(value.code, ("plan_stale", "validation_failed"))
            else:
                self.assertIn(value["created"], (0, 1))


if __name__ == "__main__":
    unittest.main()
