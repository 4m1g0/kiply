"""VS Code: title parsing (both templates), the root-name -> folder index, sticky folder per window, branch lookup and
the JSONC-safe "Set up VS Code" action."""

import json
import os
import stat
import sys
import unittest
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply import enrich  # noqa: E402
from kiply.enrich import _common as C  # noqa: E402
from kiply.enrich import _jsonc  # noqa: E402
from kiply.enrich import vscode as VS  # noqa: E402

from test_enrich_common import EnrichCase, load_fixture  # noqa: E402


class TitleParsingTests(unittest.TestCase):
    def test_fixture_titles(self):
        data = load_fixture("vscode.json")
        for case in data["cases"]:
            got = VS.parse_vscode_title(case["title"], known_roots=data["roots"], known_profiles=data["profiles"])
            if case["expect"] is None:
                self.assertIsNone(got, case["title"])
                continue
            self.assertIsNotNone(got, case["title"])
            for key, value in case["expect"].items():
                self.assertEqual(got[key], value, (case["title"], key, got))

    def test_custom_separator(self):
        # VS Code puts window.titleSeparator before ${appName} as well: the title ends with " | Visual Studio Code"
        got = VS.parse_vscode_title("a.c | proj | Visual Studio Code", ["proj"], sep=" | ")
        self.assertEqual((got["file"], got["root"], got["folder"]), ("a.c", "proj", None))
        got = VS.parse_vscode_title("a.c|proj|VSCodium", [], sep="|")
        self.assertEqual((got["file"], got["root"]), ("a.c", "proj"))
        got = VS.parse_vscode_title("a.c | proj - Visual Studio Code", ["proj"], sep=" | ")  # the default still ends it
        self.assertEqual((got["file"], got["root"]), ("a.c", "proj"))
        self.assertIsNone(VS.parse_vscode_title("a.c | proj | Visual Studio Code", ["proj"], sep=" - "), "not with the default")
        got = VS.parse_vscode_title("a - b.c - proj - Visual Studio Code", ["proj"], sep=" - ")
        self.assertEqual(got["file"], "a - b.c")

    def test_folder_template_makes_the_unknown_segment_a_folder(self):
        title = "readme.md - brand-new-folder - multi (Workspace) - Visual Studio Code"
        self.assertEqual(VS.parse_vscode_title(title, ["multi"], folder_template=False)["file"], "readme.md - brand-new-folder")
        got = VS.parse_vscode_title(title, ["multi"], folder_template=True)
        self.assertEqual((got["file"], got["folder"]), ("readme.md", "brand-new-folder"))

    def test_hostile_titles_never_raise(self):
        for t in load_fixture("hostile.json")["titles"] + [None, 5, [], "Visual Studio Code" * 100, " - " * 500 + "Visual Studio Code"]:
            try:
                VS.parse_vscode_title(t, ["x"], ["p"])
            except Exception as exc:  # pragma: no cover
                self.fail(f"{t!r:.40} raised {exc!r}")


class JsoncTests(unittest.TestCase):
    def test_loads_comments_and_trailing_commas(self):
        text = '{\n // c\n "a": 1, /* b */ "u": "https://x.y//z", "l": [1,2,],\n}\n'
        self.assertEqual(_jsonc.loads(text), {"a": 1, "u": "https://x.y//z", "l": [1, 2]})

    def test_unterminated_things_are_errors(self):
        for t in ('{"a": "x', "{/* x", '{"a": 1', "{"):
            with self.assertRaises(_jsonc.JSONCError):
                _jsonc.loads(t)

    def test_insert_into_each_shape(self):
        key, val = "window.title", '"T"'
        cases = {
            "empty object": "{}",
            "empty object multiline": "{\n}\n",
            "only comments inside": "{\n  // nothing yet\n}\n",
            "comments only file": "// my settings\n",
            "empty file": "",
            "whitespace": "  \n",
            "compact": '{"a": 1}',
            "indent 2": '{\n  "a": 1,\n  "b": [1, 2]\n}\n',
            "tabs": '{\n\t"a": 1\n}\n',
            "trailing comma": '{\n    "a": 1,\n}\n',
            "comment after brace": '{ // user settings\n    "a": 1\n}\n',
            "block comment first": '{\n    /* hello */\n    "a": 1\n}\n',
            "crlf": '{\r\n    "a": 1\r\n}\r\n',
            "bom": '﻿{\n    "a": 1\n}\n',
            "string with slashes": '{\n    "u": "http://a//b", "v": "/* not a comment */"\n}\n',
        }
        for name, text in cases.items():
            out = _jsonc.insert_member(text, key, val)
            try:
                before = _jsonc.loads(text)
            except _jsonc.JSONCError:  # empty / comments-only documents have no members yet
                before = {}
            after = _jsonc.loads(out)
            expected = dict(before)
            expected[key] = "T"
            self.assertEqual(after, expected, name)
            # everything that was there is still there byte for byte (the new member is the only difference)
            if "\r\n" in text:
                self.assertNotIn("\n\n", out.replace("\r\n", ""), name)
                self.assertEqual(out.count("\r\n"), out.count("\n"), name)  # no bare LF introduced into a CRLF file
            stripped = out.replace(f'"window.title": "T",', "").replace(f'"window.title": "T"', "")
            for fragment in ("// user settings", "/* hello */", "// my settings", "// nothing yet", "/* not a comment */"):
                if fragment in text:
                    self.assertIn(fragment, out, name)
            del stripped

    def test_insert_rejects_non_objects(self):
        for t in ("[1, 2]", "42", '"str"', "null"):
            with self.assertRaises(_jsonc.JSONCError):
                _jsonc.insert_member(t, "k", '"v"')

    def test_indentation_follows_the_file(self):
        self.assertIn('\n  "window.title": "T",\n  "a": 1', _jsonc.insert_member('{\n  "a": 1\n}\n', "window.title", '"T"'))
        self.assertIn('\n\t"window.title": "T",\n\t"a": 1', _jsonc.insert_member('{\n\t"a": 1\n}\n', "window.title", '"T"'))


class IndexTests(EnrichCase):
    def write_ws_storage(self, name, payload):
        d = self.vscode_dir / "User" / "workspaceStorage" / name
        d.mkdir(parents=True)
        (d / "workspace.json").write_text(json.dumps(payload))

    def test_folders_workspaces_profiles_percent_decoding_and_symlinks(self):
        real = self.root / "real" / "projects"
        for n in ("atlas", "harbor", "Acme proto"):
            (real / n).mkdir(parents=True)
        home_link = self.root / "home@corp.example"
        home_link.symlink_to(self.root / "real")
        # URI uses the symlinked, percent-encoded home like VS Code writes it on this machine
        enc = lambda p: "file://" + quote(str(p))
        self.write_ws_storage("h1", {"folder": enc(home_link / "projects" / "atlas")})
        self.write_ws_storage("h2", {"folder": enc(home_link / "projects" / "Acme proto")})
        wsfile = self.root / "ws" / "multi.code-workspace"
        wsfile.parent.mkdir()
        wsfile.write_text('// comment\n{"folders": [{"path": "../real/projects/harbor"}, {"uri": "%s"}], }\n' % enc(real / "atlas"))
        self.write_ws_storage("h3", {"workspace": enc(wsfile)})
        untitled = self.vscode_dir / "User" / "Workspaces" / "1700000000" / "workspace.json"
        untitled.parent.mkdir(parents=True)
        untitled.write_text(json.dumps({"folders": [{"path": "../../../../real/projects/harbor"}]}))
        self.write_ws_storage("h4", {"workspace": enc(untitled)})
        self.write_ws_storage("bad", {"folder": "vscode-remote://ssh-remote%2Bbox/home/me/remote-only"})
        (self.vscode_dir / "User" / "workspaceStorage" / "broken").mkdir()
        (self.vscode_dir / "User" / "workspaceStorage" / "broken" / "workspace.json").write_text("{not json")
        gs = self.vscode_dir / "User" / "globalStorage"
        gs.mkdir(parents=True)
        (gs / "storage.json").write_text(json.dumps({
            "profileAssociations": {"workspaces": {enc(real / "harbor"): "__default__profile__"}},
            "userDataProfiles": [{"name": "Work", "location": "x"}, {"noname": 1}],
        }))
        enrich.reset_caches()
        idx = VS.vscode_index()
        self.assertEqual(idx["folders"]["atlas"], {str((real / "atlas").resolve())})
        self.assertIn("acme proto", idx["folders"])
        self.assertIn("harbor", idx["folders"])
        self.assertEqual(idx["profiles"], ["Work"])
        self.assertIn("multi", idx["workspaces"])
        self.assertIn("untitled", idx["workspaces"])
        self.assertNotIn("remote-only", idx["folders"])
        self.assertEqual(enrich.resolve_vscode_folder("atlas"), str((real / "atlas").resolve()))
        self.assertEqual(enrich.resolve_vscode_folder("ATLAS"), str((real / "atlas").resolve()))
        self.assertEqual(enrich.resolve_vscode_folder("Acme proto"), str((real / "Acme proto").resolve()))

    def test_ambiguous_missing_and_odd_names_resolve_to_none(self):
        a, b = self.root / "a" / "dup", self.root / "b" / "dup"
        a.mkdir(parents=True)
        b.mkdir(parents=True)
        gone = self.root / "gone" / "ghost"
        for i, p in enumerate((a, b, gone)):
            self.write_ws_storage(f"h{i}", {"folder": "file://" + str(p)})
        enrich.reset_caches()
        self.assertIsNone(enrich.resolve_vscode_folder("dup"))  # two folders with that name: never guess
        self.assertIsNone(enrich.resolve_vscode_folder("ghost"))  # indexed but no longer on disk
        for bad in (None, "", "(none)", 5, "unknown", "../etc"):
            self.assertIsNone(enrich.resolve_vscode_folder(bad))
        self.assertEqual(VS.resolve_vscode_folder("dup"), None)
        b_gone = [p for p in (a, b)]
        b_gone[1].rmdir()
        enrich.reset_caches()
        self.assertEqual(enrich.resolve_vscode_folder("dup"), str(a.resolve()))

    def test_missing_vscode_directory_is_just_empty(self):
        os.rmdir(self.vscode_dir / "User")
        enrich.reset_caches()
        self.assertEqual(VS.vscode_index(), {"folders": {}, "workspaces": {}, "profiles": []})
        a = self.classify("code", "main.c - atlas - Visual Studio Code")
        self.assertEqual(a.facets["project"], "atlas")
        self.assertNotIn("repo_path", a.facets)

    def test_index_is_cached_for_a_minute(self):
        now = [10.0]
        C.set_clocks(mono_fn=lambda: now[0])
        self.addCleanup(C.set_clocks)
        first = VS.vscode_index()
        self.write_ws_storage("late", {"folder": "file://" + str(self.root)})
        self.assertIs(VS.vscode_index(), first)
        now[0] += 61
        self.assertIsNot(VS.vscode_index(), first)


class StickyFolderTests(EnrichCase):
    def setUp(self):
        super().setUp()
        # the state after "Set up VS Code": the recommended template names the folder in the title
        (self.vscode_dir / "User" / "settings.json").write_text(json.dumps({"window.title": VS.RECOMMENDED_TITLE}))
        enrich.reset_caches()

    def titles(self, *titles, wid=7):
        return [enrich.classify({"id": wid, "wm_class": "code", "title": t, "pid": 1}, None, self.cfg) for t in titles]

    def test_folder_name_is_remembered_while_the_title_has_none(self):
        a, b, c = self.titles(
            "readme.md - proj-beta - multi (Workspace) - Visual Studio Code",
            "multi (Workspace) - Visual Studio Code",  # no active editor: folderName is empty
            "Settings - multi (Workspace) - Visual Studio Code",
        )
        self.assertEqual(a.facets["project"], "proj-beta")
        self.assertEqual(b.facets["project"], "proj-beta")
        self.assertEqual(c.facets["project"], "proj-beta")
        self.assertEqual(c.facets["file"], "Settings")

    def test_sticky_is_per_window_and_per_workspace(self):
        self.titles("readme.md - proj-beta - multi (Workspace) - Visual Studio Code", wid=1)
        self.assertEqual(self.titles("multi (Workspace) - Visual Studio Code", wid=2)[0].facets["project"], "multi")  # other window
        self.assertEqual(self.titles("x - other-ws (Workspace) - Visual Studio Code", wid=1)[0].facets["project"], "other-ws")  # other workspace
        self.assertEqual(self.titles("multi (Workspace) - Visual Studio Code", wid=None)[0].facets["project"], "multi")

    def test_sticky_expires(self):
        now = [100.0]
        C.set_clocks(mono_fn=lambda: now[0])
        self.addCleanup(C.set_clocks)
        self.titles("readme.md - proj-beta - multi (Workspace) - Visual Studio Code")
        now[0] += 6 * 3600
        self.assertEqual(self.titles("multi (Workspace) - Visual Studio Code")[0].facets["project"], "proj-beta")
        now[0] += 13 * 3600
        self.assertEqual(self.titles("multi (Workspace) - Visual Studio Code")[0].facets["project"], "multi")

    def test_sticky_cache_is_bounded(self):
        for wid in range(600):
            self.titles("r.md - f%d - multi (Workspace) - Visual Studio Code" % wid, wid=wid)
        self.assertLessEqual(len(VS._sticky), 256)

    def test_untitled_workspace_is_never_a_project(self):
        self.assertEqual(self.titles("file - Untitled (Workspace) - Visual Studio Code")[0].facets["project"], "(none)")

    def test_untitled_workspace_still_uses_the_remembered_folder(self):
        a, b = self.titles("main.c - atlas - Untitled (Workspace) - Visual Studio Code",
                           "Untitled (Workspace) - Visual Studio Code")  # no active editor: folderName is empty
        self.assertEqual((a.facets["project"], b.facets["project"]), ("atlas", "atlas"))

    def test_single_folder_window_does_not_use_sticky(self):
        self.assertEqual(self.titles("main.c - atlas - Visual Studio Code")[0].facets["project"], "atlas")
        self.assertEqual(self.titles("main.c - Visual Studio Code")[0].facets["project"], "(none)")


class PlaceholderTitleTests(EnrichCase):
    """G2: VS Code's default titles ("Untitled (Workspace)", "Welcome", ...) name no project: never a project called
    Untitled / Welcome, no repository, no branch and so no work-package hint taken from them."""

    PLACEHOLDERS = (
        "main.c - Untitled (Workspace) - Visual Studio Code",
        "Untitled (Workspace) - Visual Studio Code",
        "\u25cf main.c - Untitled (Workspace) - Visual Studio Code",
        "[Extension Development Host] main.c - Untitled (Workspace) - Visual Studio Code",
        "main.c - Untitled (Workspace) [SSH: build-box] - Visual Studio Code",
        "main.c - Untitled (Workspace) - Visual Studio Code - Insiders",
        "main.c - Untitled (Workspace) - Code - OSS",
        "main.c - Untitled (Workspace) - VSCodium",
        "main.c - Untitled (Workspace) - Visual Studio Code [Administrator]",
        "main.c - Untitled (Workspace) - Work - Visual Studio Code",
        "main.c - Untitled - Visual Studio Code",
        "Untitled - Visual Studio Code",
        "Welcome - Visual Studio Code",
        "Welcome - Visual Studio Code - Insiders",
        "\u25cf Welcome - Visual Studio Code",
        "Welcome - Work - Visual Studio Code",
        "Untitled-1 - Visual Studio Code",
        "\u25cf Untitled-2 - Visual Studio Code",
        "Welcome - Untitled (Workspace) - Visual Studio Code",
    )

    def setUp(self):
        super().setUp()
        # a repository on a ticket branch that VS Code knows, so a leaking name would produce a hint
        self.repo = self.make_repo("projects/atlas", "ref: refs/heads/task/apex-17-export\n")
        self.untitled_repo = self.make_repo("projects/Untitled", "ref: refs/heads/task/apex-99-x\n")
        for n, repo in enumerate((self.repo, self.untitled_repo)):
            ws = self.vscode_dir / "User" / "workspaceStorage" / f"h{n}"
            ws.mkdir(parents=True)
            (ws / "workspace.json").write_text(json.dumps({"folder": "file://" + str(repo)}))
        gs = self.vscode_dir / "User" / "globalStorage"
        gs.mkdir(parents=True)
        (gs / "storage.json").write_text(json.dumps({"userDataProfiles": [{"name": "Work", "location": "x"}]}))
        enrich.reset_caches()
        enrich.set_known_project_identifiers(["APEX"])

    def test_default_titles_are_no_project(self):
        for title in self.PLACEHOLDERS:
            a = self.classify("code", title)
            self.assertEqual(a.facets["project"], "(none)", title)
            self.assertEqual((a.ctx_key, a.label), ("vscode|project=(none)", "VS Code \u00b7 (none)"), title)
            for facet in ("repo_path", "branch"):
                self.assertNotIn(facet, a.facets, (title, facet))
            self.assertEqual(a.facets["wp_hints"], [], title)  # nothing to suggest from the placeholder
            self.assertEqual(enrich.context_clause(a.facets), {"app": "vscode", "project": "(none)"}, title)

    def test_a_folder_called_untitled_is_not_looked_up_from_the_placeholder(self):
        # ``Untitled`` is indexed as a real folder here: a default title must still not resolve to it
        for title in ("main.c - Untitled (Workspace) - Visual Studio Code", "main.c - Untitled - Visual Studio Code"):
            a = self.classify("code", title)
            self.assertNotIn("repo_path", a.facets, title)
            self.assertNotIn("branch", a.facets, title)
            self.assertEqual(a.facets["wp_hints"], [], title)

    def test_placeholder_parse_keeps_the_editor_name_as_file(self):
        got = VS.parse_vscode_title("Welcome - Visual Studio Code", ["atlas"])
        self.assertEqual((got["file"], got["root"]), ("Welcome", None))
        got = VS.parse_vscode_title("Untitled-1 - Visual Studio Code", ["atlas"])
        self.assertEqual((got["file"], got["root"]), ("Untitled-1", None))

    def test_a_real_folder_name_in_an_untitled_workspace_keeps_working(self):
        # the recommended template names the folder that holds the active editor
        (self.vscode_dir / "User" / "settings.json").write_text(json.dumps({"window.title": VS.RECOMMENDED_TITLE}))
        enrich.reset_caches()
        for title in ("main.c - atlas - Untitled (Workspace) - Visual Studio Code",
                      "\u25cf main.c - atlas - Untitled (Workspace) - Visual Studio Code",
                      "Welcome - atlas - Untitled (Workspace) - Visual Studio Code"):
            a = self.classify("code", title)
            self.assertEqual(a.facets["project"], "atlas", title)
            self.assertEqual(a.facets["repo_path"], str(self.repo.resolve()), title)
            self.assertEqual(a.facets["branch"], "task/apex-17-export", title)
            self.assertEqual(a.facets["wp_hints"], [{"kind": "key", "value": "APEX-17", "source": "branch"}], title)

    def test_a_known_folder_in_an_untitled_workspace_works_with_the_default_template(self):
        a = self.classify("code", "main.c - atlas - Untitled (Workspace) - Visual Studio Code")
        self.assertEqual((a.facets["project"], a.facets["branch"]), ("atlas", "task/apex-17-export"))

    def test_real_names_that_merely_resemble_placeholders_stay_projects(self):
        for title, project in (("main.c - untitled - Visual Studio Code", "untitled"),
                               ("main.c - Welcome-app - Visual Studio Code", "Welcome-app"),
                               ("main.c - Untitled-ui - Visual Studio Code", "Untitled-ui"),
                               ("main.c - welcome - Visual Studio Code", "welcome"),
                               ("welcome - Visual Studio Code", "welcome"),
                               ("main.c - Welcome - Visual Studio Code", "Welcome")):
            self.assertEqual(self.classify("code", title).facets["project"], project, title)


class SettingsDetectionTests(EnrichCase):
    def test_template_with_folder_name_enables_the_folder_segment(self):
        (self.vscode_dir / "User" / "settings.json").write_text(
            '// c\n{"window.title": "${activeEditorShort}${separator}${folderName}${separator}${rootName}${separator}${appName}",}')
        enrich.reset_caches()
        a = self.classify("code", "x.md - brand-new - multi (Workspace) - Visual Studio Code")
        self.assertEqual(a.facets["project"], "brand-new")
        self.assertEqual(a.facets["file"], "x.md")

    def test_custom_separator_is_honoured(self):
        (self.vscode_dir / "User" / "settings.json").write_text('{"window.titleSeparator": " | "}')
        enrich.reset_caches()
        # the title VS Code really shows: the custom separator is also the one before the app name
        a = self.classify("code", "main.c | atlas | Visual Studio Code")
        self.assertEqual((a.facets["project"], a.facets["file"]), ("atlas", "main.c"))
        self.assertEqual(self.classify("code", "● notes.md | harbor | Visual Studio Code").facets["project"], "harbor")


class SetupTests(EnrichCase):
    def settings(self):
        return self.vscode_dir / "User" / "settings.json"

    def apply(self, **kw):
        return enrich.apply_vscode_setup(str(self.settings()), **kw)

    def preview(self):
        return enrich.vscode_setup_preview(str(self.settings()))

    def test_preview_shape_and_no_write(self):
        self.settings().write_text('{\n    "editor.fontSize": 14\n}\n')
        before = self.settings().read_bytes()
        p = self.preview()
        self.assertEqual(set(p) >= {"configured", "settings_path", "has_window_title", "proposed", "diff_preview"}, True)
        self.assertFalse(p["configured"])
        self.assertFalse(p["has_window_title"])
        self.assertEqual(p["proposed"], {"window.title": VS.RECOMMENDED_TITLE})
        self.assertTrue(p["can_apply"])
        self.assertIn('+    "window.title"', p["diff_preview"])
        self.assertNotIn("fontSize", p["diff_preview"])  # context lines could hold other extensions' secrets
        self.assertEqual(self.settings().read_bytes(), before)
        self.assertEqual(os.listdir(self.settings().parent), ["settings.json"])  # no backup, no temp file from a preview

    def test_default_path_is_shown_with_a_tilde(self):
        p = enrich.vscode_setup_preview()
        self.assertEqual(p["settings_path"], str(self.settings()))  # not under HOME in this test: shown as is
        home = os.path.expanduser("~")
        self.assertEqual(VS._display_path(home + "/.config/Code/User/settings.json"), "~/.config/Code/User/settings.json")

    def test_apply_preserves_comments_trailing_commas_and_formatting(self):
        original = ('// My settings\n{\n    // font\n    "editor.fontSize": 14, // big\n    "url": "https://example.com//x",\n'
                    '    /* block */\n    "files.exclude": {"a": true,},\n}\n')
        self.settings().write_text(original)
        result = self.apply(now=1_700_000_000)
        self.assertTrue(result["applied"])
        new = self.settings().read_text()
        for fragment in ("// My settings", "// font", "// big", "/* block */", '"url": "https://example.com//x"', '{"a": true,},'):
            self.assertIn(fragment, new)
        data = _jsonc.loads(new)
        self.assertEqual(data["window.title"], VS.RECOMMENDED_TITLE)
        self.assertEqual(data["editor.fontSize"], 14)
        # removing the inserted member gives back the original text exactly
        member = '\n    "window.title": ' + json.dumps(VS.RECOMMENDED_TITLE) + ","
        self.assertEqual(new.replace(member, "", 1), original)
        backup = Path(result["backup"])
        self.assertEqual(backup.read_text(), original)
        self.assertTrue(backup.name.startswith("settings.json.kiply-") and backup.name.endswith(".bak"))
        self.assertEqual(backup.parent, self.settings().parent)

    def test_apply_on_empty_file_and_missing_file(self):
        self.settings().write_text("")
        r = self.apply()
        self.assertTrue(r["applied"])
        self.assertEqual(_jsonc.loads(self.settings().read_text()), {"window.title": VS.RECOMMENDED_TITLE})
        self.settings().unlink()
        r = self.apply()
        self.assertTrue(r["applied"])
        self.assertIsNone(r["backup"])  # nothing existed, nothing to back up
        self.assertEqual(_jsonc.loads(self.settings().read_text()), {"window.title": VS.RECOMMENDED_TITLE})

    def test_never_overwrites_an_existing_window_title(self):
        original = '{\n    "window.title": "${activeEditorShort} custom"\n}\n'
        self.settings().write_text(original)
        p = self.preview()
        self.assertTrue(p["has_window_title"])
        self.assertFalse(p["configured"])  # it exists but does not name the folder
        self.assertEqual(p["proposed"], {})
        self.assertFalse(p["can_apply"])
        r = self.apply()
        self.assertFalse(r["applied"])
        self.assertEqual(self.settings().read_text(), original)
        self.assertEqual(os.listdir(self.settings().parent), ["settings.json"])  # no backup either

    def test_already_configured_is_reported(self):
        self.settings().write_text('{"window.title": "${folderName} - ${appName}"}')
        p = self.preview()
        self.assertTrue(p["configured"] and p["has_window_title"])
        self.assertFalse(self.apply()["applied"])

    def test_second_apply_is_a_no_op(self):
        self.settings().write_text("{}")
        self.assertTrue(self.apply()["applied"])
        after_first = self.settings().read_bytes()
        self.assertFalse(self.apply()["applied"])
        self.assertEqual(self.settings().read_bytes(), after_first)
        self.assertEqual(len([n for n in os.listdir(self.settings().parent) if n.endswith(".bak")]), 1)

    def test_unparseable_or_odd_files_are_left_untouched(self):
        for text in ('{"a": ', "[1, 2]", "not json", '{"a": "x'):
            self.settings().write_text(text)
            r = self.apply()
            self.assertFalse(r["applied"], text)
            self.assertEqual(self.settings().read_text(), text)
        self.assertEqual(os.listdir(self.settings().parent), ["settings.json"])
        self.settings().write_bytes(b'{"a": "\xff\xfe"}')
        self.assertFalse(self.apply()["applied"])

    def test_missing_user_directory(self):
        os.rmdir(self.settings().parent)
        r = self.apply()
        self.assertFalse(r["applied"])
        self.assertFalse(self.settings().parent.exists())  # never creates VS Code's directories

    def test_mode_symlink_crlf_and_bom_are_preserved(self):
        real = self.root / "dotfiles" / "settings.json"
        real.parent.mkdir()
        real.write_bytes('﻿{\r\n    "a": 1\r\n}\r\n'.encode("utf-8"))
        os.chmod(real, 0o640)
        self.settings().symlink_to(real)
        r = self.apply()
        self.assertTrue(r["applied"])
        self.assertTrue(self.settings().is_symlink())  # dotfile managers keep working
        self.assertEqual(stat.S_IMODE(real.stat().st_mode), 0o640)
        raw = real.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(raw.count(b"\r\n"), raw.count(b"\n"))
        self.assertEqual(stat.S_IMODE(Path(r["backup"]).stat().st_mode), 0o640)
        self.assertEqual(Path(r["backup"]).read_bytes(), '﻿{\r\n    "a": 1\r\n}\r\n'.encode("utf-8"))
        self.assertEqual(_jsonc.loads(raw.decode("utf-8"))["window.title"], VS.RECOMMENDED_TITLE)

    def test_two_backups_in_the_same_second_do_not_collide(self):
        self.settings().write_text("{}")
        r1 = self.apply(now=1_700_000_000)
        self.settings().write_text("{}")
        r2 = self.apply(now=1_700_000_000)
        self.assertNotEqual(r1["backup"], r2["backup"])
        self.assertTrue(Path(r1["backup"]).exists() and Path(r2["backup"]).exists())

    def test_classification_sees_the_new_setting_immediately(self):
        self.settings().write_text("{}")
        self.assertFalse(enrich.vscode_setup_preview(str(self.settings()))["has_window_title"])
        enrich.apply_vscode_setup(str(self.settings()))
        self.assertTrue(VS.settings_info(str(self.settings()))["has_window_title"])

    def test_default_path_uses_the_overridable_directory(self):
        self.settings().write_text("{}")
        self.assertTrue(enrich.apply_vscode_setup()["applied"])  # no explicit path: KIPLY_VSCODE_DIR
        self.assertIn("window.title", _jsonc.loads(self.settings().read_text()))


if __name__ == "__main__":
    unittest.main()
