"""kiply.cli: every subcommand against temp dirs, shim tools and a fake loopback daemon.

The process environment is replaced for the duration of each test (``clear=True``): PATH holds only the
logging shims of tests/shimenv.py, HOME and the Kiply/XDG directories are temporary, so no test can
reach the real systemd, GNOME settings, config directory or OpenProject.
"""

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from shimenv import ROOT, FakeDaemon, ShimEnv, local_page_path  # noqa: E402

from kiply import cli, config  # noqa: E402

UUID = "kiply@kiply.com"


class CliCase(unittest.TestCase):
    shims: tuple | None = None

    def setUp(self) -> None:
        self.sh = ShimEnv() if self.shims is None else ShimEnv(self.shims)
        self.addCleanup(self.sh.close)
        self.cfg = self.sh.root / "cfg"
        self.data = self.sh.root / "data"
        env = self.sh.env(KIPLY_CONFIG_DIR=str(self.cfg), KIPLY_DATA_DIR=str(self.data),
                          XDG_CONFIG_HOME=str(self.sh.home / ".config"), XDG_DATA_HOME=str(self.sh.home / ".local" / "share"))
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        config._tokens.clear()
        config._cache.update(key=None, cfg=None, warned=None)
        self.addCleanup(config._tokens.clear)

    # -- helpers -----------------------------------------------------------------------------

    def tokens(self) -> tuple[str, str]:
        config.ensure_dirs()
        config.init_tokens()
        return config.ingest_token(), config.ui_token()

    def run_cli(self, *argv: str, tty: bool = False, answers: tuple = (), getpass_value: str | None = None,
                stdin_text: str | None = None) -> tuple:
        out, err = io.StringIO(), io.StringIO()
        stack = contextlib.ExitStack()
        with stack:
            stack.enter_context(mock.patch.object(cli, "_is_interactive", return_value=tty))
            asked = stack.enter_context(mock.patch.object(cli, "_ask", side_effect=list(answers)))
            if getpass_value is not None:
                stack.enter_context(mock.patch("getpass.getpass", return_value=getpass_value))
            if stdin_text is not None:
                stack.enter_context(mock.patch.object(sys, "stdin", io.StringIO(stdin_text)))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        self.asked = asked.call_args_list
        return code, out.getvalue(), err.getvalue()

    def use_port(self, port: int) -> None:
        os.environ["KIPLY_PORT"] = str(port)

    def raw_config(self) -> dict:
        path = self.cfg / "config.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def path_without(self, *shims: str) -> None:
        """Replace PATH by a second shim directory that offers only ``shims`` (e.g. no xdg-open)."""
        other = ShimEnv(shims=shims)
        self.addCleanup(other.close)
        os.environ["PATH"] = str(other.bin)

    def free_port(self) -> int:
        import socket

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]


# --------------------------------------------------------------------------- basics


class BasicsTest(CliCase):
    def test_version_command_and_flag(self):
        code, out, _ = self.run_cli("version")
        self.assertEqual((code, out), (0, "kiply 0.1.0\n"))
        code, out, _ = self.run_cli("--version")
        self.assertEqual((code, out), (0, "kiply 0.1.0\n"))

    def test_no_command_is_a_usage_error(self):
        code, out, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("COMMAND", err)

    def test_help_lists_every_command(self):
        code, out, _ = self.run_cli("--help")
        self.assertEqual(code, 0)
        for name in ("serve", "open", "doctor", "show-token", "rotate-tokens", "set-key", "pause", "resume", "config", "version"):
            self.assertIn(name, out)

    def test_there_is_no_command_line_key_option(self):
        for argv in (["set-key", "--api-key", "abc"], ["set-key", "abc"], ["set-key", "--key=abc"]):
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 2, argv)
        self.assertFalse((self.cfg / "secrets.json").exists())

    def test_python_dash_m_kiply_works(self):
        env = {"PATH": str(self.sh.bin), "PYTHONPATH": str(ROOT), "HOME": str(self.sh.home),
               "KIPLY_CONFIG_DIR": str(self.cfg), "KIPLY_DATA_DIR": str(self.data)}
        proc = subprocess.run([sys.executable, "-B", "-m", "kiply", "version"], env=env, capture_output=True, text=True,
                              cwd=str(self.sh.root), check=False)
        self.assertEqual(proc.stdout, "kiply 0.1.0\n", proc.stderr)

    def test_clean_flattens_and_truncates_remote_text(self):
        self.assertEqual(cli._clean("a\nb\x1b[31mc\td"), "a b [31mc d")
        self.assertEqual(len(cli._clean("x" * 1000)), 300)
        self.assertTrue(cli._clean("x" * 1000).endswith("…"))

    def test_invalid_config_is_reported_not_a_traceback(self):
        self.cfg.mkdir(parents=True)
        (self.cfg / "config.json").write_text("{ nope")
        code, out, err = self.run_cli("open")
        self.assertEqual(code, 2)
        self.assertIn("configuration problem", err)


# --------------------------------------------------------------------------- serve


class ServeTest(CliCase):
    def test_missing_server_module_is_a_clear_error(self):
        missing = ModuleNotFoundError("No module named 'kiply.server'", name="kiply.server")
        with mock.patch.object(cli.importlib, "import_module", side_effect=missing):
            code, _, err = self.run_cli("serve")
        self.assertEqual(code, 2)
        self.assertIn("server.py is missing", err)

    def test_a_broken_import_inside_the_server_is_not_hidden(self):
        broken = ModuleNotFoundError("No module named 'nonexistent'", name="nonexistent")
        with mock.patch.object(cli.importlib, "import_module", side_effect=broken):
            with self.assertRaises(ModuleNotFoundError):
                self.run_cli("serve")

    def test_serve_delegates_to_server_run_on_loopback(self):
        stub = mock.Mock()
        with mock.patch.object(cli.importlib, "import_module", return_value=stub):
            self.assertEqual(self.run_cli("serve")[0], 0)
            self.assertEqual(self.run_cli("serve", "--port", "9123")[0], 0)
        self.assertEqual(stub.run.call_args_list, [mock.call(host="127.0.0.1", port=None),
                                                   mock.call(host="127.0.0.1", port=9123)])

    def test_invalid_ports_are_usage_errors_and_there_is_no_host_option(self):
        for argv in (["serve", "--port", "0"], ["serve", "--port", "70000"], ["serve", "--port", "x"],
                     ["serve", "--host", "0.0.0.0"]):
            self.assertEqual(self.run_cli(*argv)[0], 2, argv)


# --------------------------------------------------------------------------- open


class OpenTest(CliCase):
    def pending_nonce(self) -> str:
        return json.loads((self.cfg / "open-nonce").read_text())["nonce"]

    def opener_target(self) -> str:
        calls = self.sh.calls_of("xdg-open")
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), 1, "xdg-open gets exactly one argument")
        return calls[0][0]

    def test_opens_the_browser_with_a_single_use_nonce_and_does_not_print_it(self):
        with FakeDaemon() as daemon:
            self.use_port(daemon.port)
            code, out, err = self.run_cli("open")
        self.assertEqual(code, 0, err)
        nonce = self.pending_nonce()
        self.assertRegex(nonce, r"^[A-Za-z0-9_-]{20,}$")
        self.assertEqual(self.sh.opened_urls(), [f"http://127.0.0.1:{daemon.port}/#nonce={nonce}"])
        self.assertNotIn(nonce, out + err)
        self.assertEqual(stat.S_IMODE((self.cfg / "open-nonce").stat().st_mode), 0o600)
        self.assertTrue(config.consume_open_nonce(nonce))  # the daemon's side of the pairing
        self.assertFalse(config.consume_open_nonce(nonce))  # single use

    def test_the_nonce_never_reaches_the_argv_of_the_opener(self):
        """SEC-03: /proc/<pid>/cmdline of xdg-open (and of a browser it starts) is readable by every local user,
        who could exchange the nonce for the UI token before the browser does."""
        with FakeDaemon() as daemon:
            self.use_port(daemon.port)
            self.assertEqual(self.run_cli("open")[0], 0)
        nonce = self.pending_nonce()
        argv = [arg for call in self.sh.calls() for arg in call]
        self.assertTrue(all(nonce not in arg for arg in argv), argv)
        self.assertTrue(all("nonce" not in arg for arg in argv), argv)
        self.assertTrue(self.opener_target().startswith("file:///"), "a local one-shot page is opened instead")

    def test_the_pairing_page_is_private_and_redirects_with_the_nonce_in_the_fragment(self):
        with FakeDaemon() as daemon:
            self.use_port(daemon.port)
            old = os.umask(0)  # a loose umask must not widen the file
            try:
                self.assertEqual(self.run_cli("open")[0], 0)
            finally:
                os.umask(old)
        page = local_page_path(self.opener_target())
        self.assertEqual(stat.S_IMODE(page.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(page.parent.stat().st_mode) & 0o077, 0, "the page lives in a private directory")
        text = page.read_text()
        self.assertIn(f'location.replace("http://127.0.0.1:{daemon.port}/#nonce={self.pending_nonce()}")', text)
        self.assertNotIn("<script src", text)  # nothing is loaded from anywhere

    def test_the_page_goes_to_a_private_runtime_dir_when_there_is_one(self):
        runtime = self.sh.root / "run"
        runtime.mkdir(mode=0o700)
        os.environ["XDG_RUNTIME_DIR"] = str(runtime)
        with FakeDaemon() as daemon:
            self.use_port(daemon.port)
            self.assertEqual(self.run_cli("open")[0], 0)
        self.assertEqual(local_page_path(self.opener_target()).parent, runtime)

    def test_a_runtime_dir_that_is_not_ours_or_not_private_is_not_trusted(self):
        shared = self.sh.root / "shared-run"
        shared.mkdir()
        shared.chmod(0o755)
        foreign = self.sh.root / "foreign-run"
        foreign.mkdir(mode=0o700)
        for value, patch_uid in ((str(shared), False), ("relative/run", False), (str(foreign), True)):
            self.sh.reset_log()
            os.environ["XDG_RUNTIME_DIR"] = value
            with FakeDaemon() as daemon, contextlib.ExitStack() as stack:
                self.use_port(daemon.port)
                if patch_uid:
                    stack.enter_context(mock.patch.object(cli.os, "getuid", return_value=os.getuid() + 1))
                self.assertEqual(self.run_cli("open")[0], 0)
            page = local_page_path(self.opener_target())
            self.assertEqual(page.parent, self.cfg, value)  # the 0700 config directory instead

    def test_a_second_open_replaces_the_page_and_leaves_a_single_one(self):
        with FakeDaemon() as daemon:
            self.use_port(daemon.port)
            self.assertEqual(self.run_cli("open")[0], 0)
            first = self.pending_nonce()
            self.sh.reset_log()
            self.assertEqual(self.run_cli("open")[0], 0)
        second = self.pending_nonce()
        self.assertNotEqual(first, second)
        pages = [p for p in self.cfg.iterdir() if p.suffix == ".html"]
        self.assertEqual(len(pages), 1)
        self.assertNotIn(first, pages[0].read_text())
        self.assertEqual(self.sh.opened_urls(), [f"http://127.0.0.1:{daemon.port}/#nonce={second}"])

    def test_without_an_opener_the_url_is_printed_and_no_page_is_written(self):
        self.path_without("systemctl")
        with FakeDaemon() as daemon:
            self.use_port(daemon.port)
            code, out, _ = self.run_cli("open")
        self.assertEqual(code, 0)
        self.assertIn("xdg-open was not found", out)
        self.assertRegex(out, r"http://127\.0\.0\.1:\d+/#nonce=[A-Za-z0-9_-]{20,}")
        self.assertEqual([p.name for p in self.cfg.iterdir() if p.suffix == ".html"], [])

    def test_a_failing_opener_falls_back_to_printing_the_url_and_removes_the_page(self):
        self.sh.set_state("xdg-open-rc", "1")
        with FakeDaemon() as daemon:
            self.use_port(daemon.port)
            code, out, _ = self.run_cli("open")
        self.assertEqual(code, 0)
        self.assertIn("xdg-open failed", out)
        self.assertIn(f"http://127.0.0.1:{daemon.port}/#nonce={self.pending_nonce()}", out)
        self.assertEqual([p.name for p in self.cfg.iterdir() if p.suffix == ".html"], [])

    def test_an_unwritable_page_location_prints_the_url_instead_of_putting_it_in_argv(self):
        with FakeDaemon() as daemon:
            self.use_port(daemon.port)
            real_open = os.open

            def deny_pages(path, *args, **kwargs):
                if str(path).endswith(".html"):
                    raise OSError(13, "denied")
                return real_open(path, *args, **kwargs)

            with mock.patch.object(cli.os, "open", side_effect=deny_pages):
                code, out, _ = self.run_cli("open")
        self.assertEqual(code, 0)
        self.assertEqual(self.sh.calls_of("xdg-open"), [])
        self.assertIn("could not prepare the pairing page", out)
        self.assertIn(f"#nonce={self.pending_nonce()}", out)

    def test_daemon_not_running_is_an_error_and_writes_no_nonce(self):
        self.use_port(self.free_port())
        code, out, err = self.run_cli("open")
        self.assertEqual(code, 1)
        self.assertIn("not running", err)
        self.assertFalse((self.cfg / "open-nonce").exists())
        self.assertEqual(self.sh.calls_of("xdg-open"), [])

    def test_something_else_on_the_port_is_refused(self):
        with FakeDaemon() as daemon:
            daemon.health_status = 500
            self.use_port(daemon.port)
            code, _, err = self.run_cli("open")
        self.assertEqual(code, 1)
        self.assertIn("HTTP 500", err)
        self.assertFalse((self.cfg / "open-nonce").exists())


# --------------------------------------------------------------------------- tokens


class TokensTest(CliCase):
    def test_show_token_with_yes_prints_the_ingest_url_and_token_only(self):
        ingest, ui = self.tokens()
        code, out, err = self.run_cli("show-token", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("url:   http://127.0.0.1:8731\n", out)
        self.assertIn(f"token: {ingest}\n", out)
        self.assertNotIn(ui, out + err)

    def test_show_token_refuses_without_a_terminal_or_yes(self):
        ingest, _ = self.tokens()
        code, out, err = self.run_cli("show-token")
        self.assertEqual(code, 2)
        self.assertNotIn(ingest, out + err)
        self.assertEqual(out, "")

    def test_show_token_asks_at_a_terminal(self):
        ingest, _ = self.tokens()
        code, out, _ = self.run_cli("show-token", tty=True, answers=("n",))
        self.assertEqual(code, 1)
        self.assertNotIn(ingest, out)
        code, out, _ = self.run_cli("show-token", tty=True, answers=("y",))
        self.assertEqual(code, 0)
        self.assertIn(ingest, out)

    def test_show_token_uses_the_configured_port(self):
        self.tokens()
        self.use_port(9001)
        self.assertIn("http://127.0.0.1:9001", self.run_cli("show-token", "--yes")[1])

    def _pairing_setup(self) -> Path:
        """What install.sh leaves behind: an extension directory whose pairing.json is a link to extension.json."""
        chrome = self.sh.root / "chrome-ext"
        chrome.mkdir()
        config.update({"integrations": {"chrome_extension_dir": str(chrome)}})
        os.symlink(os.path.abspath(str(config.extension_file())), chrome / "pairing.json")
        return chrome

    def test_rotate_replaces_both_tokens_rewrites_the_pairing_file_and_signals_the_daemon(self):
        old_ingest, old_ui = self.tokens()
        chrome = self._pairing_setup()
        self.sh.set_state("service-active")
        code, out, err = self.run_cli("rotate-tokens")
        self.assertEqual(code, 0, err)
        new_ingest = (self.cfg / "ingest-token").read_text().strip()
        new_ui = (self.cfg / "ui-token").read_text().strip()
        self.assertEqual(len(new_ingest), 64)
        self.assertNotIn(old_ingest, (new_ingest,))
        self.assertNotEqual(old_ui, new_ui)
        # The daemon writes ONLY extension.json; the Chrome extension's pairing.json is a link that follows it.
        self.assertTrue((chrome / "pairing.json").is_symlink())
        for path in (self.cfg / "extension.json", chrome / "pairing.json"):
            self.assertEqual(json.loads(path.read_text()), {"url": "http://127.0.0.1:8731", "token": new_ingest})
        self.assertEqual(sorted(p.name for p in chrome.iterdir()), ["pairing.json"])  # nothing else written there
        self.assertIn(["systemctl", "--user", "kill", "--signal=SIGHUP", "--kill-whom=main", "kiply.service"],
                      self.sh.calls())
        self.assertIn("SIGHUP", out)
        for secret in (old_ingest, old_ui, new_ingest, new_ui):
            self.assertNotIn(secret, out + err)

    def test_rotate_with_the_service_stopped_does_not_signal_anything(self):
        self.tokens()
        code, out, _ = self.run_cli("rotate-tokens")
        self.assertEqual(code, 0)
        self.assertEqual([c for c in self.sh.calls() if "kill" in c], [])
        self.assertIn("not running", out)

    def test_rotate_without_systemctl_says_to_restart(self):
        self.path_without()
        self.tokens()
        code, out, _ = self.run_cli("rotate-tokens")
        self.assertEqual(code, 0)
        self.assertIn("Could not signal", out)


# --------------------------------------------------------------------------- set-key

KEY = "op_AbC123xyz987"


class SetKeyTest(CliCase):
    def stored(self) -> str | None:
        path = self.cfg / "secrets.json"
        return json.loads(path.read_text()).get("openproject_api_key") if path.exists() else None

    def key_file(self, content: str = KEY + "\n", mode: int = 0o600) -> Path:
        path = self.sh.root / "keyfile"
        path.write_text(content)
        os.chmod(path, mode)
        return path

    def test_from_file_saves_without_echoing_the_key(self):
        code, out, err = self.run_cli("set-key", "--from-file", str(self.key_file()))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.stored(), KEY)
        self.assertEqual(stat.S_IMODE((self.cfg / "secrets.json").stat().st_mode), 0o600)
        self.assertNotIn(KEY, out + err)
        self.assertIn("NOT tested: the daemon is not reachable", out)  # no daemon, no UI token
        self.assertEqual(self.raw_config().get("openproject_api_key"), None)

    def test_the_key_is_verified_through_the_daemon_with_the_ui_token(self):
        _, ui = self.tokens()
        with FakeDaemon(ui_token=ui) as daemon:
            self.use_port(daemon.port)
            code, out, err = self.run_cli("set-key", "--from-file", str(self.key_file()))
        self.assertEqual(code, 0, err)
        self.assertIn("verified against OpenProject", out)
        (request,) = [r for r in daemon.requests if r.path == "/api/op/test"]
        self.assertEqual(request.json(), {"api_key": KEY})
        self.assertEqual(request.header("Authorization"), f"Bearer {ui}")
        self.assertNotIn(KEY, out + err)

    def test_a_rejected_key_is_not_saved_unless_the_user_insists(self):
        _, ui = self.tokens()
        with FakeDaemon(ui_token=ui) as daemon:
            daemon.op_test_body = (200, {"ok": False, "code": "auth", "message": "bad key"})
            self.use_port(daemon.port)
            path = str(self.key_file())
            code, _, err = self.run_cli("set-key", "--from-file", path)
            self.assertEqual(code, 1)
            self.assertIsNone(self.stored())
            self.assertIn("auth", err)
            code, _, _ = self.run_cli("set-key", "--from-file", path, tty=True, answers=("n",))
            self.assertEqual(code, 1)
            self.assertIsNone(self.stored())
            code, _, _ = self.run_cli("set-key", "--from-file", path, tty=True, answers=("y",))
            self.assertEqual(code, 0)
            self.assertEqual(self.stored(), KEY)

    def test_a_network_problem_during_verification_still_saves_with_a_warning(self):
        _, ui = self.tokens()
        with FakeDaemon(ui_token=ui) as daemon:
            daemon.op_test_body = (200, {"ok": False, "code": "network", "message": "timeout"})
            self.use_port(daemon.port)
            code, out, err = self.run_cli("set-key", "--from-file", str(self.key_file()))
        self.assertEqual(code, 0)
        self.assertEqual(self.stored(), KEY)
        self.assertIn("NOT tested: OpenProject could not be reached", out)
        self.assertNotIn("did not accept", err)

    def test_a_key_set_before_the_url_is_saved_and_says_it_was_not_tested(self):
        # a new installation starts with no OpenProject URL: the key can come first, it just cannot be tested yet
        _, ui = self.tokens()
        for code_word, reason in (("not_configured", "no OpenProject URL is set yet"),
                                  ("untrusted_host", "kiply config trust-host")):
            with self.subTest(code=code_word), FakeDaemon(ui_token=ui) as daemon:
                (self.cfg / "secrets.json").unlink(missing_ok=True)
                daemon.op_test_body = (200, {"ok": False, "code": code_word, "message": "Enter the OpenProject URL first"})
                self.use_port(daemon.port)
                code, out, err = self.run_cli("set-key", "--from-file", str(self.key_file()))  # no terminal: no prompt
                self.assertEqual(code, 0, err)
                self.assertEqual(self.stored(), KEY)
                self.assertIn("NOT tested", out)
                self.assertIn(reason, out)
                self.assertNotIn("did not accept", err)
                self.assertNotIn(KEY, out + err)

    def test_an_unexpected_test_failure_counts_as_rejected_and_needs_a_confirmation(self):
        _, ui = self.tokens()
        with FakeDaemon(ui_token=ui) as daemon:
            daemon.op_test_body = (200, {"ok": False, "code": "forbidden", "message": "x"})
            self.use_port(daemon.port)
            code, _, err = self.run_cli("set-key", "--from-file", str(self.key_file()))
            self.assertEqual(code, 1)
            self.assertIsNone(self.stored())
            daemon.op_test_body = (200, {"ok": False, "message": "no code at all"})
            code, _, err = self.run_cli("set-key", "--from-file", str(self.key_file()))
            self.assertEqual(code, 1)
            self.assertIn("did not accept", err)
            self.assertIsNone(self.stored())

    def test_hidden_prompt(self):
        code, out, err = self.run_cli("set-key", tty=True, getpass_value=f"  {KEY}  ")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.stored(), KEY)
        self.assertNotIn(KEY, out + err)

    def test_stdin_dash(self):
        code, _, err = self.run_cli("set-key", "--from-file", "-", stdin_text=KEY + "\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.stored(), KEY)

    def test_no_terminal_and_no_file_is_a_usage_error(self):
        code, _, err = self.run_cli("set-key")
        self.assertEqual(code, 2)
        self.assertIn("--from-file", err)
        self.assertIsNone(self.stored())

    def test_invalid_keys_are_refused_before_anything_is_stored_or_sent(self):
        for content in ("has space inside", "tab\tinside", "x" * 300, "   \n", "cafékey"):
            code, out, err = self.run_cli("set-key", "--from-file", str(self.key_file(content)))
            self.assertEqual(code, 2, repr(content))
            self.assertIsNone(self.stored())

    def test_an_invalid_key_is_never_sent_to_the_daemon(self):
        _, ui = self.tokens()
        with FakeDaemon(ui_token=ui) as daemon:
            self.use_port(daemon.port)
            code, _, _ = self.run_cli("set-key", "--from-file", str(self.key_file("has space")))
        self.assertEqual(code, 2)
        self.assertEqual([r for r in daemon.requests if r.path == "/api/op/test"], [])

    def test_unreadable_or_oversized_files(self):
        code, _, err = self.run_cli("set-key", "--from-file", str(self.sh.root / "missing"))
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)
        code, _, err = self.run_cli("set-key", "--from-file", str(self.key_file("k" * 5000)))
        self.assertEqual(code, 2)
        self.assertIn("too large", err)

    def test_a_group_readable_key_file_is_warned_about(self):
        code, _, err = self.run_cli("set-key", "--from-file", str(self.key_file(mode=0o644)))
        self.assertEqual(code, 0)
        self.assertIn("readable by other users", err)

    def test_replaces_an_existing_key_and_keeps_other_secrets_file_content(self):
        config.ensure_dirs()
        (self.cfg / "secrets.json").write_text(json.dumps({"openproject_api_key": "old", "other": 1}))
        self.assertEqual(self.run_cli("set-key", "--from-file", str(self.key_file()))[0], 0)
        self.assertEqual(json.loads((self.cfg / "secrets.json").read_text()), {"openproject_api_key": KEY, "other": 1})


# --------------------------------------------------------------------------- pause / resume


class PauseTest(CliCase):
    def test_duration_parsing(self):
        for text, want in (("30m", {"minutes": 30}), ("2h", {"minutes": 120}), ("1m", {"minutes": 1}),
                           ("1440m", {"minutes": 1440}), ("24h", {"minutes": 1440}), ("until-tomorrow", {"until": "tomorrow"})):
            self.assertEqual(cli._pause_arg(text), want, text)
        for bad in ("0m", "0h", "25h", "1441m", "abc", "-5m", "30", "30s", "1h30m", "", "until-friday", "10000m"):
            with self.assertRaises(Exception, msg=bad):
                cli._pause_arg(bad)

    def test_bad_durations_exit_with_usage_error_and_send_nothing(self):
        for bad in ("0m", "25h", "abc"):
            self.assertEqual(self.run_cli("pause", bad)[0], 2, bad)

    def call(self, *argv: str):
        _, ui = self.tokens()
        with FakeDaemon(ui_token=ui) as daemon:
            self.use_port(daemon.port)
            result = self.run_cli(*argv)
        return result, daemon, ui

    def test_pause_posts_with_the_ui_token_only(self):
        for argv, body in ((("pause", "30m"), {"minutes": 30}), (("pause", "2h"), {"minutes": 120}),
                           (("pause", "until-tomorrow"), {"until": "tomorrow"}), (("resume",), {"resume": True})):
            (code, out, err), daemon, ui = self.call(*argv)
            self.assertEqual(code, 0, err)
            (request,) = daemon.requests
            self.assertEqual((request.method, request.path), ("POST", "/api/pause"))
            self.assertEqual(request.json(), body)
            self.assertEqual(request.header("Authorization"), f"Bearer {ui}")
            self.assertIsNone(request.header("X-Kiply-Token"))
            self.assertEqual(request.header("Content-Type"), "application/json")
            self.assertEqual(request.header("Host"), f"127.0.0.1:{daemon.port}")
            self.assertIsNone(request.header("Origin"))
            self.assertNotIn(ui, out + err)
        self.assertIn("resumed", out)

    def test_pause_prints_the_end_time(self):
        (code, out, _), _, _ = self.call("pause", "30m")
        self.assertIn("paused until", out)

    def test_daemon_not_running(self):
        self.tokens()
        self.use_port(self.free_port())
        code, _, err = self.run_cli("pause", "30m")
        self.assertEqual(code, 1)
        self.assertIn("not running", err)

    def test_no_ui_token_yet(self):
        code, _, err = self.run_cli("resume")
        self.assertEqual(code, 1)
        self.assertIn("no UI token", err)

    def test_rejected_token_and_daemon_errors_are_explained(self):
        self.tokens()
        with FakeDaemon(ui_token="z" * 64) as daemon:  # the daemon knows another token than the file
            self.use_port(daemon.port)
            code, _, err = self.run_cli("pause", "30m")
        self.assertEqual(code, 1)
        self.assertIn("rejected the UI token", err)
        _, ui = self.tokens()
        with FakeDaemon(ui_token=ui) as daemon:
            daemon.pause_body = (400, {"error": {"code": "bad_request", "message": "minutes out of range"}})
            self.use_port(daemon.port)
            code, _, err = self.run_cli("pause", "30m")
        self.assertEqual(code, 1)
        self.assertIn("bad_request: minutes out of range", err)


# --------------------------------------------------------------------------- trust-host

TRUSTED_HOST = "openproject.acme.example"


class TrustHostTest(CliCase):
    def test_confirmed_host_is_appended_and_other_keys_survive(self):
        config.ensure_dirs()
        (self.cfg / "config.json").write_text(json.dumps({"ui": {"theme": "dark"},
                                                          "openproject": {"trusted_hosts": [TRUSTED_HOST]}}))
        code, out, err = self.run_cli("config", "trust-host", "OpenProject.Example.com.", tty=True,
                                      answers=("openproject.example.com",))
        self.assertEqual(code, 0, err)
        raw = self.raw_config()
        self.assertEqual(raw["openproject"]["trusted_hosts"], [TRUSTED_HOST, "openproject.example.com"])
        self.assertEqual(raw["ui"], {"theme": "dark"})
        self.assertEqual(stat.S_IMODE((self.cfg / "config.json").stat().st_mode), 0o600)
        self.assertIn("read your key", out)

    def test_nothing_is_trusted_until_the_user_trusts_a_host(self):
        self.assertEqual(config.get(config.load(), "openproject.trusted_hosts"), [])
        code, _, err = self.run_cli("config", "trust-host", TRUSTED_HOST, tty=True, answers=(TRUSTED_HOST,))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.raw_config()["openproject"]["trusted_hosts"], [TRUSTED_HOST])

    def test_a_wrong_confirmation_changes_nothing(self):
        code, _, err = self.run_cli("config", "trust-host", "openproject.example.com", tty=True, answers=("y",))
        self.assertEqual(code, 1)
        self.assertEqual(self.raw_config(), {})

    def test_it_cannot_be_scripted(self):
        code, _, err = self.run_cli("config", "trust-host", "openproject.example.com")
        self.assertEqual(code, 2)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.raw_config(), {})
        self.assertEqual(self.run_cli("config", "trust-host", "--yes", "openproject.example.com")[0], 2)

    def test_hosts_that_are_not_plain_dns_names_are_refused_without_asking(self):
        for bad in ("https://openproject.example.com", "openproject.example.com/path", "openproject.example.com:8443",
                    "user@openproject.example.com", "10.0.0.5", "127.0.0.1", "localhost", "bad host.example.com",
                    "bücher.example", "-bad.example.com", "a..b.com", ""):
            code, _, _ = self.run_cli("config", "trust-host", bad, tty=True, answers=())
            self.assertEqual(code, 2, repr(bad))
        self.assertEqual(self.raw_config(), {})

    def test_an_already_trusted_host_needs_no_confirmation(self):
        config.ensure_dirs()
        (self.cfg / "config.json").write_text(json.dumps({"openproject": {"trusted_hosts": [TRUSTED_HOST]}}))
        code, out, _ = self.run_cli("config", "trust-host", TRUSTED_HOST.upper() + ".", tty=True)
        self.assertEqual(code, 0)
        self.assertIn("already trusted", out)
        self.assertEqual(self.asked, [])

    def test_config_without_subcommand_is_a_usage_error(self):
        self.assertEqual(self.run_cli("config")[0], 2)


# --------------------------------------------------------------------------- doctor


def status_with(setup_states: dict, configured: bool = False) -> dict:
    return {"version": "0.1.0", "setup": [{"id": k, "state": v, "detail": f"{k} detail", "action": None if v == "ok" else f"fix {k}"}
                                         for k, v in setup_states.items()],
            "openproject": {"configured": configured}}


ALL_OK = {"daemon": "ok", "window_source": "ok", "browser_source": "ok", "openproject": "ok", "git_roots": "ok", "calendar": "optional"}


class DoctorTest(CliCase):
    def healthy(self, daemon: FakeDaemon, *, configured: bool = True) -> Path:
        """Everything a working installation has: tokens, pairing files, shims reporting active."""
        daemon.status_body = status_with(ALL_OK, configured)
        self.use_port(daemon.port)
        chrome = self.sh.root / "chrome-ext"
        chrome.mkdir(exist_ok=True)
        config.update({"integrations": {"chrome_extension_dir": str(chrome)}})
        config.write_extension_file(daemon.port)
        os.symlink(os.path.abspath(str(config.extension_file())), chrome / "pairing.json")  # what install.sh does
        self.sh.set_state("service-active")
        self.sh.set_state("service-enabled")
        self.sh.set_state("ext-known", "ACTIVE\n")
        settings = self.sh.home / ".config" / "Code" / "User"
        settings.mkdir(parents=True, exist_ok=True)
        return chrome

    def doctor(self, *extra: str) -> tuple:
        code, out, err = self.run_cli("doctor", "--json", *extra)
        return code, json.loads(out), out + err

    @staticmethod
    def states(report: dict) -> dict:
        return {item["id"]: item["state"] for item in report["setup"]}

    def new_daemon(self, **kw) -> FakeDaemon:
        ingest, ui = self.tokens()
        return FakeDaemon(ingest_token=ingest, ui_token=ui, **kw)

    def test_a_healthy_installation_is_ok_and_exits_zero(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            code, report, raw = self.doctor()
        self.assertEqual(code, 0, report)
        self.assertEqual(report["verdict"], "ok")
        self.assertEqual(report["exit_code"], 0)
        states = self.states(report)
        for key in ("config", "service", "port", "health", "ui_session", "daemon", "window_source", "browser_source",
                    "openproject", "op_connection", "gnome_extension", "extension_json", "pairing_json", "vscode",
                    "tools", "permissions"):
            self.assertIn(key, states)
        self.assertEqual(states["ui_session"], "ok")
        self.assertEqual(set(states.values()) - {"ok", "optional"}, set())
        methods = [(r.method, r.path) for r in daemon.requests]
        self.assertIn(("POST", "/api/op/test"), methods)
        health = [r for r in daemon.requests if r.path == "/api/health"]
        self.assertEqual(health[0].header("X-Kiply-Token"), config.ingest_token())

    def test_the_report_has_the_status_setup_structure_and_never_a_token(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            ingest, ui = config.ingest_token(), config.ui_token()
            code, report, raw = self.doctor()
            human = self.run_cli("doctor")
        self.assertEqual(set(report), {"verdict", "exit_code", "setup"})
        for item in report["setup"]:
            self.assertEqual(set(item), {"id", "state", "detail", "action"})
            self.assertIn(item["state"], ("ok", "todo", "error", "optional"))
        for text in (raw, human[1], human[2]):
            self.assertNotIn(ingest, text)
            self.assertNotIn(ui, text)
        self.assertIn("Verdict: OK", human[1])

    def test_human_output_lists_actions_and_the_verdict(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            daemon.status_body = status_with({**ALL_OK, "window_source": "todo"}, True)
            code, out, _ = self.run_cli("doctor")
        self.assertEqual(code, 1)
        self.assertIn("todo", out)
        self.assertIn("-> fix window_source", out)
        self.assertIn("Verdict: ACTION NEEDED (1 to do)", out)

    def test_daemon_down_is_an_error(self):
        self.tokens()
        self.use_port(self.free_port())
        code, report, _ = self.doctor()
        self.assertEqual(code, 2)
        states = self.states(report)
        self.assertEqual((states["port"], states["daemon"]), ("error", "error"))
        self.assertEqual(report["verdict"], "problems")
        self.assertNotIn("window_source", states)  # unknown without a daemon: not invented

    def test_a_daemon_that_rejects_the_ui_token_on_disk_is_a_todo_not_a_crash(self):
        ingest, _ = self.tokens()
        with FakeDaemon(ingest_token=ingest, ui_token="x" * 64) as daemon:  # a different UI token than on disk
            self.healthy(daemon)
            code, report, raw = self.doctor()
        item = next(i for i in report["setup"] if i["id"] == "ui_session")
        self.assertEqual(item["state"], "todo")
        self.assertIn("systemctl --user restart", item["action"])
        self.assertEqual(code, 1)
        self.assertNotIn("x" * 64, raw)

    def test_a_todo_from_the_daemon_gives_exit_one(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            daemon.status_body = status_with({**ALL_OK, "openproject": "todo"}, False)
            code, report, _ = self.doctor()
        self.assertEqual((code, report["verdict"]), (1, "action_needed"))
        self.assertEqual(self.states(report)["openproject"], "todo")
        self.assertNotIn("op_connection", self.states(report))  # no key: nothing to test

    def test_op_connection_failure_is_an_error_and_skip_flag_skips_it(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            daemon.op_test_body = (200, {"ok": False, "code": "auth", "message": "Invalid API key"})
            code, report, _ = self.doctor()
            self.assertEqual(code, 2)
            self.assertEqual(self.states(report)["op_connection"], "error")
            before = len([r for r in daemon.requests if r.path == "/api/op/test"])
            code, report, _ = self.doctor("--skip-op-test")
            self.assertEqual(self.states(report)["op_connection"], "optional")
            self.assertEqual(len([r for r in daemon.requests if r.path == "/api/op/test"]), before)
            self.assertEqual(code, 0)

    def test_the_daemon_rejecting_the_ingest_token_on_disk_is_an_error(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            daemon.ingest_token = "f" * 64
            code, report, _ = self.doctor()
        self.assertEqual(self.states(report)["health"], "error")
        self.assertEqual(code, 2)

    def test_stale_extension_json_is_a_todo(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            (self.cfg / "extension.json").write_text(json.dumps({"url": "http://127.0.0.1:1", "token": "x"}))
            code, report, _ = self.doctor()
        self.assertEqual(self.states(report)["extension_json"], "todo")
        self.assertEqual(code, 1)

    def test_missing_pairing_file_and_missing_chrome_dir(self):
        with self.new_daemon() as daemon:
            chrome = self.healthy(daemon)
            pairing = chrome / "pairing.json"
            pairing.unlink()
            report = self.doctor()[1]
            self.assertEqual(self.states(report)["pairing_json"], "todo")
            item = next(i for i in report["setup"] if i["id"] == "pairing_json")
            self.assertIn("missing", item["detail"])
            self.assertIn("./install.sh", item["action"])
            self.assertIn("show-token", item["action"])  # the manual fallback is named
            chrome.rmdir()
            self.assertEqual(self.states(self.doctor()[1])["pairing_json"], "error")

    def test_pairing_file_that_is_a_plain_copy_is_a_todo_because_it_goes_stale_at_a_rotation(self):
        with self.new_daemon() as daemon:
            chrome = self.healthy(daemon)
            pairing = chrome / "pairing.json"
            content = (self.cfg / "extension.json").read_text()
            pairing.unlink()
            pairing.write_text(content)  # an older install copied the file: current today, wrong after a rotation
            report = self.doctor()[1]
        item = next(i for i in report["setup"] if i["id"] == "pairing_json")
        self.assertEqual(item["state"], "todo")
        self.assertIn("plain file", item["detail"])
        self.assertIn("./install.sh", item["action"])

    def test_pairing_link_with_nothing_behind_it_is_a_todo_that_asks_for_a_restart(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            (self.cfg / "extension.json").unlink()  # the daemon writes it at start: the link dangles until then
            report = self.doctor()[1]
        item = next(i for i in report["setup"] if i["id"] == "pairing_json")
        self.assertEqual(item["state"], "todo")
        self.assertIn("link exists", item["detail"])
        self.assertIn("systemctl --user restart", item["action"])

    def test_pairing_link_to_a_stale_extension_json_is_a_todo(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            (self.cfg / "extension.json").write_text(json.dumps({"url": "http://127.0.0.1:1", "token": "x"}))
            report = self.doctor()[1]
        self.assertEqual(self.states(report)["pairing_json"], "todo")

    def test_chrome_dir_not_configured_is_only_optional(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            config.save_raw({})
            report = self.doctor()[1]
        self.assertEqual(self.states(report)["pairing_json"], "optional")

    def test_service_states(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            self.sh.clear_state("service-enabled")
            self.assertEqual(self.states(self.doctor()[1])["service"], "todo")
            self.sh.clear_state("service-active")
            code, report, _ = self.doctor()
            self.assertEqual(self.states(report)["service"], "error")
            self.assertEqual(code, 2)
            self.sh.set_state("fail-systemctl")
            self.assertEqual(self.states(self.doctor()[1])["service"], "optional")  # no user manager reachable

    def test_gnome_extension_states(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            self.sh.set_state("ext-known", "ERROR\n")
            self.assertEqual(self.states(self.doctor()[1])["gnome_extension"], "error")
            self.sh.set_state("ext-known", "INACTIVE\n")
            self.assertEqual(self.states(self.doctor()[1])["gnome_extension"], "todo")
            self.sh.clear_state("ext-known")  # unknown to the running shell, not installed
            report = self.doctor()[1]
            item = next(i for i in report["setup"] if i["id"] == "gnome_extension")
            self.assertEqual((item["state"], item["detail"]), ("todo", "not installed"))
            ext_dir = self.sh.home / ".local" / "share" / "gnome-shell" / "extensions" / UUID
            ext_dir.mkdir(parents=True)  # installed but not listed: it must be enabled first
            item = next(i for i in self.doctor()[1]["setup"] if i["id"] == "gnome_extension")
            self.assertEqual(item["state"], "todo")
            self.assertIn("gnome-extensions enable", item["action"])
            self.sh.set_gsettings("enabled-extensions", f"['{UUID}']")  # listed, the shell just has not loaded it yet
            item = next(i for i in self.doctor()[1]["setup"] if i["id"] == "gnome_extension")
            self.assertEqual(item["state"], "todo")
            self.assertIn("Log out", item["action"])

    def test_no_gnome_extensions_tool_is_optional(self):
        self.path_without("systemctl")
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            self.assertEqual(self.states(self.doctor()[1])["gnome_extension"], "optional")

    def test_loose_permissions_are_reported_by_file_name_only(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            config.set_api_key("op_SomeKey12345")
            os.chmod(self.cfg / "secrets.json", 0o644)
            os.chmod(self.cfg, 0o755)
            code, report, raw = self.doctor()
        item = next(i for i in report["setup"] if i["id"] == "permissions")
        self.assertEqual(item["state"], "todo")
        self.assertIn("secrets.json", item["detail"])
        self.assertIn("directory cfg is accessible", item["detail"])
        self.assertNotIn("op_SomeKey12345", raw)

    def test_a_loose_mcp_token_is_reported_too(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            token = config.mcp_token_file()
            token.write_text("m" * 64)
            os.chmod(token, 0o600)
            self.assertEqual(self.states(self.doctor()[1])["permissions"], "ok")
            os.chmod(token, 0o644)
            code, report, raw = self.doctor()
        item = next(i for i in report["setup"] if i["id"] == "permissions")
        self.assertEqual(item["state"], "todo")
        self.assertIn("file mcp-token is accessible by group/others", item["detail"])
        self.assertNotIn("m" * 64, raw)

    def test_missing_optional_tools_are_named_with_the_feature_they_cost_but_change_no_verdict(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            gh = self.sh.bin / "gh"  # every other optional tool is a shim already
            gh.write_text("#!/bin/sh\nexit 0\n")
            os.chmod(gh, 0o755)
            code, report, _ = self.doctor()
            item = next(i for i in report["setup"] if i["id"] == "tools")
            self.assertEqual((code, item["state"]), (0, "ok"))
            gh.unlink()
            item = next(i for i in self.doctor()[1]["setup"] if i["id"] == "tools")
            self.assertEqual(item["state"], "optional")
            self.assertEqual(item["detail"], "not found: gh (no GitHub pull request hints)")
            self.path_without("systemctl", "gnome-extensions", "gh")
            code, report, out = self.doctor()
        item = next(i for i in report["setup"] if i["id"] == "tools")
        self.assertEqual(item["state"], "optional")
        for tool, feature in (("pactl", "meeting detection"), ("git", "git evidence"),
                              ("notify-send", "outage notifications"), ("xdg-open", "opening the browser")):
            self.assertIn(f"{tool} (no {feature})", item["detail"])
        self.assertNotIn("gh (", item["detail"])
        self.assertIn("package manager", item["action"])
        self.assertEqual(code, 0, out)  # optional: never a todo or an error

    def test_vscode_check_through_the_daemon_and_locally_without_it(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            daemon.vscode_body = (200, {"configured": False, "has_window_title": False})
            item = next(i for i in self.doctor()[1]["setup"] if i["id"] == "vscode")
            self.assertEqual(item["state"], "optional")
            self.assertIn("Set up VS Code", item["action"])
        self.use_port(self.free_port())  # daemon gone: fall back to reading settings.json
        settings = self.sh.home / ".config" / "Code" / "User" / "settings.json"
        settings.write_text('{\n  // my settings\n  "window.title": "${folderName}"\n}\n')
        self.assertEqual(self.states(self.doctor()[1])["vscode"], "ok")
        settings.write_text("{}\n")
        self.assertEqual(self.states(self.doctor()[1])["vscode"], "optional")

    def test_every_check_appears_once_and_empty_daemon_rows_get_a_text(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            body = status_with({**ALL_OK, "vscode": "ok"}, True)
            for item in body["setup"]:
                if item["id"] in ("daemon", "calendar"):
                    item["detail"], item["action"] = "", None  # what the daemon sends: the UI words these rows itself
            daemon.status_body = body
            daemon.vscode_body = (200, {"configured": True, "has_window_title": True})
            report = self.doctor()[1]
        ids = [i["id"] for i in report["setup"]]
        self.assertEqual(len(ids), len(set(ids)), ids)
        by_id = {i["id"]: i for i in report["setup"]}
        self.assertEqual(by_id["daemon"]["detail"], "running")
        self.assertIn("no calendar feed", by_id["calendar"]["detail"])
        self.assertIn("Calendar feeds", by_id["calendar"]["action"])
        self.assertEqual(by_id["vscode"]["detail"], "window.title is set")

    def test_status_text_from_the_daemon_is_sanitised(self):
        with self.new_daemon() as daemon:
            self.healthy(daemon)
            daemon.status_body = {"setup": [{"id": "window_source", "state": "todo", "detail": "x\ny\x1b[2J" + "z" * 600,
                                              "action": "a\nb"}, {"id": 5, "state": "ok"}, {"id": "x", "state": "weird"},
                                             "junk"], "openproject": {"configured": False}}
            report = self.doctor()[1]
        item = next(i for i in report["setup"] if i["id"] == "window_source")
        self.assertNotIn("\n", item["detail"] + item["action"])
        self.assertNotIn("\x1b", item["detail"])
        self.assertLessEqual(len(item["detail"]), 300)
        self.assertNotIn("x", [i["id"] for i in report["setup"]])  # unknown state: dropped

    def test_invalid_config_is_reported_as_an_error_and_doctor_still_runs(self):
        self.cfg.mkdir(parents=True)
        (self.cfg / "config.json").write_text("{ nope")
        code, report, _ = self.doctor()
        self.assertEqual(self.states(report)["config"], "error")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
