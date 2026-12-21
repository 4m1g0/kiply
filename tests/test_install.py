"""install.sh / uninstall.sh / packaging/kiplyinstall.py against a throw-away HOME.

Every script run gets a CLEAN environment whose PATH holds only logging shims for the desktop tools
(systemctl, gnome-extensions, gsettings, gnome-shell, xdg-open, notify-send, loginctl, pactl, git) plus a
short allowlist of harmless real utilities (tests/shimenv.py). A real systemctl or gsettings is simply not
on that PATH, so no test can reach the user's systemd, GNOME settings or session; the shims only record
what they were asked.
"""

import importlib.util
import json
import os
import pty
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from shimenv import ROOT, FakeDaemon, ShimEnv, tree_snapshot  # noqa: E402

BASH = shutil.which("bash") or "/bin/bash"
UUID = "kiply@kiply.com"
CORE_MODULES = ("__init__.py", "config.py", "schedule.py", "db.py", "model.py", "timeutil.py", "cli.py", "__main__.py")  # config imports schedule


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def load_helper():
    spec = importlib.util.spec_from_file_location("kiplyinstall", ROOT / "packaging" / "kiplyinstall.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_source_tree(dest: Path) -> Path:
    """A snapshot of the parts of the repo the installer ships, with only the stable core modules, so the
    suite is not at the mercy of other engineers' half-written files. (RealTreeTest uses the real tree.)"""
    dest.mkdir(parents=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    for name in ("install.sh", "uninstall.sh", "README.md"):
        if (ROOT / name).exists():
            shutil.copy2(ROOT / name, dest / name)
    for name in ("packaging", "systemd"):
        shutil.copytree(ROOT / name, dest / name, ignore=ignore)
    (dest / "kiply" / "web").mkdir(parents=True)
    for name in CORE_MODULES:
        shutil.copy2(ROOT / "kiply" / name, dest / "kiply" / name)
    (dest / "kiply" / "web" / "index.html").write_text("<!doctype html><title>stub</title>\n")
    (dest / "gnome-extension").mkdir()
    shutil.copytree(ROOT / "gnome-extension" / UUID, dest / "gnome-extension" / UUID, ignore=ignore)
    shutil.copy2(ROOT / "gnome-extension" / "pack.sh", dest / "gnome-extension" / "pack.sh")
    shutil.copytree(ROOT / "chrome-extension", dest / "chrome-extension", ignore=ignore)
    return dest


_SNAPSHOT: dict = {}


def setUpModule() -> None:
    """One read-only snapshot of the shipped tree for every test; tests that edit the source copy it first."""
    tmp = tempfile.TemporaryDirectory(prefix="kiply-src_")
    _SNAPSHOT["tmp"] = tmp
    _SNAPSHOT["path"] = make_source_tree(Path(os.path.realpath(tmp.name)) / "src")


def tearDownModule() -> None:
    _SNAPSHOT.pop("tmp").cleanup()


class InstallCase(unittest.TestCase):
    """Shared plumbing: a ShimEnv, a source tree, a free port and a ``script`` runner."""

    shims: tuple[str, ...] | None = None

    def setUp(self) -> None:
        self.sh = ShimEnv() if self.shims is None else ShimEnv(self.shims)
        self.addCleanup(self.sh.close)
        self.src = _SNAPSHOT["path"]
        self.port = free_port()
        self.home = self.sh.home
        self.cfg_dir = self.home / ".config" / "kiply"
        self.data_dir = self.home / ".local" / "share" / "kiply"
        self.app_dir = self.home / ".local" / "share" / "kiply-app"
        self.launcher = self.home / ".local" / "bin" / "kiply"
        self.unit = self.home / ".config" / "systemd" / "user" / "kiply.service"
        self.gnome_dir = self.home / ".local" / "share" / "gnome-shell" / "extensions" / UUID
        self.desktop = self.home / ".local" / "share" / "applications" / "kiply.desktop"

    def own_source(self) -> Path:
        """A private, editable copy of the source tree (the shared snapshot must stay pristine)."""
        self.src = shutil.copytree(_SNAPSHOT["path"], self.sh.root / "src")
        return self.src

    # -- running ---------------------------------------------------------------------------

    def env(self, **extra: str) -> dict[str, str]:
        base = {"KIPLY_PORT": str(self.port), "KIPLY_INSTALL_WAIT_S": "0", "XDG_SESSION_ID": "3"}
        base.update(extra)
        return self.sh.env(**base)

    def script(self, name: str, *args: str, env: dict | None = None, src: Path | None = None,
               stdin=subprocess.DEVNULL) -> subprocess.CompletedProcess:
        return subprocess.run([BASH, str((src or self.src) / name), *args], env=env or self.env(), stdin=stdin,
                              capture_output=True, text=True, timeout=180, cwd=str(self.sh.root), check=False)

    def install(self, *args: str, **kw) -> subprocess.CompletedProcess:
        return self.script("install.sh", "--yes", "--no-open", *args, **kw)

    def uninstall(self, *args: str, **kw) -> subprocess.CompletedProcess:
        return self.script("uninstall.sh", *args, **kw)

    def ok(self, proc: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        return proc

    def seed_user_files(self, *, config: dict | None = None) -> dict[str, str]:
        """Pre-existing config, tokens and data that must survive install, upgrade and uninstall."""
        self.cfg_dir.mkdir(parents=True, mode=0o700)
        self.data_dir.mkdir(parents=True, mode=0o700)
        tokens = {"ingest-token": "a" * 64, "ui-token": "b" * 64}
        for name, value in tokens.items():
            (self.cfg_dir / name).write_text(value + "\n")
            os.chmod(self.cfg_dir / name, 0o600)
        if config is not None:
            (self.cfg_dir / "config.json").write_text(json.dumps(config, indent=2, sort_keys=True) + "\n")
            os.chmod(self.cfg_dir / "config.json", 0o600)
        (self.data_dir / "kiply.db").write_bytes(b"not really a database")
        os.chmod(self.data_dir / "kiply.db", 0o600)
        return tokens

    def mutating_calls(self) -> list[list[str]]:
        """Shim calls that are not pure queries."""
        readonly = {("systemctl", "--user", "is-active"), ("systemctl", "--user", "is-enabled"),
                    ("systemctl", "--user", "show-environment"),
                    ("gnome-shell", "--version"), ("gnome-extensions", "info"), ("gsettings", "get")}
        out = []
        for call in self.sh.calls():
            if tuple(call[:3]) in readonly or tuple(call[:2]) in readonly:
                continue
            out.append(call)
        return out


# --------------------------------------------------------------------------- helper functions


class HelperFunctionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = load_helper()

    def test_parse_shell_major(self):
        for text, want in (("GNOME Shell 51.1", 51), ("GNOME Shell 50.beta", 50), ("GNOME Shell 49.alpha.1\n", 49),
                           ("", None), ("bash: gnome-shell: command not found", None), (None, None)):
            self.assertEqual(self.h.parse_shell_major(text), want, text)

    def test_merge_shell_versions_keeps_older_majors_and_adds_the_running_one(self):
        merge = self.h.merge_shell_versions
        self.assertEqual(merge(["49", "50", "51"], 52), (["49", "50", "51", "52"], None))
        self.assertEqual(merge(["49", "50", "51"], 51), (["49", "50", "51"], None))
        self.assertEqual(merge(["49", "50", "51"], None), (["49", "50", "51"], None))
        self.assertEqual(merge(["51", "49", "50"], 53)[0], ["49", "50", "51", "53"])

    def test_merge_shell_versions_never_claims_an_older_shell(self):
        versions, warning = self.h.merge_shell_versions(["49", "50", "51"], 48)
        self.assertEqual(versions, ["49", "50", "51"])
        self.assertIn("older", warning)

    def test_gvariant_roundtrip_handles_empty_lists_and_odd_strings(self):
        for items in ([], ["a@b.c"], ["a@b.c", "it's", 'say "hi"', "back\\slash"]):
            self.assertEqual(self.h.parse_gvariant_strv(self.h.format_gvariant_strv(items)), items)
        self.assertEqual(self.h.parse_gvariant_strv("@as []"), [])
        self.assertEqual(self.h.parse_gvariant_strv("['a', 'b']\n"), ["a", "b"])

    def test_gvariant_parse_rejects_garbage(self):
        for text in ("", "nonsense(", "42", "[1, 2]", "{'a': 1}"):
            with self.assertRaises(self.h.HelperError):
                self.h.parse_gvariant_strv(text)

    def test_unit_paths_with_unsafe_characters_are_refused(self):
        with self.assertRaises(self.h.HelperError):
            self.h._safe_path("/home/me/with space/x", "dir")
        with self.assertRaises(self.h.HelperError):
            self.h._safe_path("/home/me/it's", "dir")
        self.assertEqual(self.h._safe_path("/home/me@corp.example/.config/kiply", "dir"),
                         "/home/me@corp.example/.config/kiply")


# --------------------------------------------------------------------------- hygiene


class ScriptHygieneTest(unittest.TestCase):
    SCRIPTS = ("install.sh", "uninstall.sh", "tests/run_all.sh", "packaging/launcher.in")

    def test_syntax(self):
        for name in ("install.sh", "uninstall.sh", "tests/run_all.sh"):
            proc = subprocess.run([BASH, "-n", str(ROOT / name)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"{name}: {proc.stderr}")

    def test_strict_mode_first(self):
        for name in ("install.sh", "uninstall.sh", "tests/run_all.sh"):
            code = [ln for ln in (ROOT / name).read_text().splitlines() if ln.strip() and not ln.startswith("#")]
            self.assertTrue(code[0].startswith("set -e") and "pipefail" in code[0] and "u" in code[0].split()[1], name)

    def test_no_dangerous_constructs(self):
        for name in ("install.sh", "uninstall.sh", "tests/run_all.sh"):
            for number, line in enumerate((ROOT / name).read_text().splitlines(), 1):
                code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
                where = f"{name}:{number}: {line.strip()}"
                for banned in ("eval ", "`", "sudo", "curl", "wget", "chmod 777", "|sh", "| sh", "| bash"):
                    self.assertNotIn(banned, code, where)
                if " rm " in f" {code} ":
                    self.assertIn(" -- ", code, where)  # an option-looking path can never become a flag
                    self.assertNotRegex(code, r"rm\s+-[a-z]*r[a-z]*\s+(--\s+)?\$[A-Za-z_{(]", where)  # unquoted variable

    def test_shellcheck_when_installed(self):
        shellcheck = shutil.which("shellcheck")
        if not shellcheck:
            self.skipTest("shellcheck is not installed")
        proc = subprocess.run([shellcheck, "-x", "-S", "warning", str(ROOT / "install.sh"), str(ROOT / "uninstall.sh"),
                               str(ROOT / "tests" / "run_all.sh")], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout)


# --------------------------------------------------------------------------- dry run


class DryRunTest(InstallCase):
    def snapshot(self) -> dict:
        return tree_snapshot(self.home)

    def test_dry_run_changes_nothing_and_only_queries(self):
        before = self.snapshot()
        proc = self.ok(self.script("install.sh", "--dry-run", "--yes"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([p for p in self.home.rglob("*")], [])  # not even an empty directory
        self.assertEqual(self.mutating_calls(), [])
        self.assertIn("Dry run finished", proc.stdout)
        self.assertIn("would", proc.stdout)

    def test_dry_run_on_an_existing_installation_changes_nothing(self):
        self.seed_user_files(config={"ui": {"theme": "dark"}})
        self.ok(self.install())
        before = self.snapshot()
        self.sh.reset_log()
        self.ok(self.script("install.sh", "--dry-run"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.mutating_calls(), [])

    def test_a_first_install_is_not_mistaken_for_a_missing_systemd_manager(self):
        # Regression: on systemd 262 `is-active` for a unit that is not installed yet prints "inactive" but exits 4
        # (an installed, stopped unit exits 3). The installer used to read "not 0 or 3" as "no manager" and refused
        # every first real install. The shim reproduces the real exit codes; the manager itself answers fine.
        self.assertFalse((self.home / ".config/systemd/user/kiply.service").exists())
        proc = self.ok(self.script("install.sh", "--dry-run"))
        self.assertNotIn("systemd user manager", proc.stderr)
        self.assertNotIn("systemd user manager", proc.stdout)
        done = self.ok(self.install())
        self.assertNotIn("systemd user manager", done.stderr)
        self.assertTrue((self.home / ".config/systemd/user/kiply.service").exists())
        self.assertTrue((self.sh.state / "service-active").exists())

    def test_dry_run_with_a_running_service_still_does_not_stop_it(self):
        self.sh.set_state("service-active")
        self.ok(self.script("install.sh", "--dry-run"))
        self.assertEqual(self.mutating_calls(), [])
        self.assertTrue((self.sh.state / "service-active").exists())

    def test_uninstall_dry_run_changes_nothing(self):
        self.ok(self.install())
        before = self.snapshot()
        self.sh.reset_log()
        proc = self.ok(self.uninstall("--dry-run", "--purge-data"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.mutating_calls(), [])
        self.assertIn("Dry run finished", proc.stdout)


# --------------------------------------------------------------------------- fresh install


class FreshInstallTest(unittest.TestCase):
    """One real install shared by read-only assertions (each install costs about a second)."""

    @classmethod
    def setUpClass(cls):
        cls.case = InstallCase("run")  # only borrows the plumbing
        cls.case.setUp()
        c = cls.case
        c.tokens = c.seed_user_files(config={"push": {"round_minutes": 30}, "ui": {"theme": "dark"}})
        cls.proc = c.install()
        cls.calls = c.sh.calls()

    @classmethod
    def tearDownClass(cls):
        cls.case.sh.close()

    def test_succeeds(self):
        self.assertEqual(self.proc.returncode, 0, self.proc.stderr)

    def test_exact_command_sequence(self):
        c = self.case
        self.assertEqual(self.calls, [
            ["systemctl", "--user", "show-environment"],
            ["systemctl", "--user", "is-active", "kiply.service"],
            ["gnome-shell", "--version"],
            ["gnome-extensions", "info", UUID],
            ["gsettings", "get", "org.gnome.shell", "enabled-extensions"],
            ["gsettings", "set", "org.gnome.shell", "enabled-extensions", f"['{UUID}']"],
            ["gsettings", "get", "org.gnome.shell", "disabled-extensions"],
            ["gsettings", "get", "org.gnome.shell", "disable-user-extensions"],
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "reset-failed", "kiply.service"],
            ["systemctl", "--user", "enable", "--now", "kiply.service"],
            ["loginctl", "show-session", "3", "-p", "Type", "--value"],
        ])
        self.assertTrue(all(call[0] != "systemctl" or call[1] == "--user" for call in c.sh.calls()))

    def test_no_real_binary_is_reachable(self):
        c = self.case
        for tool in ("systemctl", "gsettings", "gnome-extensions", "xdg-open", "loginctl"):
            self.assertEqual(os.path.realpath(c.sh.bin / tool), str(c.sh.root / "shim.sh"))
        self.assertEqual(c.env()["PATH"], str(c.sh.bin))

    def test_launcher_and_app_are_installed(self):
        c = self.case
        self.assertTrue(os.access(c.launcher, os.X_OK))
        self.assertEqual(stat.S_IMODE(c.launcher.stat().st_mode), 0o755)
        out = subprocess.run([str(c.launcher), "version"], env=c.sh.env(), capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "kiply 0.1.0")
        self.assertTrue((c.app_dir / "kiply" / "cli.py").is_file())
        self.assertTrue((c.app_dir / "kiply" / "web" / "index.html").is_file())
        self.assertTrue((c.app_dir / "uninstall.sh").is_file())
        self.assertTrue((c.app_dir / "install.manifest").is_file())

    def test_chrome_extension_copy_has_no_test_files(self):
        chrome = self.case.app_dir / "chrome-extension"
        self.assertTrue((chrome / "manifest.json").is_file())
        self.assertTrue((chrome / "background.js").is_file())
        for unwanted in ("test", "tools", "package.json", ".gitignore", "node_modules"):
            self.assertFalse((chrome / unwanted).exists(), unwanted)
        self.assertEqual([p for p in chrome.rglob("*") if p.suffix in (".pyc", ".pem", ".crx")], [])

    def test_unit_has_the_specified_hardening_and_correct_paths(self):
        c = self.case
        text = c.unit.read_text()
        for directive in ("Restart=on-failure", "UMask=0077", "NoNewPrivileges=yes", "PrivateTmp=yes",
                          "ProtectSystem=strict", "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
                          "LockPersonality=yes", "RestrictNamespaces=yes", "After=graphical-session.target",
                          "WantedBy=graphical-session.target", f"ExecStart={c.launcher} serve"):
            self.assertIn(directive + "\n", text, directive)
        self.assertNotIn("KIPLY_PORT", text)  # the chosen port is server.port in config.json, read by every process
        chrome = c.app_dir / "chrome-extension"
        # The Chrome extension directory holds code Chrome runs: the daemon must NOT be able to write there. Its
        # pairing.json is a link to extension.json in the config directory instead (see the pairing tests below).
        self.assertIn(f"ReadWritePaths={c.cfg_dir} {c.data_dir} -{c.home}/.config/Code/User\n", text)
        self.assertNotIn(str(chrome), text)
        self.assertNotRegex(text, r"@[A-Z_]+@")
        self.assertEqual(stat.S_IMODE(c.unit.stat().st_mode), 0o644)

    def test_unit_passes_systemd_analyze_verify(self):
        analyze = shutil.which("systemd-analyze")
        if not analyze:
            self.skipTest("systemd-analyze is not installed")
        c = self.case
        runtime = c.sh.root / "runtime"
        runtime.mkdir(mode=0o700, exist_ok=True)
        env = {"HOME": str(c.home), "XDG_RUNTIME_DIR": str(runtime), "PATH": "/usr/bin:/bin"}  # no session reachable
        proc = subprocess.run([analyze, "--user", "verify", str(c.unit)], env=env, capture_output=True, text=True,
                              timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr.strip(), "")

    def test_desktop_entry(self):
        c = self.case
        text = c.desktop.read_text()
        self.assertIn(f"Exec={c.launcher} open\n", text)
        self.assertIn(f"Icon={c.app_dir}/chrome-extension/icons/icon128.png\n", text)
        validate = shutil.which("desktop-file-validate")
        if validate:
            proc = subprocess.run([validate, str(c.desktop)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_gnome_extension_is_complete_and_listed(self):
        c = self.case
        for name in ("metadata.json", "extension.js", "sender.js"):
            self.assertTrue((c.gnome_dir / name).is_file(), name)
        source = {p.name for p in (ROOT / "gnome-extension" / UUID).iterdir()}
        self.assertEqual({p.name for p in c.gnome_dir.iterdir()}, source)
        self.assertEqual(c.sh.get_gsettings("enabled-extensions"), f"['{UUID}']")

    def test_config_json_merged_and_user_keys_kept(self):
        c = self.case
        raw = json.loads((c.cfg_dir / "config.json").read_text())
        self.assertEqual(raw["push"], {"round_minutes": 30})
        self.assertEqual(raw["ui"], {"theme": "dark"})
        self.assertEqual(raw["integrations"]["chrome_extension_dir"], str(c.app_dir / "chrome-extension"))
        self.assertEqual(raw["server"], {"port": c.port})  # KIPLY_PORT was exported for the install
        self.assertEqual(stat.S_IMODE((c.cfg_dir / "config.json").stat().st_mode), 0o600)

    def test_tokens_and_data_untouched_and_never_printed(self):
        c = self.case
        for name, value in c.tokens.items():
            self.assertEqual((c.cfg_dir / name).read_text().strip(), value)
        self.assertEqual((c.data_dir / "kiply.db").read_bytes(), b"not really a database")
        for value in c.tokens.values():
            self.assertNotIn(value, self.proc.stdout + self.proc.stderr)

    def test_private_directories(self):
        c = self.case
        self.assertEqual(stat.S_IMODE(c.cfg_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(c.data_dir.stat().st_mode), 0o700)

    def test_prints_the_manual_steps_and_the_wayland_message(self):
        out = self.proc.stdout
        self.assertIn("Manual steps left", out)
        self.assertIn("Log out and back in once", out)
        self.assertIn("Wayland", out)
        self.assertIn("chrome://extensions", out)
        self.assertIn(f"{self.case.app_dir}/chrome-extension", out)
        self.assertIn("OpenProject API key", out)

    def test_launcher_ignores_pythonpath_and_the_current_directory(self):
        c = self.case
        evil = c.sh.root / "evil"
        evil.mkdir(exist_ok=True)
        marker = c.sh.root / "hijacked"
        (evil / "json.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
        (evil / "kiply").mkdir(exist_ok=True)
        (evil / "kiply" / "__init__.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
        env = c.sh.env(PYTHONPATH=str(evil), PYTHONSTARTUP=str(evil / "json.py"))
        proc = subprocess.run([str(c.launcher), "version"], env=env, cwd=str(evil), capture_output=True, text=True, check=False)
        self.assertEqual(proc.stdout.strip(), "kiply 0.1.0", proc.stderr)
        self.assertFalse(marker.exists())

    def test_default_config_dir_writes_no_environment_file(self):
        c = self.case
        self.assertFalse((c.home / ".config" / "environment.d").exists())
        self.assertNotIn("KIPLY_CONFIG_DIR", c.unit.read_text())

    def test_running_install_from_the_installed_copy_is_refused(self):
        c = self.case
        proc = c.script("install.sh", "--yes", src=c.app_dir)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("source checkout", proc.stderr)
        self.assertTrue((c.app_dir / "kiply" / "cli.py").is_file())

    def test_manifest_records_what_was_installed(self):
        text = (self.case.app_dir / "install.manifest").read_text()
        for key in ("version=0.1.0", f"launcher={self.case.launcher}", f"unit_file={self.case.unit}",
                    f"gnome_dir={self.case.gnome_dir}"):
            self.assertIn(key + "\n", text)
        self.assertNotIn("port_env=", text)  # config.json remembers the port


# --------------------------------------------------------------------------- behaviours


class IdempotencyAndUpgradeTest(InstallCase):
    def test_reinstall_reaches_the_same_state_and_only_repeats_what_is_still_pending(self):
        self.seed_user_files(config={"ui": {"theme": "dark"}})
        first = self.ok(self.install())
        self.assertIn("Log out and back in once", first.stdout)
        snapshot = tree_snapshot(self.home)
        second = self.ok(self.install())
        self.assertEqual(tree_snapshot(self.home), snapshot)
        self.assertIn(": unchanged", second.stdout)
        self.assertIn("integrations.chrome_extension_dir: unchanged", second.stdout)
        self.assertEqual(self.sh.get_gsettings("enabled-extensions"), f"['{UUID}']")  # not duplicated
        self.assertIn("Log out and back in once", second.stdout)  # the shell still has not loaded it
        # Once the running shell has loaded the unchanged extension nothing is left to say about it.
        self.sh.set_state("ext-known", "ACTIVE\n")
        self.sh.reset_log()
        third = self.ok(self.install())
        self.assertNotIn("Log out and back in once", third.stdout)
        self.assertIn(["gnome-extensions", "enable", UUID], self.sh.calls())
        self.assertEqual(tree_snapshot(self.home), snapshot)

    def test_upgrade_stops_then_starts_the_running_service_and_skips_the_port_check(self):
        self.ok(self.install())
        self.assertTrue((self.sh.state / "service-active").exists())
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", self.port))
        listener.listen()  # our own "daemon" holds the port while the installer runs
        self.sh.reset_log()
        proc = self.ok(self.install())
        verbs = [c[2] for c in self.sh.calls() if c[0] == "systemctl"]
        self.assertEqual(verbs, ["show-environment", "is-active", "stop", "daemon-reload", "reset-failed", "enable"])
        self.assertIn("in use by the running Kiply service", proc.stdout)

    def pairing_link(self) -> Path:
        return self.app_dir / "chrome-extension" / "pairing.json"

    def assert_linked(self) -> None:
        link = self.pairing_link()
        self.assertTrue(link.is_symlink(), "pairing.json must be a link, not a copy of the token")
        self.assertEqual(os.readlink(link), str(self.cfg_dir / "extension.json"))

    def test_upgrade_keeps_the_manifest_and_the_pairing_link_and_drops_files_that_left_the_source(self):
        self.own_source()
        self.ok(self.install())
        self.assert_linked()
        (self.app_dir / "kiply" / "stale_module.py").write_text("x = 1\n")
        (self.src / "kiply" / "web" / "index.html").write_text("<!doctype html><title>v2</title>\n")
        proc = self.ok(self.install())
        self.assertIn(": changed", proc.stdout)
        self.assertIn("v2", (self.app_dir / "kiply" / "web" / "index.html").read_text())
        self.assertFalse((self.app_dir / "kiply" / "stale_module.py").exists())
        self.assert_linked()
        self.assertTrue((self.app_dir / "install.manifest").is_file())

    def test_the_chrome_extension_reaches_the_daemons_token_through_the_link_and_follows_a_rotation(self):
        # The user-facing symptom was "no valid pairing file: nothing will be sent": the daemon is sandboxed and
        # cannot write into the extension directory, so the installer has to provide the way in.
        self.own_source()
        self.ok(self.install())
        target = self.cfg_dir / "extension.json"
        link = self.pairing_link()
        self.assertFalse(target.exists(), "the daemon creates it at its first start: the link may dangle until then")
        target.write_text('{"url": "http://127.0.0.1:8731", "token": "one"}\n')
        os.chmod(target, 0o600)
        self.assertEqual(json.loads(link.read_text())["token"], "one")
        target.write_text('{"url": "http://127.0.0.1:8731", "token": "two"}\n')  # what a token rotation does
        self.assertEqual(json.loads(link.read_text())["token"], "two")

    def test_a_deleted_or_stale_pairing_file_is_repaired_by_a_rerun_even_when_nothing_else_changed(self):
        self.own_source()
        self.ok(self.install())
        link = self.pairing_link()
        link.unlink()
        proc = self.ok(self.install())
        self.assertIn(": unchanged", proc.stdout)
        self.assert_linked()
        # an older install left a plain copy of a token there: it would stop working at the next rotation
        link.unlink()
        link.write_text('{"url": "http://127.0.0.1:1", "token": "stale"}\n')
        self.ok(self.install())
        self.assert_linked()
        self.assertNotIn("stale", link.read_text() if link.exists() else "")

    def test_a_first_install_over_a_tree_without_a_link_creates_it_on_the_changed_path_too(self):
        # exactly what happened on the first real machine: the application tree was there, the link was not
        self.own_source()
        self.ok(self.install())
        self.pairing_link().unlink()
        (self.src / "kiply" / "web" / "index.html").write_text("<!doctype html><title>v3</title>\n")
        proc = self.ok(self.install())
        self.assertIn(": changed", proc.stdout)
        self.assert_linked()

    def test_uninstall_removes_the_link_but_never_the_daemons_token_file_it_points_to(self):
        self.own_source()
        self.ok(self.install())
        target = self.cfg_dir / "extension.json"
        target.write_text('{"url": "http://127.0.0.1:8731", "token": "keep"}\n')
        self.ok(self.uninstall())
        self.assertFalse(self.app_dir.exists())
        self.assertEqual(json.loads(target.read_text())["token"], "keep")

    def test_the_dry_run_announces_the_link_and_creates_nothing(self):
        proc = self.ok(self.script("install.sh", "--dry-run", "--yes"))
        self.assertIn("would link", proc.stdout)
        self.assertIn("extension.json", proc.stdout)
        self.assertFalse(self.app_dir.exists())

    def test_open_step_runs_kiply_open_and_lists_only_the_steps_left(self):
        tokens = self.seed_user_files()
        with FakeDaemon(ingest_token=tokens["ingest-token"], ui_token=tokens["ui-token"]) as daemon:
            daemon.status_body = {"version": "0.1.0", "openproject": {"configured": False}, "setup": [
                {"id": "window_source", "state": "ok", "detail": "", "action": None},
                {"id": "browser_source", "state": "ok", "detail": "", "action": None},
                {"id": "openproject", "state": "todo", "detail": "API key missing", "action": "Settings"}]}
            self.port = daemon.port
            self.sh.set_state("service-active")  # the shim "service" is the fake daemon, already listening
            self.ok(self.install("--no-gnome-extension"))
            self.sh.reset_log()
            proc = self.ok(self.script("install.sh", "--yes", "--no-gnome-extension",
                                       env=self.env(KIPLY_INSTALL_WAIT_S="5")))
            all_ok = [{"id": k, "state": "ok", "detail": "", "action": None}
                      for k in ("window_source", "browser_source", "openproject")]
            daemon.status_body = {"version": "0.1.0", "openproject": {"configured": False}, "setup": all_ok}
            done = self.ok(self.install("--no-gnome-extension", env=self.env(KIPLY_INSTALL_WAIT_S="5")))
        opens = self.sh.calls_of("xdg-open")
        self.assertEqual(len(opens), 1)
        urls = self.sh.opened_urls()
        self.assertRegex(urls[0], rf"^http://127\.0\.0\.1:{self.port}/#nonce=[A-Za-z0-9_-]{{20,}}$")
        nonce = urls[0].split("#nonce=")[1]
        self.assertNotIn(nonce, opens[0][0], "the nonce must not be in the argv of xdg-open (SEC-03)")
        self.assertNotIn(nonce, proc.stdout + proc.stderr)
        self.assertEqual(json.loads((self.cfg_dir / "open-nonce").read_text())["nonce"], nonce)
        self.assertIn("Manual steps left", proc.stdout)
        self.assertIn("Paste your OpenProject API key", proc.stdout)
        self.assertNotIn("Log out", proc.stdout)
        self.assertNotIn("chrome://extensions", proc.stdout)
        self.assertIn("Nothing left to do", done.stdout)
        for secret in tokens.values():
            self.assertNotIn(secret, proc.stdout + proc.stderr + done.stdout)


class ChromeReloadNoteTest(InstallCase):
    """INS-3: Chrome never reloads an unpacked extension whose files changed on disk, so an upgrade that rewrites
    the installed chrome-extension tree has to say so (GNOME gets the same kind of note: a log out)."""

    RELOAD = "chrome://extensions"

    def setUp(self) -> None:
        super().setUp()
        self.own_source()
        self.tokens = self.seed_user_files()
        self.all_ok = [{"id": k, "state": "ok", "detail": "", "action": None}
                       for k in ("window_source", "browser_source", "openproject")]

    def daemon(self, setup: list | None = None) -> FakeDaemon:
        daemon = FakeDaemon(ingest_token=self.tokens["ingest-token"], ui_token=self.tokens["ui-token"])
        daemon.status_body = {"version": "0.1.0", "openproject": {"configured": False},
                              "setup": self.all_ok if setup is None else setup}
        return daemon

    def run_install(self, *args: str, port: int | None = None) -> subprocess.CompletedProcess:
        if port is not None:
            self.port = port
            self.sh.set_state("service-active")  # the shim "service" is the fake daemon, already listening
        return self.ok(self.install(*args, env=self.env(KIPLY_INSTALL_WAIT_S="5" if port else "0")))

    def edit_chrome_source(self, text: str = "// changed\n") -> None:
        with open(self.src / "chrome-extension" / "background.js", "a", encoding="utf-8") as fh:
            fh.write(text)

    def mentions_reload(self, proc: subprocess.CompletedProcess) -> bool:
        out = proc.stdout.lower()
        return self.RELOAD in out and "reload" in out

    def test_an_upgrade_that_changes_the_extension_files_says_to_reload_it(self):
        for extra in (("--no-gnome-extension",), ()):
            with self.subTest(extra=extra), self.daemon() as daemon:
                self.run_install(*extra, port=daemon.port)
                self.edit_chrome_source(f"// change {len(extra)}\n")
                proc = self.run_install(*extra, port=daemon.port)
                self.assertTrue(self.mentions_reload(proc), proc.stdout)
                self.assertIn("Kiply Browser Collector", proc.stdout)
                self.assertIn("Manual steps left", proc.stdout)
                self.assertNotIn("Nothing left to do", proc.stdout)
                self.assertIn(f"change {len(extra)}", (self.app_dir / "chrome-extension" / "background.js").read_text())

    def test_the_note_does_not_depend_on_the_daemon_answering(self):
        self.run_install("--no-gnome-extension")
        self.edit_chrome_source()
        proc = self.run_install("--no-gnome-extension")  # no daemon: the summary cannot ask doctor anything
        self.assertTrue(self.mentions_reload(proc), proc.stdout)
        self.assertNotIn("Nothing left to do", proc.stdout)

    def test_a_pending_browser_step_keeps_the_load_instructions_and_also_offers_the_reload(self):
        pending = [{"id": "browser_source", "state": "optional", "detail": "", "action": "Load unpacked"}]
        with self.daemon(setup=pending) as daemon:
            self.run_install("--no-gnome-extension", port=daemon.port)
            first = self.run_install("--no-gnome-extension", port=daemon.port)  # nothing changed yet
            self.assertIn("Load unpacked", first.stdout)
            self.assertNotIn("reload", first.stdout.lower())
            self.edit_chrome_source()
            proc = self.run_install("--no-gnome-extension", port=daemon.port)
        self.assertIn("Load unpacked", proc.stdout)
        self.assertIn(f"{self.app_dir}/chrome-extension", proc.stdout)
        self.assertTrue(self.mentions_reload(proc), proc.stdout)

    def test_nothing_changed_nothing_to_reload(self):
        with self.daemon() as daemon:
            self.run_install("--no-gnome-extension", port=daemon.port)
            proc = self.run_install("--no-gnome-extension", port=daemon.port)
        self.assertIn("Nothing left to do", proc.stdout)
        self.assertNotIn("reload", proc.stdout.lower())

    def test_a_first_install_has_nothing_to_reload(self):
        with self.daemon() as daemon:
            proc = self.run_install("--no-gnome-extension", port=daemon.port)
        self.assertNotIn("reload", proc.stdout.lower())

    def test_pairing_json_written_by_the_daemon_is_not_an_extension_change(self):
        with self.daemon() as daemon:
            self.run_install("--no-gnome-extension", port=daemon.port)
            (self.app_dir / "chrome-extension" / "pairing.json").write_text('{"url": "http://127.0.0.1:1", "token": "x"}\n')
            proc = self.run_install("--no-gnome-extension", port=daemon.port)
        self.assertIn("Nothing left to do", proc.stdout)
        self.assertNotIn("reload", proc.stdout.lower())

    def test_changing_only_the_application_or_the_gnome_extension_does_not_mention_chrome(self):
        with self.daemon() as daemon:
            self.run_install(port=daemon.port)
            (self.src / "kiply" / "web" / "index.html").write_text("<!doctype html><title>v2</title>\n")
            with open(self.src / "gnome-extension" / UUID / "extension.js", "a", encoding="utf-8") as fh:
                fh.write("// gnome change\n")
            proc = self.run_install(port=daemon.port)
        self.assertIn("Log out and back in once", proc.stdout)
        self.assertNotIn("reload", proc.stdout.lower())

    def test_install_app_reports_the_chrome_tree_on_a_second_line_and_keeps_the_first_word(self):
        helper = ["python3", "-I", "-B", str(self.src / "packaging" / "kiplyinstall.py"), "install-app",
                  "--src", str(self.src), "--dest", str(self.app_dir)]

        def run() -> list[str]:
            done = subprocess.run(helper, env=self.env(), capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout.splitlines()

        self.assertEqual(run(), ["changed"])  # first install: nothing was loaded in Chrome yet
        self.assertEqual(run(), ["unchanged"])
        (self.src / "kiply" / "web" / "index.html").write_text("<!doctype html><title>v3</title>\n")
        self.assertEqual(run(), ["changed"])  # the app changed, the extension did not
        self.edit_chrome_source()
        self.assertEqual(run(), ["changed", "chrome-extension: changed"])
        self.assertEqual(run(), ["unchanged"])


class OptionsAndVariantsTest(InstallCase):
    def test_no_gnome_extension_makes_no_gnome_calls_and_no_extension_dir(self):
        proc = self.ok(self.install("--no-gnome-extension"))
        self.assertEqual([c for c in self.sh.calls() if c[0] in ("gnome-shell", "gnome-extensions", "gsettings")], [])
        self.assertFalse(self.gnome_dir.exists())
        self.assertNotIn("Log out", proc.stdout)
        self.assertNotIn("gnome_dir=", (self.app_dir / "install.manifest").read_text())

    def test_shell_version_gets_the_running_major_and_keeps_older_ones(self):
        self.sh.set_state("gnome-shell-version", "GNOME Shell 52.1\n")
        self.ok(self.install())
        meta = json.loads((self.gnome_dir / "metadata.json").read_text())
        self.assertEqual(meta["shell-version"], ["49", "50", "51", "52"])
        self.assertEqual(meta["uuid"], UUID)
        source_meta = json.loads((ROOT / "gnome-extension" / UUID / "metadata.json").read_text())
        self.assertEqual(source_meta["shell-version"], ["49", "50", "51"])  # the repo copy is never edited

    def test_install_gnome_command_handles_every_version_output(self):
        helper = str(ROOT / "packaging" / "kiplyinstall.py")
        source = _SNAPSHOT["path"] / "gnome-extension" / UUID
        for output, want, warns in (("GNOME Shell 51.1", ["49", "50", "51"], False), ("GNOME Shell 50.beta", ["49", "50", "51"], False),
                                    ("something else", ["49", "50", "51"], False), ("", ["49", "50", "51"], False),
                                    ("GNOME Shell 53.0", ["49", "50", "51", "53"], False),
                                    ("GNOME Shell 48.2", ["49", "50", "51"], True)):
            with self.subTest(output=output):
                dest = self.sh.root / "ext" / output.replace(" ", "_") / "extensions" / UUID
                proc = subprocess.run([sys.executable, "-I", "-B", helper, "install-gnome", "--src", str(source), "--dest",
                                       str(dest), "--shell-version-output", output], capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "changed")
                self.assertEqual(("older than" in proc.stderr), warns)
                self.assertEqual(json.loads((dest / "metadata.json").read_text())["shell-version"], want)
                self.assertTrue((dest / "sender.js").is_file())

    def test_install_gnome_refuses_a_bundle_without_sender_js(self):
        helper = str(ROOT / "packaging" / "kiplyinstall.py")
        broken = self.sh.root / "broken" / UUID
        shutil.copytree(_SNAPSHOT["path"] / "gnome-extension" / UUID, broken)
        (broken / "sender.js").unlink()  # what a plain `gnome-extensions pack` produces
        proc = subprocess.run([sys.executable, "-I", "-B", helper, "install-gnome", "--src", str(broken), "--dest",
                               str(self.sh.root / "x" / "extensions" / UUID)], capture_output=True, text=True, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("sender.js", proc.stderr)

    def test_existing_extensions_are_preserved_and_a_known_one_is_enabled_through_gnome_extensions(self):
        self.sh.set_gsettings("enabled-extensions", "['dash-to-dock@micxgx.gmail.com', 'appindicatorsupport@rgcjonas.gmail.com']")
        self.sh.set_gsettings("disabled-extensions", f"['{UUID}', 'old@thing']")
        self.sh.set_state("ext-known", "INACTIVE\n")
        self.ok(self.install())
        self.assertEqual(self.sh.get_gsettings("enabled-extensions"),
                         f"['dash-to-dock@micxgx.gmail.com', 'appindicatorsupport@rgcjonas.gmail.com', '{UUID}']")
        self.assertEqual(self.sh.get_gsettings("disabled-extensions"), "['old@thing']")
        self.assertIn(["gnome-extensions", "enable", UUID], self.sh.calls())

    def test_a_listed_extension_is_not_listed_twice(self):
        self.sh.set_gsettings("enabled-extensions", f"['{UUID}', 'other@x']")
        self.ok(self.install())
        self.assertEqual(self.sh.get_gsettings("enabled-extensions"), f"['{UUID}', 'other@x']")
        self.assertEqual([c for c in self.sh.calls() if c[:2] == ["gsettings", "set"]], [])

    def test_gsettings_failure_is_a_warning_with_the_manual_command(self):
        self.sh.set_state("fail-gsettings")
        proc = self.ok(self.install())
        self.assertIn(f"gnome-extensions enable {UUID}", proc.stderr)
        self.assertTrue(self.gnome_dir.is_dir())

    def test_prefix_moves_the_launcher_and_the_application(self):
        prefix = self.sh.root / "pfx"
        self.ok(self.install("--prefix", str(prefix)))
        launcher = prefix / "bin" / "kiply"
        app = prefix / "share" / "kiply-app"
        self.assertTrue(launcher.is_file() and (app / "kiply" / "cli.py").is_file())
        self.assertFalse((self.home / ".local" / "bin").exists())
        self.assertFalse(self.app_dir.exists())
        self.assertIn(f"ExecStart={launcher} serve\n", self.unit.read_text())
        self.assertNotIn(f"{app}/chrome-extension", self.unit.read_text())  # never granted to the sandboxed daemon
        link = app / "chrome-extension" / "pairing.json"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(self.cfg_dir / "extension.json"))
        raw = json.loads((self.cfg_dir / "config.json").read_text())
        self.assertEqual(raw["integrations"]["chrome_extension_dir"], str(app / "chrome-extension"))
        self.assertIn(f"prefix={prefix}\n", (app / "install.manifest").read_text())
        self.ok(self.uninstall("--prefix", str(prefix)))
        self.assertFalse(launcher.exists() or app.exists())

    def test_prefix_equals_form_and_relative_prefix(self):
        proc = self.ok(self.script("install.sh", "--dry-run", "--prefix=relpfx"))  # relative to the working directory
        self.assertIn(f"launcher       {self.sh.root}/relpfx/bin/kiply", proc.stdout)

    def test_a_chosen_port_is_written_to_config_json_so_every_kiply_command_uses_it(self):
        self.seed_user_files(config={"ui": {"theme": "dark"}})
        dry = self.ok(self.script("install.sh", "--dry-run", "--yes"))
        self.assertIn(f"would set server.port={self.port}", dry.stdout)
        self.ok(self.install())  # env() exports KIPLY_PORT=self.port
        raw = json.loads((self.cfg_dir / "config.json").read_text())
        self.assertEqual(raw["server"], {"port": self.port})
        self.assertEqual(raw["ui"], {"theme": "dark"})  # merged: the user's keys are kept
        self.assertNotIn("KIPLY_PORT", self.unit.read_text())
        self.assertNotIn("port_env=", (self.app_dir / "install.manifest").read_text())
        # a command run later from another terminal, without the installer's environment, looks at that port
        done = subprocess.run([str(self.launcher), "doctor", "--json", "--skip-op-test"], env=self.sh.env(),
                              capture_output=True, text=True, timeout=60, cwd=str(self.sh.root), check=False)
        port_check = [c for c in json.loads(done.stdout)["setup"] if c["id"] == "port"][0]
        self.assertIn(f"127.0.0.1:{self.port}", port_check["detail"])
        # a re-run without the variable keeps the port (config.json remembers it) and leaves the file alone
        before = (self.cfg_dir / "config.json").read_bytes()
        again = self.ok(self.install(env=self.env(KIPLY_PORT="")))
        self.assertIn(f"web UI         http://127.0.0.1:{self.port}", again.stdout)
        self.assertEqual((self.cfg_dir / "config.json").read_bytes(), before)

    def test_merge_config_records_a_port_only_when_one_was_chosen(self):
        cfg = self.sh.root / "cfg"
        env = self.sh.env(KIPLY_CONFIG_DIR=str(cfg), KIPLY_DATA_DIR=str(self.sh.root / "data"))
        helper = [sys.executable, "-I", "-B", str(ROOT / "packaging" / "kiplyinstall.py"), "merge-config",
                  "--chrome-dir", str(self.sh.root)]

        def run(*extra: str) -> str:
            done = subprocess.run(helper + list(extra), env=env, capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout.strip()

        self.assertEqual(run(), "changed")
        self.assertNotIn("server", json.loads((cfg / "config.json").read_text()))
        self.assertEqual(run("--port", "8800"), "unchanged\nport: changed")
        self.assertEqual(run("--port", "8800"), "unchanged\nport: unchanged")
        self.assertEqual(run(), "unchanged")  # no port chosen this time: the recorded one stays
        self.assertEqual(json.loads((cfg / "config.json").read_text())["server"], {"port": 8800})
        bad = subprocess.run(helper + ["--port", "70000"], env=env, capture_output=True, text=True, timeout=60, check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(json.loads((cfg / "config.json").read_text())["server"], {"port": 8800})

    def test_custom_config_dir_is_carried_into_unit_environment_and_manifest(self):
        custom = self.sh.root / "altcfg" / "cfg"
        proc = self.ok(self.install(env=self.env(KIPLY_CONFIG_DIR=str(custom), XDG_SESSION_TYPE="x11")))
        text = self.unit.read_text()
        self.assertIn(f"Environment=KIPLY_CONFIG_DIR={custom}\n", text)
        self.assertIn(f"ReadWritePaths={custom} ", text)
        envd = self.home / ".config" / "environment.d" / "kiply.conf"
        self.assertIn(f"KIPLY_CONFIG_DIR={custom}\n", envd.read_text())
        self.assertIn("Log out and back in once", proc.stdout)
        self.assertIn("Alt+F2", proc.stdout)  # the X11 wording
        self.assertTrue((custom / "config.json").is_file())
        self.assertFalse(self.cfg_dir.exists())
        self.assertIn(f"config_dir_env={custom}\n", (self.app_dir / "install.manifest").read_text())
        # A later run without the variable keeps the custom location instead of silently switching.
        again = self.ok(self.install())
        self.assertIn("keeping KIPLY_CONFIG_DIR", again.stdout)
        self.assertIn(f"Environment=KIPLY_CONFIG_DIR={custom}\n", self.unit.read_text())
        self.ok(self.uninstall())
        self.assertFalse(envd.exists())


class NoGnomeShellTest(InstallCase):
    shims = ("systemctl", "xdg-open", "notify-send", "pactl", "git")  # a machine without GNOME

    def test_the_extension_is_skipped_politely(self):
        proc = self.ok(self.install())
        self.assertIn("gnome-shell not found", proc.stdout)
        self.assertFalse((self.home / ".local" / "share" / "gnome-shell").exists())
        self.assertNotIn("Log out", proc.stdout)
        self.assertTrue(self.launcher.is_file())


class RefusalTest(InstallCase):
    def test_python_too_old_is_a_clear_error_and_changes_nothing(self):
        old = self.sh.root / "old-python"
        old.write_text("#!/bin/sh\nexit 1\n")
        old.chmod(0o755)
        proc = self.script("install.sh", "--yes", env=self.env(KIPLY_PYTHON=str(old)))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Python 3.10 or newer", proc.stderr)
        self.assertEqual(list(self.home.rglob("*")), [])
        self.assertEqual(self.mutating_calls(), [])

    def test_port_in_use_by_someone_else_stops_before_any_change(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", self.port))
            listener.listen()
            proc = self.install()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"port {self.port}", proc.stderr)
        self.assertIn("already in use", proc.stderr)
        self.assertEqual(list(self.home.rglob("*")), [])
        self.assertEqual(self.mutating_calls(), [])

    def test_a_foreign_launcher_is_never_overwritten(self):
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("#!/bin/sh\necho mine\n")
        proc = self.install()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("was not created by Kiply", proc.stderr)
        self.assertEqual(self.launcher.read_text(), "#!/bin/sh\necho mine\n")
        self.assertFalse(self.app_dir.exists())

    def test_invalid_config_json_is_left_untouched(self):
        self.cfg_dir.mkdir(parents=True, mode=0o700)
        (self.cfg_dir / "config.json").write_text("{ this is not json")
        proc = self.install()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual((self.cfg_dir / "config.json").read_text(), "{ this is not json")

    def test_failed_upgrades_keep_the_old_installation_and_restart_the_service(self):
        self.own_source()
        self.ok(self.install())
        extension = self.src / "gnome-extension" / UUID / "extension.js"
        saved = extension.read_text()
        extension.unlink()  # an incomplete source tree is refused before anything is replaced
        self.sh.reset_log()
        proc = self.install()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("incomplete", proc.stderr)
        self.assertTrue((self.app_dir / "gnome-extension" / UUID / "extension.js").is_file())
        self.assertIn(["systemctl", "--user", "start", "kiply.service"], self.sh.calls())
        extension.write_text(saved)
        (self.src / "kiply" / "cli.py").write_text("raise SystemExit('broken build')\n")  # the smoke test fails
        self.sh.reset_log()
        proc = self.install()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("does not run", proc.stderr)
        self.assertIn(["systemctl", "--user", "start", "kiply.service"], self.sh.calls())

    def test_unsafe_path_characters_are_refused_before_any_change(self):
        proc = self.install(env=self.env(KIPLY_CONFIG_DIR=str(self.sh.root / "has space")))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("characters this installer does not accept", proc.stderr)
        self.assertEqual(self.mutating_calls(), [])
        self.assertEqual(list(self.home.rglob("*")), [])

    def test_non_interactive_without_yes_refuses(self):
        proc = self.script("install.sh", "--no-open")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--yes", proc.stderr)
        self.assertEqual(list(self.home.rglob("*")), [])

    def test_answering_no_at_the_prompt_changes_nothing(self):
        master, slave = pty.openpty()
        try:
            os.write(master, b"n\n")
            proc = subprocess.run([BASH, str(self.src / "install.sh"), "--no-open"], env=self.env(), stdin=slave,
                                  capture_output=True, text=True, timeout=120, cwd=str(self.sh.root), check=False)
        finally:
            os.close(master)
            os.close(slave)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("aborted", proc.stderr)
        self.assertEqual(list(self.home.rglob("*")), [])

    def test_unknown_option_and_help(self):
        bad = self.script("install.sh", "--frobnicate")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("Usage:", bad.stderr)
        helped = self.ok(self.script("install.sh", "--help"))
        for flag in ("--dry-run", "--no-gnome-extension", "--prefix", "--yes"):
            self.assertIn(flag, helped.stdout)

    def test_systemd_user_manager_unreachable_stops_a_real_install(self):
        self.sh.set_state("fail-systemctl")  # exit 1 for everything: "Failed to connect to bus"
        proc = self.install()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("systemd user manager", proc.stderr)
        self.assertEqual(list(self.home.rglob("*")), [])


# --------------------------------------------------------------------------- uninstall


class UninstallTest(InstallCase):
    def seed_neighbours(self) -> None:
        """Other people's files next to ours: they must be left exactly as they were."""
        for rel, text in ((".config/systemd/user/other.service", "[Unit]\n"),
                          (".local/share/gnome-shell/extensions/other@x/metadata.json", "{}\n"),
                          (".config/environment.d/10-foo.conf", "FOO=1\n"),
                          (".local/share/applications/other.desktop", "[Desktop Entry]\n"),
                          (".local/bin/other-tool", "#!/bin/sh\n")):
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.sh.set_gsettings("enabled-extensions", "['other@x']")

    def test_install_then_uninstall_restores_the_tree(self):
        self.seed_neighbours()
        tokens = self.seed_user_files(config={"push": {"round_minutes": 30}, "ui": {"theme": "dark"}})
        before = tree_snapshot(self.home)
        installed = self.ok(self.install())
        self.assertNotEqual(tree_snapshot(self.home), before)
        self.sh.reset_log()
        proc = self.ok(self.uninstall())
        self.assertEqual(tree_snapshot(self.home), before)  # config, tokens, data and neighbours byte for byte
        self.assertEqual(self.sh.get_gsettings("enabled-extensions"), "['other@x']")
        self.assertIn("Kiply is uninstalled", proc.stdout)
        calls = self.sh.calls()
        self.assertIn(["systemctl", "--user", "disable", "--now", "kiply.service"], calls)
        self.assertIn(["systemctl", "--user", "daemon-reload"], calls)
        for value in tokens.values():
            self.assertNotIn(value, installed.stdout + installed.stderr + proc.stdout + proc.stderr)

    def test_uninstall_removes_the_pairing_config_even_when_config_did_not_exist(self):
        self.ok(self.install())
        self.assertTrue((self.cfg_dir / "config.json").exists())
        self.ok(self.uninstall())
        self.assertFalse((self.cfg_dir / "config.json").exists())  # it only held the installer's key
        for path in (self.launcher, self.unit, self.desktop, self.gnome_dir, self.app_dir):
            self.assertFalse(path.exists(), str(path))

    def test_uninstall_disables_a_loaded_extension(self):
        self.sh.set_state("ext-known", "ACTIVE\n")
        self.ok(self.install())
        self.sh.reset_log()
        proc = self.ok(self.uninstall())
        self.assertIn(["gnome-extensions", "disable", UUID], self.sh.calls())
        self.assertIn("Log out and back in", proc.stdout)
        self.assertNotIn(UUID, self.sh.get_gsettings("enabled-extensions"))

    def test_purge_data_needs_a_typed_confirmation_and_then_removes_config_and_data(self):
        tokens = self.seed_user_files(config={"ui": {"theme": "dark"}})
        self.ok(self.install())
        refused = self.uninstall("--purge-data")  # stdin is not a terminal and no --yes
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("confirmation", refused.stderr)
        master, slave = pty.openpty()
        try:
            os.write(master, b"yes\n")  # "yes" is not the word that was asked for
            wrong = subprocess.run([BASH, str(self.src / "uninstall.sh"), "--purge-data"], env=self.env(), stdin=slave,
                                   capture_output=True, text=True, timeout=120, cwd=str(self.sh.root), check=False)
        finally:
            os.close(master)
            os.close(slave)
        self.assertNotEqual(wrong.returncode, 0)
        self.assertTrue(self.launcher.exists() and (self.cfg_dir / "ingest-token").exists())
        proc = self.ok(self.uninstall("--purge-data", "--yes"))
        self.assertFalse(self.cfg_dir.exists() or self.data_dir.exists())
        for value in tokens.values():
            self.assertNotIn(value, proc.stdout + proc.stderr + refused.stdout + refused.stderr + wrong.stdout + wrong.stderr)

    def test_custom_location_purge_only_deletes_files_kiply_created(self):
        custom = self.sh.root / "my-docs"
        custom.mkdir()
        (custom / "precious.txt").write_text("keep me")
        env = self.env(KIPLY_CONFIG_DIR=str(custom))
        (custom / "ingest-token").write_text("t" * 64)
        self.ok(self.install(env=env))
        self.ok(self.uninstall("--purge-data", "--yes", env=env))
        self.assertEqual(sorted(p.name for p in custom.iterdir()), ["precious.txt"])

    def test_uninstall_from_the_installed_copy_removes_the_copy_itself(self):
        self.ok(self.install())
        proc = self.ok(self.script("uninstall.sh", src=self.app_dir))
        self.assertFalse(self.app_dir.exists())
        self.assertFalse(self.launcher.exists())
        self.assertIn("Kiply is uninstalled", proc.stdout)

    def test_the_installed_uninstaller_uses_the_prefix_it_was_installed_under(self):
        prefix = self.sh.root / "opt-k"
        self.ok(self.install("--prefix", str(prefix)))
        app, launcher = prefix / "share" / "kiply-app", prefix / "bin" / "kiply"
        self.assertTrue(app.is_dir() and launcher.is_file())
        proc = self.ok(self.script("uninstall.sh", src=app))  # no --prefix: the installed copy knows its own
        self.assertNotIn("No install manifest", proc.stdout)
        for path in (app, launcher, self.unit, self.desktop, self.gnome_dir):
            self.assertFalse(path.exists(), str(path))
        self.assertIn("Kiply is uninstalled", proc.stdout)

    def test_the_checkout_uninstaller_without_the_installations_prefix_names_it_and_changes_nothing(self):
        prefix = self.sh.root / "opt-k"
        self.ok(self.install("--prefix", str(prefix)))
        before = tree_snapshot(self.home)
        self.sh.reset_log()
        proc = self.uninstall()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"--prefix {prefix}", proc.stderr)
        self.assertNotIn("Kiply is uninstalled", proc.stdout)
        self.assertEqual(tree_snapshot(self.home), before)
        self.assertEqual(self.mutating_calls(), [])
        self.assertTrue((prefix / "bin" / "kiply").is_file())
        self.ok(self.uninstall("--prefix", str(prefix)))
        self.assertFalse((prefix / "bin" / "kiply").exists() or (prefix / "share" / "kiply-app").exists())

    def test_the_port_the_installer_wrote_is_taken_back_but_a_port_the_user_set_is_kept(self):
        self.ok(self.install())  # env() exports KIPLY_PORT: the installer writes server.port
        self.assertIn(f"server_port={self.port}\n", (self.app_dir / "install.manifest").read_text())
        path = self.cfg_dir / "config.json"
        raw = json.loads(path.read_text())
        raw["server"]["port"] = self.port + 1  # changed by the user since: theirs now
        path.write_text(json.dumps(raw))
        self.ok(self.uninstall())
        self.assertEqual(json.loads(path.read_text()), {"server": {"port": self.port + 1}})
        # a port that was already in config.json before the install is the user's too
        self.ok(self.install(env=self.env(KIPLY_PORT=str(self.port + 1))))
        self.assertNotIn("server_port=", (self.app_dir / "install.manifest").read_text())
        self.ok(self.uninstall())
        self.assertEqual(json.loads(path.read_text()), {"server": {"port": self.port + 1}})

    def test_uninstall_with_nothing_installed_is_harmless(self):
        proc = self.ok(self.uninstall())
        self.assertIn("No install manifest", proc.stdout)
        self.assertEqual(list(self.home.rglob("*")), [])

    def test_a_tampered_manifest_cannot_make_uninstall_delete_other_paths(self):
        self.ok(self.install())
        victim = self.sh.root / "victim"
        victim.mkdir()
        (victim / "important").write_text("x")
        manifest = self.app_dir / "install.manifest"
        manifest.write_text(manifest.read_text() + f"app_dir={victim}\nlauncher={victim}/important\n"
                            f"gnome_dir={victim}\nunit_file={victim}/important\n")
        self.ok(self.uninstall())
        self.assertTrue((victim / "important").exists())


class PurgeHelperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="kiply-purge_")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(os.path.realpath(self.tmp.name)) / "home"
        self.home.mkdir()
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}

    def purge(self, kind: str, path: Path) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", "-B", str(ROOT / "packaging" / "kiplyinstall.py"), "purge", "--kind", kind,
                               str(path)], env=self.env, capture_output=True, text=True, check=False)

    def test_refuses_home_its_parents_relative_paths_and_symlinks(self):
        link = self.home / "link"
        link.symlink_to(self.home / "..")
        for target in (self.home, self.home.parent, Path("/"), Path("relative/dir"), link):
            proc = self.purge("config", target)
            self.assertNotEqual(proc.returncode, 0, str(target))
        self.assertTrue(self.home.is_dir())

    def test_default_named_directory_is_removed_whole(self):
        target = self.home / ".config" / "kiply"
        (target / "sub").mkdir(parents=True)
        (target / "sub" / "anything").write_text("x")
        self.assertEqual(self.purge("config", target).stdout.strip(), "removed")
        self.assertFalse(target.exists())

    def test_other_names_only_lose_known_files(self):
        target = self.home / "elsewhere"
        target.mkdir()
        for name in ("kiply.db", "kiply.db-wal", "kiply.db-shm", "mine.txt"):
            (target / name).write_text("x")
        self.assertEqual(self.purge("data", target).stdout.strip(), "kept-unknown-files")
        self.assertEqual([p.name for p in target.iterdir()], ["mine.txt"])

    def test_a_custom_data_directory_loses_its_screenshots_and_nothing_else(self):
        target = self.home / "elsewhere"
        day = target / "screenshots" / "2026-12-10"
        day.mkdir(parents=True)
        sid = "0123456789abcdef01234567"
        for name in ("kiply.db", f"screenshots/2026-12-10/{sid}.jpg", f"screenshots/2026-12-10/{sid}.thumb.jpg",
                     f"screenshots/2026-12-10/{sid}.jpg.part"):
            (target / name).write_text("x")
        self.assertEqual(self.purge("data", target).stdout.strip(), "removed")
        self.assertFalse(target.exists())

        target.mkdir()
        mine = target / "screenshots" / "holidays"
        mine.mkdir(parents=True)
        (mine / "beach.jpg").write_text("x")
        day.mkdir()
        (day / f"{sid}.jpg").write_text("x")
        (day / "notes.txt").write_text("x")
        outside = self.home / "outside"
        outside.mkdir()
        (outside / f"{sid}.jpg").write_text("x")
        (target / "screenshots" / "2026-12-11").symlink_to(outside)
        self.assertEqual(self.purge("data", target).stdout.strip(), "kept-unknown-files")
        left = sorted(str(p.relative_to(target)) for p in target.rglob("*"))
        self.assertEqual(left, ["screenshots", "screenshots/2026-12-10", "screenshots/2026-12-10/notes.txt",
                                "screenshots/2026-12-11", "screenshots/holidays", "screenshots/holidays/beach.jpg"])
        self.assertTrue((outside / f"{sid}.jpg").exists())

    def test_the_pairing_page_of_kiply_open_is_one_of_the_known_files(self):
        """`kiply open` writes kiply-pairing.html into the config directory when there is no private
        runtime directory: a custom config directory must not be left behind because of it."""
        from kiply import cli  # noqa: PLC0415

        target = self.home / "elsewhere"
        target.mkdir()
        for name in ("config.json", "open-nonce", cli.PAIRING_PAGE):
            (target / name).write_text("x")
        self.assertEqual(self.purge("config", target).stdout.strip(), "removed")
        self.assertFalse(target.exists())

    def test_missing_directory_is_fine(self):
        self.assertEqual(self.purge("data", self.home / "nope" / "kiply").stdout.strip(), "absent")

    def test_a_custom_directory_called_kiply_only_loses_known_files(self):
        # only the default XDG location is Kiply's own; a KIPLY_*_DIR that happens to be named kiply is the user's
        for kind, known in (("config", "config.json"), ("data", "kiply.db")):
            target = self.home / "Documents" / kind / "kiply"
            target.mkdir(parents=True)
            (target / known).write_text("x")
            (target / "thesis.odt").write_text("mine")
            self.assertEqual(self.purge(kind, target).stdout.strip(), "kept-unknown-files", kind)
            self.assertEqual([p.name for p in target.iterdir()], ["thesis.odt"])
        # the data directory's default is not the config directory's: a data purge of ~/.config/kiply keeps the rest
        config_default = self.home / ".config" / "kiply"
        config_default.mkdir(parents=True)
        (config_default / "mine.txt").write_text("x")
        self.assertEqual(self.purge("data", config_default).stdout.strip(), "kept-unknown-files")

    def test_the_default_location_follows_the_xdg_variables(self):
        xdg = self.home / "xdg-config"
        target = xdg / "kiply"
        (target / "sub").mkdir(parents=True)
        (target / "sub" / "anything").write_text("x")
        self.env["XDG_CONFIG_HOME"] = str(xdg)
        other_default = self.home / ".config" / "kiply"
        other_default.mkdir(parents=True)
        (other_default / "mine.txt").write_text("x")
        self.assertEqual(self.purge("config", other_default).stdout.strip(), "kept-unknown-files")
        self.assertEqual(self.purge("config", target).stdout.strip(), "removed")
        self.assertFalse(target.exists())

    def test_the_mcp_token_is_one_of_the_known_files(self):
        target = self.home / "elsewhere"
        target.mkdir()
        for name in ("config.json", "ingest-token", "ui-token", "mcp-token", ".config.json.0a1b2c3d.tmp"):
            (target / name).write_text("x")
        self.assertEqual(self.purge("config", target).stdout.strip(), "removed")
        self.assertFalse(target.exists())


# --------------------------------------------------------------------------- the real tree


class RealTreeTest(InstallCase):
    """The scripts against the real repository (not the snapshot): catches a missing required file."""

    def test_dry_run_on_the_real_tree(self):
        proc = self.ok(self.script("install.sh", "--dry-run", "--yes", src=ROOT))
        self.assertIn("Dry run finished", proc.stdout)
        self.assertEqual(list(self.home.rglob("*")), [])

    def test_install_and_uninstall_the_real_tree(self):
        self.ok(self.install(src=ROOT))
        self.assertTrue((self.app_dir / "kiply" / "cli.py").is_file())
        self.assertTrue((self.app_dir / "chrome-extension" / "manifest.json").is_file())
        for name in ("metadata.json", "extension.js", "sender.js"):
            self.assertTrue((self.gnome_dir / name).is_file(), name)
        out = subprocess.run([str(self.launcher), "version"], env=self.sh.env(), capture_output=True, text=True, check=True)
        self.assertTrue(out.stdout.startswith("kiply "))
        self.assertEqual([p for p in (self.app_dir / "chrome-extension").rglob("*") if p.name in ("test", "tools")], [])
        self.ok(self.uninstall())
        self.assertFalse(self.app_dir.exists())


if __name__ == "__main__":
    unittest.main()
