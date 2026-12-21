"""Claude's side of the HTTP API: the /api/mcp/* routes, the proposals a model leaves and the user's decision (docs/SPEC.md 7.11).

Run: ``python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_mcp_api.py'``
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from serverkit import MON, THU, TUE, WED, WP_A, WP_B, Harness, at  # noqa: E402
from kiply import api, config, proposals, pushplan  # noqa: E402

ATLAS = {"app": "vscode", "project": "atlas"}
GITHUB = {"app": "chrome", "domain": "github.com"}


def concrete(template: str) -> str:
    return template.replace("<id>", "1").replace("<ref>", "4217")


def mcp_routes() -> list:
    return [r for r in api.ROUTES if r.auth == "mcp"]


def proposal(**kw) -> dict:
    body = {"day": TUE, "scope": "day", "clause": dict(ATLAS), "label": "VS Code · atlas", "action": "assign", "wp_id": WP_A,
            "confidence": 0.9, "rationale": "Every earlier day this clause went to this work package."}
    body.update(kw)
    return body


class McpCase(unittest.TestCase):
    enabled = True

    def setUp(self) -> None:
        self.h = Harness(self, fake_op=True)
        self.h.add_segment(at(TUE, 9), at(TUE, 11))
        self.h.add_segment(at(WED, 9), at(WED, 10))
        if self.enabled:
            config.update({"mcp": {"enabled": True}})

    def ok(self, resp, status: int = 200):
        self.assertEqual(resp.status, status, resp.text[:400])
        return resp.json

    def err(self, resp, status: int, code: str):
        self.assertEqual((resp.status, resp.error_code), (status, code), resp.text[:400])

    def get(self, path: str):
        return self.h.get(path, token="mcp")

    def post(self, path: str, body=None):
        return self.h.post(path, body, token="mcp")

    def propose(self, *items):
        return self.ok(self.post("/api/mcp/proposals", {"proposals": list(items)}))


class AuthTests(McpCase):
    def test_every_mcp_route_needs_the_mcp_token_and_no_other(self):
        self.assertGreaterEqual(len(mcp_routes()), 13)
        for route in mcp_routes():
            path, body = concrete(route.template), ({} if route.method != "GET" else None)
            for kw in ({"token": None}, {"token": "ui"}, {"token": "ingest"}, {"token": "0" * 64},
                       {"token": None, "headers": {"X-Kiply-Token": self.h.mcp_token}},
                       {"token": None, "headers": {"Authorization": "Basic " + self.h.mcp_token}}):
                r = self.h.request(route.method, path, body, **kw)
                self.err(r, 401, "unauthorized")
                self.assertEqual(r.headers["www-authenticate"], "Bearer", route.template)
            self.err(self.h.request(route.method, path + "?token=" + self.h.mcp_token, body, token=None), 401, "unauthorized")

    def test_the_mcp_token_opens_nothing_else(self):
        """No UI route, not the push, not the settings: Claude reaches /api/mcp/* and that is all."""
        for route in [r for r in api.ROUTES if r.auth == "ui"]:
            path, body = concrete(route.template), ({} if route.method != "GET" else None)
            self.err(self.h.request(route.method, path, body, token="mcp"), 401, "unauthorized")
        self.err(self.h.post("/api/push/execute", {"plan_id": "p_x", "confirm": True}, token="mcp"), 401, "unauthorized")
        self.err(self.h.request("POST", "/api/proposals/1/accept", {}, token="mcp"), 401, "unauthorized")
        self.err(self.h.get("/api/settings", token="mcp"), 401, "unauthorized")

    def test_the_tokens_are_three_different_secrets(self):
        self.assertEqual(len({self.h.ui_token, self.h.ingest_token, self.h.mcp_token}), 3)
        self.err(self.h.get("/api/mcp/overview", token=self.h.ui_token), 401, "unauthorized")

    def test_the_mcp_token_is_not_in_any_answer(self):
        for path in ("/api/status", "/api/settings", "/api/settings/connection-info"):
            self.assertNotIn(self.h.mcp_token, self.h.get(path).text, path)


class GateTests(McpCase):
    enabled = False

    def test_off_by_default_and_every_route_says_so(self):
        self.assertFalse(config.get(config.load(), "mcp.enabled"))
        for route in mcp_routes():
            path, body = concrete(route.template), ({} if route.method != "GET" else None)
            r = self.h.request(route.method, path, body, token="mcp")
            self.err(r, 403, "mcp_disabled")

    def test_turning_it_on_needs_the_safety_confirmation(self):
        self.err(self.h.request("PUT", "/api/settings", {"mcp": {"enabled": True}}), 400, "bad_settings")
        self.assertFalse(config.get(config.load(), "mcp.enabled"))
        self.ok(self.h.request("PUT", "/api/settings", {"mcp": {"enabled": True}, "confirm_safety_change": True}))
        self.ok(self.get("/api/mcp/overview"))
        self.ok(self.h.request("PUT", "/api/settings", {"mcp": {"enabled": False}}))  # turning it off never needs it
        self.err(self.get("/api/mcp/overview"), 403, "mcp_disabled")


class ReadTests(McpCase):
    def test_overview_lists_the_days_with_what_is_left_to_assign(self):
        out = self.ok(self.get(f"/api/mcp/overview?from={MON}&to={THU}"))
        days = {d["date"]: d for d in out["days"]}
        self.assertEqual(days[TUE]["unassigned_s"], 7200)
        self.assertEqual(days[WED]["unassigned_s"], 3600)
        self.assertEqual((out["today"], out["pending_proposals"], out["hidden_apps"]), (THU, 0, []))
        self.assertTrue(out["openproject_configured"])

    def test_overview_without_a_range_is_the_last_two_weeks(self):
        out = self.ok(self.get("/api/mcp/overview"))
        self.assertEqual((out["from"], out["to"], len(out["days"])), ("2026-11-20", THU, 14))

    def test_activities_carry_the_outcomes_of_every_node(self):
        self.ok(self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [dict(ATLAS)],
                                            "window": {"start": at(TUE, 9), "end": at(TUE, 10)}, "wp": {"id": WP_A}}))
        tree = self.ok(self.get(f"/api/mcp/activities?from={TUE}&to={TUE}"))
        node = tree["groups"][0]["nodes"][0]
        self.assertEqual(node["clause"], ATLAS)
        self.assertEqual(node["seconds"], 7200)
        self.assertEqual([(o["state"], o["wp_id"], o["seconds"], o["via"]) for o in node["outcomes"]],
                         [("assigned", WP_A, 3600, {"manual": 3600})])
        self.assertEqual((node["assigned_s"], node["unassigned_s"]), (3600, 3600))  # what is left has no outcome: it is unassigned_s

    def test_activities_of_a_time_window(self):
        win = f"start={at(TUE, 9)}&end={at(TUE, 9, 30)}"
        tree = self.ok(self.get(f"/api/mcp/activities?from={TUE}&to={TUE}&{win}"))
        self.assertEqual(tree["groups"][0]["nodes"][0]["seconds"], 1800)
        self.err(self.get(f"/api/mcp/activities?from={TUE}&to={TUE}&start=5"), 400, "bad_request")

    def test_ranges_are_limited(self):
        self.err(self.get("/api/mcp/activities?from=2026-01-01&to=2026-12-01"), 400, "bad_range")
        self.err(self.get("/api/mcp/activities"), 400, "bad_range")

    def test_history_gives_the_patterns_of_the_days_already_assigned(self):
        self.ok(self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [dict(ATLAS)],
                                            "scope": {"from": TUE, "to": TUE}, "wp": {"id": WP_A}}))
        out = self.ok(self.get(f"/api/mcp/history?from={MON}&to={THU}"))
        self.assertEqual(out["days_with_data"], 2)
        top = out["patterns"][0]
        self.assertEqual((top["app"], top["clause"], top["days"]), ("vscode", ATLAS, 2))
        self.assertEqual(top["assigned"][0]["wp_id"], WP_A)
        self.assertEqual(top["assigned"][0]["seconds"], 7200)
        self.assertEqual(top["unassigned_s"], 3600)

    def test_work_packages_the_rules_and_the_suggestions_are_the_ui_answers(self):
        wps = self.ok(self.get("/api/mcp/work-packages?scope=mine"))["work_packages"]
        self.assertIn(WP_A, [w["id"] for w in wps])
        self.assertEqual(self.ok(self.get(f"/api/mcp/work-packages/{WP_A}"))["work_package"]["key"], "APEX-17")
        self.err(self.get("/api/mcp/work-packages/999999"), 404, "wp_not_found")
        self.assertEqual(self.ok(self.get("/api/mcp/rules"))["rules"], [])
        self.assertIn("suggestions", self.ok(self.get(f"/api/mcp/suggestions?from={MON}&to={THU}")))
        self.assertIn("activities", self.ok(self.get(f"/api/mcp/op-activities?wp_id={WP_A}")))

    def test_rules_carry_a_one_line_health_and_suggestions_no_time_ranges(self):
        ok = self.ok(self.h.post("/api/rules", {"clauses": [dict(ATLAS)], "action": "suggest", "wp": {"id": WP_A}}), 201)["rule"]
        typo = self.ok(self.h.post("/api/rules", {"clauses": [{"app": "vscode", "project": "atlsa"}], "action": "assign",
                                                  "wp": {"id": WP_A}}), 201)["rule"]
        rules = {r["id"]: r for r in self.ok(self.get("/api/mcp/rules"))["rules"]}
        self.assertEqual(rules[ok["id"]]["health"], "ok")
        self.assertEqual(rules[ok["id"]]["action"], "suggest")
        self.assertTrue(rules[typo["id"]]["health"].startswith("needs attention: never matched"))
        # the UI accepts a suggest-only rule's suggestion with its exact ranges; Claude gets the clause, not the ranges
        ui = self.ok(self.h.get(f"/api/suggestions?from={TUE}&to={WED}"))["suggestions"]
        self.assertTrue([s for s in ui if s["kind"] == "rule" and s["ranges"]])
        mcp = self.ok(self.get(f"/api/mcp/suggestions?from={TUE}&to={WED}"))["suggestions"]
        rule_items = [s for s in mcp if s["kind"] == "rule"]
        self.assertEqual(len(rule_items), 1)
        self.assertNotIn("ranges", json.dumps(mcp))
        self.assertEqual((rule_items[0]["clause"], rule_items[0]["candidates"][0]["wp_id"]), (ATLAS, WP_A))

    def test_hidden_apps_are_never_shown(self):
        self.h.add_segment(at(TUE, 12), at(TUE, 13), app="slack", label="Slack")
        self.assertIn("slack", json.dumps(self.ok(self.get(f"/api/mcp/activities?from={TUE}&to={TUE}"))))
        config.update({"mcp": {"exclude_apps": ["Slack"]}})
        tree = self.ok(self.get(f"/api/mcp/activities?from={TUE}&to={TUE}"))
        self.assertEqual([g["app"] for g in tree["groups"]], ["vscode"])
        self.assertNotIn("slack", json.dumps(self.ok(self.get(f"/api/mcp/history?from={MON}&to={THU}"))))
        self.assertEqual(self.ok(self.get("/api/mcp/overview"))["hidden_apps"], ["slack"])
        out = self.propose(proposal(clause={"app": "slack"}), proposal())
        self.assertEqual([r["code"] for r in out["rejected"]], ["app_hidden"])
        self.assertEqual(len(out["created"]), 1)

    def test_a_hidden_app_stays_hidden_when_it_was_in_front_during_a_meeting(self):
        """What was in front during a meeting is listed inside it (``nested``): a hidden app is left out there too."""
        self.h.add_segment(at(TUE, 12), at(TUE, 13), app="slack", label="Slack")
        self.h.add_meeting(at(TUE, 12), at(TUE, 13), title="Sprint review")
        tree = self.ok(self.get(f"/api/mcp/activities?from={TUE}&to={TUE}"))
        (meeting,) = [g for g in tree["groups"] if g["app"] == "meeting"][0]["nodes"]
        self.assertEqual([(c["app"], c["nested"], c["clause"]) for c in meeting["children"]], [("slack", True, None)])
        config.update({"mcp": {"exclude_apps": ["Slack"]}})
        tree = self.ok(self.get(f"/api/mcp/activities?from={TUE}&to={TUE}"))
        self.assertNotIn("slack", json.dumps(tree).lower())
        (meeting,) = [g for g in tree["groups"] if g["app"] == "meeting"][0]["nodes"]
        self.assertEqual(meeting["children"], [])

    def test_hidden_apps_are_left_out_of_the_push_preview_comments(self):
        self.h.add_segment(at(TUE, 12), at(TUE, 13), app="teams", label="Teams")
        self.h.add_segment(at(WED, 12), at(WED, 13), app="teams", label="Teams")
        for day, comment in ((TUE, None), (WED, "Harbor release chat")):
            for clause in (dict(ATLAS), {"app": "teams"}):
                self.ok(self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [clause],
                                                    "scope": {"from": day, "to": day}, "wp": {"id": WP_A},
                                                    "comment": comment if clause.get("app") == "teams" else None}))

        def comments(path_or_view):
            return {e["date"]: e["comment"] for e in path_or_view["entries"]}

        seen = comments(self.ok(self.get(f"/api/mcp/push-preview?from={TUE}&to={WED}")))
        self.assertIn("teams", seen[TUE].lower())  # generated from the apps of the entry
        self.assertIn("Harbor release chat", seen[WED])  # the comment of the assignment
        config.update({"mcp": {"exclude_apps": ["Teams"]}})
        hidden = comments(self.ok(self.get(f"/api/mcp/push-preview?from={TUE}&to={WED}")))
        self.assertNotIn("teams", json.dumps(hidden).lower())
        self.assertNotIn("Harbor release chat", json.dumps(hidden))
        self.assertIn("VS Code", hidden[TUE])
        proposed = self.ok(self.post("/api/mcp/proposals/push", {"from": TUE, "to": WED, "note": "Ready to push."}))
        self.assertNotIn("teams", json.dumps(proposed["plan"]).lower())
        # the user's own preview is not affected: the push itself still carries the real comments
        ui = self.ok(self.h.post("/api/push/preview", {"from": TUE, "to": WED}))
        self.assertEqual(comments(ui), seen)

    def test_a_push_preview_never_shows_or_registers_a_plan_id(self):
        self.ok(self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [dict(ATLAS)],
                                            "scope": {"from": TUE, "to": TUE}, "wp": {"id": WP_A}}))
        before = len(pushplan.STORE)
        r = self.get(f"/api/mcp/push-preview?from={TUE}&to={TUE}")
        out = self.ok(r)
        self.assertNotIn("plan_id", r.text)
        self.assertEqual(len(pushplan.STORE), before)
        self.assertEqual((out["totals"]["entries"], out["entries"][0]["wp"]["id"], out["entries"][0]["minutes"]), (1, WP_A, 120))
        self.err(self.get("/api/mcp/push-preview?from=2026-01-01&to=2026-12-01"), 400, "bad_range")


class ProposeAssignTests(McpCase):
    def test_a_proposal_is_stored_pending_and_assigns_nothing(self):
        out = self.propose(proposal())
        self.assertEqual((len(out["created"]), out["rejected"], out["pending"]), (1, [], 1))
        p = out["created"][0]
        self.assertEqual((p["kind"], p["status"], p["day"], p["scope"], p["wp"]["id"], p["seconds"]), ("assign", "pending", TUE, "day", WP_A, 7200))
        self.assertEqual(p["wp"]["key"], "APEX-17")
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 0)
        self.assertEqual(self.ok(self.h.get("/api/rules"))["rules"], [])

    def test_the_invalid_ones_are_refused_one_by_one(self):
        items = [proposal(scope="forever"), proposal(day="2099-01-01"), proposal(wp_id=999999), proposal(clause={"app": "vscode", "project": "other"}),
                 proposal(confidence=3), proposal(rationale=""), proposal(scope="window"), proposal(), proposal(action="delete")]
        out = self.propose(*items)
        self.assertEqual([(r["index"], r["code"]) for r in out["rejected"]],
                         [(0, "bad_proposal"), (1, "bad_proposal"), (2, "wp_not_found"), (3, "no_matching_time"),
                          (4, "bad_proposal"), (5, "bad_proposal"), (6, "bad_proposal"), (8, "bad_proposal")])
        self.assertEqual(len(out["created"]), 1)

    def test_the_body_is_checked(self):
        for body in ({}, {"proposals": []}, {"proposals": "x"}, {"proposals": [proposal()] * 51}):
            self.err(self.post("/api/mcp/proposals", body), 400, "bad_request")

    def test_a_window_proposal_measures_only_its_window(self):
        win = {"start": at(TUE, 9, 30), "end": at(TUE, 10)}
        p = self.propose(proposal(scope="window", window=win))["created"][0]
        self.assertEqual((p["scope"], p["seconds"]), ("window", 1800))

    def test_a_proposal_that_proposes_the_same_replaces_the_pending_one(self):
        first = self.propose(proposal())["created"][0]
        second = self.propose(proposal(wp_id=WP_B))["created"][0]
        listed = self.ok(self.get("/api/mcp/proposals?status=all"))["proposals"]
        states = {p["id"]: p["status"] for p in listed}
        self.assertEqual(states, {first["id"]: "withdrawn", second["id"]: "pending"})
        self.assertEqual(self.ok(self.get("/api/mcp/overview"))["pending_proposals"], 1)

    def test_claude_can_withdraw_but_not_accept(self):
        pid = self.propose(proposal())["created"][0]["id"]
        out = self.ok(self.post(f"/api/mcp/proposals/{pid}/withdraw"))
        self.assertEqual(out["proposal"]["status"], "withdrawn")
        self.err(self.post(f"/api/mcp/proposals/{pid}/withdraw"), 409, "not_pending")
        self.err(self.post("/api/mcp/proposals/9999/withdraw"), 404, "not_found")
        self.err(self.get("/api/mcp/proposals?status=nope"), 400, "bad_request")

    def test_text_fields_are_plain_one_line_text(self):
        p = self.propose(proposal(rationale="line one\n\x1b[31mline two\x00", label="a   b"))["created"][0]
        self.assertEqual((p["rationale"], p["label"]), ("line one [31mline two", "a b"))


class DecisionTests(McpCase):
    def accept(self, pid: int):
        return self.ok(self.h.post(f"/api/proposals/{pid}/accept", {}))

    def test_accepting_a_day_proposal_assigns_that_day_only_and_can_be_undone(self):
        pid = self.propose(proposal())["created"][0]["id"]
        out = self.accept(pid)
        self.assertEqual(out["proposal"]["status"], "accepted")
        self.assertEqual((out["assign"]["affected_s"], out["assign"]["manual_count"], out["assign"]["rule"]), (7200, 1, None))
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 7200)
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={WED}"))["totals"]["assigned_s"], 0)
        self.assertEqual(self.ok(self.h.get("/api/rules"))["rules"], [])
        self.ok(self.h.post("/api/assign/undo", {k: out["assign"][k] for k in ("created_rule_ids", "created_manual_ids", "replaced")}))
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 0)

    def test_accepting_a_window_proposal_assigns_only_the_window(self):
        pid = self.propose(proposal(scope="window", window={"start": at(TUE, 10), "end": at(TUE, 10, 30)}))["created"][0]["id"]
        self.assertEqual(self.accept(pid)["assign"]["affected_s"], 1800)
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 1800)

    def test_accepting_a_rule_proposal_creates_a_rule_from_the_monday_of_its_day(self):
        pid = self.propose(proposal(scope="rule", comment="Implementation"))["created"][0]["id"]
        out = self.accept(pid)
        rule = out["assign"]["rule"]
        self.assertEqual((rule["wp"]["id"], rule["origin"], rule["comment"], rule["applies_from"]), (WP_A, "manual", "Implementation", MON))
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={WED}"))["totals"]["assigned_s"], 3600)  # the rule reaches the next day too

    def test_accepting_an_ignore_proposal(self):
        pid = self.propose(proposal(action="ignore", wp_id=None))["created"][0]["id"]
        out = self.accept(pid)
        self.assertEqual(out["assign"]["manual_count"], 1)
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["ignored_s"], 7200)

    def test_what_the_user_accepted_is_kept_with_what_it_did(self):
        pid = self.propose(proposal())["created"][0]["id"]
        self.accept(pid)
        done = self.ok(self.h.get("/api/proposals?status=accepted"))["proposals"][0]
        self.assertEqual((done["id"], done["result"]["affected_s"]), (pid, 7200))
        self.assertEqual(len(done["result"]["created_manual_ids"]), 1)

    def test_a_decided_proposal_cannot_be_decided_again(self):
        pid = self.propose(proposal())["created"][0]["id"]
        self.accept(pid)
        self.err(self.h.post(f"/api/proposals/{pid}/accept", {}), 409, "not_pending")
        self.err(self.h.post(f"/api/proposals/{pid}/reject", {}), 409, "not_pending")
        self.err(self.h.post("/api/proposals/9999/accept", {}), 404, "not_found")

    def test_a_proposal_whose_work_package_is_gone_fails_and_stays_pending(self):
        pid = self.propose(proposal())["created"][0]["id"]
        self.h.fake.work_packages.pop(WP_A, None)
        r = self.h.post(f"/api/proposals/{pid}/accept", {})
        self.assertGreaterEqual(r.status, 400)
        self.assertEqual(self.ok(self.h.get("/api/proposals"))["pending"], 1)

    def test_a_proposal_withdrawn_while_it_is_being_accepted_is_a_409_and_assigns_nothing(self):
        pid = self.propose(proposal())["created"][0]["id"]
        original = api.resolve_wp

        def withdrawn_meanwhile(ctx, wp):
            # Claude withdraws it (its own request, its own connection) after the accept has read it as pending
            other = self.h.db()
            proposals.decide(other, pid, "withdrawn", at(THU, 12))
            return original(ctx, wp)

        api.resolve_wp = withdrawn_meanwhile
        self.addCleanup(setattr, api, "resolve_wp", original)
        self.err(self.h.post(f"/api/proposals/{pid}/accept", {}), 409, "not_pending")
        api.resolve_wp = original
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={TUE}"))["totals"]["assigned_s"], 0)  # nothing was applied
        done = self.ok(self.h.get("/api/proposals?status=all"))["proposals"]
        self.assertEqual([(p["id"], p["status"]) for p in done], [(pid, "withdrawn")])

    def test_a_proposal_decided_meanwhile_is_a_409_for_reject_and_resolve_too(self):
        for path, body in (("reject", {}), ("resolve", {"status": "rejected"})):
            with self.subTest(path=path):
                pid = self.propose(proposal())["created"][0]["id"]
                original = api._proposal_or_error

                def read_then_withdrawn(ctx, kind=None, pid=pid):
                    p = original(ctx, kind)
                    proposals.decide(self.h.db(), pid, "withdrawn", at(THU, 12))
                    return p

                api._proposal_or_error = read_then_withdrawn
                try:
                    self.err(self.h.post(f"/api/proposals/{pid}/{path}", body), 409, "not_pending")
                finally:
                    api._proposal_or_error = original

    def test_reject_and_resolve(self):
        a, b, c = (self.propose(proposal(day=d, scope=sc))["created"][0]["id"] for d, sc in ((TUE, "day"), (WED, "day"), (TUE, "rule")))
        self.assertEqual(self.ok(self.h.post(f"/api/proposals/{a}/reject", {}))["proposal"]["status"], "rejected")
        self.assertEqual(self.ok(self.h.post(f"/api/proposals/{b}/resolve", {"status": "accepted"}))["proposal"]["status"], "accepted")
        self.err(self.h.post(f"/api/proposals/{c}/resolve", {"status": "withdrawn"}), 400, "bad_request")
        self.assertEqual(self.ok(self.h.get(f"/api/day?date={WED}"))["totals"]["assigned_s"], 0)  # resolve never assigns
        listed = self.ok(self.h.get("/api/proposals"))
        self.assertEqual(([p["id"] for p in listed["proposals"]], listed["pending"]), ([c], 1))

    def test_the_list_is_newest_day_first(self):
        a = self.propose(proposal(day=TUE))["created"][0]["id"]
        b = self.propose(proposal(day=WED))["created"][0]["id"]
        self.assertEqual([p["id"] for p in self.ok(self.h.get("/api/proposals"))["proposals"]], [b, a])


class ProposePushTests(McpCase):
    def assign_tuesday(self):
        self.ok(self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [dict(ATLAS)],
                                            "scope": {"from": TUE, "to": TUE}, "wp": {"id": WP_A}}))

    def test_a_push_proposal_is_stored_with_a_summary_and_executes_nothing(self):
        self.assign_tuesday()
        before, entries = len(pushplan.STORE), dict(self.h.fake.entries)
        r = self.post("/api/mcp/proposals/push", {"from": TUE, "to": TUE, "note": "Tuesday is fully assigned."})
        out = self.ok(r)
        self.assertNotIn("plan_id", r.text)
        p = out["created"][0]
        self.assertEqual((p["kind"], p["status"], p["from"], p["to"]), ("push", "pending", TUE, TUE))
        self.assertEqual((p["summary"]["entries"], p["summary"]["minutes"], p["summary"]["blocking_errors"]), (1, 120, []))
        self.assertEqual(len(pushplan.STORE), before)
        self.assertEqual(self.ok(self.h.get("/api/pushes"))["pushes"], [])
        self.assertEqual(self.h.fake.entries, entries)  # nothing was written to OpenProject

    def test_nothing_to_push_is_refused(self):
        self.err(self.post("/api/mcp/proposals/push", {"from": TUE, "to": TUE, "note": "x"}), 400, "nothing_to_push")

    def test_the_range_and_the_note_are_checked(self):
        self.assign_tuesday()
        for body in ({}, {"from": TUE, "to": TUE}, {"from": WED, "to": TUE, "note": "x"}, {"from": TUE, "to": "2099-01-01", "note": "x"},
                     {"from": "2026-01-01", "to": TUE, "note": "x"}, {"from": TUE, "to": TUE, "note": 5}):
            self.err(self.post("/api/mcp/proposals/push", body), 400, "bad_proposal")

    def test_the_user_accepting_it_only_closes_it(self):
        self.assign_tuesday()
        pid = self.post("/api/mcp/proposals/push", {"from": TUE, "to": TUE, "note": "Ready."}).json["created"][0]["id"]
        self.err(self.h.post(f"/api/proposals/{pid}/accept", {}), 400, "bad_request")  # a push is reviewed in the Push view
        self.ok(self.h.post(f"/api/proposals/{pid}/resolve", {"status": "accepted"}))
        self.assertEqual(self.ok(self.h.get("/api/pushes"))["pushes"], [])


if __name__ == "__main__":
    unittest.main()
