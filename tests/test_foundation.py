import copy
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kiply import config, db, timeutil  # noqa: E402


class FoundationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["KIPLY_CONFIG_DIR"] = str(Path(self.tmp.name) / "cfg")
        os.environ["KIPLY_DATA_DIR"] = str(Path(self.tmp.name) / "data")
        for var in ("KIPLY_PORT", "KIPLY_OP_API_KEY", "KIPLY_ALLOW_INSECURE_OP"):
            os.environ.pop(var, None)
        config._tokens.clear()
        config._cache.update(key=None, cfg=None, warned=None)

    # ------------------------------------------------------------------ database
    def test_schema_created_and_idempotent(self):
        conn = db.connect()
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("segments", "window_spans", "tab_spans", "meetings", "evidence", "rules",
                  "manual_assignments", "wp_cache", "pushes", "pushed_intervals", "cache", "meta"):
            self.assertIn(t, tables)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertEqual(conn.execute("PRAGMA secure_delete").fetchone()[0], 1)
        conn.close()
        db.connect().close()
        self.assertEqual(stat.S_IMODE(os.stat(config.db_path()).st_mode), 0o600)

    def test_v1_rules_are_migrated_to_v2_with_their_ids_and_the_id_high_water_mark(self):
        path = Path(self.tmp.name) / "v1.sqlite3"
        conn = sqlite3.connect(str(path), isolation_level=None)
        self.addCleanup(conn.close)
        for statement in db._split_statements(db.MIGRATIONS[0]):  # noqa: SLF001 - a database as release 1 left it
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 1")
        for name, action, wp in (("atlas", "assign", 4217), ("lunch", "ignore", None), ("gone", "assign", 4218)):
            conn.execute("INSERT INTO rules(name,action,wp_id,wp_key,clauses,priority,applies_from,origin,created_at,updated_at) "
                         "VALUES(?,?,?,?,'[{\"app\":\"vscode\",\"project\":\"atlas\"}]',2,'2026-11-30','suggestion',10,11)",
                         (name, action, wp, "APEX-17" if wp == 4217 else None))
        conn.execute("DELETE FROM rules WHERE name = 'gone'")  # id 3 was handed out once: it must never come back
        db.init_db(conn)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
        rows = conn.execute("SELECT id, name, action, wp_id, wp_key, clauses, priority, applies_from, origin, created_at, "
                            "updated_at, until_branch FROM rules ORDER BY id").fetchall()
        self.assertEqual(rows, [(1, "atlas", "assign", 4217, "APEX-17", '[{"app":"vscode","project":"atlas"}]', 2, "2026-11-30",
                                 "suggestion", 10.0, 11.0, None),
                                (2, "lunch", "ignore", None, None, '[{"app":"vscode","project":"atlas"}]', 2, "2026-11-30",
                                 "suggestion", 10.0, 11.0, None)])
        cur = conn.execute("INSERT INTO rules(action,wp_id,clauses,created_at,updated_at) VALUES('suggest',4217,'[]',1,1)")
        self.assertEqual(cur.lastrowid, 4)
        with self.assertRaises(sqlite3.IntegrityError):  # a suggest-only rule names its work package, like assign
            conn.execute("INSERT INTO rules(action,clauses,created_at,updated_at) VALUES('suggest','[]',1,1)")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO rules(action,wp_id,clauses,created_at,updated_at) VALUES('other',1,'[]',1,1)")
        db.init_db(conn)  # idempotent
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM rules").fetchone()[0], 3)

    def test_quantise(self):
        self.assertEqual(timeutil.q(1.23456789), 1.235)

    def test_constraints_and_new_columns(self):
        conn = db.connect()
        with self.assertRaises(Exception):
            conn.execute("INSERT INTO rules(action,clauses,created_at,updated_at) VALUES('assign','[]',1,1)")
        conn.execute("INSERT INTO rules(action,clauses,created_at,updated_at,applies_until) VALUES('ignore','[]',1,1,'2026-12-01')")
        conn.execute("INSERT INTO pushes(batch_id,created_at,spent_on,wp_id,hours,seconds,status) "
                     "VALUES('b',1,'2026-12-01',5,1,3600,'released')")
        with self.assertRaises(Exception):
            conn.execute("INSERT INTO pushes(batch_id,created_at,spent_on,wp_id,hours,seconds,status) "
                         "VALUES('b',1,'2026-12-01',5,1,3600,'bogus')")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(segments)")}
        self.assertIn("row_key", cols)
        idx = {r[1] for r in conn.execute("PRAGMA index_list(meetings)")}
        self.assertIn("idx_meetings_time", idx)
        conn.close()

    # ------------------------------------------------------------------ config: persistence
    def test_update_persists_only_overrides_and_never_env_port(self):
        os.environ["KIPLY_PORT"] = "8899"
        cfg = config.load()
        self.assertEqual(cfg["server"]["port"], 8899)
        config.apply_settings_patch({"push": {"round_minutes": 30}})
        raw = json.loads(config.config_file().read_text())
        self.assertEqual(raw, {"push": {"round_minutes": 30}})  # no defaults, no env port frozen
        self.assertEqual(stat.S_IMODE(os.stat(config.config_file()).st_mode), 0o600)
        os.environ.pop("KIPLY_PORT")
        cfg = config.load()
        self.assertEqual(cfg["server"]["port"], config.DEFAULT_PORT)
        self.assertEqual(cfg["push"]["round_mode"], "nearest")

    def test_the_mail_switch_defaults_on_and_is_validated(self):
        self.assertIs(config.load()["tracking"]["mail_details"], True)  # default on
        self.assertTrue(config.mail_details({}))
        config.apply_settings_patch({"tracking": {"mail_details": False}})
        self.assertFalse(config.mail_details(config.load()))
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({"tracking": {"mail_details": "yes"}})

    def test_load_cached_survives_corrupt_file(self):
        config.apply_settings_patch({"push": {"round_minutes": 30}})
        self.assertEqual(config.load_cached()["push"]["round_minutes"], 30)
        config.config_file().write_text("{ not json", encoding="utf-8")
        cfg = config.load_cached()  # must not raise
        self.assertEqual(cfg["push"]["round_minutes"], 30)  # last good config
        with self.assertRaises(config.ConfigError):
            config.load()

    # ------------------------------------------------------------------ config: patch allowlist & safety
    def test_patch_rejects_unknown_and_protected_keys(self):
        for bad in ({"evil": {"x": 1}}, {"server": {"port": 9000}},
                    {"openproject": {"trusted_hosts": ["evil.example"]}},
                    {"integrations": {"chrome_extension_dir": "/tmp"}}, {"push": {"nonsense": 1}}):
            with self.assertRaises(config.ConfigError, msg=str(bad)):
                config.apply_settings_patch(bad)
        for bad in ({"push": {"max_hours_per_day": float("nan")}}, {"push": {"round_minutes": True}},
                    {"push": {"round_mode": "sideways"}}, {"openproject": {"allowed_project_ids": []}}):
            with self.assertRaises(config.ConfigError, msg=str(bad)):
                config.apply_settings_patch(dict(bad, confirm_safety_change=True))

    def test_a_dotted_key_is_refused_at_every_level_instead_of_crashing_or_being_stored_dead(self):
        """D4: ``{"push.round_minutes": 30}`` answered 200 and wrote a dead dotted key to config.json (the real value stayed
        15), ``{"openproject.base_url": ...}`` raised a KeyError (HTTP 500). A key is one name; nesting is the path."""
        config.apply_settings_patch({"push": {"round_minutes": 20}})
        before = config.config_file().read_text()
        bad = ({"push.round_minutes": 30}, {"ui.theme": "dark"}, {"meetings.min_duration_s": 70},
               {"openproject.base_url": "https://openproject.acme.example"}, {"openproject.api_key": "abc"},
               {"push.round_minutes": 30, "push": {"round_mode": "up"}},  # the dotted key spoils the whole patch
               {"push": {"round_minutes.x": 1}}, {"openproject": {"base_url.y": "https://a.example"}},
               {"meetings.teams_title_patterns": [{"kind": "chat", "pattern": "^(?P<chat>.+?)$"}]})
        for patch in bad:
            with self.subTest(patch=json.dumps(patch)[:60]):
                with self.assertRaises(config.ConfigError) as cm:
                    config.apply_settings_patch(patch)
                self.assertIn("nested", str(cm.exception))
                self.assertEqual(config.config_file().read_text(), before, "a refused patch must change nothing")
        self.assertEqual(config.load()["push"]["round_minutes"], 20)
        self.assertEqual(config.load()["push"]["round_mode"], config.DEFAULTS["push"]["round_mode"])
        # the dot is only refused as a SETTING name: the keys inside a map leaf are data and keep their dots
        config.apply_settings_patch({"tracking": {"pwa_apps": {"app.example.com": "Example"}}})
        self.assertEqual(config.load()["tracking"]["pwa_apps"]["app.example.com"], "Example")

    def test_safety_changes_need_confirmation(self):
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({"push": {"allow_weekends": True}})
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({"push": {"max_hours_per_day": 10}})
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({"openproject": {"allowed_project_ids": [1]}})
        config.apply_settings_patch({"push": {"max_hours_per_day": 7}})  # lowering the cap is fine
        config.apply_settings_patch({"push": {"allow_weekends": True}, "confirm_safety_change": True})
        self.assertTrue(config.load()["push"]["allow_weekends"])
        # an unrelated patch must not trip the scope check once the user customised the scope
        config.apply_settings_patch({"openproject": {"allowed_project_ids": [100]}, "confirm_safety_change": True})
        config.apply_settings_patch({"push": {"round_minutes": 30}})

    # ------------------------------------------------------------------ config: base url and key
    def test_base_url_validation(self):
        trusted = ["openproject.acme.example"]
        ok = config.validate_base_url("https://openproject.acme.example/", trusted)
        self.assertEqual(ok, "https://openproject.acme.example")
        for bad in ("http://openproject.acme.example", "https://evil.example",
                    "https://apikey:KEY@openproject.acme.example",
                    "https://openproject.acme.example@evil.example", "https://openproject.acme.example/?a=1",
                    "https://openproject.acme.example/#x", "", "ftp://x", "https://exämple.com"):
            with self.assertRaises(config.ConfigError, msg=bad):
                config.validate_base_url(bad, trusted)
        # without a list nothing is trusted: the defaults trust no host at all
        with self.assertRaises(config.ConfigError) as cm:
            config.validate_base_url("https://openproject.acme.example/")
        self.assertIn("kiply config trust-host openproject.acme.example", str(cm.exception))
        os.environ["KIPLY_ALLOW_INSECURE_OP"] = "1"
        self.assertEqual(config.validate_base_url("http://127.0.0.1:9999"), "http://127.0.0.1:9999")
        with self.assertRaises(config.ConfigError):
            config.validate_base_url("http://evil.example")

    def test_api_key_lives_only_in_secrets_and_is_never_returned(self):
        config.apply_settings_patch({"openproject": {"api_key": " secret-token-abcd "}})
        self.assertEqual(config.get_api_key(), ("secret-token-abcd", "secrets"))
        self.assertEqual(stat.S_IMODE(os.stat(config.secrets_file()).st_mode), 0o600)
        self.assertNotIn("secret-token", config.config_file().read_text() if config.config_file().exists() else "")
        self.assertNotIn("api_key", config.load()["openproject"])
        pub = config.public_view(config.load())
        self.assertNotIn("api_key", pub["openproject"])
        self.assertNotIn("secret-token", json.dumps(pub))
        self.assertTrue(pub["openproject"]["api_key_set"])
        self.assertEqual(pub["openproject"]["api_key_source"], "secrets")
        # unrelated patch keeps it
        config.apply_settings_patch({"push": {"round_minutes": 30}})
        self.assertEqual(config.get_api_key()[0], "secret-token-abcd")
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({"openproject": {"api_key": "has space"}})
        config.apply_settings_patch({"openproject": {"api_key": ""}})
        self.assertEqual(config.get_api_key(), (None, None))

    def test_changing_origin_clears_key(self):
        # trusted hosts are never set through the settings API (``kiply config trust-host`` writes them)
        config.save_raw({"openproject": {"trusted_hosts": ["openproject.acme.example", "other.example.org"],
                                         "base_url": "https://openproject.acme.example"}})
        config.apply_settings_patch({"openproject": {"api_key": "abcdefgh1234"}})
        config.apply_settings_patch({"openproject": {"base_url": "https://openproject.acme.example/"}})
        self.assertEqual(config.get_api_key()[0], "abcdefgh1234")  # same origin: key kept
        config.apply_settings_patch({"openproject": {"base_url": "https://other.example.org"}})
        self.assertEqual(config.get_api_key(), (None, None))  # origin changed: key cleared
        config.apply_settings_patch({"openproject": {"base_url": "https://openproject.acme.example",
                                                     "api_key": "newkey-123456"}})
        self.assertEqual(config.get_api_key()[0], "newkey-123456")

    def test_openproject_starts_unconfigured_and_the_empty_defaults_are_a_valid_config(self):
        cfg = config.load()
        self.assertEqual((cfg["openproject"]["base_url"], cfg["openproject"]["trusted_hosts"],
                          cfg["openproject"]["allowed_project_ids"]), ("", [], []))
        self.assertEqual(cfg["git"]["roots"], ["~/projects"])
        config.validate(copy.deepcopy(config.DEFAULTS))
        # the same empty values written on disk (what a fresh install leaves) load as they are, without a fallback
        config.save_raw({"openproject": {"base_url": "", "trusted_hosts": [], "allowed_project_ids": []}})
        self.assertEqual(config.load()["openproject"]["allowed_project_ids"], [])
        self.assertFalse(config.public_view(config.load())["openproject"]["api_key_set"])
        # a URL needs its host trusted first
        with self.assertRaises(config.ConfigError) as cm:
            config.apply_settings_patch({"openproject": {"base_url": "https://openproject.acme.example"}})
        self.assertIn("trust-host", str(cm.exception))
        config.save_raw({"openproject": {"trusted_hosts": ["openproject.acme.example"]}})
        config.apply_settings_patch({"openproject": {"base_url": "https://openproject.acme.example"}})
        self.assertEqual(config.load()["openproject"]["base_url"], "https://openproject.acme.example")
        # an empty scope is fine on disk, but the settings API never sets it empty, not even with the confirmation
        config.apply_settings_patch({"openproject": {"allowed_project_ids": [100, 200]}, "confirm_safety_change": True})
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({"openproject": {"allowed_project_ids": []}, "confirm_safety_change": True})
        self.assertEqual(config.load()["openproject"]["allowed_project_ids"], [100, 200])

    def test_api_key_file_and_env_sources(self):
        keyfile = Path(self.tmp.name) / "tok"
        keyfile.write_text("file-key-123456\n")
        config.save_raw({"openproject": {"api_key_file": str(keyfile)}})
        self.assertEqual(config.get_api_key(), ("file-key-123456", "file"))
        config.set_api_key("secrets-key-12345")
        self.assertEqual(config.get_api_key(), ("secrets-key-12345", "secrets"))  # secrets win

    def test_calendar_ics_urls_masked_in_public_view(self):
        config.apply_settings_patch({"meetings": {"calendar_ics": ["https://outlook.office365.com/owa/calendar/TOKEN123/reachcalendar.ics"]}})
        pub = config.public_view(config.load())
        self.assertNotIn("TOKEN123", json.dumps(pub))
        self.assertEqual(pub["meetings"]["calendar_ics_display"], ["outlook.office365.com/…"])
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({"meetings": {"calendar_ics": ["http://insecure.example/x.ics"]}})

    # ------------------------------------------------------------------ tokens
    def test_tokens(self):
        config.ensure_dirs()
        config.init_tokens()
        info = config.write_extension_file(8731)
        self.assertEqual(info["url"], "http://127.0.0.1:8731")
        self.assertEqual(len(info["token"]), 64)
        self.assertTrue(config.ingest_token_matches(info["token"]))
        self.assertFalse(config.ingest_token_matches("nope"))
        self.assertFalse(config.ingest_token_matches(None))
        self.assertFalse(config.ingest_token_matches(config.ui_token()))  # tokens are distinct
        self.assertTrue(config.ui_token_matches(config.ui_token()))
        self.assertEqual(json.loads(config.extension_file().read_text()), info)
        self.assertEqual(stat.S_IMODE(os.stat(config.extension_file()).st_mode), 0o600)
        # matching never touches the disk: deleting the file must not change the answer or recreate a token
        config.token_file().unlink()
        self.assertTrue(config.ingest_token_matches(info["token"]))
        self.assertFalse(config.token_file().exists())
        # wrong mode is repaired on load
        config.ui_token_file().chmod(0o644)
        config._tokens.clear()
        config.init_tokens()
        self.assertEqual(stat.S_IMODE(os.stat(config.ui_token_file()).st_mode), 0o600)

    def test_rotate_tokens_rewrites_extension_json_with_the_new_ingest_token(self):
        config.init_tokens()
        a = config.write_extension_file(8731)
        config.rotate_tokens()
        b = config.write_extension_file(8731)
        self.assertNotEqual(a["token"], b["token"])
        self.assertFalse(config.ingest_token_matches(a["token"]))
        self.assertTrue(config.ingest_token_matches(b["token"]))
        self.assertEqual(json.loads(config.extension_file().read_text()), b)

    def chrome_dir(self) -> Path:
        chrome_dir = Path(self.tmp.name) / "chrome-ext"
        chrome_dir.mkdir()
        config.save_raw({"integrations": {"chrome_extension_dir": str(chrome_dir)}})
        return chrome_dir

    def test_the_daemon_never_writes_into_the_chrome_extension_directory(self):
        """INS-4: the unit stops granting that directory (it holds code Chrome runs), so the daemon must not write there.
        ``install-app`` links ``pairing.json`` to ``extension.json``, which is written inside the sandbox."""
        chrome_dir = self.chrome_dir()
        config.init_tokens()
        info = config.write_extension_file(8731)
        self.assertEqual(list(chrome_dir.iterdir()), [])
        self.assertEqual(json.loads(config.extension_file().read_text()), info)
        self.assertEqual(config.write_extension_file(8731, {"integrations": {"chrome_extension_dir": str(chrome_dir)}}), info)
        self.assertEqual(list(chrome_dir.iterdir()), [])  # the cfg argument is still accepted, and still not a place to write

    def test_a_pairing_symlink_to_extension_json_survives_a_rotation_and_shows_the_new_token(self):
        """The link is what the Chrome extension fetches: replacing it with a regular file (what an atomic write into
        that directory did) would freeze the pairing at the token of that moment."""
        chrome_dir = self.chrome_dir()
        config.init_tokens()
        link = chrome_dir / "pairing.json"
        link.symlink_to(config.extension_file())  # install-app makes it; the daemon creates its target when it starts
        a = config.write_extension_file(8731)
        self.assertEqual(json.loads(link.read_text()), a)
        config.rotate_tokens()
        b = config.write_extension_file(8731)
        self.assertTrue(link.is_symlink(), "the pairing link was replaced by a regular file")
        self.assertEqual(os.readlink(link), str(config.extension_file()))
        self.assertEqual(json.loads(link.read_text()), b)
        self.assertEqual(json.loads(link.read_text())["token"], config.ingest_token())

    def test_a_read_only_chrome_directory_is_no_problem(self):
        """It used to raise (INS-2 made that a separate error, INS-4 removes the write altogether)."""
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        chrome_dir = self.chrome_dir()
        os.chmod(chrome_dir, 0o500)
        self.addCleanup(os.chmod, chrome_dir, 0o700)
        config.init_tokens()
        info = config.write_extension_file(8731)
        self.assertEqual(json.loads(config.extension_file().read_text()), info)

    def test_open_nonce_single_use_and_expiry(self):
        config.ensure_dirs()
        n = config.create_open_nonce()
        self.assertFalse(config.consume_open_nonce("wrong"))
        self.assertTrue(config.consume_open_nonce(n))  # SEC-02: a wrong guess does not burn the pending nonce
        self.assertFalse(config.consume_open_nonce(n))  # single use
        n = config.create_open_nonce()
        data = json.loads(config.nonce_file().read_text())
        data["expires"] = time.time() - 1
        config.nonce_file().write_text(json.dumps(data))
        self.assertFalse(config.consume_open_nonce(n))
        self.assertFalse(config.nonce_file().exists(), "an expired nonce is cleaned up")

    def test_a_flood_of_wrong_nonces_cannot_deny_the_holder(self):
        """SEC-02: any local process can POST /api/session; the 128-bit nonce makes guessing hopeless, so burning the
        pending nonce on a wrong guess protected nothing and let that process lock the user out of `kiply open`."""
        config.ensure_dirs()
        n = config.create_open_nonce()
        for i in range(200):
            self.assertFalse(config.consume_open_nonce("w%03d" % i + "x" * 10))
        self.assertTrue(config.nonce_file().exists())
        self.assertTrue(config.consume_open_nonce(n))
        self.assertFalse(config.nonce_file().exists())

    def test_the_correct_nonce_has_exactly_one_winner_under_concurrency(self):
        import threading
        config.ensure_dirs()
        for _ in range(30):
            n = config.create_open_nonce()
            results: list[bool] = []
            gate = threading.Barrier(6)

            def worker():
                gate.wait()
                results.append(config.consume_open_nonce(n))

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(results.count(True), 1, results)

    def test_a_malformed_nonce_file_is_removed_and_refused(self):
        config.ensure_dirs()
        for body in ('{"nonce": "abc12345", "expires": "soon"}\n', "not json", '{"nonce": 5, "expires": 1}'):
            config.nonce_file().write_text(body)
            self.assertFalse(config.consume_open_nonce("abc12345"))
            self.assertFalse(config.nonce_file().exists(), body)

    def test_ensure_dirs_does_not_chmod_existing(self):
        existing = Path(self.tmp.name) / "existing"
        existing.mkdir(mode=0o755)
        os.chmod(existing, 0o755)
        os.environ["KIPLY_CONFIG_DIR"] = str(existing)
        config.ensure_dirs()
        self.assertEqual(stat.S_IMODE(os.stat(existing).st_mode), 0o755)

    # ------------------------------------------------------------------ time
    def test_timeutil_dst(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Madrid"
        time.tzset()
        try:
            s, e = timeutil.day_bounds("2026-03-29")
            self.assertEqual(e - s, 23 * 3600)
            s, e = timeutil.day_bounds("2026-10-25")
            self.assertEqual(e - s, 25 * 3600)
            s, e = timeutil.day_bounds("2026-12-03")
            self.assertEqual(e - s, 24 * 3600)
            self.assertEqual(timeutil.local_day(s + 5), "2026-12-03")
            self.assertEqual(timeutil.next_midnight(s + 5), e)
            self.assertTrue(timeutil.is_weekend("2026-12-05"))
            self.assertFalse(timeutil.is_weekend("2026-12-03"))
            self.assertEqual(list(timeutil.iter_days("2026-12-30", "2027-01-02")),
                             ["2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02"])
            # the hour the fall-back repeats: the same wall clock twice, told apart by the offset (the export uses this)
            fallback = timeutil.day_bounds("2026-10-25")[0] + 2 * 3600 + 1800  # 02:30, first time
            self.assertEqual(timeutil.local_iso(fallback), "2026-10-25T02:30:00+02:00")
            self.assertEqual(timeutil.local_iso(fallback + 3600), "2026-10-25T02:30:00+01:00")
            self.assertEqual(timeutil.local_iso(s + 0.4), "2026-12-03T00:00:00+01:00")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()


class TitlePatternSettingsTest(unittest.TestCase):
    """G6: ``meetings.teams_title_patterns`` / ``meetings.outlook_title_patterns`` are real, validated settings.

    The patterns are regular expressions that run on window titles other people influence, so the gate is strict on SAVE
    and lenient on LOAD (an old hand-edited entry must never invalidate the whole config.json)."""

    TEAMS = "meetings.teams_title_patterns"
    OUTLOOK = "meetings.outlook_title_patterns"
    CHAT = "^Conversaci(?:\u00f3|o)n con (?P<chat>[^|]+?) *[|] *Microsoft Teams$"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["KIPLY_CONFIG_DIR"] = str(Path(self.tmp.name) / "cfg")
        os.environ["KIPLY_DATA_DIR"] = str(Path(self.tmp.name) / "data")
        for var in ("KIPLY_PORT", "KIPLY_OP_API_KEY", "KIPLY_ALLOW_INSECURE_OP"):
            os.environ.pop(var, None)
        config._tokens.clear()
        config._cache.update(key=None, cfg=None, warned=None)

    def put(self, key: str, value, **rest) -> dict:
        section, name = key.split(".")
        return config.apply_settings_patch({section: {name: value}, **rest})

    def entry(self, pattern: str, kind: str = "chat", **kw) -> dict:
        return dict({"kind": kind, "pattern": pattern}, **kw)

    def assertRefused(self, key: str, value, msg=None):
        before = config.config_file().read_text() if config.config_file().exists() else None
        with self.assertRaises(config.ConfigError, msg=msg or repr(value)[:80]):
            self.put(key, value)
        after = config.config_file().read_text() if config.config_file().exists() else None
        self.assertEqual(after, before, "a refused patch must change nothing")

    # ------------------------------------------------------------------ the keys exist
    def test_both_keys_are_settings_with_empty_defaults(self):
        for key in (self.TEAMS, self.OUTLOOK):
            self.assertIn(key, config._SCHEMA)
            self.assertEqual(config.get(config.load(), key), [])
            self.assertEqual(config.get(config.public_view(config.load()), key), [])
        self.assertEqual(config.DEFAULTS["meetings"]["teams_title_patterns"], [])
        self.assertEqual(config.DEFAULTS["meetings"]["outlook_title_patterns"], [])

    def test_a_valid_list_is_stored_canonical_read_back_and_used_by_the_matcher(self):
        from kiply.enrich import policy, teams
        title = "Conversaci\u00f3n con Ana Torres | Microsoft Teams"
        before = policy.get_policy(config.load())
        self.assertEqual(teams.teams_facets(title, before.teams_patterns, record=False)["section"], "meeting")  # built-in guess
        out = config.apply_settings_patch({"meetings": {
            self.TEAMS.split(".")[1]: [self.entry(self.CHAT), {"kind": "other", "pattern": "^Call with .* [|] Microsoft Teams$",
                                                              "strength": "strong"}, self.entry("^Huddle$", "app", strength=None)],
            self.OUTLOOK.split(".")[1]: [{"kind": "section", "pattern": "^(?P<section>Correo) de (?P<account>.+?) - Outlook$"}]}})
        stored = json.loads(config.config_file().read_text())["meetings"]
        self.assertEqual(stored["teams_title_patterns"],
                         [{"kind": "chat", "pattern": self.CHAT, "strength": ""},
                          {"kind": "other", "pattern": "^Call with .* [|] Microsoft Teams$", "strength": "strong"},
                          {"kind": "app", "pattern": "^Huddle$", "strength": ""}])  # canonical: strength always present
        self.assertEqual(out["meetings"]["teams_title_patterns"], stored["teams_title_patterns"])
        self.assertEqual(config.public_view(config.load())["meetings"]["outlook_title_patterns"], stored["outlook_title_patterns"])
        policy.reset_caches()
        after = policy.get_policy(config.load())
        self.assertEqual(teams.teams_facets(title, after.teams_patterns, record=False), {"section": "chat", "chat": "Ana Torres"})
        self.assertEqual(teams.outlook_facets("Correo de Ana - Outlook", None, after.outlook_patterns, record=False),
                         {"section": "mail"})
        info = teams.parse_teams_title("Call with Lab | Microsoft Teams", after.teams_patterns)
        self.assertEqual((info["kind"], info["strength"]), ("other", "strong"))

    def test_an_empty_list_clears_and_a_replacement_is_whole(self):
        self.put(self.TEAMS, [self.entry(self.CHAT)])
        self.put(self.TEAMS, [self.entry("^A (?P<chat>.+?)$"), self.entry("^B (?P<chat>.+?)$")])
        self.assertEqual([e["pattern"] for e in config.load()["meetings"]["teams_title_patterns"]],
                         ["^A (?P<chat>.+?)$", "^B (?P<chat>.+?)$"])
        self.put(self.TEAMS, [])
        self.assertEqual(config.load()["meetings"]["teams_title_patterns"], [])

    def test_a_patch_that_does_not_touch_the_patterns_never_spawns_the_probe(self):
        from unittest import mock
        with mock.patch.object(config.subprocess, "run", side_effect=AssertionError("probe spawned")) as run:
            config.apply_settings_patch({"push": {"round_minutes": 30}})
            self.put(self.TEAMS, [])
        run.assert_not_called()

    # ------------------------------------------------------------------ shape
    def test_the_shape_of_the_value_and_of_every_entry_is_checked(self):
        pattern = self.CHAT
        for value in (None, "nope", {}, {"kind": "chat", "pattern": "a"}, 5, True, [5], ["x"], [None], [[]], [{}],
                      [{"kind": "chat"}], [{"pattern": "abc"}], [{"kind": "nope", "pattern": "abc"}],
                      [{"kind": 5, "pattern": "abc"}], [{"kind": None, "pattern": "abc"}],
                      [{"kind": ["chat"], "pattern": "abc"}], [{"kind": {"a": 1}, "pattern": "abc"}],  # unhashable kinds
                      [self.entry("")], [self.entry(5)], [self.entry(None)], [self.entry(["a"])],
                      [self.entry("abc", strength="Strong")], [self.entry("abc", strength="STRONG")],
                      [self.entry("abc", strength=1)], [self.entry("abc", strength=True)], [self.entry("abc", strength="maybe")],
                      [dict(self.entry("abc"), extra=1)], [dict(self.entry("abc"), flags="i")],
                      [self.entry(pattern)] * (config.MAX_TITLE_PATTERNS + 1),
                      [self.entry("a" * (config.MAX_TITLE_PATTERN_LEN + 1))],
                      [self.entry("abc\n")], [self.entry("a\x00b")], [self.entry("a\u202eb")], [self.entry("a\u2028b")]):
            with self.subTest(value=repr(value)[:60]):
                self.assertRefused(self.TEAMS, value)
                self.assertRefused(self.OUTLOOK, value)

    def test_the_limits_are_inclusive(self):
        self.put(self.TEAMS, [self.entry(f"^p{i} (?P<chat>.+?)$") for i in range(config.MAX_TITLE_PATTERNS)])
        self.assertEqual(len(config.load()["meetings"]["teams_title_patterns"]), config.MAX_TITLE_PATTERNS)
        self.put(self.OUTLOOK, [self.entry("^" + "a" * (config.MAX_TITLE_PATTERN_LEN - 2) + "$", "other")])

    def test_no_message_echoes_the_pattern(self):
        secret = "SECRET-TITLE-TEXT-77"
        for pattern in (f"({secret}+)+$", f"(?={secret})", f"{secret}{{", "[" + secret):
            with self.assertRaises(config.ConfigError) as cm:
                self.put(self.TEAMS, [self.entry(pattern)])
            self.assertNotIn(secret, str(cm.exception))
            self.assertIn("[0]", str(cm.exception))  # but it names the entry

    # ------------------------------------------------------------------ the regular expression
    def test_unsafe_or_unsupported_regular_expressions_are_refused(self):
        bad = [
            "(a+)+$", "(a*)*b", "(a|aa)+$", "(a|aa)*$", "(a|aa){1,300}$", "(.*)*x", "(.+)+", "(?:a+)*", "(?:a?){1,5}",
            "(?:(?:a|b)?){5}", "((a+)b)+", "^(?P<chat>\\w+(?: \\w+){0,3})$",  # a repeated group may hold plain characters only
            "(?P<chat>a)\\1", "^(.*)\\1$", "(?P<chat>.+)(?P=chat)",  # back-references
            "(?=a)b", "(?!a)b", "(?<=a)b", "(?<!a)b", "(?i)abc", "(?s:a)", "(?#comment)", "(?>a+)", "(?(1)a|b)",  # (? constructs
            "a*+", "a++", "a?+", "a**", "a+*", "a{2}{3}", "a*?*",  # stacked and possessive quantifiers
            "a{99999999999}", "a{4294967296}", "a{1,4294967296}", "a{301}", "a{0,301}", "a{5,2}",  # counts (OverflowError)
            "{foo}", "a{", "a{,}", "a{x}", "[[:alpha:]]", "[a[b]", "[a--b]", "[a&&b]", "[abc", "(abc", "abc)", "\\", "a\\",
            "\\Aabc", "\\Zabc", "\\x41", "\\u0041", "\\g<1>", "\\k<a>", "\\é", "^*", "$+", "\\b*",
            "(" * 4 + "a" + ")" * 4,  # nesting depth
            "^" + ".*" * (config._MAX_WIDE + 1) + "x$",  # too many repeating quantifiers
            "^" + "a?" * (config._MAX_OPTIONAL + 1) + "$", "a|" * (config._MAX_BARS + 1) + "b",
            "(?:a|b)(?:c|d)(?:e|f)(?:g|h)(?:i|j)",  # too many groups with alternatives
            "[z-a]", "(?P<1>a)", "(?P<chat>a)(?P<chat>b)",
        ]
        for pattern in bad:
            with self.subTest(pattern=pattern[:50]):
                self.assertRefused(self.TEAMS, [self.entry(pattern)])
                self.assertRefused(self.OUTLOOK, [self.entry(pattern, "section")])

    def test_only_the_group_names_the_matcher_reads_are_allowed(self):
        self.put(self.TEAMS, [self.entry("^(?P<channel>.+?) in (?P<team>.+?)(?: on (?P<tenant>.+?))?$", "channel"),
                              self.entry("^(?P<meeting>.+?)$", "meeting"), self.entry("^(?P<section>.+?)$", "section")])
        for name in ("kind", "strength", "account", "evil", "__class__", "chat_2", "Chat"):
            self.assertRefused(self.TEAMS, [self.entry(f"^(?P<{name}>.+?)$")], name)
        self.put(self.OUTLOOK, [self.entry("^(?P<section>Mail) - (?P<account>.+?) - Outlook$", "section")])
        for name in ("chat", "team", "channel", "meeting", "tenant", "kind"):
            self.assertRefused(self.OUTLOOK, [self.entry(f"^(?P<{name}>.+?)$", "section")], name)

    def test_what_the_matcher_would_silently_drop_is_refused_not_saved(self):
        """``enrich.teams._regex_is_safe`` ignores a pattern whose group holding a repeat is directly followed by a repeat
        (``(?P<x>.+?)\\s*``); saving it would leave a dead entry the user believes works, so the gate asks for the same."""
        from kiply.enrich import teams
        for pattern in (r"^(?P<chat>[^|]+?)\s*\|\s*Microsoft Teams$",):
            if teams._regex_is_safe(pattern):  # noqa: SLF001 - the matcher was fixed to accept it: nothing to refuse
                self.put(self.TEAMS, [self.entry(pattern)])
            else:
                self.assertRefused(self.TEAMS, [self.entry(pattern)])
        for pattern in (r"^(?P<chat>[^|]+?) *\| *Microsoft Teams$", r"^(?P<chat>[^|]+?)[ ]*[|][ ]*Microsoft Teams$"):
            self.assertTrue(teams._regex_is_safe(pattern), pattern)  # noqa: SLF001
            self.put(self.TEAMS, [self.entry(pattern)])

    def test_useful_patterns_are_accepted(self):
        good = [
            "^Conversaci(?:\u00f3|o)n con (?P<chat>.+?) [|] Microsoft Teams$",
            "^(?P<channel>[^|]+?) [|] (?P<team>[^|]+?)(?: [|] (?P<tenant>[^|]+?))? [|] Microsoft Teams$",
            "^(?:[(]\\d+\\+?[)] ?)?(?P<chat>[^|]{1,100}?) [|] Microsoft Teams$", "^Reuni\u00f3n: (?P<meeting>.{1,200}) [|] Microsoft",
            "^\\{literal\\}$", "Teams call", "^Llamada (?:con|de) (?P<chat>[^|]+?)$",
            # natural shapes the tightened gate must keep: 3 wildcards, separators that may be padded
            "^(?P<chat>[^|]+?) *[|] *Microsoft Teams$",
            "^(?P<channel>[^|]+?) [|] (?P<team>[^|]+?)(?: [|] (?P<tenant>[^|]+?))? [|] Microsoft Teams$",
            "^(?P<chat>[^|]+?) - (?P<team>[^|]+?) - (?P<channel>.+?)$", "^Chat: (?P<chat>.+?) [|] .+$",
        ]
        for pattern in good:
            with self.subTest(pattern=pattern):
                self.put(self.TEAMS, [self.entry(pattern)])

    # ------------------------------------------------------------------ D1 / DEF-1: polynomial patterns
    # Each of these passed every layer of the first round (grammar, re.compile, _regex_is_safe, the probe) and costs seconds
    # to ever on ONE 300-character title that merely holds the pattern's own literals. ``re`` holds the GIL, so the whole
    # daemon stops answering, not just the request.
    FREEZERS = (
        "^Chat: " + ".*" * 5 + "!$",  # D1: the probe's titles never began with 'Chat: ', so it matched nothing and returned
        "^Chat: " + r"\w*" * 4 + "!$",
        "^Chat: " + ".*" * 10 + "!$",
        "^" + ".*;" * 4 + "(?P<chat>z)$",  # DEF-1: ';' was not a character the probe built its titles from
        "^" + ".*;" * 5 + "(?P<chat>z)$",
        "^" + ".*;" * 6 + "(?P<chat>z)$",
    )

    def test_a_polynomial_pattern_is_refused_whatever_literal_it_starts_with(self):
        started = time.monotonic()
        for pattern in self.FREEZERS:
            with self.subTest(pattern=pattern):
                self.assertRefused(self.TEAMS, [self.entry(pattern)])
                self.assertRefused(self.OUTLOOK, [self.entry(pattern.replace("(?P<chat>", "(?P<section>"), "section")])
        self.assertLess(time.monotonic() - started, 5, "the refusal is a scan, not a wait for the probe to give up")

    def test_the_scanner_bounds_wildcards_and_repeats_that_swallow_each_other(self):
        scan = lambda p: config._scan_title_regex(p, config._TITLE_GROUPS["teams_title_patterns"])  # noqa: E731
        for ok in (".*;" * config._MAX_WILD + "z",  # inclusive limits ...
                   r"\w*" * config._MAX_LINKED + "z", "a*;" * config._MAX_WIDE + "z",  # (a* cannot swallow the ';': a unique split)
                   "^(?P<channel>[^|]+?) [|] (?P<team>[^|]+?) [|] Microsoft Teams$",  # ... and natural shapes
                   "^(?P<channel>[^|]+?) [|] (?P<team>[^|]+?)(?: [|] (?P<tenant>[^|]+?))? [|] Microsoft Teams$",
                   "^(?P<chat>[^|]+?) *[|] *Microsoft Teams$", "^(?P<chat>.{1,100}?) - (?P<team>.+?)$",
                   "^(?P<chat>.+?) - (?P<team>.+?) - (?P<channel>.+?)$", r"\d+[a-z]+\d+[a-z]+\d+[a-z]+\d+[a-z]+",  # disjoint classes
                   "[\\w;]*;[\\w,]*,[\\w:]*:[\\w.]*[.]z"):  # each separator can be swallowed by one side only
            with self.subTest(ok=ok[:50]):
                scan(ok)
        too_many_wild = (".*;" * (config._MAX_WILD + 1) + "z", ".{1,50};" * (config._MAX_WILD + 1), "[^|]+;" * (config._MAX_WILD + 1),
                         r"\S+;" * (config._MAX_WILD + 1), r"\W*;" * (config._MAX_WILD + 1), r"\D*;" * (config._MAX_WILD + 1),
                         "(?:.*)" * (config._MAX_WILD + 1))
        chains = (r"\w*" * (config._MAX_LINKED + 1), "x*" * (config._MAX_LINKED + 1), "a*a?a*a?a*a?a*",  # adjacent
                  r"(?P<chat>\w*)(?:\w*)\w*\w*", "a+" * (config._MAX_LINKED + 1), "a{2,9}" * (config._MAX_LINKED + 1),
                  r"\w*\s*\d*\w*\w*", r"\w*\s*\d*[a-z0-9]*[a-z]*",  # \s* may match nothing: the others are next to each other
                  r"\d*[a-z]*\d*[a-z]*\d*[a-z]*\d*[a-z]*",  # on digits alone the [a-z]* match nothing: \d*\d*\d*\d*
                  "[\\w;]*;" * (config._MAX_LINKED + 1) + "z", "[\\w ;,:]*;[\\w ;,:]*,[\\w ;,:]*:[\\w ;,:]*;z",  # separators both sides swallow
                  "[\\w -]+ - " * (config._MAX_LINKED + 1) + "z",  # a multi-character separator
                  r"\w*(?:-)?\w*\w*\w*", r"\w*(?:-|;)?\w*\w*\w*", r"\w*(?:-|)\w*\w*\w*",  # a group that may match nothing
                  "(?P<chat>x*)" * (config._MAX_LINKED + 1), "(?:ab)*" * (config._MAX_LINKED + 1), "\u00fc*" * (config._MAX_LINKED + 1))
        # separate chains multiply (3 + 3 steps on a title of a run of x's, then a run of spaces): counted over the whole pattern
        total = ("^x*\\S+ * *[ ;]*!$", "^[|;]*Chat: .*\\w*x?x*(?:; )+[|]z$",  # about 0.1 s each on the worst title
                 "^a?\\w*x[^|]+?x *\\s*[|;]*[ ;]* - Chat: z$", "^[a-z]*[a-z]*a* - .{1,50}.+?a?1(?:ab)*[\\w -]+(?P<chat>z)$",
                 "^(?P<channel>[^|]+?) *[|] *(?P<team>[^|]+?) *[|] *Microsoft Teams$",  # ~0.1 s on 75 spaces, a '|', 224 spaces
                 "^(?P<channel>[^|]+?) *[|] *(?P<team>[^|]+?)(?: *[|] *(?P<tenant>[^|]+?))? *[|] *Microsoft Teams$")  # never ends
        for bad in (*too_many_wild, *chains, *total, "a*;" * (config._MAX_WIDE + 1) + "z"):
            with self.subTest(bad=bad[:50]):
                with self.assertRaises(config._Unsafe):
                    scan(bad)
        self.assertLessEqual(config._MAX_WIDE, 8)  # D1: 10 adjacent quantifiers never finished on 300 characters

    def test_title_pattern_problem_tells_the_consumer_what_the_gate_would_refuse_without_running_anything(self):
        for pattern in self.FREEZERS:
            reason = config.title_pattern_problem("teams_title_patterns", pattern)
            self.assertIsInstance(reason, str, pattern)
            self.assertNotIn("Chat", reason)  # never the pattern itself
        self.assertIsNone(config.title_pattern_problem("teams_title_patterns", self.CHAT))
        self.assertIsNone(config.title_pattern_problem("outlook_title_patterns", "^(?P<section>Correo) - Outlook$"))
        self.assertIn("named group", config.title_pattern_problem("outlook_title_patterns", "^(?P<chat>.+?)$"))
        for key, value in (("teams_title_patterns", None), ("nope", "a"), ("teams_title_patterns", "a" * 301),
                           ("teams_title_patterns", "a\nb")):
            self.assertIsInstance(config.title_pattern_problem(key, value), str)

    def test_the_probe_builds_its_titles_from_the_literals_of_each_pattern(self):
        semi = config._probe_strings("^" + ".*;" * 5 + "(?P<chat>z)$")
        self.assertIn(";" * 299 + "\x01", semi)  # every literal character, in a long run
        chat = config._probe_strings("^Chat: " + ".*" * 5 + "!$")
        self.assertTrue(any(s.startswith("Chat: " + "a" * 50) for s in chat), "the literal prefix followed by a filler")
        sep = config._probe_strings(r"^[\w -]+ - [\w -]+ - [\w -]+ - !$")
        self.assertTrue(any(s.startswith(" - " * 50) for s in sep), "a multi-character separator, repeated")
        for s in (*semi, *chat, *sep):
            self.assertLessEqual(len(s), 300)  # what the title matcher sees
            self.assertTrue(s.endswith("\x01"))  # a character no literal accepts: the match has to fail at the very end
        self.assertLessEqual(len(config._probe_strings("^" + "".join(chr(0x4e00 + i) for i in range(120)) + "$")), 260)

    # ------------------------------------------------------------------ the time guard
    def test_the_probe_alone_refuses_the_freezers_it_used_to_wave_through(self):
        started = time.monotonic()
        for pattern in self.FREEZERS:  # the scanner would refuse them first: the probe is the second, measured layer
            with self.subTest(pattern=pattern):
                with self.assertRaises(config.ConfigError) as cm:
                    config.probe_title_patterns([(self.TEAMS, 0, pattern)])
                self.assertIn("too slow", str(cm.exception))
        self.assertLess(time.monotonic() - started, 6 * 1.5)  # interrupted by the CPU budget, not by the 5 s timeout

    def test_a_pattern_the_scanner_accepts_is_still_measured_against_a_cpu_budget(self):
        from unittest import mock
        pattern = "^" + ".*;" * config._MAX_WILD + "(?P<chat>z)$"  # allowed by the scanner; tens of ms on 300 ';'
        self.assertEqual(config.check_title_patterns(self.TEAMS, [self.entry(pattern)])[0]["pattern"], pattern)
        with mock.patch.object(config, "_PROBE_MATCH_BUDGET_S", 0.001):
            with self.assertRaises(config.ConfigError) as cm:
                self.put(self.TEAMS, [self.entry("^(?P<chat>.+?)$"), self.entry(pattern)])
        self.assertIn("[1]", str(cm.exception))
        self.assertIn("too slow", str(cm.exception))
        self.assertFalse(config.config_file().exists())

    def test_a_pattern_that_backtracks_for_ever_is_killed_at_the_timeout_and_nothing_is_left_running(self):
        """The backstop behind the CPU budget: a child that cannot be interrupted is killed at the wall-clock timeout."""
        from unittest import mock
        slow = "^" + ".*" * 10 + "x$"  # not inside the grammar any more: measured by the probe directly
        with mock.patch.object(config, "_PROBE_TIMEOUT_S", 1.0), mock.patch.object(config, "_PROBE_MATCH_BUDGET_S", 1000.0):
            started = time.monotonic()
            with self.assertRaises(config.ConfigError) as cm:
                config.probe_title_patterns([(self.TEAMS, 0, "^(?P<chat>.+?)$"), (self.TEAMS, 1, slow)])
        self.assertLess(time.monotonic() - started, 5)  # killed at the timeout, not when it would have ended
        self.assertIn("[1]", str(cm.exception))  # names the slow entry, not the fine one
        self.assertIn("too slow", str(cm.exception))
        mine = subprocess.run(["pgrep", "-P", str(os.getpid())], capture_output=True, text=True).stdout.split()
        self.assertEqual(mine, [], "no probe process may outlive its check")

    def test_nothing_the_gate_accepts_can_freeze_the_matcher_on_a_title_of_the_patterns_own_characters(self):
        """The property the gate exists for, measured instead of argued: random patterns made of the pieces titles and
        wildcards are made of go through the whole gate (grammar, ``re.compile``, the consumer's check, the probe); every
        one it ACCEPTS is then matched, in a child with a hard limit, against titles built independently of the probe (blocks
        of one or two characters, a literal prefix, whole words). Before D1 / DEF-1 this loop saved patterns that need
        seconds to for ever; the worst accepted one costs a few tens of milliseconds."""
        import random
        rng = random.Random(11)
        literals = ["Chat: ", ";", "[|]", " - ", "a", "1", "x", ": ", ", ", "-", " "]
        items = [".*", ".+?", r"\w*", r"\w+", r"\s*", " *", "[^|]+?", "[^;]*", r"\d+", "[a-z]*", "a*", "x*", r"[\w ;]*", r"[\w -]+",
                 r"\S+", ".{1,50}", "[ ;]*", "[|;]*", "(?:ab)*", "(?:; )+", "x?", "a?"]
        accepted: list[str] = []
        for _ in range(110):
            body = "".join(rng.choice(items) if rng.random() < 0.6 else rng.choice(literals) for _ in range(rng.randint(2, 11)))
            pattern = "^" + body + rng.choice(["!", "z", "(?P<chat>z)"]) + "$"
            try:
                config.check_title_patterns(self.TEAMS, [self.entry(pattern)])
                config.probe_title_patterns([(self.TEAMS, 0, pattern)])
            except config.ConfigError:
                continue
            accepted.append(pattern)
        self.assertGreater(len(accepted), 40, "the generator must produce patterns the gate accepts, or this proves nothing")
        pool = ["Chat: ", ";", "|", " - ", "a", "1", "x", ": ", ", ", "-", " ", "ab", "; ", "a "]
        titles = []
        for f in pool:
            titles += [(f * 300)[:299], ("Chat: " + f * 300)[:299], ("a" + f * 300)[:299]]
        titles += [(a * 150 + b * 150)[:299] for a in pool for b in pool] + [((a + b) * 150)[:299] for a in pool for b in pool]
        titles += ["".join(rng.choice(pool) for _ in range(300))[:299] for _ in range(30)]
        script = ("import json, re, resource, sys, time\n"
                  "resource.setrlimit(resource.RLIMIT_CPU, (150, 150))\n"
                  "job = json.load(sys.stdin)\n"
                  "worst = 0.0\n"
                  "for pattern in job['patterns']:\n"
                  "    rx = re.compile(pattern, re.IGNORECASE)\n"
                  "    for text in job['titles']:\n"
                  "        t0 = time.process_time(); rx.match(text + '\\x01'); worst = max(worst, time.process_time() - t0)\n"
                  "print(worst)\n")
        done = subprocess.run([sys.executable, "-I", "-c", script], input=json.dumps({"patterns": accepted, "titles": titles}),
                              capture_output=True, text=True, timeout=170, check=False)
        self.assertEqual(done.returncode, 0, "an accepted pattern ran into the 150 s CPU limit: " + done.stderr[-200:])
        self.assertLess(float(done.stdout), 0.35, "the slowest accepted pattern, in CPU seconds for ONE match")

    def test_an_unavailable_probe_fails_closed(self):
        from unittest import mock
        for exc in (FileNotFoundError("no python"), PermissionError("denied"), OSError("EMFILE")):
            with mock.patch.object(config.subprocess, "run", side_effect=exc):
                self.assertRefused(self.TEAMS, [self.entry("^(?P<chat>.+?)$")])
        crashed = subprocess.CompletedProcess([], 1, stdout="0\n", stderr="Traceback")
        with mock.patch.object(config.subprocess, "run", return_value=crashed):
            self.assertRefused(self.TEAMS, [self.entry("^(?P<chat>.+?)$")])
        unfinished = subprocess.CompletedProcess([], 0, stdout="0\n", stderr="")  # exited 0 without finishing
        with mock.patch.object(config.subprocess, "run", return_value=unfinished):
            self.assertRefused(self.TEAMS, [self.entry("^(?P<chat>.+?)$")])
        self.assertFalse(config.config_file().exists())

    def test_the_other_leaves_of_a_refused_patch_are_not_applied_either(self):
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({"push": {"round_minutes": 30},
                                         "meetings": {"teams_title_patterns": [self.entry("(a+)+$")]}})
        self.assertEqual(config.load()["push"]["round_minutes"], 15)
        self.assertFalse(config.config_file().exists())

    def test_a_dotted_top_level_key_is_refused_instead_of_being_stored_where_nothing_reads_it(self):
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({self.TEAMS: [self.entry("^(?P<chat>.+?)$")]})
        self.assertFalse(config.config_file().exists())

    # ------------------------------------------------------------------ load stays lenient
    def test_a_hand_edited_file_with_unusable_entries_still_loads(self):
        """The keys were free-form hand-edit keys: an entry the gate would refuse (look-around, unknown group, a non-list
        value) must not make load() raise and drop the rest of the user's settings."""
        config.config_dir().mkdir(parents=True, exist_ok=True)
        config.config_file().write_text(json.dumps({"push": {"round_minutes": 30}, "meetings": {
            "teams_title_patterns": [{"kind": "chat", "pattern": "(?=x)(?P<evil>.+)"}, "junk", 7,
                                     {"kind": "chat", "pattern": 5, "strength": None, "extra": 1}] + [{"kind": "chat", "pattern": "a"}] * 30,
            "outlook_title_patterns": "nope"}}), encoding="utf-8")
        cfg = config.load()
        self.assertEqual(cfg["push"]["round_minutes"], 30)
        view = config.public_view(cfg)["meetings"]
        self.assertEqual(view["outlook_title_patterns"], [])
        shown = view["teams_title_patterns"]
        self.assertEqual(len(shown), config.MAX_TITLE_PATTERNS)  # what the matcher reads
        self.assertEqual(shown[0], {"kind": "chat", "pattern": "(?=x)(?P<evil>.+)", "strength": ""})  # visible, so it can be fixed
        self.assertEqual(shown[1], {"kind": "chat", "pattern": "", "strength": ""})
        for e in shown:
            self.assertEqual(set(e), {"kind", "pattern", "strength"})
            self.assertTrue(all(isinstance(v, str) for v in e.values()))
        # and saving a good list over it works
        self.put(self.TEAMS, [self.entry("^(?P<chat>.+?)$")])


if __name__ == "__main__":
    unittest.main()
