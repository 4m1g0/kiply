"""What the REAL classifier lets the REAL sessionizer persist (PRV-001, PRV-007, PRV-008, PRV-009).

Unit tests of ``classify`` prove what the classifier returns; these drive a real ``Sessionizer`` (real enrich, throw-away
SQLite file, injected clock) and then search EVERY table, and the raw database and WAL bytes, for sentinel strings that
must never reach the disk. Each test also has a positive control: an ordinary window whose text IS stored, so an empty
search cannot be a broken search.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from day_simulator import FakeClock, browser_sample, browser_window, tab, window, window_sample  # noqa: E402

from kiply import config, enrich  # noqa: E402
from kiply.enrich import terminal  # noqa: E402
from kiply.sessionizer import Sessionizer  # noqa: E402

T0 = 1_796_202_000.0  # 2026-12-02 10:00 UTC; only used as a starting point of the fake clock

CONTROL_TITLE = "PositiveControl page title"
CONTROL_URL = "https://example.org/control/page"


def chrome_window(title: str, wid: int = 201) -> dict:
    return window(wid, f"{title} - Google Chrome", "google-chrome", "google-chrome", 5100)


class Rig:
    """A real ``Sessionizer`` (real enrich) on a throw-away database with an injected clock. A few lines of its own, rather
    than ``day_simulator.Rig``, so these tests only depend on the sample builders and the public constructor."""

    def __init__(self, tmp_dir: str, cfg: dict | None = None) -> None:
        self.path = str(Path(tmp_dir) / "kiply.db")
        self.clock = FakeClock(T0)
        self.cfg = config.deep_merge(config.DEFAULTS, cfg or {})
        self.s = Sessionizer(self.path, cfg_loader=lambda: self.cfg, clock=self.clock, enrich=None,
                             notifier=lambda title, body: None, lock_check=lambda: False)

    def w(self, rel: float, focus: dict | None, windows: list[dict] | None = None) -> None:
        self.clock.now = T0 + rel
        self.s.on_window_sample(window_sample(T0 + rel, focus, windows))

    def b(self, rel: float, windows: list[dict], focused: int | None = None) -> None:
        self.clock.now = T0 + rel
        self.s.on_browser_sample(browser_sample(T0 + rel, windows, focused))

    def run(self, start: float, stop: float, step: float, focus: dict) -> None:
        for i in range(int(round((stop - start) / step)) + 1):
            self.w(start + i * step, focus)

    def close(self) -> None:
        self.s.close()


class PersistedCase(unittest.TestCase):
    def setUp(self) -> None:
        enrich.reset_caches()
        enrich.clear_unclassified()
        enrich.set_known_project_identifiers([])
        terminal.set_proc_reader(lambda pid, title_path: None)
        self.addCleanup(enrich.reset_caches)
        self.addCleanup(enrich.clear_unclassified)
        self.addCleanup(terminal.set_proc_reader, None)

    def rig(self, **cfg_tracking) -> Rig:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r = Rig(tmp.name, cfg={"tracking": cfg_tracking} if cfg_tracking else None)
        self.addCleanup(r.close)
        return r

    def chrome_tab(self, r: Rig, start: float, url: str | None, title: str | None, *, incognito: bool = False) -> float:
        """A focused Chrome window with one active tab, reported by both collectors for 20 s; returns the next free time."""
        r.b(start, [browser_window(1, [tab(1, url, title, active=True)], focused=True, incognito=incognito)], 1)
        r.run(start + 0.1, start + 20.1, 5, chrome_window(title or "x"))
        return start + 21

    def everything_stored(self, r: Rig) -> str:
        """Every cell of every table plus the raw main and WAL files, as one searchable text."""
        r.s.flush()
        conn = sqlite3.connect(r.path)
        parts: list[str] = []
        try:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            for name in tables:
                for row in conn.execute('SELECT * FROM "%s"' % name.replace('"', '""')):
                    parts.append(" | ".join(str(v) for v in row))
        finally:
            conn.close()
        for suffix in ("", "-wal"):
            path = r.path + suffix
            if os.path.exists(path):
                with open(path, "rb") as fh:
                    parts.append(fh.read().decode("utf-8", "replace"))
        return "\n".join(parts)

    def assert_stored(self, r: Rig, controls=(), absent=()) -> str:
        blob = self.everything_stored(r)
        for needle in controls:  # not assertIn/assertNotIn: their failure message would dump the whole database
            self.assertTrue(needle in blob, f"positive control {needle!r} is not stored: the search is blind")
        for needle in absent:
            self.assertTrue(needle not in blob, f"{needle!r} reached the database")
        return blob


class OutlookWebPersistedTests(PersistedCase):
    HOSTS = ("outlook.cloud.microsoft", "outlook.office365.us", "outlook.office.us", "outlook-sdf.office.com",
             "outlook.office.com")  # the last one is the control that always worked

    def test_no_subject_mailbox_or_message_id_is_stored_for_any_outlook_host(self):
        r = self.rig()
        t = self.chrome_tab(r, 0, CONTROL_URL, CONTROL_TITLE)
        needles = []
        for i, host in enumerate(self.HOSTS):
            subject, mailbox, msg_id = f"SENT_SUBJ_{i}", f"alice{i}@corp.example", f"AAMkSENTID{i}"
            title = f"{subject} - Mail - {mailbox} - Outlook"
            t = self.chrome_tab(r, t, f"https://{host}/mail/inbox/id/{msg_id}", title)
            needles += [subject, mailbox, msg_id]
        blob = self.assert_stored(r, controls=(CONTROL_TITLE,), absent=needles)
        self.assertTrue("outlook|section=mail" in blob)

    def test_a_background_outlook_tab_does_not_keep_writing_subjects(self):
        r = self.rig()
        # Outlook is the active tab of a window that is NOT the focused one: only the inventory sees it
        outlook = browser_window(2, [tab(7, "https://outlook.cloud.microsoft/mail/inbox/id/AAMkSENTBG",
                                         "SENT_BG_SUBJECT - Mail - bob@corp.example - Outlook", active=True)])
        other = browser_window(1, [tab(1, CONTROL_URL, CONTROL_TITLE, active=True)], focused=True)
        r.b(0, [other, outlook], 1)
        r.run(0.1, 20.1, 5, chrome_window(CONTROL_TITLE))
        r.b(25, [other, outlook], 1)
        self.assert_stored(r, controls=(CONTROL_TITLE,), absent=("SENT_BG_SUBJECT", "bob@corp.example", "AAMkSENTBG"))


class PrivateWindowPersistedTests(PersistedCase):
    def test_private_and_guest_windows_of_any_locale_leave_no_title_even_when_titles_are_opted_in(self):
        r = self.rig(store_unmatched_browser_titles=True)  # Chrome without a connected extension, and Firefox, store titles
        r.run(0, 10, 5, chrome_window(CONTROL_TITLE))
        windows = [("google-chrome", "SENT_DE - Google Chrome (Anonym)"),
                   ("google-chrome", "SENT_FR - Google Chrome (Navigation privée)"),
                   ("google-chrome", "SENT_RU - Google Chrome (инкогнито)"),
                   ("google-chrome", "SENT_JA - Google Chrome （シークレット モード）"),
                   ("google-chrome", "SENT_GUEST - Google Chrome (Gast)"),
                   ("brave-browser", "SENT_BRAVE - Brave (Private)"),
                   ("firefox", "SENT_FF_DE — Mozilla Firefox Privater Modus"),
                   ("firefox", "SENT_FF_PT — Mozilla Firefox — navegação privativa"),
                   ("firefox", "SENT_FF_UNKNOWN — Mozilla Firefox Zzz Modus")]
        for i, (wm, title) in enumerate(windows):
            r.run(12 + i * 11, 22 + i * 11, 5, window(300 + i, title, wm, wm, 5100 + i))
        self.assert_stored(r, controls=(CONTROL_TITLE,),
                           absent=("SENT_DE", "SENT_FR", "SENT_RU", "SENT_JA", "SENT_GUEST", "SENT_BRAVE", "SENT_FF_DE", "SENT_FF_PT", "SENT_FF_UNKNOWN"))


class UrlSecretPersistedTests(PersistedCase):
    SECRETS = ("AbCdEfGhIjKlMnOpQrStUv", "c2VudHNlY3JldHRva2VuMDEyMw", "SENTJSESSION", "SENT_ENCQ", "SENTDOT")

    def test_secret_shaped_path_segments_reach_no_table(self):
        r = self.rig()
        t = self.chrome_tab(r, 0, CONTROL_URL, CONTROL_TITLE)
        for url in ("https://app.example.com/invite/v2.local.AbCdEfGhIjKlMnOpQrStUv",
                    "https://app.example.com/s/c2VudHNlY3JldHRva2VuMDEyMw==",
                    "https://app.example.com/home;jsessionid=SENTJSESSIONABCDEF0123456789",
                    "https://app.example.com/oauth/redirect/https%3A%2F%2Fx.example%2Fcb%3Fcode%3DSENT_ENCQ",
                    "https://app.example.com/invite/ya29.SENTDOT1234567890abcdefgh?code=1#f"):
            t = self.chrome_tab(r, t, url, "Invite page")
        blob = self.assert_stored(r, controls=(CONTROL_TITLE, "https://app.example.com/home"), absent=self.SECRETS)
        self.assertTrue("https://app.example.com/oauth/redirect/*" in blob)


class TerminalPersistedTests(PersistedCase):
    def test_command_text_after_a_prompt_path_is_stored_in_no_table(self):
        import pwd
        user = pwd.getpwuid(os.getuid()).pw_name
        r = self.rig()
        t = self.chrome_tab(r, 0, CONTROL_URL, CONTROL_TITLE)
        titles = [f"{user}@localhost:~/SENT_DIR; export TOKEN=SENT_TOKEN_TERM",
                  f"{user}@localhost:~/proj$ export API_TOKEN=SENT_TOK_A",
                  f"{user}@build-server.example:~/proj - mysql -u root -pSENT_TOK_C"]
        for i, title in enumerate(titles):
            r.run(t + i * 11, t + i * 11 + 10, 5, window(401, title, "org.gnome.Ptyxis", "org.gnome.Ptyxis", 6200))
        # the next window has a plain title: it must not inherit a polluted directory either
        r.run(t + 40, t + 50, 5, window(401, "vim main.c", "org.gnome.Ptyxis", "org.gnome.Ptyxis", 6200))
        blob = self.assert_stored(r, controls=(CONTROL_TITLE,), absent=("SENT_DIR", "SENT_TOKEN_TERM", "SENT_TOK_A", "SENT_TOK_C"))
        self.assertTrue("terminal|cwd=(unknown)" in blob)

    def test_a_plain_prompt_title_is_still_recorded(self):
        import pwd
        user = pwd.getpwuid(os.getuid()).pw_name
        r = self.rig()
        r.run(0, 10, 5, window(401, f"{user}@localhost:/tmp", "org.gnome.Ptyxis", "org.gnome.Ptyxis", 6200))
        self.assert_stored(r, controls=(f"terminal|cwd={os.path.realpath('/tmp')}", f"{user}@localhost:/tmp"))


if __name__ == "__main__":
    unittest.main()
