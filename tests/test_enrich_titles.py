"""The title table of enrich.titles: code editors (app ``ide``), mail clients (Thunderbird, Evolution, Geary, Gmail), the
project-name resolver, the Chromium family predicate, Cursor / Windsurf and Neovim in a terminal."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply import enrich, resolver, sessionizer  # noqa: E402
from kiply.enrich import titles as TT  # noqa: E402
from kiply.enrich import vscode as VS  # noqa: E402
from kiply.model import is_chromium_ident  # noqa: E402

from test_enrich_common import EnrichCase, load_fixture, make_cfg  # noqa: E402

GMAIL_URL = "https://mail.google.com/mail/u/0/#inbox"


def mail_format(app):
    return next(f for f in TT.MAIL_CLIENTS if f.app == app)


class EditorTests(EnrichCase):
    def editor(self, case_or_ids, title=None):
        case = case_or_ids if isinstance(case_or_ids, dict) else {"wm_class": case_or_ids, "title": title}
        return self.classify(case.get("wm_class"), case["title"], app_id=case.get("app_id"))

    def test_fixture_titles(self):
        for case in load_fixture("editors.json")["cases"]:
            TT.reset_caches()
            a = self.editor(case)
            name = case["title"] or case.get("wm_class") or case.get("app_id")
            self.assertEqual(a.app, "ide", name)
            self.assertEqual(a.facets["project"], case["project"], name)
            self.assertEqual(a.facets.get("file"), case["file"], name)
            self.assertEqual(a.facets.get("branch"), case.get("branch"), name)
            self.assertEqual(a.label, f"{case['product']} · {case['project']}", name)
            self.assertEqual(a.ctx_key, f"ide|project={case['project']}", name)
            self.assertEqual(enrich.context_clause(a.facets), {"app": "ide", "project": case["project"]}, name)

    def test_an_editor_is_never_other_apps(self):
        a = self.editor("jetbrains-pycharm", "atlas – main.py")
        self.assertEqual(resolver.app_label(a.app), "IDEs")
        self.assertNotEqual(resolver.app_label(a.app), resolver.app_label("other"))
        for wm in ("gnome-text-editor", "jetbrains-clion", "sublime_text", "Arduino IDE", "STM32CubeIDE"):
            self.assertEqual(self.editor(wm, "").app, "ide", wm)

    def test_a_project_only_title_is_taken_once_the_project_was_seen_with_a_file(self):
        """A project-only title is also the title of the IDE's dialogs ("Settings"): it needs the project to be known."""
        self.assertEqual(self.editor("jetbrains-pycharm", "atlas").facets["project"], "(none)")
        self.assertEqual(self.editor("jetbrains-pycharm", "atlas – main.py").facets["project"], "atlas")
        self.assertEqual(self.editor("jetbrains-pycharm", "atlas").facets["project"], "atlas")
        self.assertEqual(self.editor("jetbrains-pycharm", "Settings").facets["project"], "(none)")
        qt = "org.qt-project.qtcreator"
        self.assertEqual(self.classify(None, "[main] - harbor - Qt Creator", app_id=qt).facets["project"], "(none)")
        self.classify(None, "main.cpp @ harbor [main] - Qt Creator", app_id=qt)
        a = self.classify(None, "[main] - harbor - Qt Creator", app_id=qt)
        self.assertEqual((a.facets["project"], a.facets["branch"]), ("harbor", "main"))

    def write_recent_projects(self, *folders, product="PyCharm2026.1"):
        options = self.root / "xdg" / "JetBrains" / product / "options"
        options.mkdir(parents=True, exist_ok=True)
        entries = "".join(f'<entry key="{f}"><value><RecentProjectMetaInfo/></value></entry>' for f in folders)
        (options / "recentProjects.xml").write_text(
            f'<application><component name="RecentProjectsManager"><option name="additionalInfo"><map>{entries}'
            "</map></option></component></application>")

    def test_a_title_directory_resolves_to_the_repository_and_its_branch(self):
        repo = self.make_repo("src/atlas", head="ref: refs/heads/feature/apex-17\n")
        (repo / "docs").mkdir()
        cases = [
            ("jetbrains-pycharm", f"atlas [{repo}] – main.py", "atlas"),
            ("sublime_text", f"{repo}/docs/readme.md (atlas) - Sublime Text", "atlas"),
            ("gnome-text-editor", f"notes.md ({repo / 'docs'}) - Text Editor", "atlas"),  # no project in the title: the repo's
        ]
        for wm, title, project in cases:
            a = self.editor(wm, title)
            self.assertEqual(a.facets["project"], project, title)
            self.assertEqual(a.facets["repo_path"], str(repo), title)
            self.assertEqual(a.facets["branch"], "feature/apex-17", title)
            self.assertNotIn("cwd", a.facets, title)  # the folder is resolved, never stored itself

    def test_a_project_name_resolves_through_the_jetbrains_recent_projects(self):
        repo = self.make_repo("work/harbor")
        self.write_recent_projects(str(repo), "/nonexistent/old-project")
        a = self.editor("jetbrains-idea", "harbor – Service.kt")
        self.assertEqual((a.facets["repo_path"], a.facets["branch"]), (str(repo), "main"))
        a = self.editor("jetbrains-idea", "harbor")  # a project-only title of a known folder is no dialog
        self.assertEqual((a.facets["project"], a.facets["repo_path"]), ("harbor", str(repo)))
        # the same name in another editor is the same folder
        a = self.editor("dev.zed.Zed", "harbor — README.md")
        self.assertEqual(a.facets["repo_path"], str(repo))
        self.assertIsNone(TT.resolve_project_folder("old-project"))  # a folder that no longer exists is no answer

    def test_a_project_name_resolves_through_the_folders_vs_code_knows(self):
        repo = self.make_repo("work/atlas")
        ws = self.vscode_dir / "User" / "workspaceStorage" / "h1"
        ws.mkdir(parents=True)
        (ws / "workspace.json").write_text(json.dumps({"folder": repo.as_uri()}))
        self.assertEqual(self.editor("jetbrains-pycharm", "atlas – main.py").facets["repo_path"], str(repo))

    def test_an_ambiguous_project_name_is_never_resolved(self):
        one, two = self.make_repo("a/atlas"), self.make_repo("b/atlas")
        self.write_recent_projects(str(one))
        self.write_recent_projects(str(two), product="CLion2026.1")
        self.assertIsNone(TT.resolve_project_folder("atlas"))
        a = self.editor("jetbrains-pycharm", "atlas – main.py")
        self.assertEqual(a.facets["project"], "atlas")
        self.assertNotIn("repo_path", a.facets)
        self.assertNotIn("branch", a.facets)

    def test_an_editor_is_recognised_by_its_title_when_its_ids_are_unknown(self):
        a = self.classify("x-custom-launcher", "main.py (atlas) - Sublime Text")
        self.assertEqual((a.app, a.facets["project"]), ("ide", "atlas"))
        self.assertEqual(self.classify("x-custom-launcher", "Blink | Arduino IDE 2.3.2").app, "ide")
        # a product name alone, or a format another app could write, is not enough
        for title in ("Sublime Text", "Qt Creator", "atlas – main.py", "atlas — main.rs"):
            self.assertEqual(self.classify("x-custom-launcher", title).app, "other", title)

    def test_no_title_apps_drops_the_editor_title(self):
        cfg = make_cfg(no_title_apps=["ide"])
        a = enrich.classify(self.win("jetbrains-pycharm", "atlas – secret-plan.py"), None, cfg)
        self.assertEqual(a.facets["project"], "atlas")
        self.assertNotIn("secret-plan", json.dumps(a.facets))

    def test_ide_detail_node_is_the_branch(self):
        repo = self.make_repo("src/atlas", head="ref: refs/heads/main\n")
        a = self.editor("jetbrains-pycharm", f"atlas [{repo}] – main.py")
        self.assertEqual(enrich.detail_nodes(a.facets),
                         [{"id": "branch=main", "label": "main", "clause": {"app": "ide", "project": "atlas", "branch": "main"}}])

    def test_hostile_titles_fail_safe(self):
        for fmt in TT.EDITORS:
            for title in ("x" * 5000, "–" * 400, "a [ ] – " * 200, "\x00‮", None, 5, ""):
                ctx = TT.editor_context(fmt, title)
                self.assertTrue(ctx["project"])
                self.assertLessEqual(len(ctx["project"]), 200)


class VSCodeFamilyTests(EnrichCase):
    def test_cursor_windsurf_and_the_wayland_ids_are_vs_code(self):
        for wm in ("Cursor", "cursor", "Windsurf", "com.microsoft.VSCode", "com.microsoft.VSCodeInsiders"):
            a = self.classify(wm, "main.py - atlas - Visual Studio Code")
            self.assertEqual(a.app, "vscode", wm)
            self.assertEqual(a.facets["project"], "atlas", wm)

    def test_the_folders_of_cursor_and_windsurf_are_read(self):
        xdg = self.root / "xdg"
        for name in ("Cursor", "Windsurf", "Code"):
            (xdg / name / "User").mkdir(parents=True)
        (xdg / "Unrelated" / "User").mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if k != "KIPLY_VSCODE_DIR"}
        with mock.patch.dict(os.environ, env, clear=True):
            roots = VS._roots()
        self.assertEqual(sorted(os.path.basename(r) for r in roots), ["Code", "Cursor", "Windsurf"])


class NeovimInATerminalTests(EnrichCase):
    def test_the_folder_of_a_vim_title_gives_the_repository(self):
        repo = self.make_repo("src/harbor")
        (repo / "src").mkdir()
        for title in (f"main.c ({repo}/src) - NVIM", f"main.c + ({repo}/src) - VIM", f"main.c ({repo}/src) - Nvim"):
            a = self.classify("org.gnome.Ptyxis", title)
            self.assertEqual(a.app, "terminal", title)
            self.assertEqual(a.facets["cwd"], str(repo / "src"), title)
            self.assertEqual((a.facets["repo_path"], a.facets["file"]), (str(repo), "main.c"), title)

    def test_a_vim_title_of_a_folder_that_is_not_here_gives_nothing(self):
        for title in ("main.c (/nonexistent/src) - NVIM", "main.c (relative/src) - NVIM", "vim main.c"):
            a = self.classify("org.gnome.Ptyxis", title)
            self.assertEqual(a.facets["cwd"], "(unknown)", title)
            self.assertNotIn("file", a.facets, title)


class MailClientTests(EnrichCase):
    def gmail(self, title, cfg=None, mail=None, url=GMAIL_URL):
        tab = self.tab(url, title)
        if mail is not None:
            tab["mail"] = mail
        return self.classify("google-chrome", f"{title} - Google Chrome", tab=tab, cfg=cfg)

    def mail_activity(self, case, cfg=None):
        if case["app"] == "gmail":
            return self.gmail(case["title"], cfg)
        return self.classify(case.get("wm_class"), case["title"], cfg=cfg, app_id=case.get("app_id"))

    def test_fixture_titles(self):
        for case in load_fixture("mail.json")["cases"]:
            fmt = mail_format(case["app"])
            self.assertEqual(TT.parse_mail_title(fmt, case["title"]), (case["section"], case["subject"]), case["title"])
            a = self.mail_activity(case)
            self.assertEqual(a.app, case["app"], case["title"])
            self.assertEqual(a.facets["section"], case["section"], case["title"])
            self.assertEqual(a.facets.get("subject"), case["subject"], case["title"])
            self.assertEqual(a.ctx_key, f"{case['app']}|section={case['section']}")
            self.assertEqual(a.label, f"{fmt.product} · {case['section'].capitalize()}")
            self.assertEqual(enrich.context_clause(a.facets), {"app": case["app"], "section": case["section"]})
            for key in ("title", "page_title", "url"):
                self.assertNotIn(key, a.facets, case["title"])  # a mail client's title is never stored

    def test_with_the_switch_off_only_the_section_is_kept(self):
        cfg = make_cfg(mail_details=False)
        for case in load_fixture("mail.json")["cases"]:
            a = self.mail_activity(case, cfg)
            self.assertEqual(a.facets["section"], case["section"], case["title"])
            self.assertNotIn("subject", a.facets, case["title"])
            if case["subject"]:
                blob = json.dumps([a.facets, a.label, a.ctx_key, enrich.detail_nodes(a.facets)])
                self.assertNotIn(case["subject"], blob, case["title"])

    def test_mail_detail_node_is_the_open_message(self):
        a = self.classify("thunderbird", "APEX-17 export review - Mozilla Thunderbird")
        node = enrich.detail_nodes(a.facets)[0]
        self.assertEqual(node["clause"], {"app": "thunderbird", "section": "mail", "subject": "APEX-17 export review"})
        self.assertEqual(node["label"], "APEX-17 export review")
        self.assertEqual(enrich.detail_nodes(self.classify("thunderbird", "Mozilla Thunderbird").facets), [])

    def test_a_redacted_subject_makes_the_mail_window_private(self):
        cfg = make_cfg(redact_title_globs=["*apex-17*"])
        self.assertEqual(self.classify("thunderbird", "APEX-17 export review - Mozilla Thunderbird", cfg=cfg).app, "private")
        self.assertEqual(self.gmail("APEX-17 export review - jane.doe@example.net - Gmail", cfg).app, "private")
        mail = {"subject": "APEX-17 export review", "to": []}
        self.assertEqual(self.gmail("Inbox - jane.doe@example.net - Gmail", cfg, mail=mail).app, "private")

    def test_gmail_recipients_come_from_the_page_while_the_switch_is_on(self):
        mail = {"subject": None, "to": ["robin.lee@example.net", "jane.doe@example.net"]}
        a = self.gmail("APEX-17 export review - jane.doe@example.net - Gmail", mail=mail)
        self.assertEqual((a.facets["subject"], a.facets["to"]),
                         ("APEX-17 export review", "robin.lee@example.net, jane.doe@example.net"))
        node = enrich.detail_nodes(a.facets)[0]
        self.assertEqual(node["label"], "APEX-17 export review (To: robin.lee@example.net, jane.doe@example.net)")
        off = self.gmail("APEX-17 export review - jane.doe@example.net - Gmail", make_cfg(mail_details=False), mail=mail)
        self.assertNotIn("robin.lee", json.dumps(off.facets))
        self.assertNotIn("subject", off.facets)

    def test_a_gmail_window_without_its_tab_gives_the_section_only(self):
        a = self.classify("google-chrome", "APEX-17 export review - jane.doe@example.net - Gmail - Google Chrome")
        self.assertEqual((a.app, a.facets["section"]), ("gmail", "mail"))
        self.assertNotIn("APEX-17", json.dumps([a.facets, a.label]))

    def test_gmail_chat_and_the_installed_app(self):
        chat = self.gmail("Chat - jane.doe@example.net - Gmail", url="https://mail.google.com/chat/u/0/#chat/home")
        self.assertEqual((chat.app, chat.facets["section"], chat.label), ("gmail", "chat", "Gmail · Chat"))
        pwa = self.classify("crx_abcdefghijklmnopabcdefghijklmnop", "Gmail",
                            tab=self.tab(GMAIL_URL, "Inbox (2) - jane.doe@example.net - Gmail"))
        self.assertEqual((pwa.app, pwa.facets["section"]), ("gmail", "mail"))

    def test_the_tab_inventory_keeps_the_section_of_gmail_only(self):
        tab = self.tab(GMAIL_URL, "APEX-17 export review - jane.doe@example.net - Gmail")
        tab["mail"] = {"subject": "APEX-17 export review", "to": ["robin.lee@example.net"]}
        a = enrich.classify_tab(tab, {"id": 1}, self.cfg)
        self.assertEqual((a.app, a.facets["section"]), ("gmail", "mail"))
        self.assertNotIn("APEX-17", json.dumps([a.facets, a.label]))
        self.assertNotIn("robin.lee", json.dumps(a.facets))
        background = enrich.classify_tab({**tab, "active": False}, {"id": 1}, self.cfg)
        self.assertEqual(background.facets["domain"], "mail.google.com")
        self.assertNotIn("APEX-17", json.dumps(background.facets))

    def test_every_mail_client_has_a_label_and_is_never_other_apps(self):
        for app in TT.MAIL_APPS:
            self.assertEqual(resolver.app_label(app), TT.MAIL_PRODUCTS[app])


class ChromiumFamilyTests(EnrichCase):
    BROWSERS = ("google-chrome", "chromium-browser", "Brave-browser", "brave-browser-beta", "microsoft-edge",
                "Microsoft-edge-dev", "vivaldi-stable", "Opera", "com.brave.Browser", "com.microsoft.Edge",
                "com.vivaldi.Vivaldi", "org.chromium.Chromium", "com.google.Chrome")

    def test_every_chromium_browser_is_chrome_for_both_the_classifier_and_the_sessionizer(self):
        for wm in self.BROWSERS:
            self.assertTrue(is_chromium_ident(wm.lower()), wm)
            self.assertEqual(self.classify(wm, "Docs", tab=self.tab("https://wiki.acme.example/x", "Docs")).app, "chrome", wm)
            self.assertTrue(sessionizer.is_chrome_family({"wm_class": wm}, make_cfg()), wm)
            self.assertTrue(sessionizer.is_chrome_family({"app_id": wm}, make_cfg()), wm)

    def test_other_apps_are_not_chromium(self):
        for wm in ("firefox", "org.gnome.Nautilus", "code", "thunderbird", "operator-console", "edge-detector", ""):
            self.assertFalse(is_chromium_ident(wm.lower()), wm)
            self.assertFalse(sessionizer.is_chrome_family({"wm_class": wm}, make_cfg()), wm)


if __name__ == "__main__":
    unittest.main()
