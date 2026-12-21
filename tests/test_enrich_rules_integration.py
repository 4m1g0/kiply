"""enrich x rules: the clauses ``enrich`` builds must be accepted and honoured by the real ``kiply.rules``.

The other ``test_enrich_*`` files use a small local matcher so they stay independent of another module; this file
runs the same corpus through the real collaborator (validation, matching, winner lookup and subsumption) and is
skipped when ``kiply.rules`` is not importable.
"""

import unittest

from test_enrich_common import EnrichCase, LOCAL_HOST, load_fixture, local_match

from kiply import enrich

try:
    from kiply import rules
except ImportError:  # pragma: no cover - the collaborator is optional for this file
    rules = None


def corpus_cases():
    for case in load_fixture("windows.json"):
        window = dict(case["window"])
        if isinstance(window.get("title"), str):
            window["title"] = window["title"].replace("{host}", LOCAL_HOST)
        yield case["name"], window, case["tab"]


@unittest.skipIf(rules is None, "kiply.rules is not available")
class RealRulesIntegrationTests(EnrichCase):
    def activities(self):
        for name, window, tab in corpus_cases():
            yield name, enrich.classify(window, tab, self.cfg)

    def test_context_clauses_validate_and_match_their_own_facets(self):
        count = 0
        for name, a in self.activities():
            clause = enrich.context_clause(a.facets)
            self.assertTrue(clause, name)
            rules.validate_clauses([clause])  # facet names are in the allowlist, values within the limits
            self.assertTrue(rules.clause_matches(clause, a.facets), name)
            self.assertEqual(rules.clause_matches(clause, a.facets), local_match(clause, a.facets), name)
            count += 1
        self.assertGreaterEqual(count, 50)

    def test_detail_clauses_validate_match_and_extend_the_context_clause(self):
        details = 0
        for name, a in self.activities():
            ctx = enrich.context_clause(a.facets)
            for node in enrich.detail_nodes(a.facets):
                details += 1
                rules.validate_clauses([node["clause"]])
                self.assertTrue(rules.clause_matches(node["clause"], a.facets), name)
                self.assertTrue(rules.clause_subsumes(ctx, node["clause"]), name)  # the resolver nests it under ctx
                self.assertFalse(rules.clause_subsumes(node["clause"], ctx), name)  # and it is strictly narrower
        self.assertGreater(details, 5)

    def test_a_rule_on_the_context_clause_wins_for_that_activity_only(self):
        activities = list(self.activities())
        for name, a in activities:
            if not enrich.is_assignable(a.facets):
                continue
            ctx = enrich.context_clause(a.facets)
            rule = {"id": 1, "priority": 0, "enabled": True, "clauses": [ctx], "wp": 7}
            self.assertIs(rules.find_rule([rule], a.facets, "2026-12-03"), rule, name)
            for other_name, other in activities:
                if other.ctx_key == a.ctx_key:
                    continue
                self.assertEqual(
                    rules.clause_matches(ctx, other.facets), local_match(ctx, other.facets), (name, other_name))

    def test_url_scheme_is_stripped_on_both_sides(self):
        a = self.classify("google-chrome", "Docs", tab=self.tab("https://github.com/AcmeLabs/harbor/pull/482/files"))
        self.assertTrue(a.facets["url"].startswith("https://"))
        for value in ("github.com/AcmeLabs/harbor", "https://github.com/AcmeLabs/harbor", "GitHub.com/acmelabs"):
            self.assertTrue(rules.clause_matches({"url": {"op": "prefix", "value": value}}, a.facets), value)
        # a prefix is a path-segment prefix: half of a segment must not match
        self.assertFalse(rules.clause_matches({"url": {"op": "prefix", "value": "github.com/AcmeLabs/har"}}, a.facets))

    def test_meeting_proposal_is_a_valid_clause_that_matches(self):
        a = enrich.meeting_activity("teams", "Weekly sync 2026-12-03", self.cfg)
        proposed = enrich.meeting_proposed_clause(a.facets)
        self.assertIsNotNone(proposed)
        rules.validate_clauses([proposed])
        self.assertTrue(rules.clause_matches(proposed, a.facets))
        next_week = enrich.meeting_activity("teams", "Weekly sync 2026-12-10", self.cfg)
        self.assertTrue(rules.clause_matches(proposed, next_week.facets))

    def test_wp_hints_are_not_matchable_and_no_facet_name_is_unknown_to_rules(self):
        for name, a in self.activities():
            self.assertFalse(rules.clause_matches({"wp_hints": "x"}, a.facets), name)
            for facet in a.facets:
                if facet in ("wp_hints", "pid"):  # not matchable on purpose (SPEC 3): volatile / derived
                    continue
                self.assertIn(facet, rules.FACET_NAMES, (name, facet))


if __name__ == "__main__":
    unittest.main()
