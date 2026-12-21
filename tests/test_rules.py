"""Tests for kiply.rules: matching, validation, winner selection, rule lifecycle, manual assignments."""

import ast
import fnmatch
import json
import os
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kiply import config, db, rules  # noqa: E402
from kiply.rules import (FACET_RANK, OP_WEIGHTS, RuleSet, clause_matches, clause_subsumes,  # noqa: E402
                             find_rule, validate_clauses)


def op(o, v):
    return {"op": o, "value": v}


class DBCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["KIPLY_CONFIG_DIR"] = str(Path(self.tmp.name) / "cfg")
        os.environ["KIPLY_DATA_DIR"] = str(Path(self.tmp.name) / "data")
        self.old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Madrid"
        time.tzset()
        self.addCleanup(self._restore_tz)
        self.conn = db.connect(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.conn.close)
        self.t = 1000.0

    def _restore_tz(self):
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()

    def tick(self):
        self.t += 1.0
        return self.t

    def wp(self, wid, key=None, subject="subject"):
        return {"id": wid, "key": key or "APEX-%d" % wid, "subject": subject, "project_id": 10, "project_name": "P"}

    def make(self, clauses, wid=1, **kw):
        kw.setdefault("action", "assign")
        if kw["action"] == "assign":
            kw.setdefault("wp", self.wp(wid))
        return rules.create_rule(self.conn, clauses=clauses, now=self.tick(), **kw)


# --------------------------------------------------------------------------- clause matching


class ClauseMatchingTest(unittest.TestCase):
    def test_equality_is_case_insensitive_and_string_shorthand_equals_object(self):
        f = {"app": "vscode", "project": "Atlas"}
        self.assertTrue(clause_matches({"project": "atlas"}, f))
        self.assertTrue(clause_matches({"project": op("equals", "ATLAS")}, f))
        self.assertFalse(clause_matches({"project": "atla"}, f))
        self.assertFalse(clause_matches({"project": "atlass"}, f))
        self.assertTrue(clause_matches({"app": "VsCode", "project": "atlas"}, f))
        self.assertTrue(clause_matches({"project": "STRASSE"}, {"project": "Straße"}))  # casefold, not lower

    def test_all_conditions_must_hold_and_missing_facets_fail(self):
        f = {"app": "vscode", "project": "atlas"}
        self.assertFalse(clause_matches({"app": "vscode", "branch": "x"}, f))
        self.assertFalse(clause_matches({"app": "vscode", "project": "other"}, f))
        self.assertFalse(clause_matches({"branch": op("contains", "ma")}, f))

    def test_prefix_contains_glob(self):
        f = {"title": "Main.c - Atlas - Visual Studio Code"}
        self.assertTrue(clause_matches({"title": op("prefix", "main.c")}, f))
        self.assertFalse(clause_matches({"title": op("prefix", "atlas")}, f))
        self.assertTrue(clause_matches({"title": op("contains", "ATLAS")}, f))
        self.assertFalse(clause_matches({"title": op("contains", "zzz")}, f))
        self.assertTrue(clause_matches({"title": op("glob", "*atlas*code")}, f))
        self.assertTrue(clause_matches({"title": op("glob", "main.?")}, {"title": "main.c"}))
        self.assertFalse(clause_matches({"title": op("glob", "main.?")}, {"title": "main.cc"}))
        self.assertTrue(clause_matches({"title": op("glob", "[a-c]ain")}, {"title": "Main"}) is False)
        self.assertTrue(clause_matches({"title": op("glob", "[m-n]ain")}, {"title": "Main"}))
        self.assertFalse(clause_matches({"title": op("glob", "main")}, {"title": "main.c"}))  # whole string

    def test_scalar_facets_compared_as_strings(self):
        self.assertTrue(clause_matches({"remote": "True"}, {"remote": True}))
        self.assertTrue(clause_matches({"profile": "5"}, {"profile": 5}))
        self.assertTrue(clause_matches({"profile": op("prefix", "1.")}, {"profile": 1.5}))
        self.assertFalse(clause_matches({"profile": "5"}, {"profile": None}))
        self.assertFalse(clause_matches({"profile": "5"}, {"profile": [5]}))
        self.assertFalse(clause_matches({"profile": "5"}, {"profile": {"a": 5}}))

    def test_wp_hints_never_matchable_unknown_op_and_garbage_never_match(self):
        f = {"app": "vscode", "wp_hints": [{"kind": "key", "value": "APEX-17", "source": "branch"}]}
        self.assertFalse(clause_matches({"wp_hints": op("contains", "APEX")}, f))
        self.assertFalse(clause_matches({"wp_hints": "APEX-17"}, f))
        self.assertFalse(clause_matches({"wp_hints": "[]"}, {"wp_hints": "[]"}))
        self.assertFalse(clause_matches({"app": op("regex", "vs.*")}, f))
        self.assertFalse(clause_matches({"app": {"op": "equals"}}, f))
        self.assertFalse(clause_matches({"app": {"value": "vscode"}}, f))
        self.assertFalse(clause_matches({"app": 5}, {"app": 5}))
        self.assertFalse(clause_matches({"app": ["vscode"]}, f))
        self.assertFalse(clause_matches({}, f))  # an empty clause must not match everything
        self.assertFalse(clause_matches({"app": ""}, {"app": ""}))
        self.assertFalse(clause_matches({"app": op("prefix", "")}, f))
        self.assertFalse(clause_matches({"app": op("contains", "")}, f))
        self.assertFalse(clause_matches({"app": op(["x"], "vscode")}, f))  # unhashable op must not raise

    def test_url_compares_on_path_segment_boundaries_with_scheme_removed(self):
        url = {"url": "https://github.com/AcmeLabs/atlas/pull/482"}
        self.assertTrue(clause_matches({"url": op("prefix", "github.com/AcmeLabs/atlas/pull/482")}, url))
        self.assertTrue(clause_matches({"url": op("prefix", "https://github.com/acmelabs/atlas")}, url))
        self.assertTrue(clause_matches({"url": op("prefix", "http://github.com")}, url))  # scheme ignored on both sides
        self.assertTrue(clause_matches({"url": op("prefix", "github.com/AcmeLabs/atlas/pull/482/")}, url))
        self.assertFalse(clause_matches({"url": op("prefix", "github.com/AcmeLabs/atl")}, url))  # mid-segment
        self.assertFalse(clause_matches({"url": op("prefix", "github.com/AcmeLabs/atlas/pull/48")}, url))
        longer = {"url": "https://github.com/AcmeLabs/atlas/pull/4820"}
        self.assertFalse(clause_matches({"url": op("prefix", "github.com/AcmeLabs/atlas/pull/482")}, longer))
        files = {"url": "https://github.com/AcmeLabs/atlas/pull/482/files"}
        self.assertTrue(clause_matches({"url": op("prefix", "github.com/AcmeLabs/atlas/pull/482")}, files))
        self.assertFalse(clause_matches({"url": op("equals", "github.com/AcmeLabs/atlas/pull/482")}, files))
        self.assertTrue(clause_matches({"url": op("equals", "github.com/AcmeLabs/atlas/pull/482")}, url))
        self.assertTrue(clause_matches({"url": "http://GITHUB.com/acmelabs/atlas/pull/482/"}, url))
        # a bare scheme or slash is an empty pattern: never matches
        self.assertFalse(clause_matches({"url": op("prefix", "https://")}, url))
        self.assertFalse(clause_matches({"url": op("prefix", "/")}, url))
        # contains/glob see the scheme-less URL too
        self.assertTrue(clause_matches({"url": op("glob", "github.com/*/pull/*")}, url))
        self.assertTrue(clause_matches({"url": op("contains", "/pull/48")}, url))
        # the boundary rule is for url only
        self.assertTrue(clause_matches({"file": op("prefix", "src/ma")}, {"file": "src/main.c"}))

    def test_subjects_are_truncated_to_300_characters(self):
        long = "a" * 299 + "NEEDLE"
        self.assertTrue(clause_matches({"title": op("contains", "an")}, {"title": long}))   # char 300 is the last kept
        self.assertFalse(clause_matches({"title": op("contains", "ane")}, {"title": long}))  # 'e' is character 301
        self.assertFalse(clause_matches({"title": op("contains", "needle")}, {"title": long}))
        self.assertFalse(clause_matches({"title": op("prefix", "a" * 299 + "ne")}, {"title": long}))
        self.assertTrue(clause_matches({"title": op("contains", "a" * 299)}, {"title": long}))
        self.assertTrue(clause_matches({"title": op("equals", "b" * 300)}, {"title": "b" * 300 + "zzz"}))

    def test_glob_cannot_be_used_for_denial_of_service(self):
        pattern = "*a" * 20 + "*b"
        subject = "a" * 300
        start = time.perf_counter()
        for _ in range(20):
            self.assertFalse(clause_matches({"title": op("glob", pattern)}, {"title": subject}))
        self.assertLess(time.perf_counter() - start, 1.0)

    def test_random_conditions_agree_with_an_independent_oracle(self):
        rnd = random.Random(1234)
        alphabet = "abAB/.-_ 12ß"

        def word(n):
            return "".join(rnd.choice(alphabet) for _ in range(rnd.randint(1, n)))

        for _ in range(3000):
            subject = word(14)
            kind = rnd.choice(["equals", "prefix", "contains", "glob"])
            if rnd.random() < 0.5:
                start = rnd.randint(0, len(subject) - 1)
                value = subject[start:start + rnd.randint(1, 6)]
            else:
                value = word(5)
            if kind == "glob":
                value = "".join(rnd.choice([c, "*", "?"]) if rnd.random() < 0.3 else c for c in value)
            s, v = subject.casefold(), value.casefold()
            expected = {"equals": s == v, "prefix": s.startswith(v), "contains": v in s,
                        "glob": fnmatch.fnmatchcase(s, v)}[kind]
            got = clause_matches({"title": op(kind, value)}, {"title": subject})
            self.assertEqual(got, expected, (kind, subject, value))

    def test_clause_derived_from_facets_always_matches_them_property(self):
        rnd = random.Random(99)
        names = [n for n in FACET_RANK if n not in ("track",)]
        for _ in range(500):
            facets = {n: "".join(rnd.choice("abc/.-X Y1") for _ in range(rnd.randint(2, 20)))
                      for n in rnd.sample(names, rnd.randint(1, 6))}
            clause = {}
            for n, v in facets.items():
                kind = rnd.choice(["equals", "prefix", "contains", "glob", "plain"])
                if kind == "plain":
                    clause[n] = v
                elif kind == "contains":
                    clause[n] = op("contains", v[1:-1] or v)
                elif kind == "glob":
                    clause[n] = op("glob", v[:1] + "*" + v[-1:])
                elif kind == "prefix" and n == "url":
                    clause[n] = op("prefix", v)  # url prefixes only match on path-segment boundaries
                elif kind == "prefix":
                    clause[n] = op("prefix", v[: max(1, len(v) // 2)])
                else:
                    clause[n] = op("equals", v)
            self.assertTrue(clause_matches(clause, facets), (clause, facets))
            mutated = dict(facets)
            victim = rnd.choice(list(mutated))
            mutated[victim] = "zzzz-" + mutated[victim]
            self.assertFalse(clause_matches({victim: facets[victim]}, mutated))


# --------------------------------------------------------------------------- validation


class ValidationTest(unittest.TestCase):
    def bad(self, clauses):
        with self.assertRaises(ValueError, msg=repr(clauses)[:120]):
            validate_clauses(clauses)

    def test_accepts_the_normative_shapes(self):
        validate_clauses([{"app": "vscode", "project": "atlas"}])
        validate_clauses([{"app": "chrome", "domain": "github.com",
                           "url": op("prefix", "github.com/AcmeLabs/atlas/pull/482")}])
        validate_clauses([{"app": "meeting", "meeting": op("contains", "Weekly")}, {"app": "teams", "chat": "Ana"}])
        validate_clauses([{"title": op("glob", "*atlas*")}])

    def test_shape_errors(self):
        self.bad([])
        self.bad("app")
        self.bad(None)
        self.bad([{}])
        self.bad(["app"])
        self.bad([{"app": "vscode"}, 5])
        self.bad([{"app": 5}])
        self.bad([{"app": ""}])
        self.bad([{"app": op("equals", "")}])
        self.bad([{"app": op("regex", "x.*")}])
        self.bad([{"app": {"op": "equals", "value": "x", "extra": 1}}])
        self.bad([{"app": {"op": "equals"}}])
        self.bad([{"app": None}])

    def test_facet_name_allowlist(self):
        for name in ("wp_hints", "pid", "evil", "ctx_key", "label", ""):
            self.bad([{name: "x"}])
        for name in FACET_RANK:
            validate_clauses([{name: "value"}])

    def test_limits(self):
        validate_clauses([{"title": "x" * 200}])
        self.bad([{"title": "x" * 201}])
        validate_clauses([{"app": "vscode"}] * 50)       # a stored rule: upsert grows a rule up to 50 clauses
        self.bad([{"app": "vscode"}] * 51)
        validate_clauses([{"app": "vscode"}] * 20, rules.MAX_CLAUSES)   # one assign call
        with self.assertRaises(ValueError):
            validate_clauses([{"app": "vscode"}] * 21, rules.MAX_CLAUSES)
        names = ["app", "track", "project", "domain", "chat", "channel", "cwd", "wm_class", "pwa"]
        validate_clauses([{n: "x" for n in names[:8]}])
        self.bad([{n: "x" for n in names[:9]}])

    def test_contains_and_glob_need_two_characters(self):
        self.bad([{"title": op("contains", "a")}])
        self.bad([{"title": op("contains", "a ")}])  # 1 significant character
        self.bad([{"title": op("glob", "a")}])
        validate_clauses([{"title": op("contains", "ab")}])
        validate_clauses([{"title": op("prefix", "a")}])  # prefix/equals may be short
        validate_clauses([{"title": "a"}])

    def test_match_everything_patterns_are_refused(self):
        self.bad([{"title": op("glob", "**")}])
        self.bad([{"title": op("glob", "*?*")}])
        self.bad([{"url": op("prefix", "https://")}])
        self.bad([{"url": op("equals", "///")}])
        validate_clauses([{"title": op("glob", "*a*")}])


# --------------------------------------------------------------------------- winner selection


class FindRuleTest(unittest.TestCase):
    def rule(self, rid, clauses, **kw):
        base = {"id": rid, "enabled": True, "priority": 0, "updated_at": float(rid), "created_at": float(rid),
                "applies_from": None, "applies_until": None, "clauses": clauses}
        base.update(kw)
        return base

    def test_detail_rule_beats_its_context_rule(self):
        facets = {"app": "chrome", "domain": "github.com", "url": "https://github.com/o/r/pull/482"}
        ctx = self.rule(2, [{"app": "chrome", "domain": "github.com"}])  # newer id and updated_at
        detail = self.rule(1, [{"app": "chrome", "domain": "github.com", "url": op("prefix", "github.com/o/r/pull/482")}],
                           updated_at=0.5)
        self.assertEqual(find_rule([ctx, detail], facets, "2026-12-03")["id"], 1)
        self.assertEqual(find_rule([detail, ctx], facets, "2026-12-03")["id"], 1)
        vs = {"app": "vscode", "project": "atlas", "branch": "task/apex-17"}
        ctx = self.rule(2, [{"app": "vscode", "project": "atlas"}])
        branch = self.rule(1, [{"app": "vscode", "project": "atlas", "branch": "task/apex-17"}], updated_at=0.5)
        self.assertEqual(find_rule([ctx, branch], vs, "2026-12-03")["id"], 1)
        # a mere "contains" detail also beats the context rule (higher rank, more conditions)
        title = self.rule(3, [{"app": "vscode", "project": "atlas", "title": op("contains", "main")}], updated_at=0.1)
        self.assertEqual(find_rule([ctx, title], dict(vs, title="main.c"), "2026-12-03")["id"], 3)
        self.assertEqual(find_rule([ctx, title], dict(vs, title="other.c"), "2026-12-03")["id"], 2)

    def test_priority_dominates_specificity(self):
        f = {"app": "vscode", "project": "atlas", "branch": "b"}
        low = self.rule(1, [{"app": "vscode", "project": "atlas", "branch": "b"}])
        high = self.rule(2, [{"app": "vscode"}], priority=1)
        self.assertEqual(find_rule([low, high], f, "2026-12-03")["id"], 2)

    def test_tie_breaks_in_documented_order(self):
        f = {"app": "vscode", "project": "atlas", "domain": "d", "title": "abc"}
        pick = lambda *rs: find_rule(list(rs), f, "2026-12-03")["id"]  # noqa: E731
        # max facet rank
        a = self.rule(1, [{"title": op("contains", "ab")}])           # rank 3
        b = self.rule(2, [{"project": "atlas", "domain": "d"}])       # rank 1, 2 conds
        self.assertEqual(pick(a, b), 1)
        # number of conditions
        a = self.rule(1, [{"project": "atlas"}])
        b = self.rule(2, [{"project": "atlas", "app": "vscode"}])
        self.assertEqual(pick(a, b), 2)
        # sum of op weights (equals 3 > prefix 2 > contains 1)
        a = self.rule(1, [{"app": "vscode", "title": op("contains", "ab")}], updated_at=9)
        b = self.rule(2, [{"app": "vscode", "title": op("prefix", "ab")}], updated_at=1)
        c = self.rule(3, [{"app": "vscode", "title": op("equals", "abc")}], updated_at=0)
        self.assertEqual(pick(a, b), 2)
        self.assertEqual(pick(a, b, c), 3)
        # total length of the condition values: a longer (narrower) prefix beats a shorter one, whatever their age
        u = {"app": "chrome", "url": "https://github.com/o/r/pull/482/files"}
        short = self.rule(2, [{"app": "chrome", "url": op("prefix", "github.com/o/r")}], created_at=9)
        long = self.rule(1, [{"app": "chrome", "url": op("prefix", "github.com/o/r/pull/482")}], created_at=1)
        self.assertEqual(find_rule([short, long], u, "2026-12-03")["id"], 1)
        # created_at (immutable) then id; updated_at is NOT part of the key: any write bumps it
        a = self.rule(1, [{"app": "vscode"}], created_at=5, updated_at=99)
        b = self.rule(2, [{"app": "vscode"}], created_at=6, updated_at=1)
        self.assertEqual(pick(a, b), 2)
        a = self.rule(1, [{"app": "vscode"}], created_at=7, updated_at=1)
        self.assertEqual(pick(a, b), 1)
        a, b = self.rule(1, [{"app": "vscode"}], created_at=5), self.rule(2, [{"app": "vscode"}], created_at=5)
        self.assertEqual(pick(a, b), 2)
        self.assertEqual(pick(b, a), 2)

    def test_best_matching_clause_of_a_rule_is_used(self):
        f = {"app": "vscode", "project": "atlas", "branch": "b"}
        multi = self.rule(1, [{"app": "vscode"}, {"app": "vscode", "project": "atlas", "branch": "b"},
                              {"app": "chrome", "domain": "x", "url": "x"}])
        single = self.rule(2, [{"app": "vscode", "project": "atlas"}])
        # multi's best matching clause has rank 2, single's rank 1 -> multi wins although single is newer
        self.assertEqual(find_rule([single, multi], f, "2026-12-03")["id"], 1)
        # the non-matching clause (rank 3) must not count
        multi2 = self.rule(3, [{"app": "vscode"}, {"app": "chrome", "domain": "x", "url": "x"}])
        self.assertEqual(find_rule([single, multi2], f, "2026-12-03")["id"], 2)

    def test_disabled_and_validity_window(self):
        f = {"app": "vscode"}
        r = self.rule(1, [{"app": "vscode"}], applies_from="2026-12-01", applies_until="2026-12-05")
        for day, expected in (("2026-11-30", None), ("2026-12-01", 1), ("2026-12-03", 1), ("2026-12-05", 1),
                              ("2026-12-06", None)):
            got = find_rule([r], f, day)
            self.assertEqual(got["id"] if got else None, expected, day)
        self.assertIsNone(find_rule([self.rule(1, [{"app": "vscode"}], enabled=False)], f, "2026-12-03"))
        self.assertIsNone(find_rule([self.rule(1, [{"app": "vscode"}], enabled=0)], f, "2026-12-03"))
        self.assertIsNone(find_rule([], f, "2026-12-03"))
        old = self.rule(1, [{"app": "vscode"}], applies_until="2026-12-01")
        new = self.rule(2, [{"app": "vscode"}], applies_from="2026-12-02", updated_at=0)
        self.assertEqual(find_rule([old, new], f, "2026-12-01")["id"], 1)
        self.assertEqual(find_rule([old, new], f, "2026-12-02")["id"], 2)

    def test_matches_a_brute_force_oracle_on_random_rule_sets(self):
        rnd = random.Random(2024)
        vocab = {"app": ["vscode", "chrome", "terminal"], "project": ["atlas", "harbor", "x"],
                 "domain": ["github.com", "wiki.x"], "branch": ["task/a", "task/b", "main"],
                 "url": ["github.com/o/r", "github.com/o/r/pull/1", "wiki.x/a/b"], "title": ["main.c", "notes", "a b"]}

        def rand_cond(facet):
            value = rnd.choice(vocab[facet])
            kind = rnd.choice(["plain", "equals", "prefix", "contains", "glob"])
            if kind == "plain":
                return value
            if kind == "contains":
                return op("contains", value[: max(2, len(value) - 1)])
            if kind == "glob":
                return op("glob", value[:2] + "*")
            return op(kind, value if kind == "equals" else value[: max(1, len(value) - 2)])

        def oracle(rule_list, facets, day):
            best = None
            for r in rule_list:
                if not r["enabled"] or (r["applies_from"] and day < r["applies_from"]) or \
                        (r["applies_until"] and day > r["applies_until"]):
                    continue
                best_clause = None
                for c in r["clauses"]:
                    if not clause_matches(c, facets):
                        continue
                    weights = sum(OP_WEIGHTS[(m["op"] if isinstance(m, dict) else "equals")] for m in c.values())
                    vlen = sum(len((m["value"] if isinstance(m, dict) else m).casefold()) for m in c.values())
                    t = (max(FACET_RANK[f] for f in c), len(c), weights, vlen)
                    best_clause = t if best_clause is None or t > best_clause else best_clause
                if best_clause is None:
                    continue
                key = (r["priority"],) + best_clause + (r["created_at"], r["id"])
                if best is None or key > best[0]:
                    best = (key, r)
            return best[1] if best else None

        for _case in range(150):
            rule_list = []
            for rid in range(1, rnd.randint(2, 12)):
                clauses = []
                for _ in range(rnd.randint(1, 3)):
                    facets = rnd.sample(list(vocab), rnd.randint(1, 3))
                    clauses.append({f: rand_cond(f) for f in facets})
                rule_list.append({"id": rid, "enabled": rnd.random() < 0.85, "priority": rnd.choice([0, 0, 0, 1]),
                                  "created_at": float(rnd.randint(1, 5)), "updated_at": float(rnd.randint(1, 5)),
                                  "clauses": clauses,
                                  "applies_from": rnd.choice([None, None, "2026-12-02"]),
                                  "applies_until": rnd.choice([None, None, "2026-12-04"])})
            compiled = RuleSet(rule_list)
            for _ in range(40):
                facets = {f: rnd.choice(vocab[f]) for f in vocab if rnd.random() < 0.8}
                day = rnd.choice(["2026-12-01", "2026-12-03", "2026-12-05"])
                want = oracle(rule_list, facets, day)
                got = compiled.find(facets, day)
                self.assertEqual(got["id"] if got else None, want["id"] if want else None, (facets, day))


class SubsumptionTest(unittest.TestCase):
    def test_subsumes(self):
        base = {"app": "vscode", "project": "atlas"}
        self.assertTrue(clause_subsumes(base, base))
        self.assertTrue(clause_subsumes(base, dict(base, branch="x")))
        self.assertFalse(clause_subsumes(dict(base, branch="x"), base))
        self.assertFalse(clause_subsumes(base, {"app": "vscode", "project": "other"}))
        self.assertTrue(clause_subsumes({"app": "vscode", "project": op("prefix", "atl")}, base))
        self.assertTrue(clause_subsumes({"title": op("contains", "ab")}, {"title": op("prefix", "xabx")}))
        self.assertTrue(clause_subsumes({"title": op("glob", "a*")}, {"title": "abc"}))
        self.assertFalse(clause_subsumes({"title": op("glob", "a*")}, {"title": op("prefix", "ab")}))
        self.assertTrue(clause_subsumes({"url": op("prefix", "github.com/o")},
                                        {"url": op("prefix", "https://github.com/o/r/pull/1")}))
        self.assertFalse(clause_subsumes({"url": op("prefix", "github.com/o/r")}, {"url": op("prefix", "github.com/o/rx")}))
        self.assertEqual(rules.clause_key({"app": "A"}), rules.clause_key({"app": op("equals", "a")}))
        self.assertNotEqual(rules.clause_key({"app": "a"}), rules.clause_key({"app": "b"}))

    def test_subsumption_is_sound_on_random_clauses(self):
        rnd = random.Random(5)
        values = ["ab", "abc", "abcd", "xabc", "b"]

        def cond():
            kind = rnd.choice(["equals", "prefix", "contains", "glob"])
            v = rnd.choice(values)
            return op(kind, v + ("*" if kind == "glob" else ""))

        for _ in range(2000):
            g = {"title": cond()}
            s = {"title": cond()}
            if clause_subsumes(g, s):
                for subject in values + ["abcde", "zabcz", "a", ""]:
                    if subject and clause_matches(s, {"title": subject}):
                        self.assertTrue(clause_matches(g, {"title": subject}), (g, s, subject))


# --------------------------------------------------------------------------- CRUD


class VersioningTest(DBCase):
    def test_rules_version_fingerprint_and_generation_follow_every_write(self):
        self.assertEqual(rules.rules_version(self.conn), (0.0, 0))
        gen, fp = rules.generation(), rules.fingerprint(self.conn)
        r = self.make([{"app": "vscode"}])
        self.assertEqual(rules.rules_version(self.conn), (r["updated_at"], 1))
        self.assertGreater(rules.generation(), gen)
        self.assertNotEqual(rules.fingerprint(self.conn), fp)
        gen, fp = rules.generation(), rules.fingerprint(self.conn)
        rules.update_rule(self.conn, r["id"], enabled=False, now=r["updated_at"])  # same clock tick
        self.assertGreater(rules.generation(), gen)
        self.assertNotEqual(rules.fingerprint(self.conn), fp)
        rules.undo(self.conn, [r["id"]], [], [])
        self.assertEqual(rules.rules_version(self.conn), (0.0, 0))

    def test_clause_summary_is_short_and_readable(self):
        self.assertEqual(rules.clause_summary({"app": "vscode", "project": "atlas"}), "app=vscode, project=atlas")
        self.assertEqual(rules.clause_summary({"title": op("contains", "x" * 5)}), "title contains xxxxx")
        self.assertLessEqual(len(rules.clause_summary({"title": "x" * 200})), 80)


class RuleCrudTest(DBCase):
    def test_create_get_list_delete_and_json_shape(self):
        r = self.make([{"app": "vscode", "project": "atlas"}], name="Atlas backend", comment="  Firmware\n work ")
        self.assertEqual(set(r), {"id", "name", "enabled", "action", "wp", "clauses", "priority", "activity_id",
                                  "comment", "applies_from", "applies_until", "origin", "created_at", "updated_at",
                                  "until_branch", "stats", "warnings"})
        self.assertIsNone(r["until_branch"])
        self.assertEqual(r["wp"], {"id": 1, "key": "APEX-1", "subject": "subject", "project_id": 10, "project_name": "P"})
        self.assertEqual(r["stats"], {"seconds_30d": 0, "last_matched_ts": 0})
        self.assertEqual(r["comment"], "Firmware work")  # single-line, whitespace collapsed
        self.assertEqual(r["origin"], "manual")
        self.assertTrue(r["enabled"])
        self.assertEqual(rules.get_rule(self.conn, r["id"])["clauses"], [{"app": "vscode", "project": "atlas"}])
        self.assertEqual([x["id"] for x in rules.list_rules(self.conn)], [r["id"]])
        self.assertIsNone(rules.get_rule(self.conn, 999))
        self.assertTrue(rules.delete_rule(self.conn, r["id"]))
        self.assertFalse(rules.delete_rule(self.conn, r["id"]))
        self.assertEqual(rules.list_rules(self.conn), [])

    def test_wp_accepts_the_openproject_client_shape_and_ignore_drops_wp(self):
        r = rules.create_rule(self.conn, action="assign", clauses=[{"app": "chrome"}], now=1.0,
                              wp={"id": 7, "key": "APEX-7", "subject": "S", "project": {"id": 3, "name": "Proj"}})
        self.assertEqual((r["wp"]["project_id"], r["wp"]["project_name"]), (3, "Proj"))
        i = rules.create_rule(self.conn, action="ignore", clauses=[{"app": "chrome"}], wp={"id": 7}, now=2.0)
        self.assertIsNone(i["wp"])
        self.assertEqual(i["action"], "ignore")

    def test_validation_errors(self):
        good = [{"app": "vscode"}]
        for kw in ({"action": "assign", "clauses": good},                      # assign without wp
                   {"action": "assign", "clauses": good, "wp": {"id": True}},
                   {"action": "assign", "clauses": good, "wp": {"id": 0}},
                   {"action": "assign", "clauses": good, "wp": {"id": "5"}},
                   {"action": "delete", "clauses": good},
                   {"action": "ignore", "clauses": []},
                   {"action": "ignore", "clauses": good, "applies_from": "2026-13-01"},
                   {"action": "ignore", "clauses": good, "applies_from": "yesterday"},
                   {"action": "ignore", "clauses": good, "applies_from": "2026-12-05", "applies_until": "2026-12-01"},
                   {"action": "ignore", "clauses": good, "origin": "bogus"},
                   {"action": "ignore", "clauses": good, "priority": True},
                   {"action": "ignore", "clauses": good, "enabled": "yes"},
                   {"action": "ignore", "clauses": good, "comment": "x" * 256},
                   {"action": "ignore", "clauses": good, "unknown": 1}):
            with self.assertRaises(ValueError, msg=str(kw)[:80]):
                rules.create_rule(self.conn, **kw)
        self.assertEqual(rules.list_rules(self.conn), [])

    def test_at_most_500_rules(self):
        self.conn.execute("BEGIN")
        for i in range(500):
            self.conn.execute("INSERT INTO rules(action,clauses,created_at,updated_at) VALUES('ignore','[]',1,1)")
        self.conn.execute("COMMIT")
        with self.assertRaises(ValueError):
            rules.create_rule(self.conn, action="ignore", clauses=[{"app": "x"}])
        self.conn.execute("DELETE FROM rules WHERE id = 1")
        rules.create_rule(self.conn, action="ignore", clauses=[{"app": "x"}])

    def test_generic_call_warning(self):
        r = self.make([{"app": "meeting", "meeting_app": "teams"}])
        self.assertIn("matches generic 'Call' meetings", r["warnings"])
        r = self.make([{"app": "meeting", "meeting": op("contains", "call")}])
        self.assertIn("matches generic 'Call' meetings", r["warnings"])
        r = self.make([{"app": "meeting", "meeting": op("contains", "Weekly sync")}])
        self.assertEqual(r["warnings"], [])
        r = self.make([{"app": "vscode", "project": "atlas"}])
        self.assertEqual(r["warnings"], [])

    def test_list_rules_stats_need_the_timeline(self):
        # with a cfg the stats come from the resolver; empty data -> zeros
        r = self.make([{"app": "vscode"}])
        listed = rules.list_rules(self.conn, config.load(), today="2026-12-03")
        self.assertEqual(listed[0]["stats"], {"seconds_30d": 0, "last_matched_ts": 0})
        self.assertEqual(rules.get_rule(self.conn, r["id"], config.load(), today="2026-12-03")["id"], r["id"])


class UpdateRuleTest(DBCase):
    def test_non_semantic_edits_are_in_place(self):
        r = self.make([{"app": "vscode"}], name="a")
        out = rules.update_rule(self.conn, r["id"], name="b", enabled=False, priority=3, comment="c", activity_id=4,
                                now=2000.0, today="2026-12-03")
        self.assertEqual(out["id"], r["id"])
        self.assertIsNone(out["closed_rule_id"])
        self.assertEqual((out["name"], out["enabled"], out["priority"], out["comment"], out["activity_id"]),
                         ("b", False, 3, "c", 4))
        self.assertEqual(out["updated_at"], 2000.0)
        self.assertEqual(len(rules.list_rules(self.conn)), 1)

    def test_unchanged_semantic_fields_do_not_split(self):
        r = self.make([{"app": "vscode", "project": "atlas"}], wid=5)
        out = rules.update_rule(self.conn, r["id"], action="assign", wp=self.wp(5, subject="renamed"),
                                clauses=[{"project": "ATLAS", "app": "vscode"}], name="x", today="2026-12-03")
        self.assertEqual(out["id"], r["id"])  # same wp id and equivalent clauses: not a semantic change
        self.assertEqual(out["wp"]["subject"], "renamed")
        self.assertEqual(len(rules.list_rules(self.conn)), 1)

    def test_semantic_change_closes_old_rule_and_starts_new_one_at_from_day(self):
        r = self.make([{"app": "vscode", "project": "atlas"}], wid=5, name="n")
        out = rules.update_rule(self.conn, r["id"], wp=self.wp(6), from_day="2026-12-10", now=2000.0)
        self.assertNotEqual(out["id"], r["id"])
        self.assertEqual(out["closed_rule_id"], r["id"])
        self.assertEqual((out["wp"]["id"], out["applies_from"], out["applies_until"]), (6, "2026-12-10", None))
        self.assertEqual(out["clauses"], r["clauses"])
        self.assertEqual(out["name"], "n")
        old = rules.get_rule(self.conn, r["id"])
        self.assertEqual((old["wp"]["id"], old["applies_from"], old["applies_until"]), (5, None, "2026-12-09"))
        # clauses change the same way
        out2 = rules.update_rule(self.conn, out["id"], clauses=[{"app": "vscode", "project": "harbor"}],
                                 from_day="2026-12-20", now=3000.0)
        self.assertEqual(rules.get_rule(self.conn, out["id"])["applies_until"], "2026-12-19")
        self.assertEqual(out2["applies_from"], "2026-12-20")
        # and so does an action change to ignore
        out3 = rules.update_rule(self.conn, out2["id"], action="ignore", from_day="2026-12-25", now=4000.0)
        self.assertEqual((out3["action"], out3["wp"]), ("ignore", None))

    def test_default_from_day_is_today_and_none_means_all_history(self):
        r = self.make([{"app": "vscode"}], wid=5)
        out = rules.update_rule(self.conn, r["id"], wp=self.wp(6), today="2026-12-03")
        self.assertEqual(out["applies_from"], "2026-12-03")
        self.assertEqual(rules.get_rule(self.conn, r["id"])["applies_until"], "2026-12-02")
        r2 = self.make([{"app": "chrome"}], wid=5)
        out = rules.update_rule(self.conn, r2["id"], wp=self.wp(6), from_day=None, today="2026-12-03")
        self.assertEqual(out["id"], r2["id"])
        self.assertIsNone(out["applies_from"])
        self.assertEqual(out["wp"]["id"], 6)

    def test_rule_that_starts_at_or_after_from_day_is_edited_in_place(self):
        r = self.make([{"app": "vscode"}], wid=5, applies_from="2026-12-10")
        for day in ("2026-12-10", "2026-12-01"):
            out = rules.update_rule(self.conn, r["id"], wp=self.wp(6), from_day=day)
            self.assertEqual(out["id"], r["id"])
            self.assertEqual(out["applies_from"], "2026-12-10")
        self.assertEqual(len(rules.list_rules(self.conn)), 1)

    def test_closed_window_is_inherited_and_ended_rules_refuse_future_changes(self):
        r = self.make([{"app": "vscode"}], wid=5, applies_until="2026-12-31")
        out = rules.update_rule(self.conn, r["id"], wp=self.wp(6), from_day="2026-12-10")
        self.assertEqual(out["applies_until"], "2026-12-31")
        with self.assertRaises(ValueError):
            rules.update_rule(self.conn, r["id"], wp=self.wp(7), from_day="2027-01-05")  # old rule ended before

    def test_errors(self):
        r = self.make([{"app": "vscode"}], wid=5)
        with self.assertRaises(rules.RuleNotFound):
            rules.update_rule(self.conn, 999, name="x")
        with self.assertRaises(ValueError):
            rules.update_rule(self.conn, r["id"], bogus=1)
        with self.assertRaises(ValueError):
            rules.update_rule(self.conn, r["id"], clauses=[{"evil": "x"}], from_day=None)
        with self.assertRaises(ValueError):
            rules.update_rule(self.conn, r["id"], wp=None, from_day=None)
        with self.assertRaises(ValueError):
            rules.update_rule(self.conn, r["id"], wp=self.wp(6), from_day="not-a-date")
        with self.assertRaises(ValueError):
            rules.update_rule(self.conn, r["id"], wp=self.wp(6), from_day="2026-12-10", applies_from="2026-12-01")
        self.assertEqual(rules.get_rule(self.conn, r["id"])["wp"]["id"], 5)  # nothing was half-applied

    def test_split_is_atomic(self):
        r = self.make([{"app": "vscode"}], wid=5)
        original = rules._insert_rule

        def boom(*a, **k):
            raise RuntimeError("disk full")

        rules._insert_rule = boom
        try:
            with self.assertRaises(RuntimeError):
                rules.update_rule(self.conn, r["id"], wp=self.wp(6), from_day="2026-12-10")
        finally:
            rules._insert_rule = original
        self.assertIsNone(rules.get_rule(self.conn, r["id"])["applies_until"])  # old rule was not closed
        self.assertEqual(len(rules.list_rules(self.conn)), 1)
        self.assertFalse(self.conn.in_transaction)


class UpsertTest(DBCase):
    A = {"app": "vscode", "project": "atlas"}
    B = {"app": "vscode", "project": "harbor"}
    C = {"app": "chrome", "domain": "github.com"}

    def upsert(self, clauses, wid=1, **kw):
        kw.setdefault("action", "assign")
        if kw["action"] == "assign":
            kw.setdefault("wp", self.wp(wid))
        return rules.upsert_rule_for_clauses(self.conn, clauses=clauses, now=self.tick(), **kw)

    def test_creates_a_rule_then_noops_on_the_same_and_on_more_specific_clauses(self):
        first = self.upsert([self.A])
        self.assertFalse(first["noop"])
        self.assertEqual(first["created_rule_ids"], [first["rule"]["id"]])
        self.assertEqual(first["replaced_rule_ids"], [])
        again = self.upsert([self.A])
        self.assertTrue(again["noop"])
        self.assertEqual(again["rule"]["id"], first["rule"]["id"])
        narrower = self.upsert([dict(self.A, branch="task/x")])
        self.assertTrue(narrower["noop"])
        self.assertEqual(len(rules.list_rules(self.conn)), 1)
        self.assertEqual(rules.get_rule(self.conn, first["rule"]["id"])["updated_at"], first["rule"]["updated_at"])

    def test_noop_needs_same_target_and_coverage_of_the_requested_days(self):
        first = self.upsert([self.A], wid=1)
        other_wp = self.upsert([self.A], wid=2)
        self.assertFalse(other_wp["noop"])
        self.upsert([self.B], wid=3, applies_from="2026-12-07")
        self.assertFalse(self.upsert([self.B], wid=3, applies_from="2026-12-01")["noop"])  # does not cover earlier days
        self.assertTrue(self.upsert([self.B], wid=3, applies_from="2026-12-14")["noop"])   # covered by the 12-01 rule
        self.assertTrue(self.upsert([self.B], wid=3)["noop"] is False)  # all history is not covered by "from 12-01"
        self.assertTrue(self.upsert([self.B], wid=3, applies_from="2026-12-01")["noop"])  # but now it is (all history)
        self.assertFalse(self.upsert([self.A], wid=1, comment="other")["noop"])  # a different comment is a change
        self.assertFalse(self.upsert([self.A], action="ignore")["noop"])
        self.assertIsNotNone(first)

    def test_identical_clause_is_taken_over_from_another_wp_and_emptied_rules_are_disabled(self):
        a1 = self.upsert([self.A, self.B], wid=1)
        res = self.upsert([self.A], wid=2)
        self.assertEqual(res["replaced_rule_ids"], [a1["rule"]["id"]])
        old = rules.get_rule(self.conn, a1["rule"]["id"])
        self.assertEqual(old["clauses"], [self.B])
        self.assertTrue(old["enabled"])
        res2 = self.upsert([self.B], wid=3)
        old = rules.get_rule(self.conn, a1["rule"]["id"])
        self.assertEqual((old["clauses"], old["enabled"]), ([], False))  # emptied -> disabled
        self.assertEqual(res2["replaced_rule_ids"], [a1["rule"]["id"]])
        # the resolution now follows the new rules
        enabled = [r for r in rules.list_rules(self.conn) if r["enabled"]]
        self.assertEqual(find_rule(enabled, {"app": "vscode", "project": "atlas"}, "2026-12-03")["wp"]["id"], 2)
        self.assertEqual(find_rule(enabled, {"app": "vscode", "project": "harbor"}, "2026-12-03")["wp"]["id"], 3)

    def test_takeover_from_an_ignore_rule_and_to_an_ignore_rule(self):
        ig = self.upsert([self.A], action="ignore")
        res = self.upsert([self.A], wid=4)
        self.assertEqual(res["replaced_rule_ids"], [ig["rule"]["id"]])
        back = self.upsert([self.A], action="ignore")
        self.assertEqual(back["replaced_rule_ids"], [res["rule"]["id"]])
        self.assertEqual(back["rule"]["action"], "ignore")
        self.assertIsNone(back["rule"]["wp"])

    def test_appends_to_the_newest_matching_manual_rule(self):
        r1 = self.upsert([self.A], wid=1)
        r2 = self.upsert([self.B], wid=1)
        self.assertEqual(r2["rule"]["id"], r1["rule"]["id"])
        self.assertEqual(r2["appended_rule_id"], r1["rule"]["id"])
        self.assertEqual(r2["created_rule_ids"], [])
        self.assertEqual(len(rules.get_rule(self.conn, r1["rule"]["id"])["clauses"]), 2)
        # different applies_from / activity / comment / action / origin / disabled / closed -> a new rule
        for kw in ({"applies_from": "2026-12-07"}, {"activity_id": 3}, {"comment": "c"}, {"origin": "suggestion"}):
            clause = {"app": "chrome", "domain": "d%d" % len(kw)}
            res = self.upsert([clause], wid=1, **kw)
            self.assertNotEqual(res["rule"]["id"], r1["rule"]["id"], kw)
        # newest wins among candidates
        r3 = self.upsert([{"app": "terminal", "cwd": "/x"}], wid=9, applies_from="2026-12-07")
        r4 = self.make([{"app": "files"}], wid=9, applies_from="2026-12-07")
        res = self.upsert([{"app": "outlook", "section": "mail"}], wid=9, applies_from="2026-12-07")
        self.assertEqual(res["rule"]["id"], r4["id"])
        self.assertNotEqual(res["rule"]["id"], r3["rule"]["id"])
        rules.update_rule(self.conn, r4["id"], enabled=False)
        res = self.upsert([{"app": "outlook", "section": "cal"}], wid=9, applies_from="2026-12-07")
        self.assertEqual(res["rule"]["id"], r3["rule"]["id"])

    def test_rule_caps_at_50_clauses_then_creates_a_new_one(self):
        first = self.upsert([{"app": "other", "wm_class": "c%d" % i} for i in range(20)], wid=1)
        second = self.upsert([{"app": "other", "wm_class": "d%d" % i} for i in range(20)], wid=1)
        third = self.upsert([{"app": "other", "wm_class": "e%d" % i} for i in range(20)], wid=1)
        self.assertEqual(first["rule"]["id"], second["rule"]["id"])
        self.assertEqual(len(rules.get_rule(self.conn, first["rule"]["id"])["clauses"]), 50)
        self.assertEqual(len(third["created_rule_ids"]), 1)
        self.assertEqual(third["appended_rule_id"], first["rule"]["id"])
        self.assertEqual(len(rules.get_rule(self.conn, third["created_rule_ids"][0])["clauses"]), 10)
        self.assertEqual(sum(len(r["clauses"]) for r in rules.list_rules(self.conn)), 60)

    def test_validation_and_duplicates(self):
        with self.assertRaises(ValueError):
            self.upsert([{"evil": "x"}])
        with self.assertRaises(ValueError):
            rules.upsert_rule_for_clauses(self.conn, clauses=[self.A], action="assign", wp=None)
        with self.assertRaises(ValueError):
            self.upsert([self.A], applies_from="tomorrow")
        res = self.upsert([self.A, {"project": "ATLAS", "app": "vscode"}, self.A])
        self.assertEqual(len(res["rule"]["clauses"]), 1)
        self.assertEqual(rules.list_rules(self.conn)[0]["name"], "app=vscode, project=atlas")

    def test_history_before_applies_from_is_preserved(self):
        old = self.upsert([self.A], wid=1)  # all history -> wp 1
        res = self.upsert([self.A], wid=2, applies_from="2026-12-07")
        # the old rule only had this clause: it is closed the day before
        closed = rules.get_rule(self.conn, old["rule"]["id"])
        self.assertTrue(closed["enabled"])
        self.assertEqual((closed["clauses"], closed["applies_until"]), ([self.A], "2026-12-06"))
        rs = rules.list_rules(self.conn)
        self.assertEqual(find_rule(rs, dict(self.A), "2026-12-06")["wp"]["id"], 1)
        self.assertEqual(find_rule(rs, dict(self.A), "2026-12-07")["wp"]["id"], 2)
        self.assertEqual(res["replaced_rule_ids"], [old["rule"]["id"]])

    def test_history_preserved_with_split_when_the_old_rule_has_other_clauses(self):
        old = self.upsert([self.A, self.B], wid=1)
        res = self.upsert([self.A], wid=2, applies_from="2026-12-07")
        still = rules.get_rule(self.conn, old["rule"]["id"])
        self.assertEqual(still["clauses"], [self.B])
        self.assertIsNone(still["applies_until"])  # B keeps its open-ended assignment
        self.assertEqual(len(res["created_rule_ids"]), 2)  # the new rule + the history copy holding A
        hist = [r for r in rules.list_rules(self.conn) if r["applies_until"] == "2026-12-06"]
        self.assertEqual(len(hist), 1)
        self.assertEqual((hist[0]["clauses"], hist[0]["wp"]["id"]), ([self.A], 1))
        rs = rules.list_rules(self.conn)
        self.assertEqual(find_rule(rs, dict(self.A), "2026-12-01")["wp"]["id"], 1)
        self.assertEqual(find_rule(rs, dict(self.A), "2026-12-08")["wp"]["id"], 2)
        self.assertEqual(find_rule(rs, dict(self.B), "2026-12-08")["wp"]["id"], 1)

    def test_old_rule_starting_inside_the_new_window_loses_the_clause(self):
        later = self.upsert([self.A], wid=1, applies_from="2026-12-10")
        res = self.upsert([self.A], wid=2, applies_from="2026-12-01")
        gone = rules.get_rule(self.conn, later["rule"]["id"])
        self.assertEqual((gone["clauses"], gone["enabled"]), ([], False))
        self.assertEqual(res["replaced_rule_ids"], [later["rule"]["id"]])
        # an ended rule (applies_until before the new start) is untouched
        ended = self.make([self.B], wid=1, applies_until="2026-11-15")
        res = self.upsert([self.B], wid=2, applies_from="2026-12-01")
        kept = rules.get_rule(self.conn, ended["id"])
        self.assertEqual((kept["clauses"], kept["applies_until"], kept["enabled"]), ([self.B], "2026-11-15", True))
        self.assertEqual(res["replaced_rule_ids"], [])

    def test_disabled_rules_are_left_alone(self):
        r = self.make([self.A], wid=1, enabled=False)
        res = self.upsert([self.A], wid=2)
        self.assertEqual(res["replaced_rule_ids"], [])
        self.assertEqual(rules.get_rule(self.conn, r["id"])["clauses"], [self.A])

    def test_all_changes_are_atomic(self):
        a1 = self.upsert([self.A, self.B], wid=1)
        snapshot = json.dumps(rules.list_rules(self.conn), sort_keys=True)
        original = rules._insert_rule

        def boom(*a, **k):
            raise RuntimeError("disk full")

        rules._insert_rule = boom
        try:
            with self.assertRaises(RuntimeError):
                self.upsert([self.A], wid=2)   # would strip A from a1, then insert the new rule
        finally:
            rules._insert_rule = original
        self.assertEqual(json.dumps(rules.list_rules(self.conn), sort_keys=True), snapshot)
        self.assertEqual(rules.get_rule(self.conn, a1["rule"]["id"])["clauses"], [self.A, self.B])
        self.assertFalse(self.conn.in_transaction)

    def test_runs_inside_a_callers_transaction_with_a_savepoint(self):
        self.conn.execute("BEGIN IMMEDIATE")
        self.upsert([self.A], wid=1)
        self.conn.execute("ROLLBACK")
        self.assertEqual(rules.list_rules(self.conn), [])


class UndoTest(DBCase):
    A = {"app": "vscode", "project": "atlas"}
    B = {"app": "vscode", "project": "harbor"}

    def up(self, clauses, wid, **kw):
        return rules.upsert_rule_for_clauses(self.conn, clauses=clauses, action="assign", wp={"id": wid},
                                             now=self.tick(), **kw)

    def snapshot(self):
        return [(r["id"], r["enabled"], json.dumps(r["clauses"], sort_keys=True), r["applies_until"])
                for r in rules.list_rules(self.conn)]

    def test_undo_of_a_created_rule(self):
        res = self.up([self.A], 1)
        self.assertEqual(rules.undo(self.conn, res["created_rule_ids"], [], res["replaced"])["deleted_rules"], 1)
        self.assertEqual(rules.list_rules(self.conn), [])

    def test_undo_restores_replaced_appended_and_split_state(self):
        base = self.up([self.A, self.B], 1)
        before = self.snapshot()
        res = self.up([self.A], 2, applies_from="2026-12-07")
        self.assertNotEqual(self.snapshot(), before)
        out = rules.undo(self.conn, res["created_rule_ids"], [], res["replaced"], now=self.tick())
        self.assertEqual(out["skipped"], [])
        self.assertEqual(self.snapshot(), before)
        # appended-to rule: undo removes only the appended clauses
        r1 = self.up([{"app": "chrome", "domain": "x.org"}], 5)
        before = self.snapshot()
        r2 = self.up([{"app": "chrome", "domain": "y.org"}], 5)
        self.assertEqual(r2["appended_rule_id"], r1["rule"]["id"])
        rules.undo(self.conn, r2["created_rule_ids"], [], r2["replaced"], now=self.tick())
        self.assertEqual(self.snapshot(), before)
        # replaced + emptied rule is re-enabled with its clause
        before = self.snapshot()
        r3 = self.up([{"app": "chrome", "domain": "x.org"}], 6)
        self.assertEqual(r3["replaced_rule_ids"], [r1["rule"]["id"]])
        rules.undo(self.conn, r3["created_rule_ids"], [], r3["replaced"], now=self.tick())
        self.assertEqual(self.snapshot(), before)
        self.assertIsNotNone(base)

    def test_undo_skips_a_rule_edited_since(self):
        r1 = self.up([self.A], 1)
        r2 = self.up([self.A], 2)
        rules.update_rule(self.conn, r1["rule"]["id"], name="edited", now=self.tick())
        out = rules.undo(self.conn, r2["created_rule_ids"], [], r2["replaced"], now=self.tick())
        self.assertEqual(out["skipped"], [r1["rule"]["id"]])
        self.assertEqual(rules.get_rule(self.conn, r1["rule"]["id"])["clauses"], [])  # not clobbered
        self.assertEqual(out["deleted_rules"], 1)

    def test_undo_deletes_manual_assignments_and_ignores_garbage(self):
        ids = rules.add_manual_assignments(self.conn, [{"start": 10, "end": 20}, {"start": 30, "end": 40}],
                                           "assign", {"id": 3}, now=1.0)
        out = rules.undo(self.conn, [True, "x", None], [ids[0], "x", 10 ** 9], [5, None, {"rule_id": "x"}, {"rule_id": 999}])
        self.assertEqual(out["deleted_manual"], 2)
        left = [r[0] for r in self.conn.execute("SELECT id FROM manual_assignments")]
        self.assertEqual(left, [ids[1]])
        self.assertEqual(out["skipped"], [999])


class ManualAssignmentTest(DBCase):
    def rows(self):
        return [(r["start_ts"], r["end_ts"], r["track"], r["action"], r["wp_id"], r["created_at"])
                for r in self.conn.execute("SELECT * FROM manual_assignments ORDER BY start_ts, id")]

    def test_add_with_per_range_track(self):
        ids = rules.add_manual_assignments(
            self.conn, [{"start": 100.0004, "end": 200.0006, "track": "foreground"}, {"start": 200, "end": 300},
                        {"start": 300, "end": 400, "track": "meeting"}], "assign", {"id": 7, "key": "K-7"},
            activity_id=2, comment=" hi  there ", default_track="any", now=50.0)
        self.assertEqual(len(ids), 3)
        self.assertEqual(self.rows(), [(100.0, 200.001, "foreground", "assign", 7, 50.0),
                                       (200.0, 300.0, "any", "assign", 7, 50.0),
                                       (300.0, 400.0, "meeting", "assign", 7, 50.0)])
        row = self.conn.execute("SELECT * FROM manual_assignments WHERE id=?", (ids[0],)).fetchone()
        self.assertEqual((row["wp_key"], row["activity_id"], row["comment"]), ("K-7", 2, "hi there"))
        rules.add_manual_assignments(self.conn, [{"start": 1, "end": 2}], "ignore", None, default_track="foreground")
        self.assertEqual(self.conn.execute("SELECT track, wp_id FROM manual_assignments ORDER BY id DESC").fetchone()[:],
                         ("foreground", None))

    def test_validation(self):
        bad = ([{"start": 5, "end": 5}], [{"start": 6, "end": 5}], [{"start": float("nan"), "end": 5}],
               [{"start": 1, "end": float("inf")}], [{"start": True, "end": 5}], [{"start": "1", "end": 5}],
               [{"start": 1, "end": 2, "track": "both"}], ["x"], [{"end": 3}])
        for ranges in bad:
            with self.assertRaises(ValueError, msg=str(ranges)):
                rules.add_manual_assignments(self.conn, ranges, "ignore", None)
        with self.assertRaises(ValueError):
            rules.add_manual_assignments(self.conn, [{"start": 1, "end": 2}] * 1001, "ignore", None)
        with self.assertRaises(ValueError):
            rules.add_manual_assignments(self.conn, [{"start": 1, "end": 2}], "assign", None)
        with self.assertRaises(ValueError):
            rules.add_manual_assignments(self.conn, [{"start": 1, "end": 2}], "ignore", None, default_track="x")
        self.assertEqual(self.rows(), [])
        # an invalid range in the middle must not leave the earlier ones behind
        with self.assertRaises(ValueError):
            rules.add_manual_assignments(self.conn, [{"start": 1, "end": 2}, {"start": 3, "end": 3}], "ignore", None)
        self.assertEqual(self.rows(), [])

    def test_remove_splits_partial_overlaps_and_keeps_provenance(self):
        rules.add_manual_assignments(self.conn, [{"start": 100, "end": 400}], "assign", {"id": 7}, now=11.0)
        self.assertEqual(rules.remove_manual_assignments(self.conn, [{"start": 200, "end": 300}]), 1)
        self.assertEqual(self.rows(), [(100.0, 200.0, "any", "assign", 7, 11.0), (300.0, 400.0, "any", "assign", 7, 11.0)])
        self.assertEqual(rules.remove_manual_assignments(self.conn, [{"start": 50, "end": 150}]), 1)  # trims the head
        self.assertEqual(self.rows()[0][:2], (150.0, 200.0))
        self.assertEqual(rules.remove_manual_assignments(self.conn, [{"start": 350, "end": 500}]), 1)  # trims the tail
        self.assertEqual(self.rows()[1][:2], (300.0, 350.0))
        self.assertEqual(rules.remove_manual_assignments(self.conn, [{"start": 0, "end": 1000}]), 2)
        self.assertEqual(self.rows(), [])
        self.assertEqual(rules.remove_manual_assignments(self.conn, [{"start": 0, "end": 1000}]), 0)

    def test_remove_drops_remainders_that_are_not_positive_after_quantisation(self):
        rules.add_manual_assignments(self.conn, [{"start": 100, "end": 200}], "ignore", None, now=1.0)
        rules.remove_manual_assignments(self.conn, [{"start": 100.0004, "end": 199.9996}])
        self.assertEqual(self.rows(), [])  # 0.0004 s remainders vanish (they quantise to 0)
        rules.add_manual_assignments(self.conn, [{"start": 100, "end": 200}], "ignore", None, now=1.0)
        rules.remove_manual_assignments(self.conn, [{"start": 100.001, "end": 199.999}])
        self.assertEqual([(r[0], r[1]) for r in self.rows()], [(100.0, 100.001), (199.999, 200.0)])  # 1 ms stays
        rules.remove_manual_assignments(self.conn, [{"start": 100, "end": 200}])
        rules.add_manual_assignments(self.conn, [{"start": 100, "end": 200}], "ignore", None, now=1.0)
        rules.remove_manual_assignments(self.conn, [{"start": 100, "end": 200}])  # exact cover
        self.assertEqual(self.rows(), [])

    def test_remove_with_track_only_affects_that_track(self):
        rules.add_manual_assignments(self.conn, [{"start": 0, "end": 100, "track": "foreground"},
                                                 {"start": 0, "end": 100, "track": "meeting"},
                                                 {"start": 0, "end": 100, "track": "any"}], "ignore", None, now=1.0)
        self.assertEqual(rules.remove_manual_assignments(self.conn, [{"start": 0, "end": 100, "track": "foreground"}]), 2)
        self.assertEqual(sorted(r[2] for r in self.rows()), ["meeting", "meeting"])  # 'any' narrowed to meeting
        self.assertEqual(rules.remove_manual_assignments(self.conn, [{"start": 0, "end": 100, "track": "meeting"}]), 2)
        self.assertEqual(self.rows(), [])

    def test_remove_is_atomic_and_validates(self):
        rules.add_manual_assignments(self.conn, [{"start": 0, "end": 100}], "ignore", None, now=1.0)
        with self.assertRaises(ValueError):
            rules.remove_manual_assignments(self.conn, [{"start": 10, "end": 20}, {"start": 5, "end": 4}])
        self.assertEqual(len(self.rows()), 1)


# --------------------------------------------------------------------------- hygiene


class PermanenceTest(DBCase):
    """Resolution depends on what a rule says, never on when it was last touched (RES-01, RES-02, RES-03, RES-04, RES-08,
    RES-09). Every test advances the clock between writes: with a frozen clock all timestamps tie and mask the bugs."""

    PR = {"app": "chrome", "domain": "github.com", "url": op("prefix", "github.com/o/r/pull/482")}
    REPO = {"app": "chrome", "domain": "github.com", "url": op("prefix", "github.com/o/r")}
    PR_FACETS = {"app": "chrome", "track": "foreground", "domain": "github.com", "url": "https://github.com/o/r/pull/482"}
    CTX = {"app": "vscode", "project": "atlas"}
    DET = {"app": "vscode", "project": "atlas", "branch": "task/apex-17-x"}
    DET_FACETS = {"app": "vscode", "track": "foreground", "project": "atlas", "branch": "task/apex-17-x"}
    DAYS = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"]

    def key(self, facets, day="2026-12-03"):
        r = rules.find_rule(rules.load_rules(self.conn), facets, day)
        return r["wp"]["key"] if r else None

    def days(self, facets):
        return [self.key(facets, d) for d in self.DAYS]

    def up(self, clauses, wid, **kw):
        return rules.upsert_rule_for_clauses(self.conn, clauses=clauses, action="assign", wp=self.wp(wid),
                                             now=self.tick(), **kw)

    # -- RES-01: the winner of two equally ranked rules must not depend on edit order
    def test_a_longer_url_prefix_beats_a_shorter_one_whatever_the_creation_order_and_later_edits(self):
        for first_is_pr in (True, False):
            with self.subTest(first_is_pr=first_is_pr):
                self.conn.execute("DELETE FROM rules")
                a = self.make([self.PR], wid=1) if first_is_pr else None
                b = self.make([self.REPO], wid=2)
                a = a or self.make([self.PR], wid=1)
                self.assertEqual(self.key(self.PR_FACETS), "APEX-1")
                rules.update_rule(self.conn, a["id"], name="renamed", now=self.tick())
                self.assertEqual(self.key(self.PR_FACETS), "APEX-1")
                rules.update_rule(self.conn, b["id"], name="renamed", now=self.tick())
                self.assertEqual(self.key(self.PR_FACETS), "APEX-1")
                rules.update_rule(self.conn, b["id"], enabled=False, now=self.tick())
                rules.update_rule(self.conn, b["id"], enabled=True, comment="note", now=self.tick())
                self.assertEqual(self.key(self.PR_FACETS), "APEX-1")
                # the repo rule still wins for the pages the PR rule does not cover
                other = dict(self.PR_FACETS, url="https://github.com/o/r/issues/3")
                self.assertEqual(self.key(other), "APEX-2")

    def test_rules_with_identical_clauses_keep_their_winner_when_the_older_one_is_renamed(self):
        a = self.make([self.CTX], wid=1)
        self.make([self.CTX], wid=2)
        f = dict(self.CTX, track="foreground")
        self.assertEqual(self.key(f), "APEX-2")  # the newer rule wins an exact tie
        rules.update_rule(self.conn, a["id"], name="renamed", now=self.tick())
        self.assertEqual(self.key(f), "APEX-2")
        rules.update_rule(self.conn, a["id"], enabled=False, now=self.tick())
        rules.update_rule(self.conn, a["id"], enabled=True, now=self.tick())
        self.assertEqual(self.key(f), "APEX-2")

    def test_an_unrelated_assignment_that_appends_to_a_rule_does_not_move_other_time(self):
        self.up([self.REPO], 2)             # repo -> B (rule 1)
        self.up([self.PR], 1)               # PR page -> A (rule 2)
        self.assertEqual(self.key(self.PR_FACETS), "APEX-1")
        res = self.up([{"app": "vscode", "project": "zzz"}], 2)  # unrelated, appended to the repo rule
        self.assertEqual(res["appended_rule_id"], 1)
        self.assertEqual(self.key(self.PR_FACETS), "APEX-1")

    def test_the_impact_preview_agrees_with_the_committed_outcome_in_a_tie(self):
        from kiply import resolver
        ds, _ = timeutil_day("2026-12-03")
        self.conn.execute(
            "INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets) VALUES('2026-12-03',?,?,'active',"
            "'vscode','x','vscode|project=atlas',?)", (ds + 3600, ds + 7200, json.dumps({"app": "vscode", "project": "atlas"})))
        self.conn.commit()
        cfg = config.deep_merge(config.DEFAULTS, {})
        first = self.make([self.CTX], wid=1)
        # a NEW identical rule wins the tie once saved: the preview says so
        new = rules.rule_preview(self.conn, cfg, {"action": "assign", "wp": self.wp(2), "clauses": [self.CTX]},
                                 "2026-12-03", "2026-12-03")
        self.assertEqual(new["seconds"], 3600)
        second = self.make([self.CTX], wid=2)
        self.assertEqual(self.key(dict(self.CTX, track="foreground")), "APEX-2")
        # an edit of the OLDER rule keeps its age: it still loses the tie, and the preview must not claim the time
        edit = rules.rule_preview(self.conn, cfg, {"id": first["id"], "name": "renamed"}, "2026-12-03", "2026-12-03")
        self.assertEqual(edit["seconds"], 0)
        rules.update_rule(self.conn, first["id"], name="renamed", now=self.tick())
        self.assertEqual(self.key(dict(self.CTX, track="foreground")), "APEX-2")
        self.assertIsNotNone(second)

    # -- RES-02: a split edit must not touch the days before from_day
    def test_update_rule_with_from_day_leaves_every_earlier_day_untouched(self):
        r1 = self.make([self.CTX], wid=1, name="atlas -> A (all history)")
        self.make([self.CTX], wid=2, applies_from="2026-12-01", name="atlas -> B from Tue")
        f = dict(self.CTX, track="foreground")
        before = self.days(f)
        self.assertEqual(before, ["APEX-1", "APEX-2", "APEX-2", "APEX-2"])
        rules.update_rule(self.conn, r1["id"], from_day="2026-12-03", wp=self.wp(2), now=self.tick())
        after = self.days(f)
        self.assertEqual(after[:3], before[:3])
        self.assertEqual(after[3], "APEX-2")

    def test_an_upsert_that_closes_or_splits_rules_leaves_earlier_days_untouched(self):
        f = dict(self.CTX, track="foreground")
        self.make([self.CTX, {"app": "vscode", "project": "other"}], wid=1)  # all history; keeps another clause
        self.make([self.CTX], wid=2, applies_from="2026-12-01", applies_until="2026-12-02")
        before = self.days(f)
        self.assertEqual(before[:3], ["APEX-1", "APEX-2", "APEX-2"])
        self.up([self.CTX], 3, applies_from="2026-12-03")
        self.assertEqual(self.days(f)[:3], before[:3])
        self.assertEqual(self.days(f)[3], "APEX-3")
        # closing a rule (it has no other clause) must not reorder it either
        self.conn.execute("DELETE FROM rules")
        self.make([self.CTX], wid=1)
        self.make([self.CTX], wid=2, applies_from="2026-12-01", applies_until="2026-12-02")
        before = self.days(f)
        self.up([self.CTX], 3, applies_from="2026-12-04")
        self.assertEqual(self.days(f), before)

    # -- RES-03: an assignment must take effect even when a more specific rule outranks the holder
    def test_reassigning_a_detail_clause_to_the_context_target_is_not_a_noop_while_another_rule_wins(self):
        self.up([self.CTX], 1)
        self.up([self.DET], 2)
        self.assertEqual(self.key(self.DET_FACETS), "APEX-2")
        res = self.up([self.DET], 1)
        self.assertFalse(res["noop"])
        self.assertEqual(self.key(self.DET_FACETS), "APEX-1")
        # the context keeps its target, and undo brings the exception back
        self.assertEqual(self.key(dict(self.CTX, track="foreground", branch="main")), "APEX-1")
        rules.undo(self.conn, res["created_rule_ids"], [], res["replaced"], now=self.tick())
        self.assertEqual(self.key(self.DET_FACETS), "APEX-2")

    def test_noop_is_refused_when_a_broader_exception_outranks_the_holder(self):
        broad = {"app": "vscode"}
        mid = {"app": "vscode", "project": "atlas"}
        narrow = {"app": "vscode", "project": "atlas", "branch": "task/apex-17-x"}
        self.up([broad], 1)
        self.up([mid], 2)
        self.assertEqual(self.key(self.DET_FACETS), "APEX-2")
        res = self.up([narrow], 1)
        self.assertFalse(res["noop"])
        self.assertEqual(self.key(self.DET_FACETS), "APEX-1")

    def test_noop_is_refused_when_a_differing_rule_starts_later_inside_the_window(self):
        self.up([self.CTX], 1, applies_from="2026-12-01")
        self.up([self.DET], 2, applies_from="2026-12-10")
        res = self.up([self.DET], 1, applies_from="2026-12-05")
        self.assertFalse(res["noop"])
        self.assertEqual(self.key(self.DET_FACETS, "2026-12-12"), "APEX-1")

    def test_a_broad_assignment_still_leaves_a_more_specific_exception_alone(self):
        self.up([self.CTX], 1)
        self.up([self.DET], 2)
        res = self.up([self.CTX], 1)
        self.assertTrue(res["noop"])  # already assigned; the exception is more specific on purpose
        self.assertEqual(self.key(self.DET_FACETS), "APEX-2")

    # -- RES-04: undo of an earlier assignment must not remove a later one
    def test_undoing_the_first_of_two_assignments_keeps_the_second(self):
        r1 = self.up([self.CTX], 1)
        r2 = self.up([{"app": "vscode", "project": "harbor"}], 1)
        self.assertEqual(r2["appended_rule_id"], r1["rule"]["id"])
        out = rules.undo(self.conn, r1["created_rule_ids"], [], r1["replaced"], now=self.tick())
        self.assertEqual(out["skipped"], [])
        left = rules.load_rules(self.conn)
        self.assertEqual([r["clauses"] for r in left], [[{"app": "vscode", "project": "harbor"}]])
        self.assertEqual(self.key({"app": "vscode", "project": "harbor", "track": "foreground"}), "APEX-1")
        self.assertIsNone(self.key(dict(self.CTX, track="foreground")))
        # now the second toast: its record is stale (the rule was rewritten) and says so instead of clobbering
        out = rules.undo(self.conn, r2["created_rule_ids"], [], r2["replaced"], now=self.tick())
        self.assertEqual(out["skipped"], [r1["rule"]["id"]])

    def test_undoing_in_reverse_order_still_removes_everything(self):
        r1 = self.up([self.CTX], 1)
        r2 = self.up([{"app": "vscode", "project": "harbor"}], 1)
        rules.undo(self.conn, r2["created_rule_ids"], [], r2["replaced"], now=self.tick())
        out = rules.undo(self.conn, r1["created_rule_ids"], [], r1["replaced"], now=self.tick())
        self.assertEqual(out["deleted_rules"], 1)
        self.assertEqual(rules.load_rules(self.conn), [])

    # -- RES-08: an appended clause must not inherit a priority the user set on another clause
    def test_appending_never_raises_the_priority_of_the_new_clause(self):
        self.make([self.CTX], wid=1, priority=10)
        self.make([dict(self.CTX, branch="x")], wid=2)
        f = {"app": "vscode", "track": "foreground", "project": "atlas", "branch": "x"}
        self.assertEqual(self.key(f), "APEX-1")  # priority 10 beats the detail rule by design
        self.conn.execute("DELETE FROM rules")
        self.make([{"app": "vscode", "project": "atlas"}], wid=1, priority=10)
        self.make([{"app": "vscode", "project": "harbor", "branch": "x"}], wid=2)
        f = {"app": "vscode", "track": "foreground", "project": "harbor", "branch": "x"}
        self.assertEqual(self.key(f), "APEX-2")
        res = self.up([{"app": "vscode", "project": "harbor"}], 1)
        self.assertIsNone(res["appended_rule_id"])
        self.assertEqual(len(res["created_rule_ids"]), 1)
        self.assertEqual(rules.get_rule(self.conn, res["created_rule_ids"][0])["priority"], 0)
        self.assertEqual(self.key(f), "APEX-2")  # detail still beats its context

    def test_a_negative_priority_rule_is_never_an_append_target(self):
        self.make([{"app": "vscode", "project": "atlas"}], wid=1, priority=-5)
        self.make([{"app": "vscode"}], wid=3)
        res = self.up([{"app": "vscode", "project": "harbor"}], 1)
        self.assertIsNone(res["appended_rule_id"])
        self.assertEqual(self.key({"app": "vscode", "track": "foreground", "project": "harbor"}), "APEX-1")

    def test_a_priority_zero_rule_is_still_used_when_a_newer_one_has_a_priority(self):
        zero = self.make([self.CTX], wid=1)
        self.make([{"app": "vscode", "project": "harbor"}], wid=1, priority=3)
        res = self.up([{"app": "vscode", "project": "web"}], 1)
        self.assertEqual(res["appended_rule_id"], zero["id"])

    # -- equal-specificity ties: the newest assignment wins, also when it would be appended to an older rule
    def test_an_appended_clause_does_not_lose_an_exact_tie_to_a_newer_rule(self):
        self.up([{"app": "vscode", "project": "alpha"}], 1)   # rule 1 -> A: the append target
        self.up([{"app": "vscode", "cwd": "atlas"}], 2)       # rule 2 -> B, newer
        # same rank, conditions, weight and value length as rule 2's clause: an exact tie that overlaps
        res = self.up([{"app": "vscode", "project": "atlas"}], 1)
        self.assertIsNone(res["appended_rule_id"])             # appending would give it rule 1's (older) age
        f = {"app": "vscode", "track": "foreground", "project": "atlas", "cwd": "atlas"}
        self.assertEqual(self.key(f), "APEX-1")                # what the user just assigned wins
        # a clause that cannot overlap the newer rule is still appended
        res = self.up([{"app": "vscode", "project": "beta"}], 1)
        self.assertIsNotNone(res["appended_rule_id"])

    # -- RES-09: every rule the app can build is editable and previewable
    def test_a_rule_grown_to_fifty_clauses_can_be_edited_previewed_and_restored(self):
        cfg = config.deep_merge(config.DEFAULTS, {})
        first = self.up([{"app": "other", "wm_class": "c%d" % i} for i in range(20)], 1)
        self.up([{"app": "other", "wm_class": "d%d" % i} for i in range(5)], 1)
        rule = rules.get_rule(self.conn, first["rule"]["id"])
        self.assertEqual(len(rule["clauses"]), 25)
        rules.rule_preview(self.conn, cfg, {"id": rule["id"], "clauses": rule["clauses"]}, "2026-12-01", "2026-12-02")
        out = rules.update_rule(self.conn, rule["id"], wp=self.wp(2), clauses=rule["clauses"], from_day=None,
                                now=self.tick())
        self.assertEqual(len(out["clauses"]), 25)
        gone = rules.get_rule(self.conn, rule["id"])
        rules.delete_rule(self.conn, rule["id"])
        again = rules.create_rule(self.conn, action="assign", wp=gone["wp"], clauses=gone["clauses"], now=self.tick())
        self.assertEqual(len(again["clauses"]), 25)
        validate_clauses([{"app": "vscode"}] * rules.MAX_CLAUSES_APPENDED)
        with self.assertRaises(ValueError):
            validate_clauses([{"app": "vscode"}] * (rules.MAX_CLAUSES_APPENDED + 1))
        with self.assertRaises(ValueError):
            rules.create_rule(self.conn, action="assign", wp=self.wp(1),
                              clauses=[{"app": "other", "wm_class": "z%d" % i} for i in range(51)], now=self.tick())

    def test_one_assign_call_is_still_limited_to_twenty_clauses(self):
        with self.assertRaises(ValueError):
            self.up([{"app": "other", "wm_class": "c%d" % i} for i in range(21)], 1)
        self.up([{"app": "other", "wm_class": "c%d" % i} for i in range(20)], 1)

    # -- RES-05: the cap on server-computed ranges
    def test_too_many_separate_ranges_is_refused_with_a_specific_message_and_nothing_is_written(self):
        ranges = [{"start": 10.0 * i, "end": 10.0 * i + 5} for i in range(1001)]
        with self.assertRaises(ValueError) as cm:
            rules.add_manual_assignments(self.conn, ranges, "assign", self.wp(1), now=1.0)
        self.assertIn("1001", str(cm.exception))
        self.assertIn("narrow", str(cm.exception))
        self.assertNotIn("ranges must be a list", str(cm.exception))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM manual_assignments").fetchone()[0], 0)

    def test_server_computed_ranges_can_go_beyond_the_client_cap_and_be_undone_in_full(self):
        ranges = [{"start": 10.0 * i, "end": 10.0 * i + 5} for i in range(1500)]
        ids = rules.add_manual_assignments(self.conn, ranges, "assign", self.wp(1), now=1.0,
                                           max_ranges=rules.MAX_SERVER_RANGES)
        self.assertEqual(len(ids), 1500)
        out = rules.undo(self.conn, [], ids, [], now=2.0)
        self.assertEqual(out["deleted_manual"], 1500)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM manual_assignments").fetchone()[0], 0)


ATLAS = "/home/u/projects/atlas"
BRANCH = "task/apex-17-export"
SHA_A, SHA_B = "a" * 40, "b" * 40


class SuggestRuleTest(DBCase):
    """Action ``suggest``: validated like assign (it names a work package), stored and edited like any rule."""

    def test_a_suggest_rule_needs_a_work_package(self):
        with self.assertRaisesRegex(ValueError, "action 'suggest' needs a work package"):
            rules.create_rule(self.conn, action="suggest", clauses=[{"app": "vscode"}], now=1.0)
        r = self.make([{"app": "vscode", "project": "atlas"}], 4217, action="suggest", wp=self.wp(4217, "APEX-17"))
        self.assertEqual((r["action"], r["wp"]["id"], r["wp"]["key"]), ("suggest", 4217, "APEX-17"))
        self.assertEqual(rules.get_rule(self.conn, r["id"])["action"], "suggest")
        i = self.make([{"app": "chrome"}], action="ignore")
        with self.assertRaisesRegex(ValueError, "needs a work package"):
            rules.update_rule(self.conn, i["id"], action="suggest", from_day=None, now=self.tick())
        moved = rules.update_rule(self.conn, i["id"], action="suggest", wp=self.wp(4217), from_day=None, now=self.tick())
        self.assertEqual((moved["action"], moved["wp"]["id"]), ("suggest", 4217))

    def test_manual_and_upserted_assignments_stay_assign_or_ignore(self):
        with self.assertRaises(ValueError):
            rules.upsert_rule_for_clauses(self.conn, clauses=[{"app": "vscode"}], action="suggest", wp=self.wp(1), now=1.0)


class BranchRuleTest(DBCase):
    """``until_branch``: a rule limited to a branch of a repository that ends when the branch is merged or deleted."""

    def link(self, **kw):
        kw.setdefault("applies_from", "2026-11-30")
        return self.make([rules.branch_clause(ATLAS, BRANCH)], 4217, until_branch={"repo_path": ATLAS, "branch": BRANCH},
                         origin="branch", **kw)

    def test_until_branch_is_validated_and_stored_with_empty_bookkeeping(self):
        r = self.link()
        self.assertEqual(r["clauses"], [{"repo_path": ATLAS, "branch": BRANCH}])  # no app: any editor, IDE or terminal
        self.assertEqual(r["origin"], "branch")
        self.assertEqual(r["until_branch"], {"repo_path": ATLAS, "branch": BRANCH, "base_tip": None, "base_merged": None,
                                             "ended_at": None, "end_reason": None})
        self.assertEqual(rules.get_rule(self.conn, r["id"])["until_branch"], r["until_branch"])
        for bad in ({"repo_path": "projects/atlas", "branch": BRANCH}, {"repo_path": ATLAS + "/../x", "branch": BRANCH},
                    {"repo_path": ATLAS, "branch": "main"}, {"repo_path": ATLAS, "branch": "Master"},
                    {"repo_path": ATLAS, "branch": "develop"}, {"repo_path": ATLAS, "branch": "dev"},
                    {"repo_path": ATLAS, "branch": "-x"}, {"repo_path": ATLAS, "branch": "a..b"},
                    {"repo_path": ATLAS, "branch": "a b"}, {"repo_path": ATLAS, "branch": "x@{1}"},
                    {"repo_path": ATLAS, "branch": "x", "extra": 1}, {"repo_path": ATLAS, "branch": "x", "base_tip": "nope"},
                    {"repo_path": ATLAS, "branch": "x", "end_reason": "lost"}, [ATLAS, BRANCH], "x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rules.create_rule(self.conn, action="assign", wp=self.wp(1), clauses=[{"app": "vscode"}], until_branch=bad,
                                  now=self.tick())
        self.assertIn("default branch", str(self._error({"repo_path": ATLAS, "branch": "main"})))
        self.assertTrue(rules.branch_linkable(ATLAS, BRANCH))
        self.assertFalse(rules.branch_linkable(ATLAS, "main"))
        self.assertFalse(rules.branch_linkable("relative", BRANCH))

    def _error(self, value):
        try:
            rules.normalize_until_branch(value)
        except ValueError as exc:
            return exc
        return None

    def test_a_clause_without_app_matches_that_branch_in_any_app_and_beats_a_context_rule(self):
        link = self.link()
        ctx = self.make([{"app": "vscode", "project": "atlas"}], 4218)
        rs = rules.list_rules(self.conn)
        editor = {"app": "vscode", "project": "atlas", "repo_path": ATLAS, "branch": BRANCH}
        terminal = {"app": "terminal", "cwd": ATLAS, "repo_path": ATLAS, "branch": BRANCH}
        self.assertEqual(RuleSet(rs).find(editor, "2026-12-03")["id"], link["id"])
        self.assertEqual(RuleSet(rs).find(terminal, "2026-12-03")["id"], link["id"])
        self.assertEqual(RuleSet(rs).find(dict(editor, branch="task/apex-18"), "2026-12-03")["id"], ctx["id"])
        self.assertIsNone(RuleSet(rs).find(dict(terminal, repo_path="/home/u/projects/harbor"), "2026-12-03"))
        self.assertIsNone(RuleSet(rs).find(terminal, "2026-11-29"), "before applies_from")
        # a stronger rule in the app's own bucket still wins over the generic one
        file_rule = self.make([{"app": "vscode", "project": "atlas", "file": op("prefix", "src/")}], 4218)
        self.assertEqual(RuleSet(rules.list_rules(self.conn)).find(dict(editor, file="src/a.py"), "2026-12-03")["id"],
                         file_rule["id"])

    def test_end_branch_rule_closes_it_on_the_day_and_keeps_the_days_before(self):
        r = self.link()
        self.assertEqual([x["id"] for x in rules.branch_rules(self.conn, "2026-12-03")], [r["id"]])
        ts = time.mktime((2026, 12, 3, 15, 0, 0, 0, 0, -1))
        self.assertTrue(rules.end_branch_rule(self.conn, r["id"], reason="merged", ts=ts, now=self.tick()))
        got = rules.get_rule(self.conn, r["id"])
        self.assertEqual((got["applies_from"], got["applies_until"]), ("2026-11-30", "2026-12-03"))
        self.assertEqual((got["until_branch"]["ended_at"], got["until_branch"]["end_reason"]), (ts, "merged"))
        self.assertEqual(got["clauses"], r["clauses"])  # still the same rule: what it assigned before stays
        self.assertFalse(rules.end_branch_rule(self.conn, r["id"], reason="deleted", ts=ts + 86400))  # once
        self.assertEqual(rules.branch_rules(self.conn, "2026-12-03"), [])
        rs = rules.list_rules(self.conn)
        facets = {"app": "vscode", "repo_path": ATLAS, "branch": BRANCH}
        self.assertEqual(RuleSet(rs).find(facets, "2026-12-03")["id"], r["id"])
        self.assertIsNone(RuleSet(rs).find(facets, "2026-12-04"))
        # ended before it started (a branch deleted the day it was linked for a later start): it covers its first day only
        early = self.link(applies_from="2026-12-10")
        self.assertTrue(rules.end_branch_rule(self.conn, early["id"], reason="deleted", ts=ts))
        self.assertEqual(rules.get_rule(self.conn, early["id"])["applies_until"], "2026-12-10")
        plain = self.make([{"app": "vscode"}])
        self.assertFalse(rules.end_branch_rule(self.conn, plain["id"], reason="merged", ts=ts))
        self.assertIsNone(rules.get_rule(self.conn, plain["id"])["applies_until"])
        with self.assertRaises(ValueError):
            rules.end_branch_rule(self.conn, r["id"], reason="lost", ts=ts)

    def test_the_baseline_is_written_once_and_does_not_touch_updated_at(self):
        r = self.link()
        rules.set_branch_baseline(self.conn, r["id"], SHA_A, True)
        got = rules.get_rule(self.conn, r["id"])
        self.assertEqual((got["until_branch"]["base_tip"], got["until_branch"]["base_merged"]), (SHA_A, True))
        self.assertEqual(got["updated_at"], r["updated_at"])  # an Undo record made before still matches
        rules.set_branch_baseline(self.conn, r["id"], SHA_B, False)
        self.assertEqual(rules.get_rule(self.conn, r["id"])["until_branch"]["base_tip"], SHA_A)
        plain = self.make([{"app": "vscode"}])
        rules.set_branch_baseline(self.conn, plain["id"], SHA_A, True)  # nothing to do
        self.assertIsNone(rules.get_rule(self.conn, plain["id"])["until_branch"])

    def test_a_disabled_or_ended_link_is_not_watched(self):
        r = self.link()
        rules.update_rule(self.conn, r["id"], enabled=False, now=self.tick())
        self.assertEqual(rules.branch_rules(self.conn, "2026-12-03"), [])
        old = self.link(applies_until="2026-12-01")
        self.assertEqual(rules.branch_rules(self.conn, "2026-12-03"), [])
        self.assertEqual([x["id"] for x in rules.branch_rules(self.conn, "2026-12-01")], [old["id"]])


def timeutil_day(day):
    from kiply import timeutil
    return timeutil.day_bounds(day)


class SqlHygieneTest(unittest.TestCase):
    def test_no_interpolated_sql_in_execute_calls(self):
        root = Path(__file__).resolve().parents[1] / "kiply"
        for name in ("rules.py", "resolver.py"):
            tree = ast.parse((root / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (
                        "execute", "executemany"):
                    if node.args:
                        for sub in ast.walk(node.args[0]):
                            self.assertNotIsInstance(sub, ast.JoinedStr, "%s:%d f-string in execute()" % (name, node.lineno))
                            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "format":
                                self.fail("%s:%d .format() in execute()" % (name, node.lineno))
                            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Mod):
                                self.fail("%s:%d %% formatting in execute()" % (name, node.lineno))


if __name__ == "__main__":
    unittest.main()
