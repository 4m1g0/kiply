"""Work-package reference hints (SPEC 10.3)."""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply import enrich  # noqa: E402
from kiply.enrich import hints as H  # noqa: E402
from kiply.model import Hint  # noqa: E402

from test_enrich_common import EnrichCase, make_cfg  # noqa: E402

KNOWN = ["APEX", "DP", "HB", "MOB", "TOL", "ARC", "SU", "PD", "OPX", "CUX"]


def pairs(hs):
    return [(h.kind, h.value) for h in hs]


class ExtractHintsTests(EnrichCase):
    def setUp(self):
        super().setUp()
        enrich.set_known_project_identifiers(KNOWN)

    def test_branch_and_commit_corpus_with_known_identifiers(self):
        cases = [
            ("task/apex-17-add-csv-export-to-reports", "branch", [("key", "APEX-17")]),
            ("feature/apex-11-something", "branch", [("key", "APEX-11")]),
            ("task/dp-2-route-planner", "branch", [("key", "DP-2")]),
            ("task/apex_17_underscored", "branch", [("key", "APEX-17")]),
            ("[APEX-17] Add CSV export to reports", "commit", [("key", "APEX-17")]),
            ("fix(x): OP#4217 and HB-22 done", "commit", [("id", "4217"), ("key", "HB-22")]),
            ("https://openproject.acme.example/projects/apex/work_packages/4217/activity", "url", [("id", "4217")]),
            ("https://openproject.acme.example/work_packages/APEX-17", "url", [("key", "APEX-17")]),
            ("https://openproject.acme.example/work_packages/apex-17", "url", [("key", "APEX-17")]),
            ("bump sha-256 and utf-8, revert-1, copy-46", "branch", []),
            ("feat/nested-export-config-lists", "branch", []),
            ("171-export-uses-the-wrong-date-format", "branch", []),
            ("Task/apex 16 improve login error messages", "pr", [("key", "APEX-16")]),
        ]
        for text, source, expected in cases:
            self.assertEqual(pairs(enrich.extract_hints(text, source=source)), expected, text)

    def test_unknown_projects_are_not_hints_when_known_set_is_registered(self):
        self.assertEqual(enrich.extract_hints("ADOPT-177 COPY-46 UTF-8", source="title"), [])
        self.assertEqual(enrich.extract_hints("adopt-177", source="branch"), [])

    def test_case_rules(self):
        self.assertEqual(pairs(enrich.extract_hints("apex-17", source="title")), [])  # lower-case only in branches
        self.assertEqual(pairs(enrich.extract_hints("APEX-17", source="branch")), [("key", "APEX-17")])
        self.assertEqual(pairs(enrich.extract_hints("Apex-17", source="branch")), [("key", "APEX-17")])
        self.assertEqual(pairs(enrich.extract_hints("op#5", source="title")), [])  # OP# is upper-case

    def test_boundaries(self):
        for text in ("XAPEX-17", "APEX-17x", "APEX-17a", "aAPEX-17", "APEX17", "APEX-"):
            self.assertEqual(enrich.extract_hints(text, source="title"), [], text)
        self.assertEqual(pairs(enrich.extract_hints("see (APEX-17).", source="title")), [("key", "APEX-17")])
        self.assertEqual(pairs(enrich.extract_hints("APEX-017", source="title")), [("key", "APEX-17")])

    def test_order_preserved_and_deduplicated_across_texts(self):
        out = enrich.extract_hints("DP-2 then APEX-17", "again APEX-17 and OP#9 and DP-2", source="title")
        self.assertEqual(pairs(out), [("key", "DP-2"), ("key", "APEX-17"), ("id", "9")])
        self.assertEqual(out[0], Hint(kind="key", value="DP-2", source="title"))

    def test_sources_and_garbage(self):
        self.assertEqual(enrich.extract_hints("OP#5", source="nonsense")[0].source, "title")
        self.assertEqual(enrich.extract_hints("OP#5", source="url")[0].source, "url")
        self.assertEqual(enrich.extract_hints(None, 5, [], b"OP#5", "", source="title"), [])
        self.assertEqual(pairs(enrich.extract_hints(None, "OP#5", source="title")), [("id", "5")])
        self.assertEqual(enrich.extract_hints(source="title"), [])

    def test_bounded_work_and_output(self):
        text = " ".join(f"OP#{i}" for i in range(500))
        self.assertLessEqual(len(enrich.extract_hints(text, source="title")), 12)
        started = time.perf_counter()
        enrich.extract_hints("APEX-1 " * 100000, "a" * 1_000_000, source="branch")
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_spaces_only_for_pr_titles(self):
        self.assertEqual(pairs(enrich.extract_hints("apex 17", source="pr")), [("key", "APEX-17")])
        self.assertEqual(enrich.extract_hints("apex 17", source="branch"), [])


class FallbackModeTests(EnrichCase):
    def test_exclusion_list_without_known_identifiers(self):
        for text in ("UTF-8", "CVE-2024", "ISO-8859", "SHA-256", "PEP-8", "RFC-2616", "AES-128", "COPY-46"):
            self.assertEqual(enrich.extract_hints(text, source="title"), [], text)
        self.assertEqual(pairs(enrich.extract_hints("see APEX-17 and DP-2", source="title")), [("key", "APEX-17"), ("key", "DP-2")])
        self.assertEqual(enrich.extract_hints("CVE-2024-1234 UTF-8", source="branch"), [])

    def test_set_known_validates_and_resets(self):
        enrich.set_known_project_identifiers(["apex", "x", "TOOLONGIDENTIFIER", None, 5, "A-B", " dp "])
        self.assertEqual(H.known_project_identifiers(), frozenset({"APEX", "DP"}))
        enrich.set_known_project_identifiers(iter(["PD"]))
        self.assertEqual(H.known_project_identifiers(), frozenset({"PD"}))
        enrich.set_known_project_identifiers(None)
        self.assertEqual(H.known_project_identifiers(), frozenset())
        enrich.set_known_project_identifiers(5)  # not iterable: ignored, never raises
        self.assertEqual(H.known_project_identifiers(), frozenset())

    def test_config_extras(self):
        cfg = make_cfg()
        cfg["tracking"]["hint_exclude_prefixes"] = ["wip", "xyz"]
        self.assertEqual(enrich.extract_hints("XYZ-4", source="title", cfg=cfg), [])
        self.assertEqual(pairs(enrich.extract_hints("XYZ-4", source="title")), [("key", "XYZ-4")])
        cfg2 = make_cfg()
        cfg2["openproject"]["project_identifiers"] = ["abc"]
        self.assertEqual(pairs(enrich.extract_hints("ABC-1 XYZ-4", source="title", cfg=cfg2)), [("key", "ABC-1")])


class FacetHintsTests(EnrichCase):
    def test_hints_for_facets_use_the_right_sources(self):
        enrich.set_known_project_identifiers(KNOWN)
        facets = {"app": "vscode", "branch": "task/apex-17-x", "title": "DP-2.md - atlas - Visual Studio Code", "file": "DP-2.md",
                  "url": "https://openproject.acme.example/work_packages/4217", "pid": 5, "wp_hints": []}
        out = H.hints_for_facets(facets)
        self.assertEqual(out, [
            {"kind": "id", "value": "4217", "source": "url"},
            {"kind": "key", "value": "APEX-17", "source": "branch"},
            {"kind": "key", "value": "DP-2", "source": "file"},
        ])

    def test_chrome_openproject_tab_gets_the_id_hint(self):
        a = self.classify("google-chrome", "x", tab=self.tab("https://openproject.acme.example/projects/apex/work_packages/4217/activity", "WP"))
        self.assertEqual(a.facets["wp_hints"], [{"kind": "id", "value": "4217", "source": "url"}])

    def test_terminal_branch_hint(self):
        import os

        repo = self.make_repo("projects/atlas", "ref: refs/heads/task/apex-17-export\n")
        enrich.set_known_project_identifiers(["APEX"])
        a = self.classify("org.gnome.Ptyxis", f"me@{os.uname().nodename.split('.')[0]}:{repo}")
        self.assertIn({"kind": "key", "value": "APEX-17", "source": "branch"}, a.facets["wp_hints"])


if __name__ == "__main__":
    unittest.main()
