"""Teams / Outlook title parsing, user patterns, the unclassified ring and meeting evidence."""

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply import enrich  # noqa: E402
from kiply.enrich import _common as C  # noqa: E402
from kiply.enrich import teams as T  # noqa: E402

from test_enrich_common import TEAMS_ID, EnrichCase, load_fixture, make_cfg  # noqa: E402


class TeamsParsingTests(EnrichCase):
    def test_fixture_titles(self):
        for case in load_fixture("teams.json")["cases"]:
            info = T.parse_teams_title(case["title"])
            self.assertEqual(info["kind"] if info else None, case["kind"], case["title"])
            self.assertEqual(T.teams_facets(case["title"], record=False), case["facets"], case["title"])

    def test_ctx_and_label(self):
        self.assertEqual(T.teams_context({"section": "chat", "chat": "Ana"}), ("teams|chat=Ana", "Teams · Ana"))
        self.assertEqual(T.teams_context({"section": "channel", "team": "T", "channel": "C"}), ("teams|channel=T/C", "Teams · T/C"))
        self.assertEqual(T.teams_context({"section": "activity"}), ("teams|section=activity", "Teams · Activity"))
        self.assertEqual(T.teams_context({}), ("teams|section=other", "Teams · Other"))

    def test_section_values_are_in_the_spec_set(self):
        for case in load_fixture("teams.json")["cases"]:
            self.assertIn(T.teams_facets(case["title"], record=False)["section"], T.TEAMS_SECTIONS)

    def test_values_may_contain_pipes_equals_and_are_capped(self):
        title = "Chat | " + "x" * 250 + " | Microsoft Teams"
        info = T.teams_facets(title, record=False)
        self.assertLessEqual(len(info["chat"]), 200)

    def test_garbage_input_is_other_and_never_raises(self):
        for t in (None, 5, [], "", " ", "|", "|||", " | Microsoft Teams", "Chat | | Microsoft Teams", "\x00", "a" * 100000):
            self.assertEqual(T.teams_facets(t, record=False)["section"] in T.TEAMS_SECTIONS, True)


class PwaTitlePrefixTests(EnrichCase):
    """Chrome titles a PWA window ``<app name> - <page title>``: the app name is not part of the page."""

    PREFIX = "Microsoft Teams (PWA) - "

    def test_the_prefix_is_removed_and_the_page_is_what_is_parsed(self):
        for page, facets in (
            ("Calendar | Microsoft Teams", {"section": "calendar"}),
            ("(2) Calendar | Microsoft Teams", {"section": "calendar"}),
            ("Calendario | Microsoft Teams", {"section": "calendar"}),
            ("Chat | Jane Doe | Microsoft Teams", {"section": "chat", "chat": "Jane Doe"}),
            ("Dev | Platform | Microsoft Teams", {"section": "channel", "team": "Platform", "channel": "Dev"}),
            ("Weekly sync | Microsoft Teams", {"section": "meeting", "meeting": "Weekly sync"}),
        ):
            self.assertEqual(T.teams_facets(self.PREFIX + page, record=False), facets, page)
            self.assertEqual(T.teams_facets(page, record=False), facets, page)

    def test_a_chat_is_not_read_as_a_channel_called_chat(self):
        facets = T.teams_facets(self.PREFIX + "Chat | Jane Doe | Microsoft Teams", record=False)
        self.assertNotIn("team", facets)
        self.assertNotIn("channel", facets)

    def test_strip_pwa_prefix(self):
        self.assertEqual(T.strip_pwa_prefix("Microsoft Teams (PWA) - Calendar | Microsoft Teams"), "Calendar | Microsoft Teams")
        self.assertEqual(T.strip_pwa_prefix("microsoft teams (pwa) \u2013 Calendar"), "Calendar")
        self.assertEqual(T.strip_pwa_prefix("Outlook (PWA) - Mail - Jane - Outlook"), "Mail - Jane - Outlook")
        # the launcher of this install, whatever it was called
        self.assertEqual(T.strip_pwa_prefix("Work chat (PWA) - Calendar | Microsoft Teams", "Work chat"), "Calendar | Microsoft Teams")
        self.assertEqual(T.strip_pwa_prefix("Work chat - Calendar | Microsoft Teams", "Work chat"), "Calendar | Microsoft Teams")
        # nothing after the app name, an ordinary title, junk
        for title in ("Microsoft Teams (PWA)", "Microsoft Teams (PWA) - ", "Calendar | Microsoft Teams", "Teams - planning", "", None, 7):
            self.assertEqual(T.strip_pwa_prefix(title), title if isinstance(title, str) else "", title)

    def test_the_window_of_the_pwa_is_classified_by_its_page(self):
        for page, ctx in (
            ("Calendar | Microsoft Teams", "teams|section=calendar"),
            ("(2) Calendar | Microsoft Teams", "teams|section=calendar"),
            ("Chat | Jane Doe | Microsoft Teams", "teams|chat=Jane Doe"),
            ("Weekly sync | Microsoft Teams", "teams|section=meeting"),
        ):
            act = enrich.classify(self.win(f"crx_{TEAMS_ID}", self.PREFIX + page), None, self.cfg)
            self.assertEqual(act.ctx_key, ctx, page)

    def test_a_launcher_with_another_name_is_recognised_too(self):
        (self.apps_dir / f"chrome-{TEAMS_ID}-Default.desktop").write_text(
            f"[Desktop Entry]\nName=Work chat (PWA)\nStartupWMClass=crx_{TEAMS_ID}\n", encoding="utf-8")
        enrich.reset_caches()
        window = self.win(f"crx_{TEAMS_ID}", "Work chat (PWA) - Calendar | Microsoft Teams")
        self.assertEqual(enrich.classify(window, None, self.cfg).ctx_key, "teams|section=calendar")
        self.assertIsNone(enrich.meeting_hint(window, None, self.cfg)["title"])
        window = self.win(f"crx_{TEAMS_ID}", "Work chat - Weekly sync | Microsoft Teams")
        self.assertEqual(enrich.meeting_hint(window, None, self.cfg)["title"], "Weekly sync")


class UserPatternTests(EnrichCase):
    def cfg_with(self, *entries):
        cfg = make_cfg()
        cfg["meetings"] = dict(cfg["meetings"], teams_title_patterns=list(entries))
        return cfg

    def test_user_pattern_overrides_builtin(self):
        cfg = self.cfg_with({"kind": "chat", "pattern": r"^Konversation: (?P<chat>[^|]+?) - Teams$"})
        a = enrich.classify(self.win(f"crx_{TEAMS_ID}", "Konversation: Jane Doe - Teams"), None, cfg)
        self.assertEqual(a.ctx_key, "teams|chat=Jane Doe")
        # the built-ins still work
        self.assertEqual(enrich.classify(self.win(f"crx_{TEAMS_ID}", "Chat | Bob | Microsoft Teams"), None, cfg).ctx_key, "teams|chat=Bob")

    def test_user_pattern_wins_over_a_builtin_for_the_same_title(self):
        cfg = self.cfg_with({"kind": "section", "pattern": r"^(?P<section>Calendar) \| Microsoft Teams$"},
                            {"kind": "meeting", "pattern": r"^(?P<meeting>Weekly[^|]*) \| Microsoft Teams$", "strength": "strong"})
        self.assertEqual(enrich.classify(self.win(f"crx_{TEAMS_ID}", "Weekly sync | Microsoft Teams"), None, cfg).facets["meeting"], "Weekly sync")
        hint = enrich.meeting_hint(self.win(f"crx_{TEAMS_ID}", "Weekly sync | Microsoft Teams"), None, cfg)
        self.assertEqual(hint, {"app": "teams", "title": "Weekly sync", "strength": "strong"})

    def test_dangerous_patterns_are_rejected(self):
        evil = ["^(a+)+$", "^(.*)*x$", "^(a|aa)+$", r"^(\w+\s?)*$", r"(?P<x>a)(?P=x)", r"^(a)\1$", "x" * 400]
        for pattern in evil:
            self.assertFalse(T._regex_is_safe(pattern), pattern)
        for pattern in (r"^Chat \| (?P<chat>[^|]+) \| Microsoft Teams$", r"^(?:\(\d+\+?\)\s*)?(?P<meeting>.+)$", "^(ab)?c$", r"^(a+)?b$"):
            self.assertTrue(T._regex_is_safe(pattern), pattern)
        cfg = self.cfg_with({"kind": "chat", "pattern": "^(a+)+$"})
        with self.assertLogs("kiply.enrich", "WARNING") as logs:
            a = enrich.classify(self.win(f"crx_{TEAMS_ID}", "a" * 40 + "!"), None, cfg)  # would hang if it were compiled
        self.assertEqual(a.facets["section"], "other")
        self.assertNotIn("(a+)+", "\n".join(logs.output))  # the user's pattern text is never logged

    NATURAL = (
        r"^(?P<meeting>[^|]+?)\s*\|\s*Microsoft Teams$",
        r"^Chat\s*\|\s*(?P<chat>[^|]+?)\s*\|\s*Microsoft Teams$",
        r"^(?P<chat>[^|]+)\s+\|\s+Microsoft Teams$",
        r"^(?P<chat>[^|]+?)\s*\|\s*Microsoft Teams$",
        r"^Conversaci.n con (?P<chat>.+?)\s*\|\s*Microsoft Teams$",
        r"^Konversation\s*:\s*(?P<chat>[^|]+?)\s*\|\s*Teams$",
    )

    def test_natural_patterns_with_an_escaped_class_around_a_separator_are_safe(self):
        """D2 / DEF-2: stripping every escape glued the ``)`` of a lazy group to the ``*`` of the next ``\\s*`` and made a
        plain group followed by ``\\s*`` look like a nested repeat; the built-in shapes themselves were refused."""
        for pattern in self.NATURAL:
            self.assertTrue(T._regex_is_safe(pattern), pattern)
        for kind, rx, _strength in (*T.BUILTIN_TEAMS, *T.BUILTIN_OUTLOOK):
            self.assertTrue(T._regex_is_safe(rx.pattern), f"built-in {kind}: {rx.pattern}")
        # an escape is replaced by a placeholder, not removed: the nested-repeat shapes are still refused
        for pattern in (r"(a+)+$", r"(\w+)*x", r"(a|b)+", r"^(\w+\s?)*$", r"^(\d+\.)+$", r"(\S+\s*)*$", r"(?:\w+|\d)+x"):
            self.assertFalse(T._regex_is_safe(pattern), pattern)

    def test_a_repeated_group_is_checked_at_every_depth_of_nesting(self):
        """The first check looked one level into a repeated group: ``(((a+)))+`` hid its inner repeat two levels down."""
        for pattern in (r"^(((a+)))+$", r"^(?:x(?:y(?:a|b)))*$", r"^((?:(?:\w+\s?)))*$", r"^(?P<chat>(?:(?:(?:a*)b)c)+)$",
                        r"^((?:(?:a|b)))*$", r"^(?:(?:(?:(?:(?:\d+)))))+$", r"^(?:x(?:y(?:z{2,})))*$",
                        # a ")" or "(" inside a class is no group boundary: it must not end the outer group early
                        r"^((a+)[)])*$", r"^((?:[(]\w+))+$"):
            self.assertFalse(T._regex_is_safe(pattern), pattern)
        for pattern in (r"^((?:ab)?c)+$", r"^(?:x(?:y(?:z{2,5})))*$", r"^(?:(?:(?:a)))+$", r"^(?:[(]\d[)] )+x$",
                        r"^(?:a[|+*]b)+$", r"^(((a+)))?$", r"^(?:x(?:y(?:a|b)))$"):
            self.assertTrue(T._regex_is_safe(pattern), pattern)
        cfg = self.cfg_with({"kind": "chat", "pattern": r"^(((a+)))+$"})
        started = time.monotonic()
        with self.assertLogs("kiply.enrich", "WARNING"):
            a = enrich.classify(self.win(f"crx_{TEAMS_ID}", "a" * 40 + "!"), None, cfg)  # would hang if it were compiled
        self.assertEqual(a.facets["section"], "other")
        self.assertLess(time.monotonic() - started, 1)

    def test_the_settings_gate_and_the_matcher_agree_on_natural_patterns(self):
        from kiply import config
        path = "meetings.teams_title_patterns"
        for pattern in self.NATURAL:
            entry = {"kind": "chat", "pattern": pattern, "strength": ""}
            self.assertEqual(config.check_title_patterns(path, [entry]), [entry], pattern)
        kept = T._compile_user(tuple(("chat", p, "") for p in self.NATURAL), "teams")
        self.assertEqual([rx.pattern for _kind, rx, _s in kept], list(self.NATURAL))  # none dropped by the matcher

    def test_a_user_pattern_with_flexible_spacing_classifies_the_window(self):
        cfg = self.cfg_with({"kind": "chat", "pattern": r"^Konversation\s*:\s*(?P<chat>[^|]+?)\s*\|\s*Teams$"})
        a = enrich.classify(self.win(f"crx_{TEAMS_ID}", "Konversation :Jane Doe  | Teams"), None, cfg)
        self.assertEqual(a.ctx_key, "teams|chat=Jane Doe")
        cfg = self.cfg_with({"kind": "meeting", "pattern": r"^Reuni.n:\s*(?P<meeting>[^|]+?)\s*\|\s*Microsoft Teams$",
                             "strength": "strong"})
        hint = enrich.meeting_hint(self.win(f"crx_{TEAMS_ID}", "Reunion:Weekly sync  |  Microsoft Teams"), None, cfg)
        self.assertEqual(hint, {"app": "teams", "title": "Weekly sync", "strength": "strong"})

    def test_a_pattern_the_compiler_cannot_take_is_ignored_with_a_warning_not_an_exception(self):
        """D3: ``a{4294967296}`` passes the guard and ``re.compile`` raises OverflowError; the whole classification used
        to fail (a safe Activity, no Teams context) for as long as the entry stayed in config.json."""
        good = {"kind": "chat", "pattern": r"^Konversation: (?P<chat>[^|]+?) - Teams$"}
        cfg = self.cfg_with({"kind": "chat", "pattern": "a{4294967296}"}, {"kind": "chat", "pattern": "a{1,4294967296}"}, good)
        with self.assertLogs("kiply.enrich", "WARNING") as logs:
            a = enrich.classify(self.win(f"crx_{TEAMS_ID}", "Chat | Lab | Microsoft Teams"), None, cfg)
        self.assertEqual(a.ctx_key, "teams|chat=Lab")  # the built-ins still classify it
        self.assertEqual(enrich.classify(self.win(f"crx_{TEAMS_ID}", "Konversation: Jane Doe - Teams"), None, cfg).ctx_key,
                         "teams|chat=Jane Doe")  # and the valid entry after the broken ones still works
        self.assertIn("ignored invalid teams title pattern #0", "\n".join(logs.output))
        self.assertNotIn("4294967296", "\n".join(logs.output))  # the user's pattern text is never logged
        with self.assertLogs("kiply.enrich", "WARNING"):
            facets = T.outlook_facets("Mail - Jane - Outlook", None, (("section", "a{4294967296}", ""),))
        self.assertEqual(facets, {"section": "mail"})

    def test_every_exception_the_compiler_can_raise_is_caught(self):
        from unittest import mock
        real_compile = T.re.compile

        def compile_or_raise(pattern, *args, **kw):
            if isinstance(pattern, str) and pattern.startswith("boom"):
                raise {"boom-r": RecursionError, "boom-v": ValueError, "boom-o": OverflowError}[pattern]("x")
            return real_compile(pattern, *args, **kw)

        raw = tuple(("chat", p, "") for p in ("boom-r", "boom-v", "boom-o", r"^ok (?P<chat>[^|]+?)$"))
        with mock.patch.object(T.re, "compile", side_effect=compile_or_raise), self.assertLogs("kiply.enrich", "WARNING") as logs:
            kept = T._compile_user(raw, "teams")
        self.assertEqual([rx.pattern for _k, rx, _s in kept], [r"^ok (?P<chat>[^|]+?)$"])
        self.assertEqual(len(logs.output), 3)

    def test_invalid_entries_are_ignored(self):
        cfg = self.cfg_with("string", {"kind": "bogus", "pattern": "x"}, {"kind": "chat", "pattern": "("}, {"kind": "chat"},
                            {"kind": "chat", "pattern": 5}, None)
        with self.assertLogs("kiply.enrich", "WARNING") as logs:
            a = enrich.classify(self.win(f"crx_{TEAMS_ID}", "Chat | A | Microsoft Teams"), None, cfg)
        self.assertEqual(a.ctx_key, "teams|chat=A")
        self.assertTrue(all("ignored invalid" in line for line in logs.output))


class RingTests(EnrichCase):
    def test_unclassified_titles_land_in_the_ring_with_counts(self):
        for _ in range(3):
            self.classify(f"crx_{TEAMS_ID}", "Brand new layout")
        self.classify(f"crx_{TEAMS_ID}", "Other layout")
        ring = enrich.unclassified_titles()
        by_title = {e["title"]: e for e in ring}
        self.assertEqual(by_title["Brand new layout"]["count"], 3)
        self.assertEqual(by_title["Brand new layout"]["app"], "teams")
        self.assertEqual(by_title["Brand new layout"]["classified_as"], "other")
        self.assertEqual(ring[0]["title"], "Other layout")  # most recent first
        self.assertEqual(set(ring[0]), {"app", "title", "count", "last_ts", "classified_as"})

    def test_known_titles_are_not_recorded(self):
        self.classify(f"crx_{TEAMS_ID}", "Chat | A | Microsoft Teams")
        self.classify(f"crx_{TEAMS_ID}", "Microsoft Teams")
        self.assertEqual(enrich.unclassified_titles(), [])

    def test_outlook_unknown_titles_are_recorded_but_never_stored(self):
        a = self.classify("outlook-for-linux", "Quarterly numbers - Jane Doe - Outlook")
        self.assertEqual(a.facets["section"], "other")
        self.assertEqual([e["app"] for e in enrich.unclassified_titles()], ["outlook"])
        self.assertNotIn("Quarterly", json.dumps(a.facets))

    def test_ring_is_bounded_to_200_distinct_entries(self):
        for i in range(450):
            self.classify(f"crx_{TEAMS_ID}", f"Layout number {i}")
        ring = enrich.unclassified_titles()
        self.assertEqual(len(ring), 200)
        self.assertEqual(ring[0]["title"], "Layout number 449")
        self.assertNotIn("Layout number 0", {e["title"] for e in ring})

    def test_ring_is_a_snapshot_copy_and_titles_are_sanitised(self):
        self.classify(f"crx_{TEAMS_ID}", "Evil‮ title\x00")
        snap = enrich.unclassified_titles()
        snap[0]["count"] = 99
        self.assertEqual(enrich.unclassified_titles()[0]["count"], 1)
        self.assertEqual(enrich.unclassified_titles()[0]["title"], "Evil title")

    def test_ring_time_uses_the_injected_clock(self):
        C.set_clocks(wall_fn=lambda: 1234.5)
        self.classify(f"crx_{TEAMS_ID}", "Novel")
        self.assertEqual(enrich.unclassified_titles()[0]["last_ts"], 1234.5)

    def test_clear(self):
        self.classify(f"crx_{TEAMS_ID}", "Novel")
        enrich.clear_unclassified()
        self.assertEqual(enrich.unclassified_titles(), [])


class OutlookTests(EnrichCase):
    def test_fixture_titles(self):
        for case in load_fixture("outlook.json")["cases"]:
            self.assertEqual(T.outlook_facets(case["title"], record=False), {"section": case["section"]}, case["title"])

    def test_subject_prefixed_owa_title_still_gives_the_section(self):
        self.assertEqual(T.outlook_facets("SENT_SUBJECT - Mail - alice@corp.example - Outlook", record=False), {"section": "mail"})
        self.assertEqual(T.outlook_facets("Standup - Calendar - alice@corp.example - Outlook", record=False), {"section": "calendar"})
        self.assertEqual(T.outlook_facets("Quarterly numbers - Jane Doe - Outlook", record=False), {"section": "other"})

    def test_outlook_hosts_are_recognised_by_list_and_by_pattern(self):
        for host in ("outlook.office.com", "outlook.cloud.microsoft", "OUTLOOK.CLOUD.MICROSOFT", "outlook.office365.us",
                     "outlook.office.us", "outlook-sdf.office.com", "outlook-dod.office365.us", "owa.office365.cn",
                     "outlook.com", "eur.safelinks.protection.outlook.com", "outlook.cloud.microsoft."):
            self.assertTrue(T.is_outlook_domain(host), host)
        for host in ("outlook.evil.example", "notoutlook.office.com", "outlook.office.com.evil.example", "evil-outlook.office.com",
                     "xoutlook.com", "outlook.example.com", "office.com", "cloud.microsoft", "teams.cloud.microsoft", "login.live.com",
                     "", None, "owa", "outlook"):
            self.assertFalse(T.is_outlook_domain(host), host)

    def test_owa_url_path_beats_title(self):
        self.assertEqual(T.outlook_facets("whatever", "https://outlook.office.com/calendar/view/week"), {"section": "calendar"})
        self.assertEqual(T.outlook_facets("whatever", "https://outlook.office.com/mail/inbox"), {"section": "mail"})
        self.assertEqual(T.outlook_facets("whatever", "https://outlook.office.com/todo/lists"), {"section": "tasks"})


class MeetingHintTests(EnrichCase):
    def hint(self, wm, title="", tab=None, **extra):
        return enrich.meeting_hint(self.win(wm, title, **extra), tab, self.cfg)

    def test_teams_window_is_weak_and_names_the_subject(self):
        self.assertEqual(self.hint(f"crx_{TEAMS_ID}", "Weekly firmware sync | Microsoft Teams"),
                         {"app": "teams", "title": "Weekly firmware sync", "strength": "weak"})
        self.assertEqual(self.hint(f"crx_{TEAMS_ID}", "Chat | Jane Doe | Microsoft Teams"), {"app": "teams", "title": None, "strength": "weak"})
        self.assertEqual(self.hint("teams-for-linux", "Weekly | Microsoft Teams")["app"], "teams")

    def test_a_pwa_window_names_the_meeting_after_the_page_not_after_the_app(self):
        prefix = "Microsoft Teams (PWA) - "
        self.assertEqual(self.hint(f"crx_{TEAMS_ID}", prefix + "Weekly firmware sync | Microsoft Teams"),
                         {"app": "teams", "title": "Weekly firmware sync", "strength": "weak"})
        # sections, chats and the bare app are no meeting subjects: the call stays a "Call"
        for page in ("Calendar | Microsoft Teams", "(2) Calendar | Microsoft Teams", "Chat | Jane Doe | Microsoft Teams",
                     "Dev | Platform | Microsoft Teams", "Microsoft Teams"):
            self.assertEqual(self.hint(f"crx_{TEAMS_ID}", prefix + page), {"app": "teams", "title": None, "strength": "weak"}, page)
        self.assertEqual(self.hint(f"crx_{TEAMS_ID}", "Microsoft Teams (PWA)"), {"app": "teams", "title": None, "strength": "weak"})

    def test_teams_join_url_is_strong(self):
        for url in ("https://teams.microsoft.com/l/meetup-join/19%3ameeting", "https://teams.live.com/meet/9876", "https://teams.microsoft.com/v2/pre-join"):
            hint = self.hint("google-chrome", "x - Google Chrome", self.tab(url, "Meeting | Microsoft Teams"))
            self.assertEqual((hint["app"], hint["strength"]), ("teams", "strong"), url)

    def test_teams_tab_and_unmatched_chrome_window(self):
        tab = self.tab("https://teams.microsoft.com/v2/", "Standup | Microsoft Teams")
        self.assertEqual(self.hint("google-chrome", "x", tab), {"app": "teams", "title": "Standup", "strength": "weak"})
        self.assertEqual(self.hint("google-chrome", "Standup | Microsoft Teams - Google Chrome")["app"], "teams")

    def test_a_teams_page_that_reports_a_call_is_strong_evidence_named_after_its_meeting(self):
        url = "https://teams.cloud.microsoft/v2/"
        calendar = "Calendar | Microsoft Teams"  # the window keeps the section's title during the call
        self.assertEqual(self.hint("google-chrome", "x", self.tab(url, calendar, call={"name": "test"})),
                         {"app": "teams", "title": "test", "strength": "strong", "call": True})
        self.assertEqual(self.hint("google-chrome", "x", self.tab(url, calendar, call={"name": None})),
                         {"app": "teams", "title": None, "strength": "strong", "call": True})
        self.assertEqual(self.hint("google-chrome", "x", self.tab(url, calendar, call={})), {"app": "teams", "title": None, "strength": "strong", "call": True})
        self.assertEqual(self.hint("google-chrome", "x", self.tab(url, calendar))["strength"], "weak", "no report, no call")

    def test_a_calendar_page_that_carries_a_name_names_the_meeting(self):
        """While a meeting is on, Teams titles the Calendar page ``Calendar | <meeting> | Microsoft Teams`` (the join screen has the
        caption before the name); outside one it is only ``Calendar | Microsoft Teams`` (observed on the Spanish interface)."""
        url = "https://teams.cloud.microsoft/"
        for title, name in (("(1) Calendar | test | Microsoft Teams", "test"), ("Calendar | test | Microsoft Teams", "test"),
                            ("Calendar | Uni\u00f3n a la reuni\u00f3n | test | Microsoft Teams", "test"),
                            ("Calendario | Weekly sync | Microsoft Teams", "Weekly sync"),
                            ("Calendar | Microsoft Teams", None), ("Activity | Design weekly | Microsoft Teams", None),
                            ("Dev | Platform | Microsoft Teams", None)):
            with self.subTest(title=title):
                hint = self.hint("google-chrome", "x", self.tab(url, title))
                self.assertEqual(hint, {"app": "teams", "title": name, "strength": "weak"}, "it only names a meeting that something else proves")

    def test_the_title_names_a_call_the_page_reported_without_a_name(self):
        tab = self.tab("https://teams.cloud.microsoft/", "(1) Calendar | test | Microsoft Teams", call={"name": None})
        self.assertEqual(self.hint("google-chrome", "x", tab), {"app": "teams", "title": "test", "strength": "strong", "call": True})
        tab = self.tab("https://teams.cloud.microsoft/", "(1) Calendar | test | Microsoft Teams", call={"name": "From the chat"})
        self.assertEqual(self.hint("google-chrome", "x", tab)["title"], "From the chat", "the chat's own announcement wins")

    def test_the_join_screen_is_the_calendar_not_a_channel_called_after_a_caption(self):
        self.assertEqual(T.teams_facets("Calendar | Uni\u00f3n a la reuni\u00f3n | test | Microsoft Teams", record=False), {"section": "calendar"})
        self.assertEqual(T.teams_context({"section": "calendar"}), ("teams|section=calendar", "Teams \u00b7 Calendar"))
        self.assertEqual(T.teams_facets("Dev | Platform | Microsoft Teams", record=False), {"section": "channel", "team": "Platform", "channel": "Dev"})

    def test_a_call_report_counts_only_on_a_teams_page_and_never_in_a_private_one(self):
        call = {"name": "SECRET-NAME"}
        self.assertIsNone(self.hint("google-chrome", "x", self.tab("https://www.example.org/", "Example", call=call)))
        for bad in ("junk", 5, ["name"], True):
            self.assertEqual(self.hint("google-chrome", "x", self.tab("https://teams.cloud.microsoft/v2/", "Calendar | Microsoft Teams", call=bad))["strength"], "weak")
        cfg = make_cfg(ignore_domains=["teams.cloud.microsoft"])
        self.assertIsNone(enrich.meeting_hint(self.win("google-chrome", "x"), self.tab("https://teams.cloud.microsoft/v2/", "Calendar", call=call), cfg))
        self.assertIsNone(self.hint("google-chrome", "x", self.tab("https://teams.cloud.microsoft/v2/", "Calendar", call=call, incognito=True)))

    def test_a_reported_meeting_name_follows_the_redaction_rules_and_is_one_clean_line(self):
        tab = self.tab("https://teams.cloud.microsoft/v2/", "Calendar | Microsoft Teams", call={"name": "Salary review"})
        hint = enrich.meeting_hint(self.win("google-chrome", "x"), tab, make_cfg(redact_title_globs=["*salary*"]))
        self.assertEqual((hint["title"], hint["strength"]), (None, "strong"), "the call stays, the name goes")
        noisy = self.tab("https://teams.cloud.microsoft/v2/", "Calendar | Microsoft Teams", call={"name": "  Weekly\n\u202esync\t "})
        self.assertEqual(self.hint("google-chrome", "x", noisy)["title"], "Weekly sync")

    def test_call_name_order(self):
        cal = "Calendar | Weekly sync | Microsoft Teams"
        chat = "Chat | Ana Lopez | Microsoft Teams"
        self.assertEqual(T.call_name({"name": "From the chat", "title": chat}, cal), ("From the chat", False))
        self.assertEqual(T.call_name({"name": None, "title": chat}, cal), ("Weekly sync", False), "the page title now")
        self.assertEqual(T.call_name({"name": None, "title": cal}, chat), ("Weekly sync", False), "the page title at the start")
        self.assertEqual(T.call_name({"name": None, "title": chat}, "Calendar | Microsoft Teams"), ("Ana Lopez", True), "the chat it started in")
        self.assertEqual(T.call_name({"name": None, "title": "Activity | Microsoft Teams"}, "Calendar | Microsoft Teams"), (None, False))
        self.assertEqual(T.call_name({"name": None, "title": None}, None), (None, False))
        self.assertEqual(T.call_name(None, cal), (None, False))

    def test_a_call_hint_carries_its_key_and_says_when_its_name_is_only_the_chat(self):
        tab = self.tab("https://teams.cloud.microsoft/", "Chat | Ana Lopez | Microsoft Teams",
                       call={"name": None, "key": "p1:4", "title": "Chat | Ana Lopez | Microsoft Teams"})
        self.assertEqual(self.hint("google-chrome", "x", tab),
                         {"app": "teams", "title": "Ana Lopez", "strength": "strong", "call": True, "key": "p1:4", "weak_name": True})

    def test_clean_call(self):
        none = {"name": None, "key": None, "title": None}
        self.assertEqual(T.clean_call({"name": " Weekly  sync "}), {**none, "name": "Weekly sync"})
        self.assertLessEqual(len(T.clean_call({"name": "x" * 1000})["name"]), 200)
        self.assertEqual(T.clean_call({}), none)
        self.assertEqual(T.clean_call({"name": 5, "key": 7, "title": ["x"]}), none)
        self.assertEqual(T.clean_call({"key": "ab12cd:3", "title": "Chat | Ana | Microsoft Teams"}),
                         {"name": None, "key": "ab12cd:3", "title": "Chat | Ana | Microsoft Teams"})
        for bad in ("ab:cd", "a b:1", "x" * 41 + ":1", ":1", "ab12:", "ab12:1:2"):
            self.assertIsNone(T.clean_call({"key": bad})["key"], bad)
        for junk in (None, "x", 5, [], True):
            self.assertIsNone(T.clean_call(junk))

    def test_meet_zoom_jitsi_webex(self):
        self.assertEqual(self.hint("google-chrome", "x", self.tab("https://meet.google.com/abc-defg-hij", "Meet - abc-defg-hij")),
                         {"app": "meet", "title": None, "strength": "strong"})
        self.assertEqual(self.hint("google-chrome", "Meet - abc-defg-hij - Google Chrome")["strength"], "strong")
        self.assertIsNone(self.hint("google-chrome", "x", self.tab("https://meet.google.com/landing", "Google Meet")))
        self.assertEqual(self.hint("zoom", "Zoom Meeting"), {"app": "zoom", "title": None, "strength": "strong"})
        self.assertEqual(self.hint("zoom", "Zoom Workplace"), {"app": "zoom", "title": None, "strength": "weak"})
        self.assertIsNone(self.hint("zoom", "ZPToolBarParentWnd"))
        self.assertEqual(self.hint("google-chrome", "x", self.tab("https://meet.jit.si/MyRoom", "MyRoom | Jitsi Meet"))["strength"], "strong")
        self.assertEqual(self.hint("google-chrome", "x", self.tab("https://acme.webex.com/meet/jane", "Webex"))["strength"], "strong")

    def test_no_evidence(self):
        for wm, title in (("code", "main.c - atlas - Visual Studio Code"), ("Slack", "x"), ("org.gnome.Ptyxis", "me@h:~"), (None, "")):
            self.assertIsNone(self.hint(wm, title))
        self.assertIsNone(enrich.meeting_hint(None, None, self.cfg))
        self.assertIsNone(enrich.meeting_hint("junk", None, self.cfg))

    def test_private_windows_give_no_evidence(self):
        cfg = make_cfg(redact_title_globs=["*secret*"], ignore_domains=["teams.microsoft.com"])
        self.assertIsNone(enrich.meeting_hint(self.win(f"crx_{TEAMS_ID}", "Secret sync | Microsoft Teams"), None, cfg))
        self.assertIsNone(enrich.meeting_hint(self.win("google-chrome", "x"), self.tab("https://teams.microsoft.com/v2/", "Standup | Microsoft Teams"), cfg))
        inc = self.tab("https://meet.google.com/abc-defg-hij", "Meet", incognito=True)
        self.assertIsNone(self.hint("google-chrome", "x", inc))

    def test_redacted_subject_is_dropped_but_the_hint_stays(self):
        cfg = make_cfg(redact_title_globs=["*layoff*"])
        hint = enrich.meeting_hint(self.win(f"crx_{TEAMS_ID}", "Q4 | Microsoft Teams"), None, cfg)
        self.assertEqual(hint["title"], "Q4")
        cfg2 = make_cfg(redact_title_globs=["q4"])
        self.assertEqual(enrich.meeting_hint(self.win(f"crx_{TEAMS_ID}", "Q4 | Microsoft Teams"), None, cfg2)["title"], None)

    def test_hint_shape_is_exact(self):
        hint = self.hint(f"crx_{TEAMS_ID}", "Weekly | Microsoft Teams")
        self.assertEqual(set(hint), {"app", "title", "strength"})
        self.assertIn(hint["strength"], ("strong", "weak"))


if __name__ == "__main__":
    unittest.main()
