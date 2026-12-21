"""The push ledger recovery path of the mock daemon (``tests/web_mock_server.py``) against the contract of the real API.

The Push view is developed and tested against the mock, so the mock has to refuse and answer what the daemon does
(``api.h_pushes_verify``, ``api.h_push_resolve``, ``api.h_push_recheck`` and ``pushplan``):

* G3: ``POST /api/pushes/verify`` takes up to 400 days inclusive (the History view audits from its oldest created push),
  not the preview's 31.
* G5: ledger rows carry ``in_flight``; a row being sent cannot be settled (409 ``push_in_flight``) or rechecked (409
  ``push_in_progress``); releasing a pending/unknown row that OpenProject seems to have is 409 ``entry_may_exist`` with
  ``details.candidate_ids`` until ``acknowledge_duplicate_risk`` is exactly true; confirming an entry that differs is 409
  ``entry_mismatch`` with ``details.mismatch`` until ``acknowledge_mismatch`` is exactly true; the two flags lift only
  their own check; ``recheck`` settles a row only when exactly one look-alike exists.

Nothing leaves the machine: the mock listens on an ephemeral loopback port. Run:
``python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_web_mock_ledger*.py'``
"""

import datetime as dt
import http.client
import json
import re
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import web_mock_server as mock  # noqa: E402
from kiply import api, pushplan  # noqa: E402


def days_ago(n: int) -> str:
    return (dt.date.today() - dt.timedelta(days=n)).isoformat()


class MockLedgerCase(unittest.TestCase):
    def setUp(self):
        self.server = mock.MockServer("normal").start()
        self.addCleanup(self.server.stop)
        self.mock = self.server.mock

    def call(self, method, path, body=None, auth=True):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {mock.UI_TOKEN}"
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=15)
        try:
            conn.request(method, path, body=json.dumps(body if body is not None else {}).encode() if method != "GET" else None, headers=headers)
            res = conn.getresponse()
            return res.status, json.loads(res.read() or b"{}")
        finally:
            conn.close()

    def ok(self, method, path, body=None):
        status, data = self.call(method, path, body)
        self.assertEqual(status, 200, f"{method} {path}: {data}")
        return data

    def refused(self, method, path, body, status=409):
        got, data = self.call(method, path, body)
        self.assertEqual(got, status, f"{method} {path}: {data}")
        self.assertEqual(set(data["error"]), {"code", "message", "details"})
        return data["error"]

    def case(self, name, **params):
        qs = "&".join(f"{k}={v}" for k, v in {"case": name, **params}.items())
        return self.ok("GET", f"/__mock/ledger?{qs}")

    def row(self, pid):
        return next(p for p in self.ok("GET", "/api/pushes")["pushes"] if p["id"] == pid)

    def unknown_id(self):
        return next(p["id"] for p in self.ok("GET", "/api/pushes")["pushes"] if p["status"] == "unknown")


class VerifyRangeTest(MockLedgerCase):
    """G3: the daemon's pushplan.VERIFY_MAX_RANGE_DAYS, not the preview's 31 days."""

    def verify(self, days):
        return self.call("POST", "/api/pushes/verify", {"from": days_ago(days - 1), "to": days_ago(0)})

    def test_the_limit_is_the_daemons(self):
        self.assertEqual(mock.VERIFY_MAX_RANGE_DAYS, pushplan.VERIFY_MAX_RANGE_DAYS)

    def test_ranges_up_to_400_days_inclusive_are_answered(self):
        for days in (1, 31, 32, 40, 400):
            status, data = self.verify(days)
            self.assertEqual(status, 200, f"{days} days: {data}")
            self.assertLessEqual({"checked", "pushes", "missing_in_op", "unverified", "needs_resolution"}, set(data))

    def test_more_than_400_days_is_bad_range_with_the_daemons_message(self):
        for days in (401, 500, 900):
            status, data = self.verify(days)
            self.assertEqual(status, 400, f"{days} days")
            self.assertEqual(data["error"]["code"], "bad_range")
            self.assertEqual(data["error"]["message"], "the range may cover at most 400 days")

    def test_a_reversed_or_malformed_range_is_bad_range(self):
        for body in ({"from": days_ago(0), "to": days_ago(3)}, {"from": "x", "to": days_ago(0)}, {"from": days_ago(3)}, {}):
            status, data = self.call("POST", "/api/pushes/verify", body)
            self.assertEqual((status, data["error"]["code"]), (400, "bad_range"), body)

    def test_the_preview_keeps_its_own_31_days(self):
        status, data = self.call("POST", "/api/push/preview", {"from": days_ago(31), "to": days_ago(0)})
        self.assertEqual((status, data["error"]["code"]), (400, "bad_range"), "32 days")

    def test_an_old_created_push_is_audited_and_can_be_flagged_missing(self):
        pid = self.case("old", days=45, missing=1)["push_id"]
        row = self.row(pid)
        self.assertEqual((row["status"], row["spent_on"]), ("created", days_ago(45)))
        data = self.ok("POST", "/api/pushes/verify", {"from": days_ago(45), "to": days_ago(0)})
        self.assertIn(pid, data["missing_in_op"])
        self.assertTrue(next(p for p in data["pushes"] if p["id"] == pid)["missing_in_op"])
        self.assertEqual(self.row(pid)["in_flight"], False)


class InFlightTest(MockLedgerCase):
    def test_rows_carry_in_flight_and_it_is_false_by_default(self):
        for row in self.ok("GET", "/api/pushes")["pushes"]:
            self.assertIs(row["in_flight"], False, row["id"])
        for row in self.ok("POST", "/api/pushes/verify", {"from": days_ago(30), "to": days_ago(0)})["pushes"]:
            self.assertIs(row["in_flight"], False)

    def test_a_row_being_sent_cannot_be_settled_whatever_the_flags_say(self):
        pid = self.case("in_flight")["push_id"]
        self.assertIs(self.row(pid)["in_flight"], True)
        for body in ({"action": "release", "confirm": True}, {"action": "release", "confirm": True, "acknowledge_duplicate_risk": True},
                     {"action": "confirm", "confirm": True, "op_time_entry_id": 4321}, {"action": "confirm", "confirm": True, "op_time_entry_id": 4321, "acknowledge_mismatch": True}):
            error = self.refused("POST", f"/api/pushes/{pid}/resolve", body)
            self.assertEqual((error["code"], error["details"]), ("push_in_flight", {}), body)
        row = self.row(pid)
        self.assertEqual((row["status"], row["op_time_entry_id"]), ("unknown", None), "nothing changed")

    def test_a_row_being_sent_cannot_be_rechecked(self):
        pid = self.case("in_flight")["push_id"]
        self.assertEqual(self.refused("POST", f"/api/pushes/{pid}/recheck", {})["code"], "push_in_progress")

    def test_only_unresolved_rows_can_be_in_flight(self):
        created = next(p for p in self.ok("GET", "/api/pushes")["pushes"] if p["status"] == "created")
        self.mock.pushes[[p["id"] for p in self.mock.pushes].index(created["id"])]["in_flight"] = True
        self.assertIs(self.row(created["id"])["in_flight"], False)


class ReleaseWithLookAlikeTest(MockLedgerCase):
    def release(self, pid, **extra):
        return self.call("POST", f"/api/pushes/{pid}/resolve", {"action": "release", "confirm": True, **extra})

    def test_without_a_look_alike_release_works_as_before(self):
        pid = self.unknown_id()
        status, row = self.release(pid)
        self.assertEqual((status, row["status"], row["error"]), (200, "released", None))

    def test_a_look_alike_refuses_the_release_and_names_the_candidates(self):
        pid = self.case("lookalike", n=2)["push_id"]
        status, data = self.release(pid)
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "entry_may_exist")
        self.assertEqual(data["error"]["details"], {"candidate_ids": [9876, 9877]})
        self.assertEqual(self.row(pid)["status"], "unknown", "a refusal changes nothing")

    def test_only_an_exact_true_lifts_it_and_the_risk_stays_on_the_row(self):
        pid = self.case("lookalike", n=2)["push_id"]
        for flag in ("true", 1, None, [True], {"x": 1}, False, 0, ""):
            status, data = self.release(pid, acknowledge_duplicate_risk=flag)
            self.assertEqual((status, data["error"]["code"]), (409, "entry_may_exist"), repr(flag))
        status, row = self.release(pid, acknowledge_duplicate_risk=True)
        self.assertEqual((status, row["status"]), (200, "released"))
        self.assertIn("look-alike", row["error"])
        self.assertIn("#9876", row["error"])

    def test_the_mismatch_flag_does_not_lift_the_duplicate_check(self):
        pid = self.case("lookalike")["push_id"]
        status, data = self.release(pid, acknowledge_mismatch=True)
        self.assertEqual((status, data["error"]["code"]), (409, "entry_may_exist"))

    def test_confirm_is_still_required(self):
        pid = self.case("lookalike")["push_id"]
        status, data = self.call("POST", f"/api/pushes/{pid}/resolve", {"action": "release", "acknowledge_duplicate_risk": True})
        self.assertEqual((status, data["error"]["code"]), (400, "confirm_required"))

    def test_an_entry_linked_to_another_push_is_not_a_candidate(self):
        pid = self.case("lookalike")["push_id"]
        other = next(p for p in self.mock.pushes if p["status"] == "created")
        other["op_time_entry_id"] = 9876  # the look-alike belongs to a different row already
        status, row = self.release(pid)
        self.assertEqual((status, row["status"]), (200, "released"))


class ConfirmWithMismatchTest(MockLedgerCase):
    def confirm(self, pid, entry, **extra):
        return self.call("POST", f"/api/pushes/{pid}/resolve", {"action": "confirm", "confirm": True, "op_time_entry_id": entry, **extra})

    def test_an_entry_of_the_same_push_is_accepted_without_a_flag(self):
        pid = self.case("lookalike")["push_id"]
        status, row = self.confirm(pid, 9876)
        self.assertEqual((status, row["status"], row["op_time_entry_id"], row["error"]), (200, "created", 9876, None))

    def test_without_anything_seeded_a_typed_id_is_accepted_like_an_unreachable_openproject(self):
        pid = self.unknown_id()
        status, row = self.confirm(pid, 4321)
        self.assertEqual((status, row["status"]), (200, "created"))

    def test_a_missing_entry_is_refused_once_openproject_can_be_asked(self):
        pid = self.case("lookalike")["push_id"]
        status, data = self.confirm(pid, 5555)
        self.assertEqual((status, data["error"]["code"]), (409, "entry_not_found"))

    def test_a_mismatch_is_refused_with_the_differing_fields_in_the_daemons_order(self):
        pid = self.case("mismatch", fields="owner,minutes,work%20package,day")["push_id"]
        status, data = self.confirm(pid, 7777)
        self.assertEqual((status, data["error"]["code"]), (409, "entry_mismatch"))
        self.assertEqual(data["error"]["details"], {"mismatch": ["day", "work package", "minutes", "owner"]})
        self.assertEqual(self.row(pid)["status"], "unknown")

    def test_only_an_exact_true_lifts_it_and_the_difference_stays_on_the_row(self):
        pid = self.case("mismatch")["push_id"]
        for flag in ("true", 1, None, [True], False, 0, ""):
            status, data = self.confirm(pid, 7777, acknowledge_mismatch=flag)
            self.assertEqual((status, data["error"]["code"]), (409, "entry_mismatch"), repr(flag))
        status, row = self.confirm(pid, 7777, acknowledge_mismatch=True)
        self.assertEqual((status, row["status"], row["op_time_entry_id"]), (200, "created", 7777))
        self.assertIn("differs (day, minutes)", row["error"])

    def test_the_duplicate_flag_does_not_lift_the_mismatch_check(self):
        pid = self.case("mismatch")["push_id"]
        status, data = self.confirm(pid, 7777, acknowledge_duplicate_risk=True)
        self.assertEqual((status, data["error"]["code"]), (409, "entry_mismatch"))

    def test_a_mismatching_entry_is_not_a_look_alike_so_release_is_not_refused(self):
        pid = self.case("mismatch")["push_id"]
        status, row = self.call("POST", f"/api/pushes/{pid}/resolve", {"action": "release", "confirm": True})
        self.assertEqual((status, row["status"]), (200, "released"))


class RecheckTest(MockLedgerCase):
    def recheck(self, pid):
        return self.call("POST", f"/api/pushes/{pid}/recheck", {})

    def test_exactly_one_look_alike_settles_the_row_as_created(self):
        pid = self.case("lookalike")["push_id"]
        status, data = self.recheck(pid)
        self.assertEqual((status, data["outcome"], data["candidates"]), (200, "created", 1))
        self.assertEqual((data["push"]["status"], data["push"]["op_time_entry_id"]), ("created", 9876))
        self.assertEqual(self.row(pid)["status"], "created")

    def test_several_look_alikes_change_nothing(self):
        pid = self.case("lookalike", n=3)["push_id"]
        status, data = self.recheck(pid)
        self.assertEqual((status, data["outcome"], data["candidates"], data["push"]["status"]), (200, "ambiguous", 3, "unknown"))

    def test_no_look_alike_changes_nothing(self):
        pid = self.unknown_id()
        status, data = self.recheck(pid)
        self.assertEqual((status, data["outcome"], data["candidates"], data["push"]["status"]), (200, "not_found", 0, "unknown"))

    def test_the_refusals(self):
        created = next(p["id"] for p in self.ok("GET", "/api/pushes")["pushes"] if p["status"] == "created")
        self.assertEqual(self.refused("POST", f"/api/pushes/{created}/recheck", {})["code"], "invalid_state")
        self.assertEqual(self.refused("POST", "/api/pushes/999999/recheck", {}, status=404)["code"], "not_found")
        pid = self.unknown_id()
        self.mock.pushes[[p["id"] for p in self.mock.pushes].index(pid)]["created_at"] = time.time()
        self.assertEqual(self.refused("POST", f"/api/pushes/{pid}/recheck", {})["code"], "push_in_progress", "younger than the reconcile grace period")

    def test_openproject_not_configured_or_down_is_the_daemons_error(self):
        pid = self.unknown_id()
        self.mock.api_key_set = False
        self.assertEqual(self.refused("POST", f"/api/pushes/{pid}/recheck", {}, status=400)["code"], "op_not_configured")
        self.mock.api_key_set = True
        self.mock.scenario = "op_down"
        self.assertEqual(self.refused("POST", f"/api/pushes/{pid}/recheck", {}, status=502)["code"], "op_unreachable")

    def test_the_route_is_post_only(self):
        pid = self.unknown_id()
        status, data = self.call("GET", f"/api/pushes/{pid}/recheck")
        self.assertEqual((status, data["error"]["code"]), (405, "method_not_allowed"))


class ControlTest(MockLedgerCase):
    def test_an_unknown_case_is_refused(self):
        status, data = self.call("GET", "/__mock/ledger?case=nope", auth=False)
        self.assertEqual((status, data["error"]["code"]), (400, "bad_case"))

    def test_the_cases_start_from_a_clean_ledger_after_a_reset(self):
        pid = self.case("in_flight")["push_id"]
        self.case("lookalike")
        self.ok("GET", "/__mock/reset")
        self.assertIs(self.row(pid)["in_flight"], False)
        self.assertEqual(self.mock.op_entries, [])


class PushViewDriftTest(unittest.TestCase):
    """What ``kiply/web/views/push.js`` handles and sends against what the daemon raises and reads."""

    @classmethod
    def setUpClass(cls):
        cls.push = (ROOT / "kiply" / "web" / "views" / "push.js").read_text(encoding="utf-8")
        cls.pushplan = (ROOT / "kiply" / "pushplan.py").read_text(encoding="utf-8")
        cls.api = (ROOT / "kiply" / "api.py").read_text(encoding="utf-8")

    def test_every_recovery_code_the_view_handles_is_raised_by_the_daemon(self):
        for code in ("push_in_flight", "entry_may_exist", "entry_mismatch", "invalid_state", "not_found"):
            self.assertIn(f"'{code}'", self.push, f"push.js handles {code}")
            self.assertIn(f'"{code}"', self.pushplan, f"pushplan raises {code}")
        self.assertIn('"push_in_progress"', self.api)
        self.assertIn("/recheck", self.push)
        self.assertIn('"/api/pushes/<id>/recheck"', self.api)

    def test_the_two_acknowledgements_are_the_ones_the_api_reads_as_exact_true(self):
        for flag in ("acknowledge_duplicate_risk", "acknowledge_mismatch"):
            self.assertRegex(self.api, rf'b\.get\("{flag}"\) is True', flag)
            self.assertIn(f"body.{flag} = true", self.push, flag)

    def test_the_mismatch_words_are_the_daemons(self):
        words = re.search(r"const MISMATCH_ORDER = \[(.*?)\];", self.push).group(1)
        ui = re.findall(r"'([^']+)'", words)
        daemon = re.findall(r'wrong\.append\("([^"]+)"\)', self.pushplan)
        self.assertEqual(ui, daemon, "the same words in the same order as pushplan._check_confirm_target")

    def test_the_limits_are_the_daemons(self):
        self.assertEqual(int(re.search(r"export const VERIFY_MAX_DAYS = (\d+);", self.push).group(1)), pushplan.VERIFY_MAX_RANGE_DAYS)
        self.assertEqual(api.MAX_ID, 2**31 - 1)
        self.assertIn("const MAX_ENTRY_ID = 2 ** 31 - 1;", self.push, "the view's id bound is api.MAX_ID")


if __name__ == "__main__":
    unittest.main()
