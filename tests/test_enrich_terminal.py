"""Terminal titles, cwd resolution, /proc enrichment (faked), recent-context inference."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply import config, enrich  # noqa: E402
from kiply.enrich import _common as C  # noqa: E402
from kiply.enrich import terminal as TM  # noqa: E402

from test_enrich_common import LOCAL_HOST, EnrichCase, load_fixture, make_cfg  # noqa: E402


class TitleParsingTests(unittest.TestCase):
    def test_fixture_titles(self):
        data = load_fixture("terminal.json")
        for case in data["cases"]:
            title = case["title"].replace("{host}", LOCAL_HOST)
            got = TM.parse_terminal_title(title, home=data["home"], me="me")
            if case["expect"] is None:
                self.assertIsNone(got, title)
                continue
            self.assertIsNotNone(got, title)
            for key, value in case["expect"].items():
                self.assertEqual(got[key], value, (title, key))

    def test_tilde_uses_the_home_of_the_title_user(self):
        """``~`` belongs to the user named in the title; the user database is faked so the test is hermetic."""
        import pwd
        import types

        def getpwnam(name):
            homes = {"alice": "/home/alice", "root": "/root"}
            if name not in homes:
                raise KeyError(name)
            return types.SimpleNamespace(pw_dir=homes[name])

        with mock.patch.object(pwd, "getpwnam", getpwnam), \
                mock.patch.object(pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_name="alice")), \
                mock.patch.dict(os.environ, {"HOME": "/home/alice"}):
            self.assertEqual(TM.parse_terminal_title(f"root@{LOCAL_HOST}:~/x")["path"], "/root/x")
            self.assertEqual(TM.parse_terminal_title(f"alice@{LOCAL_HOST}:~/x", me="alice")["path"], "/home/alice/x")
            unknown = TM.parse_terminal_title(f"ghost@{LOCAL_HOST}:~/x", me="alice")
            self.assertIsNone(unknown["path"])  # an unknown user's home is never guessed (and never OUR home)

    def test_local_host_aliases(self):
        self.assertFalse(TM.parse_terminal_title("me@localhost:/tmp")["remote"])
        self.assertTrue(TM.parse_terminal_title("me@elsewhere:/tmp")["remote"])
        self.assertFalse(TM.parse_terminal_title("me@mybox:/tmp", local_hosts=("mybox",))["remote"])

    def test_control_characters_and_non_str_are_rejected(self):
        for t in ("me@localhost:/tmp\x00x", "me@localhost:/tmp\n", None, 5, [], "x" * 5000, "me@localhost:/" + "a" * 700):
            self.assertIsNone(TM.parse_terminal_title(t), repr(t)[:40])

    def test_paths_with_spaces_survive(self):
        got = TM.parse_terminal_title("me@localhost:/home/me/My  Projects/x")
        self.assertEqual(got["path"], "/home/me/My  Projects/x")


class PromptCleanlinessTests(EnrichCase):
    def clean(self, title, **kw):
        return TM.prompt_is_clean(TM.parse_terminal_title(title, home=kw.pop("home", "/home/tester"), me="me", **kw))

    def test_plain_paths_are_clean(self):
        for title in ("me@localhost:/tmp", "me@localhost: ~/projects/atlas", "me@localhost:~", "me@localhost:/",
                      "me@build-server.example:~/src/x-1.2_3", "me@localhost:/home/rlee@corp.example/p", "me@localhost:/a+b,c"):
            self.assertTrue(self.clean(title), title)

    def test_text_after_the_path_is_not_clean(self):
        for title in ("me@localhost:~/proj$ export T=1", "me@localhost:~/proj; ls", "me@localhost:~/proj | grep x",
                      "me@localhost:~/proj && make", "me@localhost: ~/proj - mysql -u root -px", "me@localhost:~/proj #note",
                      "me@localhost:/tmp > out", "me@localhost:~/proj 'q'", "me@localhost:~/a=b", "me@localhost:~/$(id)",
                      "me@build-server.example:~/proj$ export T=1", "me@build-server.example:/srv/a b",
                      "me@localhost:/" + "a" * 250):
            self.assertFalse(self.clean(title), title)

    def test_a_local_directory_with_spaces_is_clean_only_when_it_exists(self):
        d = self.root / "My  Projects" / "x"
        d.mkdir(parents=True)
        self.assertTrue(self.clean(f"me@localhost:{d}"))
        self.assertFalse(self.clean(f"me@localhost:{self.root}/No Such Dir/x"))
        self.assertFalse(self.clean(f"me@remote.example:{d}"))  # a remote path cannot be checked: only the plain shape counts

    def test_not_a_prompt_is_not_clean(self):
        for title in (None, "", "vim main.c", 5):
            self.assertFalse(TM.prompt_is_clean(TM.parse_terminal_title(title)), repr(title))
        self.assertFalse(TM.prompt_is_clean({"typed": 5}))
        self.assertFalse(TM.prompt_is_clean({"typed": "/a b", "path": "/a b\x00", "remote": False}))


class LocalContainerHostTests(EnrichCase):
    """Toolbx / Distrobox shells and the ``tracking.local_hostnames`` setting: such a prompt is on this machine, so its
    directory is used (a remote prompt loses it)."""

    def containers(self, *names, driver="overlay-containers"):
        path = self.root / "xdg-data" / "containers" / "storage" / driver / "containers.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([{"id": f"{i:064x}", "names": [n], "image": "0" * 64} for i, n in enumerate(names)]))
        return path

    def remote(self, title, **kw):
        return TM.parse_terminal_title(title, home="/home/tester", me="me", **kw)["remote"]

    def test_toolbx_host_names_are_local(self):
        for title in ("me@toolbx:/tmp", "me@toolbox:~/projects/atlas", "me@Toolbx:/tmp"):
            self.assertFalse(self.remote(title), title)
        self.assertEqual(TM.parse_terminal_title("me@toolbx:~/projects/atlas", home="/home/tester", me="me")["path"],
                         "/home/tester/projects/atlas")

    def test_the_users_podman_containers_are_local(self):
        self.assertTrue(self.remote("me@harbor-dev:/tmp"))
        self.containers("harbor-dev", "fedora-toolbox-41")
        TM.reset_caches()
        for title in ("me@harbor-dev:/tmp", "me@harbor-dev.laptop:/tmp", "me@HARBOR-DEV:/tmp", "me@fedora-toolbox-41:/tmp"):
            self.assertFalse(self.remote(title), title)
        self.assertTrue(self.remote("me@build-server.example:/tmp"))

    def test_the_vfs_driver_list_is_read_too(self):
        self.containers("atlas-box", driver="vfs-containers")
        self.assertFalse(self.remote("me@atlas-box:/tmp"))

    def test_the_container_list_is_checked_again_every_30_seconds(self):
        now = [1000.0]
        C.set_clocks(mono_fn=lambda: now[0])
        self.assertEqual(TM.container_names(), frozenset())
        self.containers("harbor-dev")
        self.assertTrue(self.remote("me@harbor-dev:/tmp"))  # not checked again yet
        now[0] += 31
        self.assertFalse(self.remote("me@harbor-dev:/tmp"))
        with mock.patch.object(TM, "_read_container_names", side_effect=AssertionError("read again")):
            now[0] += 31
            self.assertEqual(TM.container_names(), frozenset({"harbor-dev"}))  # unchanged list: one stat, no read

    def test_a_broken_or_huge_container_list_is_ignored(self):
        path = self.containers("harbor-dev")
        for content in ("{not json", json.dumps({"names": ["harbor-dev"]}), json.dumps([5, {"names": "harbor-dev"},
                        {"names": [5, "x" * 300]}]), json.dumps([{"names": ["harbor-dev"]}, {"pad": "x" * (1 << 20)}])):
            path.write_text(content)
            TM.reset_caches()
            self.assertEqual(TM.container_names(), frozenset(), content[:30])
            self.assertTrue(self.remote("me@harbor-dev:/tmp"))

    def test_the_setting_makes_a_host_local_and_the_terminal_keeps_its_directory(self):
        title = "me@devbox:/tmp"
        self.assertEqual(self.classify("org.gnome.Ptyxis", title).ctx_key, "terminal|cwd=(unknown)")
        cfg = make_cfg(local_hostnames=["DevBox "])
        got = enrich.classify(self.win("org.gnome.Ptyxis", title), None, cfg)
        self.assertEqual(got.ctx_key, f"terminal|cwd={os.path.realpath('/tmp')}")
        self.assertFalse(self.remote("me@devbox.lan:/tmp", local_hosts=("devbox",)))
        self.assertTrue(self.remote("me@devbox:/tmp", local_hosts=(5, None, "other")))

    def test_the_setting_is_a_ui_setting_with_an_empty_default(self):
        self.assertEqual(config.DEFAULTS["tracking"]["local_hostnames"], [])
        self.assertEqual(config._SCHEMA["tracking.local_hostnames"], "strlist")
        out = config.apply_settings_patch({"tracking": {"local_hostnames": ["devbox"]}})
        self.assertEqual(config.get(out, "tracking.local_hostnames"), ["devbox"])
        with self.assertRaises(config.ConfigError):
            config.apply_settings_patch({"tracking": {"local_hostnames": "devbox"}})


class CommandNameTests(unittest.TestCase):
    def test_argv0_basename_only(self):
        self.assertEqual(TM.command_basename("/usr/bin/ssh -i key user@host"), "ssh")
        self.assertEqual(TM.command_basename("-bash"), "bash")
        self.assertEqual(TM.command_basename("vim"), "vim")
        self.assertEqual(TM.command_basename("python3 script.py --token=abc"), "python3")
        self.assertEqual(TM.command_basename("./run.sh arg"), "run.sh")
        self.assertIsNone(TM.command_basename(""))
        self.assertIsNone(TM.command_basename(None))
        self.assertIsNone(TM.command_basename(5))
        self.assertLessEqual(len(TM.command_basename("x" * 500)), 64)


class InferenceTests(EnrichCase):
    def test_age_rules(self):
        base = {"cwd": "/tmp", "branch": "main"}
        self.assertIsNotNone(TM.infer_cwd({**base, "age_s": 0}))
        self.assertIsNotNone(TM.infer_cwd({**base, "age_s": 600}))
        self.assertIsNone(TM.infer_cwd({**base, "age_s": 600.5}))
        self.assertIsNone(TM.infer_cwd({**base, "age_s": -60}))  # from the future
        self.assertIsNone(TM.infer_cwd(base))  # no age: fail closed
        self.assertIsNone(TM.infer_cwd({**base, "age_s": True}))
        self.assertIsNone(TM.infer_cwd({**base, "age_s": "5"}))

    def test_ts_form_uses_the_injected_clock(self):
        C.set_clocks(wall_fn=lambda: 10_000.0)
        self.assertIsNotNone(TM.infer_cwd({"cwd": "/tmp", "ts": 9_700.0}))
        self.assertIsNone(TM.infer_cwd({"cwd": "/tmp", "ts": 9_000.0}))
        self.assertIsNotNone(TM.infer_cwd({"cwd": "/tmp", "ts": 100.0}, now=200.0))

    def test_path_validation_and_fallback_to_repo_path(self):
        self.assertEqual(TM.infer_cwd({"repo_path": "/tmp", "age_s": 1})["cwd"], os.path.realpath("/tmp"))
        for bad in ({"cwd": "relative", "age_s": 1}, {"cwd": "/tmp\x00", "age_s": 1}, {"cwd": 5, "age_s": 1}, {"age_s": 1}, None, "x", []):
            self.assertIsNone(TM.infer_cwd(bad))
        got = TM.infer_cwd({"cwd": "/tmp", "repo_path": "/tmp", "branch": "b\x00ad", "age_s": 1})
        self.assertEqual(got["branch"], "bad")


class ProcEnrichTests(EnrichCase):
    def test_results_are_cached_per_pid_and_title_path(self):
        calls = []

        def reader(pid, tp):
            calls.append((pid, tp))
            return {"cwd": "/tmp", "command": "vim", "how": "tty-atime"}

        TM.set_proc_reader(reader)
        for _ in range(5):
            TM.proc_enrich(4242, None)
        TM.proc_enrich(4242, "/tmp")
        TM.proc_enrich(4243, None)
        self.assertEqual(calls, [(4242, None), (4242, "/tmp"), (4243, None)])

    def test_cache_expires_after_8_seconds(self):
        now = [50.0]
        C.set_clocks(mono_fn=lambda: now[0])
        calls = []
        TM.set_proc_reader(lambda pid, tp: calls.append(pid) or None)
        TM.proc_enrich(5, None)
        TM.proc_enrich(5, None)
        now[0] += 9
        TM.proc_enrich(5, None)
        self.assertEqual(len(calls), 2)  # the failure was cached too (negative cache)

    def test_invalid_pids_never_reach_the_reader(self):
        TM.set_proc_reader(lambda pid, tp: self.fail("reader must not be called"))
        for pid in (None, 0, 1, -5, True, "12", 1.5):
            self.assertIsNone(TM.proc_enrich(pid, None))

    def test_garbage_results_are_sanitised(self):
        TM.set_proc_reader(lambda pid, tp: {"cwd": "/tmp\n", "command": "rm -rf /", "how": "x" * 100})
        got = TM.proc_enrich(77, None)
        self.assertIsNone(got["cwd"])
        self.assertEqual(got["command"], "rm")
        self.assertLessEqual(len(got["how"]), 20)
        TM.set_proc_reader(lambda pid, tp: {"cwd": None, "command": None})
        self.assertIsNone(TM.proc_enrich(78, None))


class RealProcTests(unittest.TestCase):
    """Read-only checks against the real /proc of this test process (no other process is touched)."""

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_process_table_contains_this_process(self):
        table = TM._proc_table(C.mono() + 5)
        self.assertIn(os.getpid(), table)
        ppid, tty_nr, tpgid, comm, sid = table[os.getpid()]
        self.assertEqual(ppid, os.getppid())
        self.assertIsInstance(comm, str)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_tabs_need_session_leaders_with_a_pty(self):
        table = {10: (1, 0, -1, "ptyxis", 10), 11: (10, 0, -1, "agent", 11), 12: (11, 34816, 12, "bash", 99)}
        self.assertEqual(TM.terminal_tabs(10, table), [])  # no session leader on a pty

    def test_deadline_stops_the_scan(self):
        table = {100 + i: (100 + i - 1, 34816, 5, "sh", 100 + i) for i in range(1000)}
        self.assertEqual(TM.terminal_tabs(99, table, deadline=C.mono() - 1), [])

    def test_proc_context_without_tabs_is_none(self):
        self.assertIsNone(TM.proc_context(2 ** 30))


if __name__ == "__main__":
    unittest.main()
