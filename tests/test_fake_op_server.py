"""The fake OpenProject must behave like the verified subset of the real one, otherwise every other test of
the push path proves nothing.  These tests talk to it with plain urllib (not with the client under test)."""

import base64
import gzip
import json
import sys
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_op_server import FakeOP, fmt_hours  # noqa: E402


def call(fake, method, path, params=None, body=None, key=None, headers=None, raw_body=None, raw=False):
    url = fake.base_url + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    hdrs = {"Authorization": "Basic " + base64.b64encode(f"apikey:{key or fake.api_key}".encode()).decode()}
    if body is not None or raw_body is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(req, timeout=3) as resp:
            payload = resp.read()
            if raw:
                return resp.status, payload, resp.headers
            try:
                return resp.status, json.loads(payload), resp.headers
            except ValueError:
                return resp.status, payload, resp.headers
    except urllib.error.HTTPError as e:
        try:
            payload = e.read()
            try:
                return e.code, json.loads(payload), e.headers
            except ValueError:
                return e.code, payload, e.headers
        finally:
            e.close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def flt(*items):
    return json.dumps(list(items))


ME = {"user_id": {"operator": "=", "values": ["42"]}}


def valid_post(fake, **over):
    body = {"spentOn": "2026-12-01", "hours": "PT1H15M", "comment": {"format": "plain", "raw": "Did things"},
            "_links": {"entity": {"href": "/api/v3/work_packages/4217"}, "project": {"href": "/api/v3/projects/320"},
                       "user": {"href": "/api/v3/users/42"},
                       "activity": {"href": "/api/v3/time_entries/activities/116"}}}
    body.update(over)
    return body


class FakeServerTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOP().start()
        self.addCleanup(self.fake.stop)

    # ------------------------------------------------------------------ auth and basics
    def test_auth_required_and_me(self):
        status, body, _ = call(self.fake, "GET", "/api/v3/users/me")
        self.assertEqual((status, body["id"], body["_type"], body["status"]), (200, 42, "User", "active"))
        status, body, _ = call(self.fake, "GET", "/api/v3/users/me", key="wrong")
        self.assertEqual(status, 401)
        self.assertTrue(body["errorIdentifier"].endswith(":Unauthenticated"))
        status, _, _ = call(self.fake, "GET", "/api/v3/users/me", headers={"Authorization": "Bearer " + self.fake.api_key})
        self.assertEqual(status, 401)  # the fake only accepts the documented Basic scheme
        self.assertEqual(call(self.fake, "GET", "/api/v3/nope")[0], 404)
        self.assertEqual(call(self.fake, "DELETE", "/api/v3/time_entries/1")[0], 405)

    # ------------------------------------------------------------------ work packages
    def test_work_package_by_id_and_key_case_sensitive(self):
        s, wp, _ = call(self.fake, "GET", "/api/v3/work_packages/4217")
        self.assertEqual((s, wp["displayId"], wp["id"]), (200, "APEX-17", 4217))
        self.assertIn("logTime", wp["_links"])
        self.assertEqual(call(self.fake, "GET", "/api/v3/work_packages/APEX-17")[1]["id"], 4217)
        self.assertEqual(call(self.fake, "GET", "/api/v3/work_packages/apex-17")[0], 404)
        self.assertEqual(call(self.fake, "GET", "/api/v3/work_packages/999999")[0], 404)
        _, viewer, _ = call(self.fake, "GET", "/api/v3/work_packages/2002")
        self.assertNotIn("logTime", viewer["_links"])  # logTime present iff project loggable

    def test_work_packages_no_filters_means_open_only(self):
        _, body, _ = call(self.fake, "GET", "/api/v3/work_packages", {"pageSize": 100})
        ids = {e["id"] for e in body["_embedded"]["elements"]}
        self.assertNotIn(4219, ids)  # Done
        _, body, _ = call(self.fake, "GET", "/api/v3/work_packages",
                          {"pageSize": 100, "filters": flt({"status": {"operator": "*", "values": []}})})
        self.assertIn(4219, {e["id"] for e in body["_embedded"]["elements"]})

    def test_id_filter_fails_wholesale_on_unknown_value(self):
        f = flt({"id": {"operator": "=", "values": ["4217", "999999"]}}, {"status": {"operator": "*", "values": []}})
        s, body, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": f})
        self.assertEqual(s, 400)
        self.assertEqual(body["message"], "Id filter has invalid values.")
        f = flt({"id": {"operator": "=", "values": ["4217", "APEX-18"]}}, {"status": {"operator": "*", "values": []}})
        s, body, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": f})
        self.assertEqual((s, body["total"]), (200, 2))
        f = flt({"id": {"operator": "=", "values": ["apex-17"]}})
        self.assertEqual(call(self.fake, "GET", "/api/v3/work_packages", {"filters": f})[0], 400)

    def test_pagination_is_page_number_and_bad_values_are_500(self):
        f = flt({"status": {"operator": "*", "values": []}})
        _, body, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": f, "pageSize": 3, "offset": 2})
        self.assertEqual((body["offset"], body["pageSize"], body["count"], body["total"]), (2, 3, 3, 8))
        _, page1, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": f, "pageSize": 3, "offset": 1,
                                                                        "sortBy": '[["id","asc"]]'})
        _, page2, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": f, "pageSize": 3, "offset": 2,
                                                                        "sortBy": '[["id","asc"]]'})
        ids = [e["id"] for e in page1["_embedded"]["elements"]] + [e["id"] for e in page2["_embedded"]["elements"]]
        self.assertEqual(len(set(ids)), 6)
        self.assertEqual(call(self.fake, "GET", "/api/v3/work_packages", {"filters": f, "offset": 0})[0], 500)
        self.assertEqual(call(self.fake, "GET", "/api/v3/work_packages", {"filters": f, "pageSize": -1})[0], 500)
        _, body, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": f, "pageSize": 0})
        self.assertEqual((body["count"], body["total"]), (0, 8))
        _, body, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": f, "pageSize": 3, "offset": 99})
        self.assertEqual((body["count"], body["total"]), (0, 8))

    def test_typeahead_project_descendants_and_select(self):
        scope = {"project": {"operator": "=", "values": ["100", "200", "300"]}}
        anyst = {"status": {"operator": "*", "values": []}}
        _, body, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": flt(scope, anyst), "pageSize": 100})
        ids = {e["id"] for e in body["_embedded"]["elements"]}
        self.assertEqual(ids, {4217, 4218, 4219, 1652, 1900, 2003})  # descendants included, OTH/VIEW excluded
        ta = {"typeahead": {"operator": "**", "values": ["EXPORT"]}}
        _, body, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": flt(scope, ta, anyst)})
        self.assertEqual([e["id"] for e in body["_embedded"]["elements"]], [4217])
        blank = {"typeahead": {"operator": "**", "values": [""]}}
        self.assertEqual(call(self.fake, "GET", "/api/v3/work_packages", {"filters": flt(blank)})[0], 400)
        sel = "total,elements/id,elements/displayId,elements/subject,elements/project"
        _, body, _ = call(self.fake, "GET", "/api/v3/work_packages", {"filters": flt(anyst), "select": sel})
        el = body["_embedded"]["elements"][0]
        self.assertEqual(set(el), {"id", "displayId", "subject", "_links"})
        self.assertEqual(set(el["_links"]), {"project"})  # logTime is not selectable
        self.assertEqual(call(self.fake, "GET", "/api/v3/work_packages",
                              {"filters": flt(anyst), "select": "elements/updatedAt"})[0], 400)
        self.assertEqual(call(self.fake, "GET", "/api/v3/work_packages", {"filters": flt({"bogus": {"operator": "=", "values": ["1"]}})})[0], 400)

    # ------------------------------------------------------------------ projects
    def test_projects_ancestor_filter_excludes_root(self):
        f = flt({"ancestor": {"operator": "=", "values": ["100"]}})
        _, body, _ = call(self.fake, "GET", "/api/v3/projects", {"filters": f, "pageSize": 100})
        self.assertEqual({e["id"] for e in body["_embedded"]["elements"]}, {110, 120})
        f = flt({"ancestor": {"operator": "=", "values": ["300"]}})
        _, body, _ = call(self.fake, "GET", "/api/v3/projects", {"filters": f})
        self.assertEqual({e["id"] for e in body["_embedded"]["elements"]}, {310, 320, 330})
        f = flt({"ancestor": {"operator": "=", "values": ["4242"]}})
        self.assertEqual(call(self.fake, "GET", "/api/v3/projects", {"filters": f})[0], 400)
        _, avail, _ = call(self.fake, "GET", "/api/v3/time_entries/available_projects", {"pageSize": 1000})
        ids = {e["id"] for e in avail["_embedded"]["elements"]}
        self.assertTrue({320, 120, 700} <= ids)
        self.assertFalse(ids & {100, 300, 200, 701})

    # ------------------------------------------------------------------ time entries
    def test_time_entries_user_filter_operators_and_defaults(self):
        f = self.fake
        f.add_time_entry("2026-12-01", 90, 4217, activity=116, comment="mine")
        f.add_time_entry("2026-12-02", 30, 4217)
        f.add_time_entry("2026-12-01", 60, 1652, user=90)
        _, body, _ = call(f, "GET", "/api/v3/time_entries", {"pageSize": 100})
        self.assertEqual(body["total"], 3)  # without a user filter every user's entries come back
        _, body, _ = call(f, "GET", "/api/v3/time_entries", {"pageSize": 100, "filters": flt(ME)})
        self.assertEqual(body["total"], 2)
        # newest first when sortBy is missing
        self.assertEqual([e["spentOn"] for e in body["_embedded"]["elements"]], ["2026-12-02", "2026-12-01"])
        between = flt(ME, {"spent_on": {"operator": "<>d", "values": ["2026-12-01", "2026-12-01"]}})
        _, body, _ = call(f, "GET", "/api/v3/time_entries", {"filters": between, "sortBy": '[["spent_on","asc"]]'})
        self.assertEqual(body["total"], 1)
        self.assertEqual(call(f, "GET", "/api/v3/time_entries",
                              {"filters": flt(ME, {"spent_on": {"operator": ">=d", "values": ["2026-12-01"]}})})[0], 400)
        self.assertEqual(call(f, "GET", "/api/v3/time_entries",
                              {"filters": flt({"workPackage": {"operator": "=", "values": ["4217"]}})})[0], 400)
        self.assertEqual(call(f, "GET", "/api/v3/time_entries",
                              {"filters": flt({"entity_id": {"operator": "=", "values": ["APEX-17"]}})})[0], 400)
        self.assertEqual(call(f, "GET", "/api/v3/time_entries", {"sortBy": '[["nope","asc"]]'})[0], 400)
        # project_id does not include descendants
        _, body, _ = call(f, "GET", "/api/v3/time_entries", {"filters": flt({"project_id": {"operator": "=", "values": ["300"]}})})
        self.assertEqual(body["total"], 0)

    def test_time_entry_shape_ongoing_and_start_end(self):
        f = self.fake
        eid = f.add_time_entry("2026-12-01", None, 4217, hours="PT2H4M", start=1_780_000_000, end=1_780_007_440)
        f.add_time_entry("2026-12-01", None, 4217, hours="PT0S", ongoing=True)
        _, e, _ = call(f, "GET", f"/api/v3/time_entries/{eid}")
        self.assertEqual((e["hours"], e["ongoing"]), ("PT2H4M", False))
        self.assertTrue(e["startTime"].endswith("Z") and e["endTime"].endswith("Z"))
        self.assertEqual(e["_links"]["activity"], {"href": None})
        self.assertEqual(e["_links"]["entity"]["displayId"], "APEX-17")
        _, body, _ = call(f, "GET", "/api/v3/time_entries", {"filters": flt(ME)})
        self.assertEqual([x["ongoing"] for x in body["_embedded"]["elements"]].count(True), 1)
        timer = f.add_time_entry("2026-12-01", None, 4217, ongoing=True, null_hours=True)
        _, t, _ = call(f, "GET", f"/api/v3/time_entries/{timer}")
        self.assertEqual((t["hours"], t["ongoing"]), (None, True))  # a running timer may carry hours: null
        self.assertEqual(call(f, "GET", "/api/v3/time_entries",
                              {"filters": flt(ME), "sortBy": '[["hours","asc"]]'})[0], 200)
        f.delete_time_entry(eid)
        self.assertEqual(call(f, "GET", f"/api/v3/time_entries/{eid}")[0], 404)
        self.assertEqual(fmt_hours(135), "PT2H15M")
        self.assertEqual(fmt_hours(120), "PT2H")
        self.assertEqual(fmt_hours(45), "PT45M")

    def test_activities(self):
        _, a, _ = call(self.fake, "GET", "/api/v3/time_entries/activities/116")
        self.assertEqual((a["name"], a["default"]), ("Engineering", False))
        # as on the real instance: links by identifier, numeric ids only in the embedded projects
        self.assertIn("/api/v3/projects/APEX", [p["href"] for p in a["_links"]["projects"]])
        self.assertIn(320, [p["id"] for p in a["_embedded"]["projects"]])
        _, holiday, _ = call(self.fake, "GET", "/api/v3/time_entries/activities/24")
        self.assertEqual(holiday["_links"]["projects"], [])
        self.assertEqual(call(self.fake, "GET", "/api/v3/time_entries/activities/5")[0], 404)

    def test_calendar_endpoints(self):
        self.fake.holidays["2026-12-08"] = "Immaculate Conception"
        f = flt({"date": {"operator": "<>d", "values": ["2026-12-04", "2026-12-09"]}})
        _, days, _ = call(self.fake, "GET", "/api/v3/days", {"filters": f})
        by = {d["date"]: d["working"] for d in days["_embedded"]["elements"]}
        self.assertEqual(by, {"2026-12-04": True, "2026-12-05": False, "2026-12-06": False, "2026-12-07": True,
                              "2026-12-08": False, "2026-12-09": True})
        _, nw, _ = call(self.fake, "GET", "/api/v3/days/non_working", {"filters": f})
        self.assertEqual([(d["date"], d["name"]) for d in nw["_embedded"]["elements"]],
                         [("2026-12-08", "Immaculate Conception")])
        self.fake.leave.append(("2026-12-21", "2026-12-23", ""))
        _, leave, _ = call(self.fake, "GET", "/api/v3/users/42/non_working_times")
        self.assertEqual(leave["_embedded"]["elements"][0]["startDate"], "2026-12-21")
        _, hours, _ = call(self.fake, "GET", "/api/v3/users/42/working_hours")
        self.assertEqual(hours["_embedded"]["elements"][0]["fridayHours"], 6.0)

    # ------------------------------------------------------------------ POST /time_entries
    def test_post_creates_entry_and_is_not_idempotent(self):
        s, body, _ = call(self.fake, "POST", "/api/v3/time_entries", body=valid_post(self.fake))
        self.assertEqual(s, 201)
        self.assertEqual((body["hours"], body["spentOn"], body["_links"]["activity"]["href"]),
                         ("PT1H15M", "2026-12-01", "/api/v3/time_entries/activities/116"))
        s2, body2, _ = call(self.fake, "POST", "/api/v3/time_entries", body=valid_post(self.fake))
        self.assertEqual(s2, 201)
        self.assertNotEqual(body["id"], body2["id"])  # the same payload creates a second entry
        self.assertEqual(len(self.fake.posts), 2)
        self.assertEqual(call(self.fake, "GET", f"/api/v3/time_entries/{body['id']}")[0], 200)

    def test_post_validation(self):
        f = self.fake

        def post(**over):
            body = valid_post(f)
            for k, v in over.items():
                if v is None:
                    body.pop(k, None)
                else:
                    body[k] = v
            return call(f, "POST", "/api/v3/time_entries", body=body)

        def links(**over):
            d = dict(valid_post(f)["_links"])
            for k, v in over.items():
                if v is None:
                    d.pop(k, None)
                else:
                    d[k] = v
            return d

        for over, needle in [
            (dict(spentOn="12/01/2026"), "spentOn"), (dict(spentOn=None), "spentOn"),
            (dict(hours="PT1.25H"), "hours"), (dict(hours="1:15"), "hours"), (dict(hours=75), "hours"),
            (dict(hours="PT0M"), "hours"),
            (dict(comment="plain string"), "comment"), (dict(comment={"format": "markdown", "raw": "x"}), "comment"),
            (dict(comment={"format": "plain", "raw": "x" * 256}), "comment"),
            (dict(startTime="2026-12-01T08:00:00Z"), "startTime"), (dict(endTime="x"), "endTime"),
            (dict(ongoing=True), "ongoing"), (dict(extra=1), "extra"),
            (dict(_links=None), "_links"),
            (dict(_links=links(entity=None)), "entity"),
            (dict(_links=links(entity={"href": "/api/v3/work_packages/999999"})), "entity"),
            (dict(_links=links(entity={"href": "/api/v3/projects/320"})), "entity"),
            (dict(_links=links(project=None)), "project"),
            (dict(_links=links(project={"href": "/api/v3/projects/120"})), "project"),
            (dict(_links=links(user=None)), "user"),
            (dict(_links=links(user={"href": "/api/v3/users/90"})), "user"),
            (dict(_links=links(activity={"href": "/api/v3/time_entries/activities/24"})), "activity"),
            (dict(_links=links(activity={"href": "/api/v3/time_entries/activities/999"})), "activity"),
            (dict(_links=dict(links(), workPackage={"href": "/api/v3/work_packages/4217"})), "workPackage"),
        ]:
            status, body, _ = post(**over)
            self.assertEqual(status, 422, msg=str(over)[:80])
            self.assertEqual(body["_embedded"]["details"]["attribute"], needle, msg=str(over)[:80])
        self.assertEqual(f.posts, [])
        # no permission on the project: 403
        status, body, _ = post(_links=links(entity={"href": "/api/v3/work_packages/2002"},
                                            project={"href": "/api/v3/projects/701"}))
        self.assertEqual(status, 403)
        self.assertTrue(body["errorIdentifier"].endswith(":MissingPermission"))
        # content type rules
        self.assertEqual(call(f, "POST", "/api/v3/time_entries", raw_body=b"{not json")[0], 400)
        self.assertEqual(call(f, "POST", "/api/v3/time_entries", raw_body=b"[1]")[0], 400)
        self.assertEqual(call(f, "POST", "/api/v3/time_entries", body=valid_post(f), headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(call(f, "POST", "/api/v3/work_packages", body={})[0], 404)
        self.assertEqual(call(f, "POST", "/api/v3/time_entries/form", body=valid_post(f))[0], 404)
        self.assertEqual(f.posts, [])

    # ------------------------------------------------------------------ failure injection
    def test_status_injection_with_body_times_and_path_match(self):
        f = self.fake
        f.inject("status", code=503, body={"message": "busy"}, path=r"/users/me", times=2)
        self.assertEqual(call(f, "GET", "/api/v3/users/me")[0], 503)
        self.assertEqual(call(f, "GET", "/api/v3/work_packages/4217")[0], 200)  # other path unaffected
        self.assertEqual(call(f, "GET", "/api/v3/users/me")[0], 503)
        self.assertEqual(call(f, "GET", "/api/v3/users/me")[0], 200)  # exhausted

    def test_redirect_malformed_gzip_and_after_phase(self):
        f = self.fake
        f.inject("redirect", location="http://127.0.0.1:1/x", path="/users/me")
        s, _, h = call(f, "GET", "/api/v3/users/me")
        self.assertEqual((s, h["Location"]), (302, "http://127.0.0.1:1/x"))
        f.inject("malformed", path="/users/me")
        s, body, _ = call(f, "GET", "/api/v3/users/me")
        self.assertEqual(s, 200)
        self.assertIsInstance(body, bytes)
        f.inject("gzip", path="/users/me")
        s, raw, h = call(f, "GET", "/api/v3/users/me", raw=True)
        self.assertEqual(h["Content-Encoding"], "gzip")
        self.assertEqual(json.loads(gzip.decompress(raw))["id"], 42)
        # "after": the POST is processed and recorded, then the answer is replaced
        f.inject("status", code=502, method="POST", phase="after", body={"message": "bad gateway"})
        s, _, _ = call(f, "POST", "/api/v3/time_entries", body=valid_post(f))
        self.assertEqual(s, 502)
        self.assertEqual(len(f.posts), 1)
        self.assertEqual(len(f.entries), 1)
        f.inject("drop", method="POST", phase="after")
        with self.assertRaises(Exception):
            call(f, "POST", "/api/v3/time_entries", body=valid_post(f))
        self.assertEqual(len(f.posts), 2)  # crash after accept: the entry exists although the client saw nothing

    def test_requests_are_recorded_with_auth_header(self):
        call(self.fake, "GET", "/api/v3/users/me")
        rec = self.fake.requests_to("GET", "/users/me")[0]
        expected = "Basic " + base64.b64encode(f"apikey:{self.fake.api_key}".encode()).decode()
        self.assertEqual(rec["auth"], expected)


if __name__ == "__main__":
    unittest.main()
