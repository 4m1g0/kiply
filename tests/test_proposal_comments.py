"""Comments Claude drafts for the entries of a push proposal (SPEC 7.11): validated like a comment the user types, stored with the
proposal, offered to the user to edit, and sent to OpenProject only with a push the user executes, as plain text with nothing
that says who wrote it.

Run: ``python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_proposal_comments.py'``
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from serverkit import ACT_ENG, MON, TUE, WED, WP_A, WP_B, Harness, at  # noqa: E402
from kiply import config, mcp_server, proposals, pushplan  # noqa: E402

ATLAS = {"app": "vscode", "project": "atlas"}
TODAY = "2026-12-03"
TEXT = "Atlas: CSV export for reports (branch apex-17)"
# what must never appear where a comment ends up: no origin, no label, no suffix
MARKERS = ("claude", "anthropic", "proposal", "proposed", "kiply", "generated", "ai-", "(ai)", "[ai]", "model", "assistant")


def push_body(**kw) -> dict:
    body = {"from": TUE, "to": TUE, "note": "Tuesday is assigned."}
    body.update(kw)
    return body


class EntryCommentTest(unittest.TestCase):
    """``proposals.entry_comment``: the rules of a comment the user types in the Push view."""

    def test_it_is_normalised_like_a_user_comment(self):
        raw = "Atlas:\tCSV export\nfor reports‮ \x07(branch​ apex-17)\r\n"
        self.assertEqual(proposals.entry_comment(raw), pushplan.normalize_comment(raw))
        self.assertEqual(proposals.entry_comment(raw), TEXT)

    def test_english_only(self):
        for text in ("Revision de la tarea y pruebas del proyecto", "Reunión semanal", "Exportación CSV"):
            with self.subTest(text=text), self.assertRaises(proposals.ProposalError) as cm:
                proposals.entry_comment(text)
            self.assertEqual(cm.exception.code, "comment_not_english")
        self.assertEqual(proposals.entry_comment("Weekly sync meeting"), "Weekly sync meeting")

    def test_length_limits_and_types(self):
        self.assertEqual(len(proposals.entry_comment("x" * pushplan.COMMENT_LIMIT)), pushplan.COMMENT_LIMIT)
        for bad in ("x" * (pushplan.COMMENT_LIMIT + 1), "y" * (pushplan.COMMENT_INPUT_LIMIT + 1), "", "  \n\t ", "‮​",
                    None, 5, ["a"], {"raw": "a"}):
            with self.subTest(bad=repr(bad)[:40]), self.assertRaises(proposals.ProposalError) as cm:
                proposals.entry_comment(bad)
            self.assertEqual(cm.exception.code, "bad_comment")

    def test_the_comments_list(self):
        p = proposals.normalize_push(push_body(**{"from": MON, "to": WED}, comments=[
            {"date": WED, "wp_id": WP_A, "comment": "Atlas review"},
            {"date": TUE, "wp_id": WP_B, "comment": "Harbor: login fix"},
            {"date": TUE, "wp_id": WP_A, "comment": "Atlas:\nCSV export"}]), TODAY)
        self.assertEqual(p["comments"], [{"date": TUE, "wp_id": WP_A, "comment": "Atlas: CSV export"},
                                         {"date": TUE, "wp_id": WP_B, "comment": "Harbor: login fix"},
                                         {"date": WED, "wp_id": WP_A, "comment": "Atlas review"}])
        self.assertNotIn("comments", proposals.normalize_push(push_body(), TODAY))
        self.assertNotIn("comments", proposals.normalize_push(push_body(comments=[]), TODAY))
        ok = {"date": TUE, "wp_id": WP_A, "comment": "Atlas"}
        bad = [
            "x", {"a": 1}, [ok] * 2, [dict(ok, date=WED)], [dict(ok, date="2026-12-32")], [dict(ok, wp_id=0)],
            [dict(ok, wp_id=True)], [dict(ok, wp_id="4217")], [dict(ok, source="claude")], ["Atlas"],
            [dict(ok, wp_id=i + 1) for i in range(proposals.MAX_PUSH_COMMENTS + 1)],
        ]
        for value in bad:
            with self.subTest(value=repr(value)[:60]), self.assertRaises(proposals.ProposalError) as cm:
                proposals.normalize_push(push_body(comments=value), TODAY)
            self.assertEqual(cm.exception.code, "bad_comment")
        with self.assertRaises(proposals.ProposalError) as cm:
            proposals.normalize_push(push_body(comments=[dict(ok, comment="Correccion de la tarea del proyecto")]), TODAY)
        self.assertEqual(cm.exception.code, "comment_not_english")


class ApiTest(unittest.TestCase):
    """Tuesday 09:00-11:00 on atlas is assigned to APEX-17 (4217) for that day; Wednesday is not assigned."""

    def setUp(self) -> None:
        self.h = Harness(self, fake_op=True)
        self.h.add_segment(at(TUE, 9), at(TUE, 11))
        self.h.add_segment(at(WED, 9), at(WED, 10))
        config.update({"mcp": {"enabled": True}})
        self.ok(self.h.post("/api/assign", {"action": "assign", "persist": False, "clauses": [dict(ATLAS)],
                                            "scope": {"from": TUE, "to": TUE}, "wp": {"id": WP_A}, "activity_id": ACT_ENG}))

    def ok(self, resp, status: int = 200):
        self.assertEqual(resp.status, status, resp.text[:400])
        return resp.json

    def err(self, resp, status: int, code: str):
        self.assertEqual((resp.status, resp.error_code), (status, code), resp.text[:400])

    def propose(self, comments) -> dict:
        return self.ok(self.h.post("/api/mcp/proposals/push", push_body(comments=comments), token="mcp"))["created"][0]

    def test_stored_with_the_proposal_and_shown_to_the_user(self):
        p = self.propose([{"date": TUE, "wp_id": WP_A, "comment": "Atlas:\nCSV export for reports‮ (branch apex-17)"}])
        want = [{"date": TUE, "wp_id": WP_A, "comment": TEXT}]
        self.assertEqual(p["comments"], want)
        mine = self.ok(self.h.get("/api/proposals"))["proposals"]
        self.assertEqual([(q["kind"], q["comments"]) for q in mine], [("push", want)])
        self.assertEqual(self.ok(self.h.get("/api/mcp/proposals", token="mcp"))["proposals"][0]["comments"], want)
        self.assertEqual(self.h.fake.posts, [], "a proposal writes nothing to OpenProject")
        self.assertEqual(self.ok(self.h.get("/api/pushes"))["pushes"], [])

    def test_a_comment_must_name_an_entry_of_the_preview(self):
        for c in ({"date": TUE, "wp_id": WP_B, "comment": "Harbor"}, {"date": TUE, "wp_id": 999, "comment": "Atlas"}):
            self.err(self.h.post("/api/mcp/proposals/push", push_body(comments=[c]), token="mcp"), 400, "no_such_entry")
        self.err(self.h.post("/api/mcp/proposals/push", push_body(to=WED, comments=[{"date": WED, "wp_id": WP_A, "comment": "x"}]),
                             token="mcp"), 400, "no_such_entry")
        self.assertEqual(self.ok(self.h.get("/api/proposals"))["proposals"], [], "a refused proposal is not stored")

    def test_refusals_reach_claude_with_their_code(self):
        self.err(self.h.post("/api/mcp/proposals/push", push_body(comments=[{"date": TUE, "wp_id": WP_A, "comment": "Revision de la tarea"}]),
                             token="mcp"), 400, "comment_not_english")
        self.err(self.h.post("/api/mcp/proposals/push", push_body(comments=[{"date": TUE, "wp_id": WP_A, "comment": "x" * 300}]),
                             token="mcp"), 400, "bad_comment")
        self.err(self.h.post("/api/mcp/proposals/push", push_body(comments={"date": TUE}), token="mcp"), 400, "bad_comment")

    def execute(self, comment_for) -> tuple[dict, dict]:
        """The user's side: preview the range and send it with the comments the Push view would send."""
        plan = self.ok(self.h.post("/api/push/preview", {"from": TUE, "to": TUE}))
        body = {"plan_id": plan["plan_id"], "confirm": True, "confirm_days": [],
                "entries": [{"id": e["id"], "include": e["include"], "minutes": e["minutes"], "comment": comment_for(e),
                             "activity_id": e["activity"]["id"] if e["activity"] else None, "overrides": [], "ack_language": False}
                            for e in plan["entries"]]}
        res = self.ok(self.h.post("/api/push/execute", body))
        self.assertEqual(res["created"], 1, res)
        return plan, body

    def assert_unmarked(self, text: str) -> None:
        (post,) = self.h.fake.posts
        self.assertEqual(set(post), {"spentOn", "hours", "comment", "_links"})
        self.assertEqual(post["comment"], {"format": "plain", "raw": text})
        flat = json.dumps(post).lower()
        for marker in MARKERS:
            self.assertNotIn(marker, flat, f"{marker!r} in what OpenProject received")
        (row,) = self.ok(self.h.get("/api/pushes"))["pushes"]
        self.assertEqual(row["comment"], text)
        stored = json.dumps(row).lower()
        for marker in ("claude", "anthropic", "proposal"):
            self.assertNotIn(marker, stored)

    def test_the_text_the_user_sends_is_what_openproject_gets_and_nothing_marks_it(self):
        p = self.propose([{"date": TUE, "wp_id": WP_A, "comment": TEXT}])
        drafted = {(c["date"], c["wp_id"]): c["comment"] for c in p["comments"]}
        _, body = self.execute(lambda e: drafted[(e["date"], e["wp"]["id"])])
        self.assertNotIn("claude", json.dumps(body).lower())
        self.assert_unmarked(TEXT)

    def test_an_edited_comment_is_sent_as_edited(self):
        self.propose([{"date": TUE, "wp_id": WP_A, "comment": TEXT}])
        self.execute(lambda e: "Atlas: CSV export, review fixes")
        self.assert_unmarked("Atlas: CSV export, review fixes")

    def test_without_a_push_nothing_reaches_openproject(self):
        self.propose([{"date": TUE, "wp_id": WP_A, "comment": TEXT}])
        self.ok(self.h.post("/api/push/preview", {"from": TUE, "to": TUE}))
        self.assertEqual(self.h.fake.posts, [])


class ToolContractTest(unittest.TestCase):
    def test_the_tool_takes_comments_and_tells_claude_how_to_write_them(self):
        tool = mcp_server.TOOLS["kiply_propose_push"]
        self.assertIn("comments", tool.body)
        schema = tool.listing()["inputSchema"]["properties"]["comments"]
        self.assertEqual(schema["items"]["required"], ["date", "wp_id", "comment"])
        self.assertEqual(schema["items"]["properties"]["comment"]["maxLength"], pushplan.COMMENT_LIMIT)
        self.assertEqual(schema["maxItems"], proposals.MAX_PUSH_COMMENTS)
        for needle in ("English", "never invent", "edit"):
            self.assertIn(needle.lower(), tool.description.lower())
        guide = mcp_server.INSTRUCTIONS.lower()
        for needle in ("comments", "factual english", "never invent", "no mention of yourself"):
            self.assertIn(needle, guide)


if __name__ == "__main__":
    unittest.main()
