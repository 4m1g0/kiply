"""classify / classify_tab / meeting_activity: the SPEC 3 per-app table, the privacy gates of SPEC 5.1 and the
clause / detail-node contract."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply import enrich  # noqa: E402
from kiply.enrich import apps, policy, terminal  # noqa: E402

from test_enrich_common import (  # noqa: E402
    LOCAL_HOST, OUTLOOK_ID, TEAMS_ID, UNKNOWN_ID, EnrichCase, local_match, make_cfg,
)


class DetectionTests(EnrichCase):
    def kind(self, wm=None, app_id=None):
        from kiply.enrich.policy import get_policy

        return apps.detect_app(wm, app_id, get_policy(self.cfg))[0]

    def test_vscode_family(self):
        for wm in ("code", "Code", "code-insiders", "VSCodium", "code-oss"):
            self.assertEqual(self.kind(wm), "vscode", wm)
        self.assertEqual(self.kind(None, "com.visualstudio.code"), "vscode")
        self.assertEqual(self.kind("com.microsoft.VSCode", "com.microsoft.VSCode"), "vscode")  # current builds on Wayland

    def test_chrome_family_and_pwa_ids(self):
        for wm in ("google-chrome", "Google-chrome", "chromium", "Chromium-browser", "brave-browser", "microsoft-edge"):
            self.assertEqual(self.kind(wm), "chrome", wm)
        self.assertEqual(self.kind(f"crx_{TEAMS_ID}"), "teams")
        self.assertEqual(self.kind(None, f"chrome-{TEAMS_ID}-Default"), "teams")
        self.assertEqual(self.kind(f"crx_{OUTLOOK_ID}"), "outlook")
        self.assertEqual(self.kind(f"CRX_{TEAMS_ID.upper()}"), "teams")
        self.assertEqual(self.kind(f"crx_{UNKNOWN_ID}"), "pwa")
        self.assertEqual(self.kind("chrome-github.com__-Default"), "pwa")

    def test_native_teams_outlook_firefox_files_terminals(self):
        self.assertEqual(self.kind("teams-for-linux"), "teams")
        self.assertEqual(self.kind("Microsoft Teams - Preview"), "teams")
        self.assertEqual(self.kind("outlook-for-linux"), "outlook")
        self.assertEqual(self.kind("firefox"), "firefox")
        self.assertEqual(self.kind("Navigator", "org.mozilla.firefox"), "firefox")
        self.assertEqual(self.kind("org.gnome.Nautilus"), "files")
        for wm in ("org.gnome.Ptyxis", "gnome-terminal-server", "kitty", "Alacritty", "foot", "konsole",
                   "org.wezfurlong.wezterm", "xterm"):
            self.assertEqual(self.kind(wm), "terminal", wm)
        self.assertEqual(self.kind("Slack"), "other")
        self.assertEqual(self.kind(None, None), "other")

    def test_configured_pwa_map_and_builtin_precedence(self):
        cfg = make_cfg(pwa_apps={UNKNOWN_ID: "Notion", TEAMS_ID: "other"})
        a = enrich.classify(self.win(f"crx_{UNKNOWN_ID}", "x"), None, cfg)
        self.assertEqual(a.ctx_key, "pwa|Notion")
        # a config entry can never unmap the built-in Teams id
        self.assertEqual(enrich.classify(self.win(f"crx_{TEAMS_ID}", "Chat | A | Microsoft Teams"), None, cfg).app, "teams")

    def test_unknown_pwa_name_from_desktop_launcher(self):
        self.write_desktop(UNKNOWN_ID, "WhatsApp")
        a = self.classify(f"crx_{UNKNOWN_ID}", "Chat with Bob")
        self.assertEqual(a.app, "chrome")
        self.assertEqual(a.ctx_key, "pwa|WhatsApp")
        self.assertEqual(a.label, "WhatsApp (PWA)")
        self.assertEqual(a.facets["pwa"], "WhatsApp")
        self.assertNotIn("title", a.facets)  # an unknown PWA window title is never stored
        self.assertEqual(enrich.context_clause(a.facets), {"app": "chrome", "pwa": "WhatsApp"})

    def test_unknown_pwa_without_launcher_gets_a_stable_name(self):
        a = self.classify(f"crx_{UNKNOWN_ID}", "x", tab=self.tab("https://web.example.com/chat/1"))
        self.assertEqual(a.ctx_key, f"pwa|crx_{UNKNOWN_ID[:8]}")
        self.assertEqual(a.facets["domain"], "web.example.com")
        self.assertNotIn("url", a.facets)


class AppTableTests(EnrichCase):
    def test_vscode_row(self):
        a = self.classify("code", "main.c - atlas - Visual Studio Code", app_id="com.visualstudio.code")
        self.assertEqual((a.app, a.label, a.ctx_key), ("vscode", "VS Code · atlas", "vscode|project=atlas"))
        f = a.facets
        self.assertEqual((f["app"], f["track"], f["project"], f["file"]), ("vscode", "foreground", "atlas", "main.c"))
        self.assertEqual((f["wm_class"], f["app_id"], f["pid"]), ("code", "com.visualstudio.code", 4242))
        self.assertEqual(f["title"], "main.c - atlas - Visual Studio Code")
        self.assertEqual(f["wp_hints"], [])
        self.assertEqual(enrich.context_clause(f), {"app": "vscode", "project": "atlas"})

    def test_vscode_no_project(self):
        a = self.classify("code", "main.c - Visual Studio Code")
        self.assertEqual(a.ctx_key, "vscode|project=(none)")
        self.assertEqual(a.label, "VS Code · (none)")
        self.assertEqual(self.classify("code", "").ctx_key, "vscode|project=(none)")
        self.assertEqual(self.classify("code", "Welcome").ctx_key, "vscode|project=(none)")

    def test_vscode_dirty_marker_profile_remote(self):
        a = self.classify("code", "● main.c - svc [SSH: build-box] - Visual Studio Code")
        self.assertEqual(a.facets["project"], "svc")
        self.assertEqual(a.facets["remote"], "SSH: build-box")
        self.assertNotIn("repo_path", a.facets)  # a remote folder is never mapped to a local one
        self.assertFalse(a.facets["title"].startswith("●"))
        self.assertEqual(a.facets["file"], "main.c")

    def test_vscode_repo_branch_and_detail_node(self):
        repo = self.make_repo("projects/atlas", "ref: refs/heads/task/apex-17-export\n")
        ws = self.vscode_dir / "User" / "workspaceStorage" / "h1"
        ws.mkdir(parents=True)
        (ws / "workspace.json").write_text(json.dumps({"folder": "file://" + str(repo)}))
        enrich.reset_caches()
        enrich.set_known_project_identifiers(["APEX"])
        a = self.classify("code", "main.c - atlas - Visual Studio Code")
        self.assertEqual(a.facets["repo_path"], str(repo.resolve()))
        self.assertEqual(a.facets["branch"], "task/apex-17-export")
        self.assertEqual(a.facets["wp_hints"], [{"kind": "key", "value": "APEX-17", "source": "branch"}])
        nodes = enrich.detail_nodes(a.facets)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["clause"], {"app": "vscode", "project": "atlas", "branch": "task/apex-17-export"})

    def test_chrome_domain_row(self):
        tab = self.tab("https://github.com/AcmeLabs/atlas/pull/482/files",
                       "Add CSV export to reports by x · Pull Request #482", label="Work")
        a = self.classify("google-chrome", "x - Google Chrome", tab=tab)
        self.assertEqual((a.app, a.label, a.ctx_key), ("chrome", "Chrome · github.com", "chrome|domain=github.com"))
        f = a.facets
        self.assertEqual(f["domain"], "github.com")
        self.assertEqual(f["host"], "github.com")
        self.assertEqual(f["url"], "https://github.com/AcmeLabs/atlas/pull/482")  # 4 segments, no query
        self.assertEqual(f["page_title"], "Add CSV export to reports by x · Pull Request #482")
        self.assertEqual(f["title"], f["page_title"])
        self.assertEqual(f["browser_label"], "Work")
        self.assertEqual(enrich.context_clause(f), {"app": "chrome", "domain": "github.com"})

    def test_chrome_detail_nodes(self):
        tab = self.tab("https://github.com/AcmeLabs/atlas/pull/482", "Add CSV export to reports by x · Pull Request #482")
        f = self.classify("google-chrome", "", tab=tab).facets
        (node,) = enrich.detail_nodes(f)
        self.assertEqual(node["label"], "AcmeLabs/atlas · pull/482 · Add CSV export to reports")
        self.assertEqual(node["clause"], {"app": "chrome", "domain": "github.com",
                                          "url": {"op": "prefix", "value": "github.com/AcmeLabs/atlas/pull/482"}})
        f = self.classify("google-chrome", "", tab=self.tab("https://github.com/AcmeLabs/atlas/actions", "Actions")).facets
        (node,) = enrich.detail_nodes(f)
        self.assertEqual(node["clause"]["url"]["value"], "github.com/AcmeLabs/atlas")
        f = self.classify("google-chrome", "", tab=self.tab("https://openproject.acme.example/projects/apex/work_packages/4217/activity", "WP")).facets
        (node,) = enrich.detail_nodes(f)
        self.assertEqual(node["clause"]["url"]["value"], "openproject.acme.example/projects/apex/work_packages/4217")
        self.assertTrue(node["label"].startswith("WP #4217"))
        f = self.classify("google-chrome", "", tab=self.tab("https://www.example.com/blog/post/comments", "x")).facets
        (node,) = enrich.detail_nodes(f)
        self.assertEqual(node["clause"]["url"]["value"], "www.example.com/blog/post")  # host exactly as stored
        # the site's root page is a node too ("/"), listed only next to other nodes, so that a domain's nodes cover it
        (root,) = enrich.detail_nodes(self.classify("google-chrome", "", tab=self.tab("https://example.com/")).facets)
        self.assertEqual((root["label"], root["only_with_siblings"]), ("/", True))
        self.assertEqual(root["clause"], {"app": "chrome", "domain": "example.com", "url": {"op": "equals", "value": "example.com"}})

    def test_pr_detail_clause_does_not_match_longer_pr_number(self):
        f1740 = self.classify("google-chrome", "", tab=self.tab("https://github.com/o/r/pull/4820")).facets
        f174 = self.classify("google-chrome", "", tab=self.tab("https://github.com/o/r/pull/482/files")).facets
        clause = enrich.detail_nodes(f174)[0]["clause"]
        self.assertTrue(local_match(clause, f174))
        self.assertFalse(local_match(clause, f1740))

    def test_url_nodes_of_a_domain_cover_all_its_urls(self):
        """The root page and urls whose owner/repo segment was masked (a long name) get nodes too, with exact clauses."""
        urls = {
            "https://github.com/": "/",
            "https://github.com/AcmeLabs/atlas/pull/482": None,
            # a 22 letter repository name is masked by the sessionizer: "AcmeLabs/*"
            "https://github.com/AcmeLabs/payment-gateway-server/pull/12": "AcmeLabs/* (long or masked paths)",
            "https://github.com/AcmeLabs/payment-gateway-server": "AcmeLabs/* (long or masked paths)",
            "https://notion.so/Aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": "Long or masked paths",
        }
        for url, label in urls.items():
            f = self.classify("google-chrome", "", tab=self.tab(url)).facets
            (node,) = enrich.detail_nodes(f)
            if label:
                self.assertEqual(node["label"], label, url)
            self.assertTrue(local_match(node["clause"], f), (url, f.get("url"), node["clause"]))
        masked = self.classify("google-chrome", "", tab=self.tab("https://github.com/AcmeLabs/payment-gateway-server/pull/12")).facets
        self.assertEqual(masked["url"], "https://github.com/AcmeLabs/*/pull/12")
        (node,) = enrich.detail_nodes(masked)
        self.assertEqual(node["clause"]["url"], {"op": "prefix", "value": "github.com/AcmeLabs/*"})
        # the root clause is exact: it does not swallow the pages below it
        (root,) = enrich.detail_nodes(self.classify("google-chrome", "", tab=self.tab("https://github.com/")).facets)
        deeper = self.classify("google-chrome", "", tab=self.tab("https://github.com/AcmeLabs/atlas")).facets
        self.assertFalse(local_match(root["clause"], deeper))

    def test_masked_nodes_end_at_the_masked_segment_and_stay_disjoint_from_their_siblings(self):
        """A masked url's node is a prefix up to its first ``*``: it never takes the urls that another node of the domain shows
        (a commit whose sha is masked belongs to its repository's node, not to a "masked paths" node)."""
        commit = self.classify("google-chrome", "", tab=self.tab("https://github.com/AcmeLabs/atlas/commit/9f8e7d6c5b4a39281706f5e4d3c2b1a0")).facets
        self.assertEqual(commit["url"], "https://github.com/AcmeLabs/atlas/commit/*")
        (repo,) = enrich.detail_nodes(commit)
        self.assertEqual(repo["clause"]["url"], {"op": "prefix", "value": "github.com/AcmeLabs/atlas"})
        masked = self.classify("google-chrome", "", tab=self.tab("https://github.com/AcmeLabs/payment-gateway-server")).facets
        (long_node,) = enrich.detail_nodes(masked)
        self.assertFalse(local_match(long_node["clause"], commit), "the masked node does not reach into another repository")
        self.assertFalse(local_match(repo["clause"], masked))
        other_owner = self.classify("google-chrome", "", tab=self.tab("https://github.com/robinlee/payment-gateway-service")).facets
        (other_node,) = enrich.detail_nodes(other_owner)
        self.assertEqual(other_node["label"], "robinlee/* (long or masked paths)")
        self.assertFalse(local_match(long_node["clause"], other_owner))
        # a generic site whose second segment is masked: the node ends there and stays apart from the named sibling
        doc = self.classify("google-chrome", "", tab=self.tab("https://docs.google.com/document/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms")).facets
        (doc_node,) = enrich.detail_nodes(doc)
        self.assertEqual(doc_node["clause"]["url"], {"op": "prefix", "value": "docs.google.com/document/*"})
        named = self.classify("google-chrome", "", tab=self.tab("https://docs.google.com/document/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/edit")).facets
        self.assertFalse(local_match(doc_node["clause"], named))
        first = self.classify("google-chrome", "", tab=self.tab("https://notion.so/Aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/x")).facets
        (first_node,) = enrich.detail_nodes(first)
        self.assertEqual((first_node["label"], first_node["clause"]["url"]), ("Long or masked paths", {"op": "prefix", "value": "notion.so/*"}))

    def test_masked_segment_gives_no_url_detail_node_for_that_segment(self):
        f = self.classify("google-chrome", "", tab=self.tab("https://docs.google.com/document/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/edit")).facets
        self.assertEqual(f["url"], "https://docs.google.com/document/d/*/edit")
        (node,) = enrich.detail_nodes(f)
        self.assertEqual(node["clause"]["url"]["value"], "docs.google.com/document/d")

    def test_chrome_unmatched_connected_and_not(self):
        a = self.classify("google-chrome", "Secret page - Google Chrome", _browser_connected=True)
        self.assertEqual((a.label, a.ctx_key), ("Chrome (unmatched)", "chrome|unmatched"))
        self.assertNotIn("title", a.facets)
        self.assertNotIn("url", a.facets)
        self.assertEqual(enrich.context_clause(a.facets), {"app": "chrome", "domain": "(unmatched)"})
        self.assertNotIn("title", self.classify("google-chrome", "Secret page - Google Chrome").facets)
        cfg = make_cfg(store_unmatched_browser_titles=True)
        off = enrich.classify(self.win("google-chrome", "Some page - Google Chrome"), None, cfg)
        self.assertEqual(off.ctx_key, "chrome|unmatched")
        self.assertEqual(off.facets["title"], "Some page")
        on = enrich.classify(self.win("google-chrome", "Some page - Google Chrome", _browser_connected=True), None, cfg)
        self.assertNotIn("title", on.facets)  # connected beats the opt-in: the tab data is the authority

    def test_chrome_internal_or_non_http_tab_is_unmatched(self):
        for url in (None, "chrome://settings", "file:///x.pdf", "javascript:alert(1)", "", 5):
            a = self.classify("google-chrome", "Settings - Google Chrome", tab=self.tab(url, None))
            self.assertEqual(a.ctx_key, "chrome|unmatched", url)
            self.assertNotIn("url", a.facets)
            self.assertNotIn("title", a.facets)

    def test_firefox_is_unmatched_and_title_needs_opt_in(self):
        a = self.classify("firefox", "Example — Mozilla Firefox")
        self.assertEqual((a.app, a.ctx_key, a.label), ("firefox", "firefox|unmatched", "Firefox (unmatched)"))
        self.assertNotIn("title", a.facets)
        on = enrich.classify(self.win("firefox", "Example - Mozilla Firefox"), None, make_cfg(store_unmatched_browser_titles=True))
        self.assertEqual(on.facets["title"], "Example")

    def test_teams_rows(self):
        a = self.classify(f"crx_{TEAMS_ID}", "(3) Chat | Jane Doe | Contoso | Microsoft Teams")
        self.assertEqual((a.app, a.ctx_key, a.label), ("teams", "teams|chat=Jane Doe", "Teams · Jane Doe"))
        self.assertEqual(a.facets["section"], "chat")
        self.assertEqual(a.facets["chat"], "Jane Doe")
        self.assertEqual(enrich.context_clause(a.facets), {"app": "teams", "chat": "Jane Doe"})
        a = self.classify(f"crx_{TEAMS_ID}", "General | Engineering | Microsoft Teams")
        self.assertEqual((a.ctx_key, a.label), ("teams|channel=Engineering/General", "Teams · Engineering/General"))
        self.assertEqual(enrich.context_clause(a.facets), {"app": "teams", "team": "Engineering", "channel": "General"})
        a = self.classify(f"crx_{TEAMS_ID}", "Calendario | Microsoft Teams")
        self.assertEqual((a.ctx_key, a.label), ("teams|section=calendar", "Teams · Calendar"))
        self.assertEqual(enrich.context_clause(a.facets), {"app": "teams", "section": "calendar"})
        a = self.classify(f"crx_{TEAMS_ID}", "Weekly firmware sync | Microsoft Teams")
        self.assertEqual(a.facets["section"], "meeting")
        self.assertEqual(a.facets["meeting"], "Weekly firmware sync")
        self.assertEqual(a.ctx_key, "teams|section=meeting")

    def test_teams_raw_title_is_never_stored(self):
        raw = "Chat | Jane Doe | Contoso | Microsoft Teams"
        for a in (self.classify(f"crx_{TEAMS_ID}", raw), self.classify("teams-for-linux", raw),
                  self.classify("google-chrome", "x", tab=self.tab("https://teams.microsoft.com/v2/", raw))):
            self.assertEqual(a.app, "teams")
            for key in ("title", "page_title", "url", "tenant"):
                self.assertNotIn(key, a.facets)
            self.assertNotIn("Contoso", json.dumps(a.facets))
            self.assertNotIn("Microsoft Teams", json.dumps(a.facets))

    def test_teams_by_tab_domain(self):
        for url in ("https://teams.microsoft.com/v2/", "https://teams.cloud.microsoft/"):
            a = self.classify("google-chrome", "x - Google Chrome", tab=self.tab(url, "Chat | Jane Doe | Microsoft Teams"))
            self.assertEqual(a.ctx_key, "teams|chat=Jane Doe", url)

    def test_outlook_rows_never_store_subject_or_account(self):
        a = self.classify(f"crx_{OUTLOOK_ID}", "Quarterly numbers - Jane Doe - Outlook")
        self.assertEqual((a.app, a.ctx_key, a.label), ("outlook", "outlook|section=other", "Outlook \u00b7 Other"))
        a = self.classify(f"crx_{OUTLOOK_ID}", "Correo - Jane Doe - Outlook")
        self.assertEqual(a.ctx_key, "outlook|section=mail")
        self.assertNotIn("Jane", json.dumps(a.facets))
        self.assertNotIn("title", a.facets)
        owa = self.classify("google-chrome", "x", tab=self.tab("https://outlook.office.com/calendar/view/week", "Calendar - Jane Doe - Outlook"))
        self.assertEqual(owa.ctx_key, "outlook|section=calendar")
        self.assertEqual(enrich.context_clause(owa.facets), {"app": "outlook", "section": "calendar"})

    def test_terminal_cwd_from_prompt_title(self):
        a = enrich.classify(self.win("org.gnome.Ptyxis", f"me@{LOCAL_HOST}:/tmp"), None, self.cfg)
        self.assertEqual((a.app, a.ctx_key, a.label), ("terminal", f"terminal|cwd={os.path.realpath('/tmp')}",
                                                         f"Terminal · {os.path.realpath('/tmp')}"))
        self.assertEqual(a.facets["title"], f"me@{LOCAL_HOST}:/tmp")
        self.assertEqual(enrich.context_clause(a.facets), {"app": "terminal", "cwd": os.path.realpath("/tmp")})

    def test_terminal_repo_and_branch_from_cwd(self):
        repo = self.make_repo("projects/atlas", "ref: refs/heads/main\n")
        sub = repo / "src"
        sub.mkdir()
        a = self.classify("org.gnome.Ptyxis", f"me@{LOCAL_HOST}:{sub}")
        self.assertEqual(a.facets["cwd"], str(sub.resolve()))
        self.assertEqual(a.facets["repo_path"], str(repo.resolve()))
        self.assertEqual(a.facets["branch"], "main")

    def test_terminal_unknown_cwd_and_remote(self):
        for title in ("✳ Fix the build — claude", "vim main.c", "", "me@build-server.example:~/src"):
            a = self.classify("kitty", title)
            self.assertEqual((a.ctx_key, a.label), ("terminal|cwd=(unknown)", "Terminal · (unknown)"), title)
        # a non-prompt title can hold a command line with secrets: not stored by default
        self.assertNotIn("title", self.classify("kitty", "psql postgres://u:secret@h/db").facets)
        self.assertIn("title", enrich.classify(self.win("kitty", "psql x"), None, make_cfg(store_all_terminal_titles=True)).facets)

    def test_terminal_inference_from_recent_context(self):
        recent = {"cwd": "/tmp", "repo_path": None, "branch": "main", "age_s": 30}
        a = self.classify("alacritty", "Alacritty", _recent_repo=recent)
        self.assertEqual(a.ctx_key, f"terminal|cwd={os.path.realpath('/tmp')}")
        self.assertEqual(a.label, f"Terminal · {os.path.realpath('/tmp')} (inferred)")
        self.assertEqual(a.facets["branch"], "main")
        stale = self.classify("alacritty", "Alacritty", _recent_repo={**recent, "age_s": 601})
        self.assertEqual(stale.ctx_key, "terminal|cwd=(unknown)")
        self.assertEqual(self.classify("alacritty", "x", _recent_repo={"cwd": "/tmp"}).ctx_key, "terminal|cwd=(unknown)")
        # a real title beats inference, and a remote shell is never inferred
        real = self.classify("alacritty", f"me@{LOCAL_HOST}:/etc", _recent_repo=recent)
        self.assertNotIn("(inferred)", real.label)
        remote = self.classify("alacritty", "me@build-server.example:~", _recent_repo=recent)
        self.assertEqual(remote.ctx_key, "terminal|cwd=(unknown)")

    def test_terminal_command_is_argv0_basename_only(self):
        terminal.set_proc_reader(lambda pid, tp: {"cwd": "/tmp", "command": "/usr/bin/ssh -i /home/me/.ssh/key user@host", "how": "tty-atime"})
        a = self.classify("org.gnome.Ptyxis", "✳ session — claude")
        self.assertEqual(a.facets["command"], "ssh")
        self.assertEqual(a.facets["cwd"], os.path.realpath("/tmp"))
        self.assertNotIn("/home/me", json.dumps(a.facets))
        self.assertNotIn("key", a.facets["command"])
        off = enrich.classify(self.win("org.gnome.Ptyxis", "x"), None, make_cfg(terminal_proc_enrich=False))
        self.assertNotIn("command", off.facets)

    def test_terminal_proc_reader_failures_degrade(self):
        def boom(pid, tp):
            raise PermissionError("EACCES")
        terminal.set_proc_reader(boom)
        self.assertEqual(self.classify("kitty", "x").ctx_key, "terminal|cwd=(unknown)")
        terminal.set_proc_reader(lambda pid, tp: "garbage")
        self.assertEqual(self.classify("kitty", "x").ctx_key, "terminal|cwd=(unknown)")
        terminal.set_proc_reader(lambda pid, tp: {"cwd": "relative\x00", "command": None})
        self.assertEqual(self.classify("kitty", "x").ctx_key, "terminal|cwd=(unknown)")

    def test_other_and_files_rows(self):
        a = self.classify("Slack", "general | Acme - Slack")
        self.assertEqual((a.app, a.label, a.ctx_key), ("other", "Slack", "other|wm=Slack"))
        self.assertEqual(a.facets["title"], "general | Acme - Slack")
        self.assertEqual(enrich.context_clause(a.facets), {"app": "other", "wm_class": "Slack"})
        self.assertEqual(self.classify("gnome-system-monitor", "x").label, "Gnome System Monitor")
        self.assertEqual(self.classify("org.gnome.Calculator", "x").label, "Calculator")
        f = self.classify("org.gnome.Nautilus", "Documents")
        self.assertEqual((f.app, f.ctx_key), ("files", "files|wm=org.gnome.Nautilus"))
        self.assertEqual(self.classify(None, "Mystery").ctx_key, "other|wm=unknown")
        self.assertEqual(self.classify(None, "x", app_id="org.example.App").ctx_key, "other|wm=org.example.App")

    def test_other_detail_node_is_a_title_contains_escape_hatch(self):
        a = self.classify("Slack", "⠋ (3) general | Acme - Slack 10:42")
        (node,) = enrich.detail_nodes(a.facets)
        self.assertEqual(node["clause"]["wm_class"], "Slack")
        self.assertEqual(node["clause"]["title"]["op"], "contains")
        self.assertTrue(local_match(node["clause"], a.facets))
        self.assertEqual(enrich.detail_nodes(self.classify("Slack", "").facets), [])

    def test_no_focus_idle_locked(self):
        for a in (enrich.classify(None, None, self.cfg), enrich.classify("not a dict", None, self.cfg)):
            self.assertEqual((a.app, a.label, a.ctx_key), ("other", "No focused window", "other|wm=none"))
        self.assertEqual(enrich.idle_activity().ctx_key, "idle")
        self.assertEqual(enrich.locked_activity().label, "Locked")
        self.assertEqual(enrich.idle_activity().facets, {"app": "idle", "track": "foreground", "wp_hints": []})
        self.assertFalse(enrich.is_assignable({"app": "idle"}))
        self.assertFalse(enrich.is_assignable("locked"))
        self.assertTrue(enrich.is_assignable({"app": "vscode"}))

    def test_meeting_activity(self):
        a = enrich.meeting_activity("teams", "Weekly sync", self.cfg)
        self.assertEqual((a.app, a.label, a.ctx_key), ("meeting", "Meeting · Weekly sync", "meeting|teams|Weekly sync"))
        self.assertEqual(a.facets["track"], "meeting")
        self.assertEqual(a.facets["meeting_app"], "teams")
        self.assertEqual(enrich.context_clause(a.facets), {"app": "meeting", "meeting_app": "teams", "meeting": "Weekly sync"})
        self.assertEqual(enrich.meeting_activity("weird", None, self.cfg).ctx_key, "meeting|other|Call")
        self.assertEqual(enrich.meeting_activity("MANUAL", "Hardware review", self.cfg).facets["meeting_app"], "manual")
        self.assertEqual(enrich.detail_nodes(a.facets), [])

    def test_meeting_title_redaction(self):
        cfg = make_cfg(redact_title_globs=["*layoff*"])
        a = enrich.meeting_activity("teams", "Q4 Layoff planning", cfg)
        self.assertEqual(a.facets["meeting"], "Private meeting")
        self.assertNotIn("ayoff", json.dumps(a.facets) + a.label + a.ctx_key)

    def test_meeting_proposed_clause(self):
        f = enrich.meeting_activity("teams", "Weekly sync 2026-12-03", self.cfg).facets
        self.assertEqual(enrich.meeting_proposed_clause(f), {"app": "meeting", "meeting": {"op": "glob", "value": "Weekly sync *"}})
        self.assertIsNone(enrich.meeting_proposed_clause(enrich.meeting_activity("teams", "Call", self.cfg).facets))
        self.assertIsNone(enrich.meeting_proposed_clause(enrich.meeting_activity("teams", None, self.cfg).facets))
        self.assertIsNone(enrich.meeting_proposed_clause({"app": "vscode"}))

    def test_a_proposed_meeting_rule_keeps_the_whole_title_with_its_changing_parts_as_wildcards(self):
        """Not the longest digit-free chunk: "Sprint 42 review" must not become "every meeting that contains Sprint"."""
        from kiply import rules

        def proposed(title):
            return enrich.meeting_proposed_clause(enrich.meeting_activity("teams", title, self.cfg).facets)

        def facets(title, app="zoom"):
            return enrich.meeting_activity(app, title, self.cfg).facets

        p = proposed("Sprint 42 review")
        self.assertEqual(p, {"app": "meeting", "meeting": {"op": "glob", "value": "Sprint * review"}})
        self.assertTrue(rules.clause_matches(p, facets("Sprint 43 review")), "next sprint, in another app")
        for other in ("Sprint planning", "Sprint 42 retro", "Sprint review"):
            self.assertFalse(rules.clause_matches(p, facets(other)), other)
        self.assertEqual(proposed("Weekly sync"), {"app": "meeting", "meeting": "Weekly sync"}, "nothing changes: the title")
        self.assertTrue(rules.clause_matches(proposed("Weekly sync"), facets("weekly SYNC")))
        self.assertFalse(rules.clause_matches(proposed("Weekly sync"), facets("Weekly sync retro")))
        self.assertEqual(proposed("Standup 09:30 - 2026-12-03")["meeting"]["value"], "Standup * - *")
        self.assertEqual(proposed("Review [draft]? 3*")["meeting"]["value"], "Review [[]draft][?] *[*]", "glob characters are literal")
        for title in ("1:1", "Q4", "2026-12-03", "Call 3", " - 12 -"):
            self.assertIsNone(proposed(title), title)
        self.assertIsNone(proposed("1 " + "Weekly ? " * 22), "too long once its glob characters are escaped")
        for title in ("Sprint 42 review", "Weekly sync", "Standup 09:30 - 2026-12-03", "Review [draft]? 3*", "APEX-17 kickoff",
                      "Retro (v2.3)", "Plan 2027/Q1"):
            p = proposed(title)
            rules.validate_clauses([p])
            self.assertTrue(rules.clause_matches(p, facets(title)), title)


class PrivacyTests(EnrichCase):
    def assertPrivate(self, a):
        self.assertEqual((a.app, a.label, a.ctx_key, a.redacted), ("private", "Private", "private", True))
        self.assertEqual(a.facets, {"app": "private", "track": "foreground", "wp_hints": []})
        self.assertEqual(enrich.context_clause(a.facets), {"app": "private"})

    def test_ignore_apps_substring_case_insensitive(self):
        self.assertPrivate(self.classify("Bitwarden", "Vault"))
        self.assertPrivate(self.classify(None, "x", app_id="org.keepassxc.KeePassXC"))
        self.assertPrivate(self.classify("something-1Password-thing", "x"))
        self.assertNotEqual(self.classify("code", "x").app, "private")

    def test_empty_ignore_entries_do_not_match_everything(self):
        cfg = make_cfg(ignore_apps=["", "  "], ignore_domains=[""], redact_title_globs=[""], no_title_apps=[""])
        a = enrich.classify(self.win("Slack", "hi"), None, cfg)
        self.assertEqual(a.app, "other")
        self.assertIn("title", a.facets)

    def test_ignore_domains_is_a_label_suffix_match(self):
        for url in ("https://bitwarden.com/", "https://vault.bitwarden.com/#/vault", "https://accounts.google.com/signin"):
            self.assertPrivate(self.classify("google-chrome", "x", tab=self.tab(url)))
        self.assertEqual(self.classify("google-chrome", "x", tab=self.tab("https://notbitwarden.com/")).app, "chrome")
        self.assertEqual(self.classify("google-chrome", "x", tab=self.tab("https://bitwarden.com.evil.io/")).app, "chrome")
        cfg = make_cfg(ignore_domains=["*.Corp.Example."])
        self.assertPrivate(enrich.classify(self.win("google-chrome", "x"), self.tab("https://wiki.corp.example/x"), cfg))

    def test_ignored_domain_on_a_pwa_and_a_teams_tab(self):
        cfg = make_cfg(ignore_domains=["web.example.com", "teams.microsoft.com"])
        self.assertPrivate(enrich.classify(self.win(f"crx_{UNKNOWN_ID}", "x"), self.tab("https://web.example.com/a"), cfg))
        self.assertPrivate(enrich.classify(self.win("google-chrome", "x"), self.tab("https://teams.microsoft.com/v2/", "Chat | A | Microsoft Teams"), cfg))

    def test_redact_title_globs_see_the_whole_stored_title(self):
        # titles are stored up to 512 characters: a glob that only looked at the first 300 let the rest be stored
        cfg = make_cfg(redact_title_globs=["*salary*"])
        title = "x" * 305 + "salary review" + "y" * 100
        self.assertEqual(title.index("salary"), 305)
        self.assertPrivate(enrich.classify(self.win("Slack", title), None, cfg))
        self.assertTrue(policy.get_policy(cfg).title_redacted(title))
        tab = self.tab("https://example.com/", "z" * 400 + " salary")
        self.assertPrivate(enrich.classify(self.win("google-chrome", "x - Google Chrome"), tab, cfg))

    def test_redact_title_globs_are_fnmatch_not_regex(self):
        cfg = make_cfg(redact_title_globs=["*Salary*", "secret?plan", "(foo|bar)", "a.*b"])
        self.assertPrivate(enrich.classify(self.win("code", "salary.xlsx - hr - Visual Studio Code"), None, cfg))
        self.assertPrivate(enrich.classify(self.win("Slack", "Secret Plan"), None, cfg))
        self.assertPrivate(enrich.classify(self.win("Slack", "(foo|bar)"), None, cfg))  # literal text, not alternation
        self.assertEqual(enrich.classify(self.win("Slack", "foo"), None, cfg).app, "other")
        self.assertEqual(enrich.classify(self.win("Slack", "aXXb"), None, cfg).app, "other")  # '.' is not a regex dot
        self.assertPrivate(enrich.classify(self.win("Slack", "a.xb"), None, cfg))  # glob '*' covers the rest
        tab_hit = enrich.classify(self.win("google-chrome", "x - Google Chrome"), self.tab("https://example.com/", "My salary"), cfg)
        self.assertPrivate(tab_hit)
        teams_hit = enrich.classify(self.win(f"crx_{TEAMS_ID}", "Chat | Salary talks | Microsoft Teams"), None, cfg)
        self.assertPrivate(teams_hit)

    def test_incognito_markers(self):
        for title in ("News - Google Chrome (Incognito)", "News - Microsoft Edge [InPrivate]", "x — Mozilla Firefox Private Browsing",
                      "News - Google Chrome (Incógnito)", "Hola - Navegación privada de Mozilla Firefox"):
            wm = "firefox" if "Firefox" in title else "google-chrome"
            self.assertPrivate(self.classify(wm, title, _browser_connected=True))
        self.assertPrivate(self.classify("google-chrome", "x", tab=self.tab(None, None, incognito=True)))
        self.assertPrivate(self.classify("google-chrome", "x", tab=self.tab("https://example.com/a", "t", incognito=True)))
        # the marker only matters for browser windows: a file called incognito.py is not private
        self.assertEqual(self.classify("code", "incognito.py - atlas - Visual Studio Code").app, "vscode")

    def test_kiply_ui_is_not_counted(self):
        for url in ("http://127.0.0.1:8731/", "http://localhost:8731/#/day"):
            a = self.classify("google-chrome", "Kiply - Google Chrome", tab=self.tab(url, "Kiply"))
            self.assertEqual((a.app, a.label, a.ctx_key, a.redacted), ("kiply", "Kiply (not counted)", "kiply", True))
            self.assertEqual(a.facets, {"app": "kiply", "track": "foreground", "wp_hints": []})
            self.assertFalse(enrich.is_assignable(a.facets))
        other_port = self.classify("google-chrome", "x", tab=self.tab("http://localhost:3000/", "Dev"))
        self.assertEqual(other_port.ctx_key, "chrome|domain=localhost")
        cfg = make_cfg()
        cfg["server"] = {"port": 9000}
        self.assertEqual(enrich.classify(self.win("google-chrome", "x"), self.tab("http://127.0.0.1:9000/"), cfg).ctx_key, "kiply")
        self.assertEqual(enrich.classify(self.win("google-chrome", "x"), self.tab("http://127.0.0.1:8731/"), cfg).app, "chrome")
        self.assertEqual(self.classify("google-chrome", "x", tab=self.tab("http://evil.example/:8731")).app, "chrome")

    def test_no_title_apps_drop_title_like_facets_only(self):
        cfg = make_cfg(no_title_apps=["code", "slack"])
        a = enrich.classify(self.win("code", "main.c - atlas - Visual Studio Code"), None, cfg)
        self.assertNotIn("title", a.facets)
        self.assertNotIn("file", a.facets)
        self.assertEqual(a.facets["project"], "atlas")
        b = enrich.classify(self.win("Slack", "general - Slack"), None, cfg)
        self.assertNotIn("title", b.facets)
        self.assertEqual(b.ctx_key, "other|wm=Slack")

    def test_no_title_domains_keep_the_domain_only(self):
        cfg = make_cfg(no_title_domains=["wiki.acme.example"])
        a = self.classify("google-chrome", "x", cfg=cfg, tab=self.tab("https://wiki.acme.example/space/page", "Harbor launch plan - Wiki"))
        self.assertEqual(a.ctx_key, "chrome|domain=wiki.acme.example")
        self.assertEqual(a.facets["domain"], "wiki.acme.example")
        for key in ("url", "title", "page_title"):
            self.assertNotIn(key, a.facets)
        self.assertNotIn("Harbor", json.dumps(a.facets))
        sub = self.classify("google-chrome", "x", cfg=cfg, tab=self.tab("https://docs.wiki.acme.example/x", "Mail"))
        self.assertNotIn("url", sub.facets)

    def test_private_activity_carries_nothing_about_the_window(self):
        a = self.classify("Bitwarden", "Vault - master password hint", app_id="com.bitwarden.desktop")
        self.assertNotIn("wm_class", a.facets)
        self.assertNotIn("pid", a.facets)
        self.assertNotIn("Bitwarden", json.dumps(a.facets) + a.label)

    def test_hints_never_come_from_redacted_text(self):
        enrich.set_known_project_identifiers(["APEX"])
        cfg = make_cfg(redact_title_globs=["*secret*"])
        a = enrich.classify(self.win("Slack", "secret APEX-17"), None, cfg)
        self.assertEqual(a.facets["wp_hints"], [])
        teams = self.classify(f"crx_{TEAMS_ID}", "Chat | APEX-9 stuff | Microsoft Teams")
        self.assertEqual(teams.facets["wp_hints"], [{"kind": "key", "value": "APEX-9", "source": "title"}])  # chat is a stored facet

    def test_wp_hints_always_present(self):
        for a in (self.classify("code", "x"), self.classify("Bitwarden", ""), enrich.idle_activity(),
                  enrich.meeting_activity("teams", "x", self.cfg), enrich.classify(None, None, self.cfg)):
            self.assertIsInstance(a.facets["wp_hints"], list)


class PrivateWindowLocaleTests(EnrichCase):
    """PRV-009: the title of a private window is recognised in every locale, and a title is never stored when the
    browser name is followed by anything but the plain form. Strings come from the Chrome locale packs and the Firefox
    language packs installed on the development machine (window title templates for Linux), not from memory."""

    # (locale, text Chrome appends to "<page> - Google Chrome" in an Incognito window)
    CHROME_INCOGNITO = (("en", "(Incognito)"), ("de", "(Anonym)"), ("fr", "(Navigation privée)"), ("pt-BR", "(Modo anônimo)"),
                        ("pt-PT", "(Navegação anónima)"), ("ru", "(инкогнито)"), ("ja", "（シークレット モード）"),
                        ("zh-CN", "（无痕模式）"), ("zh-TW", "(無痕模式)"), ("ko", "(시크릿 모드)"), ("tr", "(Gizli mod)"),
                        ("hu", "(Inkognitó mód)"), ("cs", "(Anonymní režim)"), ("it", "(In incognito)"), ("es", "(Incógnito)"),
                        ("sv", "(Inkognito)"), ("uk", "(Анонімний перегляд)"), ("ar", "(التصفح المتخفي)"), ("he", "(אנונימי)"),
                        ("th", "(โหมดไม่ระบุตัวตน)"), ("vi", "(Ẩn danh)"))
    CHROME_GUEST = ("(Guest)", "(Gast)", "(invité)", "(invitado)", "(visitante)", "(гость)", "（ゲスト）", "（访客）", "(Misafir)")
    # Firefox "browser-main-private-window-title" ([other] variant): title tail of a private window
    FIREFOX_PRIVATE = ("Mozilla Firefox Private Browsing", "Mozilla Firefox Privater Modus", "Navigation privée de Mozilla Firefox",
                       "Mozilla Firefox Navigazione anonima", "Mozilla Firefox — navegação privativa", "Приватный просмотр Mozilla Firefox",
                       "Mozilla Firefox プライベートブラウジング", "Mozilla Firefox 隐私浏览", "Mozilla Firefox Gizli Gezinti",
                       "Mozilla Firefox 사생활 보호 모드", "Mozilla Firefox Navegación privada", "Mozilla Firefox-privénavigatie",
                       "Mozilla Firefox — tryb prywatny", "Mozilla Firefox Privat surfning", "Mozilla Firefox — Yksityinen selaus")

    def setUp(self):
        super().setUp()
        self.opt_in = make_cfg(store_unmatched_browser_titles=True)

    def chrome(self, suffix, cfg=None, wm="google-chrome", product="Google Chrome"):
        return enrich.classify(self.win(wm, f"SENTPAGE - {product} {suffix}"), None, cfg or self.opt_in)

    def assert_private(self, a, what):
        self.assertEqual(a.app, "private", what)
        self.assertEqual(a.ctx_key, "private", what)
        for key in ("title", "page_title", "url", "wm_class", "app_id", "domain"):
            self.assertNotIn(key, a.facets, what)

    def test_chrome_incognito_titles_in_every_locale_are_private(self):
        for loc, suffix in self.CHROME_INCOGNITO:
            self.assert_private(self.chrome(suffix), loc)

    def test_chrome_guest_sessions_are_private(self):
        for suffix in self.CHROME_GUEST:
            self.assert_private(self.chrome(suffix), suffix)

    def test_other_chromium_browsers_and_a_profile_after_the_mode(self):
        for wm, product, suffix in (("brave-browser", "Brave", "(Private)"), ("opera", "Opera", "(Private)"),
                                    ("vivaldi-stable", "Vivaldi", "(Private)"), ("chromium", "Chromium", "(Incognito)"),
                                    ("microsoft-edge", "Microsoft Edge", "(InPrivate)"), ("google-chrome-beta", "Google Chrome Beta", "(Incognito)"),
                                    ("google-chrome", "Google Chrome", "(Anonym) - Work")):
            self.assert_private(self.chrome(suffix, wm=wm, product=product), f"{product} {suffix}")

    def test_an_unknown_mode_group_after_the_browser_name_fails_closed(self):
        self.assert_private(self.chrome("(Xyzzy mode)"), "unknown")
        self.assert_private(self.chrome("(Xyzzy mode)", cfg=self.cfg), "unknown, titles not opted in")

    def test_firefox_private_windows_in_every_locale_store_nothing(self):
        for tail in self.FIREFOX_PRIVATE:
            a = enrich.classify(self.win("firefox", f"SENTPAGE — {tail}"), None, self.opt_in)
            self.assertNotIn("SENTPAGE", json.dumps(a.facets) + a.label + a.ctx_key, tail)
            self.assertEqual(a.app, "private", tail)

    def test_firefox_in_an_unknown_locale_or_fork_stores_no_title(self):
        for title in ("SENTPAGE — Mozilla Firefox Zzz Modus", "SENTPAGE — Zzz Mozilla Firefox", "SENTPAGE — LibreWolf Zzz",
                      "SENTPAGE — Mozilla Firefox — zzz profile"):
            a = enrich.classify(self.win("firefox", title), None, self.opt_in)
            self.assertNotIn("SENTPAGE", json.dumps(a.facets) + a.label + a.ctx_key, title)

    def test_ordinary_windows_are_still_stored_and_not_private(self):
        for title in ("Private equity - Wikipedia", "Guest list - Docs", "Anonymous (TV series)", "Gizli bahçe", "Opera (disambiguation)",
                      "Google Chrome (64-bit) download", "Inkognito Tour (2019)"):
            a = enrich.classify(self.win("google-chrome", f"{title} - Google Chrome"), None, self.opt_in)
            self.assertEqual((a.app, a.facets["title"]), ("chrome", title), title)
        a = enrich.classify(self.win("google-chrome", "Page - Google Chrome - Work"), None, self.opt_in)
        self.assertEqual(a.facets["title"], "Page")  # a profile name is not a mode
        a = enrich.classify(self.win("firefox", "Page — Mozilla Firefox"), None, self.opt_in)
        self.assertEqual((a.app, a.facets["title"]), ("firefox", "Page"))

    def test_the_tab_path_is_unchanged_for_a_plain_window(self):
        a = self.classify("google-chrome", "Page - Google Chrome", tab=self.tab("https://example.com/a", "Page"))
        self.assertEqual((a.app, a.facets["title"]), ("chrome", "Page"))


class UrlSecretShapeTests(EnrichCase):
    """PRV-007 at classifier level: the masked url of the foreground and the inventory path carries no path secret."""

    URLS = (
        ("https://app.example.com/invite/v2.local.AbCdEfGhIjKlMnOpQrStUv", "AbCdEfGh"),
        ("https://app.example.com/s/c2VudHNlY3JldHRva2VuMDEyMw==", "c2VudHNl"),
        ("https://app.example.com/home;jsessionid=SENTJSESSIONABCDEF0123456789", "SENTJSESSION"),
        ("https://app.example.com/oauth/redirect/https%3A%2F%2Fx.example%2Fcb%3Fcode%3DSENT_ENCQ", "SENT_ENCQ"),
    )

    def test_foreground_and_active_tab_urls_carry_no_secret_shaped_segment(self):
        for url, secret in self.URLS:
            fg = self.classify("google-chrome", "x - Google Chrome", tab=self.tab(url, "Page"))
            inv = enrich.classify_tab(self.tab(url, "Page"), {"id": 1}, self.cfg)
            for a in (fg, inv):
                self.assertNotIn(secret, json.dumps(a.facets) + a.label + a.ctx_key, url)
                self.assertTrue(a.facets["url"].startswith("https://app.example.com/"), url)

    def test_pull_request_evidence_still_comes_through(self):
        a = self.classify("google-chrome", "x - Google Chrome",
                          tab=self.tab("https://github.com/owner/repo.name/pull/5/files?x=1#y", "PR five"))
        self.assertEqual(a.facets["url"], "https://github.com/owner/repo.name/pull/5")


class TerminalPromptTitleTests(EnrichCase):
    """PRV-008: a prompt-shaped title is stored only when everything after ``user@host:`` is a working directory."""

    def setUp(self):
        super().setUp()
        import pwd
        self.user = pwd.getpwuid(os.getuid()).pw_name  # the title's own user: a made-up one hides the cwd leak
        self.home = self.root / "home"
        (self.home / "proj").mkdir(parents=True)
        (self.home / "My  Projects" / "x").mkdir(parents=True)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tails(self, host):
        return (f"{self.user}@{host}:~/proj$ export API_TOKEN=SENT_TOK_A",
                f"{self.user}@{host}:~/proj ; curl -H 'Authorization: Bearer SENT_TOK_B' https://x.example",
                f"{self.user}@{host}: ~/proj - mysql -u root -pSENT_TOK_C",
                f"{self.user}@{host}:{self.home}/proj$ psql postgres://u:SENT_TOK_D@h/db",
                f"{self.user}@{host}:/srv/app && SENT_TOK_E=1 ./run.sh",
                f"{self.user}@{host}:~/proj | grep SENT_TOK_F")

    def test_text_after_the_directory_is_stored_nowhere_for_a_local_host(self):
        for title in self.tails(LOCAL_HOST):
            a = self.classify("org.gnome.Ptyxis", title)
            blob = json.dumps(a.facets) + a.label + a.ctx_key
            self.assertNotIn("SENT_TOK", blob, title)
            self.assertNotIn("title", a.facets, title)
            self.assertEqual(a.ctx_key, "terminal|cwd=(unknown)", title)
            self.assertEqual(enrich.context_clause(a.facets), {"app": "terminal", "cwd": "(unknown)"}, title)

    def test_text_after_the_directory_is_stored_nowhere_for_a_remote_host(self):
        for title in self.tails("build-server.example"):
            a = self.classify("org.gnome.Ptyxis", title)
            self.assertNotIn("SENT_TOK", json.dumps(a.facets) + a.label + a.ctx_key, title)
            self.assertNotIn("title", a.facets, title)
            self.assertEqual(a.ctx_key, "terminal|cwd=(unknown)", title)

    def test_a_polluted_title_cannot_become_the_inferred_directory_of_the_next_window(self):
        polluted = self.classify("org.gnome.Ptyxis", f"{self.user}@{LOCAL_HOST}:~/proj$ export API_TOKEN=SENT_TOK_A")
        recent = {"cwd": polluted.facets["cwd"], "age_s": 5}
        nxt = self.classify("org.gnome.Ptyxis", "vim main.c", _recent_repo=recent)
        self.assertNotIn("SENT_TOK", json.dumps(nxt.facets) + nxt.label + nxt.ctx_key)

    def test_plain_prompt_titles_are_still_stored_and_still_give_the_directory(self):
        home = os.path.realpath(self.home)
        cases = [
            (f"{self.user}@{LOCAL_HOST}:~/proj", f"{home}/proj"),
            (f"{self.user}@{LOCAL_HOST}: ~/proj", f"{home}/proj"),
            (f"{self.user}@{LOCAL_HOST}:/tmp", os.path.realpath("/tmp")),
            (f"{self.user}@localhost:/home/rlee@corp.example/projects/atlas", os.path.realpath("/home/rlee@corp.example/projects/atlas")),
            (f"{self.user}@{LOCAL_HOST}:{self.home}/My  Projects/x", f"{home}/My  Projects/x"),  # an existing directory may hold spaces
        ]
        for title, cwd in cases:
            a = self.classify("org.gnome.Ptyxis", title)
            self.assertEqual(a.facets["cwd"], cwd, title)
            self.assertEqual(a.facets["title"], enrich_clean(title), title)

    def test_a_remote_prompt_with_a_plain_path_keeps_its_title_but_never_a_cwd(self):
        a = self.classify("org.gnome.Ptyxis", f"{self.user}@build-server.example:~/src/x")
        self.assertEqual(a.facets["title"], f"{self.user}@build-server.example:~/src/x")
        self.assertEqual(a.facets["cwd"], "(unknown)")

    def test_a_directory_with_spaces_that_does_not_exist_is_not_trusted(self):
        a = self.classify("org.gnome.Ptyxis", f"{self.user}@{LOCAL_HOST}:{self.home}/No Such Dir/x")
        self.assertNotIn("title", a.facets)
        self.assertEqual(a.facets["cwd"], "(unknown)")

    def test_the_explicit_opt_in_still_stores_every_terminal_title(self):
        title = f"{self.user}@{LOCAL_HOST}:~/proj$ make"
        a = enrich.classify(self.win("org.gnome.Ptyxis", title), None, make_cfg(store_all_terminal_titles=True))
        self.assertEqual(a.facets["title"], title)


def enrich_clean(title):
    from kiply.enrich import _common as C
    return C.clean(title, C.MAX_TITLE)


class OutlookWebHostTests(EnrichCase):
    """PRV-001: every Outlook-on-the-web host is routed to the ``outlook`` app, which stores the section only."""

    SUBJECT, MAILBOX, MSG_ID = "SENT_OWA_SUBJECT", "alice@corp.example", "AAMkSENTID"
    HOSTS = ("outlook.office.com", "outlook.office365.com", "outlook.live.com", "outlook.cloud.microsoft",
             "outlook.office365.us", "outlook.office.us", "outlook-sdf.office.com", "outlook.com", "outlook-dod.office365.us",
             "attachments.outlook.office.com")
    NOT_OUTLOOK = ("outlook.evil.example", "notoutlook.office.com", "outlook.office.com.evil.example", "evil-outlook.office.com",
                   "outlook.example.com", "office.com", "login.live.com", "mail.proton.me", "owa.example.org")

    def url(self, host):
        return f"https://{host}/mail/inbox/id/{self.MSG_ID}"

    def title(self):
        return f"{self.SUBJECT} - Mail - {self.MAILBOX} - Outlook"

    def assert_nothing_stored(self, a, host):
        blob = json.dumps(a.facets) + a.label + a.ctx_key
        for needle in (self.SUBJECT, self.MAILBOX, self.MSG_ID, host):
            self.assertNotIn(needle, blob, host)
        for key in ("title", "page_title", "url", "host", "domain"):
            self.assertNotIn(key, a.facets, host)

    def test_foreground_tab_on_every_outlook_host_stores_the_section_only(self):
        for host in self.HOSTS:
            a = self.classify("google-chrome", self.title() + " - Google Chrome", tab=self.tab(self.url(host), self.title()))
            self.assertEqual((a.app, a.ctx_key, a.label), ("outlook", "outlook|section=mail", "Outlook \u00b7 Mail"), host)
            self.assert_nothing_stored(a, host)

    def test_active_inventory_tab_on_every_outlook_host_stores_the_section_only(self):
        for host in self.HOSTS:
            a = enrich.classify_tab(self.tab(self.url(host), self.title()), {"id": 3}, self.cfg)
            self.assertEqual((a.app, a.ctx_key), ("outlook", "outlook|section=mail"), host)
            self.assert_nothing_stored(a, host)

    def test_background_tab_on_every_outlook_host_keeps_no_title_or_path(self):
        for host in self.HOSTS:
            a = enrich.classify_tab(self.tab(self.url(host), self.title(), active=False), {"id": 3}, self.cfg)
            blob = json.dumps(a.facets)
            for needle in (self.SUBJECT, self.MAILBOX, self.MSG_ID):
                self.assertNotIn(needle, blob, host)
            for key in ("title", "page_title", "url"):
                self.assertNotIn(key, a.facets, host)

    def test_routing_does_not_depend_on_the_configured_no_title_list(self):
        cfg = make_cfg(no_title_domains=[])  # a persisted config of an existing install may hold any list
        a = self.classify("google-chrome", "x", tab=self.tab(self.url("outlook.cloud.microsoft"), self.title()), cfg=cfg)
        self.assertEqual(a.ctx_key, "outlook|section=mail")
        self.assert_nothing_stored(a, "outlook.cloud.microsoft")

    def test_hosts_that_only_look_like_outlook_stay_ordinary_sites(self):
        for host in self.NOT_OUTLOOK:
            a = self.classify("google-chrome", "Inbox - Google Chrome", tab=self.tab(f"https://{host}/inbox", "Inbox"))
            self.assertEqual((a.app, a.facets["domain"]), ("chrome", host), host)

    def test_an_owa_shaped_title_on_an_unknown_host_is_not_stored(self):
        # on-premises Exchange / custom tenants cannot be listed: the OWA title shape is the second line of defence
        for url in ("https://mail.corp.example/owa/", "https://mail.corp.example/mail/inbox/id/" + self.MSG_ID):
            a = self.classify("google-chrome", self.title() + " - Google Chrome", tab=self.tab(url, self.title()))
            self.assertEqual((a.app, a.ctx_key), ("outlook", "outlook|section=mail"), url)
            self.assert_nothing_stored(a, "mail.corp.example")
        t = enrich.classify_tab(self.tab("https://mail.corp.example/owa/", self.title()), {"id": 1}, self.cfg)
        self.assertEqual(t.app, "outlook")
        self.assert_nothing_stored(t, "mail.corp.example")

    def test_an_owa_shaped_window_title_without_a_tab_is_not_stored_even_when_titles_are_opted_in(self):
        cfg = make_cfg(store_unmatched_browser_titles=True)
        a = self.classify("google-chrome", self.title() + " - Google Chrome", cfg=cfg)
        self.assertEqual(a.app, "outlook")
        self.assert_nothing_stored(a, "x")

    def test_an_owa_shaped_browser_title_never_enters_the_unclassified_ring(self):
        # the ring is a tuning aid for Teams and the Outlook app: a browser title that only looks like Outlook must not put
        # a raw subject in it (the ring is in memory, but nothing was ever meant to show a subject there)
        title = "SENT_RING_SUBJECT - Outlook"  # an OWA shape that no section pattern matches: the case that reaches the ring
        self.classify("google-chrome", title + " - Google Chrome")
        self.classify("google-chrome", title + " - Google Chrome", tab=self.tab("https://mail.corp.example/owa/", title))
        enrich.classify_tab(self.tab("https://mail.corp.example/owa/", title), {"id": 1}, self.cfg)
        self.assertEqual(enrich.unclassified_titles(), [])
        # the control: the Outlook app window keeps feeding the ring, so the assertion above is able to see an entry
        self.classify(f"crx_{OUTLOOK_ID}", "Re: SENT_RING_CONTROL | Outlook")
        self.assertEqual([t["app"] for t in enrich.unclassified_titles()], ["outlook"])

    def test_ordinary_titles_that_mention_outlook_are_still_stored(self):
        for title in ("Outlook rules cheat sheet - Wikipedia", "How to fix Outlook", "Outlook", "Microsoft Outlook - Wikipedia"):
            a = self.classify("google-chrome", title + " - Google Chrome", tab=self.tab("https://example.com/a", title))
            self.assertEqual((a.app, a.facets["title"]), ("chrome", title), title)


class ClassifyTabTests(EnrichCase):
    def test_active_tab_keeps_masked_url_and_title(self):
        a = enrich.classify_tab(self.tab("https://github.com/o/r/pull/9/files", "PR 9"), None, self.cfg)
        self.assertEqual(a.ctx_key, "chrome|domain=github.com")
        self.assertEqual(a.facets["url"], "https://github.com/o/r/pull/9")
        self.assertEqual(a.facets["title"], "PR 9")
        self.assertNotIn("wm_class", a.facets)

    def test_inventory_tab_keeps_domain_only(self):
        a = enrich.classify_tab(self.tab("https://github.com/o/r/pull/9", "PR 9", active=False), {"id": 3}, self.cfg)
        self.assertEqual(a.ctx_key, "chrome|domain=github.com")
        for key in ("url", "title", "page_title"):
            self.assertNotIn(key, a.facets)
        self.assertEqual(a.facets["host"], "github.com")
        missing = enrich.classify_tab({"url": "https://example.com/x", "title": "T"}, None, self.cfg)
        self.assertNotIn("url", missing.facets)  # an absent `active` flag fails closed

    def test_tab_privacy_gates(self):
        self.assertEqual(enrich.classify_tab(self.tab("https://a.com/", "t", incognito=True), None, self.cfg).app, "private")
        self.assertEqual(enrich.classify_tab(self.tab("https://a.com/", "t"), {"incognito": True}, self.cfg).app, "private")
        self.assertEqual(enrich.classify_tab(self.tab("https://vault.bitwarden.com/", "t"), None, self.cfg).app, "private")
        self.assertEqual(enrich.classify_tab(self.tab("http://localhost:8731/", "Kiply"), None, self.cfg).app, "kiply")
        cfg = make_cfg(redact_title_globs=["*secret*"])
        self.assertEqual(enrich.classify_tab(self.tab("https://a.com/", "my secret"), None, cfg).app, "private")
        self.assertEqual(enrich.classify_tab(self.tab(None, None), None, self.cfg).ctx_key, "chrome|unmatched")
        self.assertEqual(enrich.classify_tab("junk", None, self.cfg).ctx_key, "chrome|unmatched")

    def test_active_teams_and_outlook_tabs_store_no_raw_title(self):
        a = enrich.classify_tab(self.tab("https://teams.microsoft.com/v2/", "Chat | Jane Doe | Microsoft Teams"), None, self.cfg)
        self.assertEqual(a.ctx_key, "teams|chat=Jane Doe")
        self.assertNotIn("title", a.facets)
        inv = enrich.classify_tab(self.tab("https://teams.microsoft.com/v2/", "Chat | Jane Doe | Microsoft Teams", active=False), None, self.cfg)
        self.assertEqual(inv.ctx_key, "chrome|domain=teams.microsoft.com")
        self.assertNotIn("Jane", json.dumps(inv.facets))


class PolicyCacheTests(EnrichCase):
    def test_in_place_config_mutation_is_picked_up(self):
        cfg = make_cfg()
        self.assertEqual(enrich.classify(self.win("Slack", "x"), None, cfg).app, "other")
        cfg["tracking"]["ignore_apps"] = ["slack"]
        self.assertEqual(enrich.classify(self.win("Slack", "x"), None, cfg).app, "private")

    def test_cfg_none_and_garbage_use_defaults(self):
        for cfg in (None, {}, "x", 5, {"tracking": "nope"}, {"tracking": {"ignore_apps": "bitwarden", "pwa_apps": [1]}}):
            self.assertEqual(enrich.classify(self.win("Slack", "x"), None, cfg).app, "other")
        self.assertEqual(enrich.classify(self.win("Bitwarden", "x"), None, None).app, "private")


class OutlookMessageDetailsTests(EnrichCase):
    """The subject and recipients of the open Outlook message (``tab["mail"]``, reported by the page) are stored as the
    ``subject`` / ``to`` facets and shown as ``<Subject> (To: a@b.c)``, unless the user switched ``tracking.mail_details`` off."""

    URL = "https://outlook.office.com/mail/inbox/id/AAMkSENTID"
    TITLE = "Mail - alice@corp.example - Outlook"

    def mail(self, subject="Re: Quarterly numbers", to=("bob@example.net",)):
        return {"subject": subject, "to": list(to)}

    def web(self, mail, cfg=None, url=None, **kw):
        return self.classify("google-chrome", self.TITLE + " - Google Chrome", cfg=cfg,
                             tab=self.tab(url or self.URL, self.TITLE, mail=mail, **kw))

    def test_the_message_is_stored_next_to_the_section_and_the_context_stays_the_section(self):
        a = self.web(self.mail())
        self.assertEqual((a.app, a.ctx_key, a.label), ("outlook", "outlook|section=mail", "Outlook \u00b7 Mail"))
        self.assertEqual((a.facets["subject"], a.facets["to"]), ("Re: Quarterly numbers", "bob@example.net"))
        for key in ("title", "page_title", "url"):
            self.assertNotIn(key, a.facets)
        self.assertNotIn("alice@corp.example", json.dumps(a.facets), "the mailbox owner is still never stored")
        self.assertEqual(enrich.context_clause(a.facets), {"app": "outlook", "section": "mail"})

    def test_the_pwa_window_stores_it_too(self):
        a = self.classify(f"crx_{OUTLOOK_ID}", "Outlook (PWA)", tab=self.tab(self.URL, self.TITLE, mail=self.mail()))
        self.assertEqual((a.ctx_key, a.facets["subject"], a.facets["to"]), ("outlook|section=mail", "Re: Quarterly numbers", "bob@example.net"))

    def test_detail_node_is_the_message_in_the_format_the_user_reads(self):
        a = self.web(self.mail())
        nodes = enrich.detail_nodes(a.facets)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["label"], "Re: Quarterly numbers (To: bob@example.net)")
        self.assertEqual(nodes[0]["clause"], {"app": "outlook", "section": "mail", "subject": "Re: Quarterly numbers", "to": "bob@example.net"})
        self.assertTrue(local_match(nodes[0]["clause"], a.facets))
        other = self.web(self.mail(to=("carol@example.net",)))
        self.assertFalse(local_match(nodes[0]["clause"], other.facets), "same subject, other recipient: a different node")

    def test_recipients_are_addresses_or_names_listed_once_and_at_most_three(self):
        a = self.web(self.mail(to=["Bob <bob@example.net>", "BOB@EXAMPLE.NET", "bob@example.net", "c@x.org", "d@x.org", "e@x.org", "f@x.org", "not an address", ""]))
        self.assertEqual(a.facets["to"], "bob@example.net, c@x.org, d@x.org")

    def test_a_recipient_shown_by_name_is_kept_as_written(self):
        a = self.web(self.mail(to=["Bob Builder", "bob builder", "Carol  Ann", "Dave"]))
        self.assertEqual(a.facets["to"], "Bob Builder, Carol Ann, Dave")
        node = enrich.detail_nodes(a.facets)[0]
        self.assertEqual(node["label"], "Re: Quarterly numbers (To: Bob Builder, Carol Ann, Dave)")
        self.assertEqual(node["clause"]["to"], "Bob Builder, Carol Ann, Dave")

    def test_what_is_not_a_plain_name_or_a_bare_address_is_not_a_recipient(self):
        for junk in ("Bob <bob@example.net>", "a@b", "x" * 81, 'say "hi"', "a;b", "a<b", "", "  ", 5, None):
            self.assertIsNone(self.web(self.mail(to=[junk])).facets.get("to"), repr(junk))
        self.assertEqual(self.web(self.mail(to=["Zoe\u202e N\u00fa\u00f1ez\n"])).facets["to"], "Zoe N\u00fa\u00f1ez")

    def test_subject_only_and_recipients_only_messages(self):
        a = self.web(self.mail(to=()))
        self.assertNotIn("to", a.facets)
        self.assertEqual(enrich.detail_nodes(a.facets)[0]["label"], "Re: Quarterly numbers")
        b = self.web(self.mail(subject="", to=("bob@example.net",)))
        self.assertNotIn("subject", b.facets)
        node = enrich.detail_nodes(b.facets)[0]
        self.assertEqual((node["label"], node["clause"]["to"]), ("(no subject) (To: bob@example.net)", "bob@example.net"))
        self.assertEqual(enrich.detail_nodes(self.web(None).facets), [], "no message reported: no detail node")

    def test_text_is_bounded_and_single_line(self):
        a = self.web(self.mail(subject="line one\nline\ttwo \u202e" + "x" * 500))
        self.assertLessEqual(len(a.facets["subject"]), 200)
        self.assertNotIn("\n", a.facets["subject"])
        self.assertNotIn("\u202e", a.facets["subject"])
        for junk in ("x", 5, ["a"], {"subject": 5, "to": 7}, {"subject": None, "to": None}, {}):
            self.assertNotIn("subject", self.web(junk).facets)
            self.assertNotIn("to", self.web(junk).facets)

    def test_the_switch_off_stores_nothing_of_the_message(self):
        cfg = make_cfg(mail_details=False)
        for a in (self.web(self.mail(), cfg=cfg),
                  self.classify(f"crx_{OUTLOOK_ID}", "Outlook (PWA)", cfg=cfg, tab=self.tab(self.URL, self.TITLE, mail=self.mail()))):
            self.assertEqual(a.ctx_key, "outlook|section=mail")
            self.assertNotIn("subject", a.facets)
            self.assertNotIn("to", a.facets)
            blob = json.dumps(a.facets) + a.label + a.ctx_key + json.dumps(a.facets.get("wp_hints"))
            self.assertNotIn("Quarterly", blob)
            self.assertNotIn("bob@example.net", blob)
            self.assertEqual(enrich.detail_nodes(a.facets), [])

    def test_the_default_is_on_and_is_independent_of_the_no_title_lists(self):
        self.assertIs(self.cfg["tracking"]["mail_details"], True)
        self.assertIn("outlook", self.cfg["tracking"]["no_title_apps"])
        self.assertEqual(self.web(self.mail()).facets["subject"], "Re: Quarterly numbers")
        cfg = make_cfg(no_title_apps=[], no_title_domains=[])
        self.assertEqual(self.web(self.mail(), cfg=cfg).facets["subject"], "Re: Quarterly numbers")

    def test_a_subject_matching_a_redaction_pattern_makes_the_time_private(self):
        cfg = make_cfg(redact_title_globs=["*salary*"])
        a = self.web(self.mail(subject="Your SALARY review"), cfg=cfg)
        self.assertEqual((a.app, a.label), ("private", "Private"))
        self.assertNotIn("subject", a.facets)
        self.assertEqual(self.web(self.mail(subject="Hello"), cfg=cfg).facets["subject"], "Hello")
        off = make_cfg(redact_title_globs=["*salary*"], mail_details=False)
        self.assertEqual(self.web(self.mail(subject="Your SALARY review"), cfg=off).app, "outlook")

    def test_ignored_domains_and_incognito_win_over_the_message(self):
        self.assertEqual(self.web(self.mail(), cfg=make_cfg(ignore_domains=["outlook.office.com"])).app, "private")
        self.assertEqual(self.web(self.mail(), incognito=True).app, "private")

    def test_subject_feeds_the_work_package_hints(self):
        a = self.web(self.mail(subject="ACME-1234 review"))
        self.assertIn({"kind": "key", "value": "ACME-1234", "source": "title"}, a.facets["wp_hints"])

    def test_inventory_tabs_never_carry_the_message(self):
        a = enrich.classify_tab(self.tab(self.URL, self.TITLE, mail=self.mail()), {"id": 3}, self.cfg)
        self.assertEqual(a.ctx_key, "outlook|section=mail")
        self.assertNotIn("subject", a.facets)
        self.assertNotIn("to", a.facets)

    def test_only_outlook_uses_the_message(self):
        a = self.classify("google-chrome", "Example - Google Chrome", tab=self.tab("https://example.org/", "Example", mail=self.mail()))
        self.assertEqual(a.app, "chrome")
        self.assertNotIn("subject", a.facets)
        self.assertNotIn("Quarterly", json.dumps(a.facets))


if __name__ == "__main__":
    unittest.main()
