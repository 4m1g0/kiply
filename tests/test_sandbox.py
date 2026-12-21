"""packaging/verify-sandbox.sh and packaging/sandbox_probe.py.

The probe is run directly against temp directories (never inside a real sandbox). verify-sandbox.sh is run in
a clean environment whose PATH holds a LOGGING shim for systemd-run, so no test ever starts a unit in the
user's systemd manager: the tests only check the command the script builds and how it reacts to the result.
"""

import os
import re
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from shimenv import ROOT, ShimEnv  # noqa: E402

BASH = shutil.which("bash") or "/bin/bash"
VERIFY = ROOT / "packaging" / "verify-sandbox.sh"
PROBE = ROOT / "packaging" / "sandbox_probe.py"
HELPER = ROOT / "packaging" / "kiplyinstall.py"
TEMPLATE = ROOT / "systemd" / "kiply.service.in"
SANDBOX_KEYS = ("UMask", "NoNewPrivileges", "PrivateTmp", "ProtectSystem", "ReadWritePaths",
                "RestrictAddressFamilies", "LockPersonality", "RestrictNamespaces")
# [Service] keys of the template that are not part of the sandbox
NOT_SANDBOX = {"Type", "ExecStartPre", "ExecStart", "Restart", "RestartSec", "TimeoutStopSec", "SyslogIdentifier",
               "Environment"}


def service_section(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    in_service = False
    for line in text.splitlines():
        if line.startswith("["):
            in_service = line.strip() == "[Service]"
        elif in_service and "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            out.setdefault(key, value)
    return out


class Env(unittest.TestCase):
    def setUp(self) -> None:
        self.sh = ShimEnv(shims=("systemd-run", "pactl", "git", "notify-send"))
        self.addCleanup(self.sh.close)
        self.addCleanup(self._unlock)
        self.cfg = self.sh.home / ".config" / "kiply"
        self.data = self.sh.home / ".local" / "share" / "kiply"

    def _unlock(self) -> None:  # a read-only directory cannot be removed by the temp-dir cleanup
        for path in (self.sh.home, self.cfg, self.data):
            if path.exists():
                path.chmod(0o700)

    def run_cmd(self, argv, env=None, **kw) -> subprocess.CompletedProcess:
        return subprocess.run([str(a) for a in argv], env=env or self.sh.env(), capture_output=True, text=True,
                              check=False, timeout=30, **kw)


class ProbeTest(Env):
    def probe(self, umask: str = "077", home_mode: int = 0o500, extra_path: Path | None = None):
        self.cfg.mkdir(parents=True)
        self.data.mkdir(parents=True)
        self.sh.home.chmod(home_mode)
        env = self.sh.env()
        if extra_path:
            env["PATH"] = f"{extra_path}:{env['PATH']}"
        return self.run_cmd([BASH, "-c", f'umask {umask}; exec "$0" -I "$@"', sys.executable, PROBE,
                             "--config-dir", self.cfg, "--data-dir", self.data], env=env)

    @staticmethod
    def lines(proc) -> dict[str, str]:
        out = {}
        for line in proc.stdout.splitlines():
            m = re.match(r"(ok|FAIL|warn|skip)\s+(\w+):", line)
            if m:
                out[m.group(2)] = m.group(1)
        return out

    @unittest.skipIf(os.geteuid() == 0, "root can write into a read-only directory")
    def test_a_read_only_home_and_private_dirs_pass(self):
        proc = self.probe()
        states = self.lines(proc)
        for ident in ("config_dir_writable", "data_dir_writable", "home_is_read_only", "home_is_readable", "umask",
                      "loopback_tcp"):
            self.assertEqual(states.get(ident), "ok", proc.stdout)
        # no_new_privs and other_families_refused depend on whether the test runner is itself sandboxed
        self.assertIn(states["no_new_privs"], ("ok", "FAIL"))
        self.assertEqual(proc.returncode, 0 if "FAIL" not in states.values() else 1, proc.stdout)
        self.assertEqual(proc.stdout.splitlines()[-1].split(" ")[1], "PASS" if proc.returncode == 0 else "FAIL")
        leftovers = [p.name for d in (self.sh.home, self.cfg, self.data) for p in d.iterdir()
                     if p.name.startswith(".sandbox-probe")]
        self.assertEqual(leftovers, [])

    def test_a_writable_home_is_a_failure_and_the_file_is_removed(self):
        proc = self.probe(home_mode=0o700)
        self.assertEqual(self.lines(proc)["home_is_read_only"], "FAIL", proc.stdout)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("home_is_read_only", proc.stdout.splitlines()[-1])
        self.assertEqual([p.name for p in self.sh.home.iterdir() if p.name.startswith(".sandbox-probe")], [])

    def test_a_wrong_umask_is_a_failure(self):
        proc = self.probe(umask="022", home_mode=0o500)
        self.assertEqual(self.lines(proc)["umask"], "FAIL", proc.stdout)
        self.assertEqual(proc.returncode, 1)

    @unittest.skipIf(os.geteuid() == 0, "root can write into a read-only directory")
    def test_a_private_dir_that_is_not_writable_is_a_failure(self):
        self.cfg.mkdir(parents=True)
        self.cfg.chmod(0o500)
        self.data.mkdir(parents=True)
        self.sh.home.chmod(0o500)
        proc = self.run_cmd([sys.executable, "-I", PROBE, "--config-dir", self.cfg, "--data-dir", self.data])
        states = self.lines(proc)
        self.assertEqual(states["config_dir_writable"], "FAIL", proc.stdout)
        self.assertEqual(states["data_dir_writable"], "ok", proc.stdout)
        self.assertEqual(proc.returncode, 1)

    @unittest.skipIf(os.geteuid() == 0, "root can write into a read-only directory")
    def test_relaxed_paths_are_probed_and_reported_without_deciding_the_verdict(self):
        """INS-4: the ReadWritePaths entries beyond the two private directories (today only the VS Code settings
        directory) used to be probed by nobody."""
        writable = self.sh.home / "Code" / "User"
        writable.mkdir(parents=True)
        locked = self.sh.home / "extra" / "grant"
        locked.mkdir(parents=True)
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        self.cfg.mkdir(parents=True)
        self.data.mkdir(parents=True)
        self.sh.home.chmod(0o500)
        proc = self.run_cmd([sys.executable, "-I", PROBE, "--config-dir", self.cfg, "--data-dir", self.data,
                             "--relaxed", writable, "--relaxed", locked])
        states = self.lines(proc)
        self.assertEqual(states["relaxed_path_1"], "ok", proc.stdout)
        self.assertIn("documented relaxation", proc.stdout)
        self.assertIn("Code/User is writable as granted", proc.stdout)
        self.assertNotIn("Chrome", proc.stdout)  # the Chrome extension directory is never granted
        self.assertEqual(states["relaxed_path_2"], "warn", proc.stdout)  # granted but not writable: the feature fails
        self.assertIn("cannot be written", proc.stdout)
        self.assertNotIn(str(self.sh.root), proc.stdout, "only the last two path components are printed")
        self.assertNotIn("relaxed_path", proc.stdout.splitlines()[-1])
        self.assertEqual([p.name for p in writable.iterdir()], [], "the probe file is removed again")

    def test_no_relaxed_paths_no_relaxed_rows(self):
        proc = self.probe(home_mode=0o700)
        self.assertNotIn("relaxed_path", proc.stdout)

    def test_a_missing_private_dir_is_a_failure_not_a_crash(self):
        self.data.mkdir(parents=True)
        proc = self.run_cmd([sys.executable, "-I", PROBE, "--config-dir", self.cfg, "--data-dir", self.data])
        self.assertEqual(self.lines(proc)["config_dir_writable"], "FAIL", proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)

    def test_optional_tools_only_warn_and_nothing_sensitive_is_printed(self):
        fake = self.sh.root / "fakebin"
        fake.mkdir()
        pactl = fake / "pactl"
        pactl.write_text('#!/bin/sh\necho \'[{"title": "SECRET-MEETING-TITLE", "url": "https://secret.example/x"}]\'\n')
        pactl.chmod(0o755)
        notify = fake / "notify-send"
        notify.write_text("#!/bin/sh\nexit 1\n")
        notify.chmod(0o755)
        proc = self.probe(home_mode=0o700, extra_path=fake)
        states = self.lines(proc)
        self.assertEqual(states["pactl"], "ok")
        self.assertIn("1 microphone streams listed", proc.stdout)
        self.assertEqual(states["notify_send"], "warn")  # an optional tool failing does not fail the probe
        self.assertNotIn("notify_send", proc.stdout.splitlines()[-1])
        self.assertNotIn("SECRET", proc.stdout + proc.stderr)
        self.assertNotIn("secret.example", proc.stdout + proc.stderr)

    def test_missing_optional_tools_are_skipped(self):
        for tool in ("pactl", "git", "notify-send"):
            (self.sh.bin / tool).unlink()
        proc = self.probe(home_mode=0o700)
        states = self.lines(proc)
        self.assertEqual({states["pactl"], states["git"], states["notify_send"]}, {"skip"})


class VerifyScriptTest(Env):
    def setUp(self) -> None:
        super().setUp()
        self.cfg.mkdir(parents=True)
        self.data.mkdir(parents=True)
        self.unit = self.sh.root / "kiply.service"
        proc = self.run_cmd([sys.executable, "-I", HELPER, "render-unit", "--template", TEMPLATE, "--out", self.unit,
                             "--launcher", self.sh.home / ".local/bin/kiply", "--mkdir", "/usr/bin/mkdir",
                             "--config-dir", self.cfg, "--data-dir", self.data,
                             "--vscode-dir", self.sh.home / ".config/Code/User"])
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def verify(self, *args, runtime: bool = True, unit: Path | None = None):
        env = self.sh.env(**({"XDG_RUNTIME_DIR": str(self.sh.root / "run")} if runtime else {}))
        return self.run_cmd([BASH, VERIFY, "--unit", unit or self.unit, *args], env=env)

    def systemd_run_calls(self) -> list[list[str]]:
        return self.sh.calls_of("systemd-run")

    @staticmethod
    def props(call: list[str]) -> dict[str, str]:
        out = {}
        for i, arg in enumerate(call):
            if arg == "-p":
                key, _, value = call[i + 1].partition("=")
                out[key] = value
        return out

    def test_without_run_it_prints_the_command_and_executes_nothing(self):
        proc = self.verify()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("nothing was run", proc.stdout)
        self.assertIn("systemd-run --user", proc.stdout)
        self.assertEqual(self.sh.calls(), [])

    def test_run_passes_exactly_the_sandbox_directives_of_the_unit(self):
        proc = self.verify("--run")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        calls = self.systemd_run_calls()
        self.assertEqual(len(calls), 1, self.sh.calls())
        call = calls[0]
        for flag in ("--user", "--wait", "--collect", "--pipe"):
            self.assertIn(flag, call)
        self.assertTrue(any(a.startswith("kiply-sandbox-probe-") for a in call))
        unit = service_section(self.unit.read_text())
        self.assertEqual(self.props(call), {key: unit[key] for key in SANDBOX_KEYS})
        tail = call[call.index("--") + 1:]
        self.assertEqual(tail[1:], ["-I", str(PROBE), "--config-dir", str(self.cfg), "--data-dir", str(self.data)])
        self.assertTrue(os.path.basename(tail[0]).startswith("python3"))
        self.assertNotIn("kiply.service", " ".join(call))  # the real service is never named
        self.assertEqual([c for c in self.sh.calls() if c[0] != "systemd-run"], [])

    def test_relaxed_grants_that_exist_are_handed_to_the_probe(self):
        """Optional ReadWritePaths entries (the leading "-") are skipped by systemd when the directory is missing;
        the script mirrors that and passes the others to the probe, in the order of the unit."""
        vscode = self.sh.home / ".config" / "Code" / "User"
        extra = self.sh.home / "extra-grant"  # the unit has ONE optional entry today; a second one proves the mechanism
        vscode.mkdir(parents=True)
        extra.mkdir()
        text = re.sub(r"^(ReadWritePaths=.*)$", lambda m: f"{m.group(1)} -{extra}", self.unit.read_text(), flags=re.M)
        unit = self.sh.root / "two-optional.service"
        unit.write_text(text)
        proc = self.verify("--run", unit=unit)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        tail = self.systemd_run_calls()[0]
        tail = tail[tail.index("--") + 1:]
        self.assertEqual(tail[1:], ["-I", str(PROBE), "--config-dir", str(self.cfg), "--data-dir", str(self.data),
                                    "--relaxed", str(vscode), "--relaxed", str(extra)])
        extra.rmdir()  # one of them is gone again: it is not passed
        self.sh.reset_log()
        self.assertEqual(self.verify("--run", unit=unit).returncode, 0)
        tail = self.systemd_run_calls()[0]
        self.assertEqual(tail[tail.index("--relaxed"):], ["--relaxed", str(vscode)])

    @unittest.skipIf(os.geteuid() == 0, "root can write into a read-only directory")
    def test_the_daemon_needs_no_grant_on_the_chrome_extension_directory(self):
        """The directory holds code Chrome runs, so the unit must not let the daemon write there (INS-4). That is
        only safe while the daemon really never needs to: ``write_extension_file`` must work with an extension
        directory nobody can write, and the Chrome extension reads ``pairing.json`` through a link made by install.sh."""
        chrome = self.sh.home / "chrome-ext"
        chrome.mkdir()
        chrome.chmod(0o500)
        self.addCleanup(chrome.chmod, 0o700)
        self.assertNotIn(str(chrome), self.unit.read_text())
        self.assertNotIn("chrome", service_section(self.unit.read_text())["ReadWritePaths"])
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from kiply import config; "
                "config.ensure_dirs(); config.write_extension_file(8731, {'integrations': {'chrome_extension_dir': sys.argv[2]}})")
        env = self.sh.env(KIPLY_CONFIG_DIR=str(self.cfg), KIPLY_DATA_DIR=str(self.data))
        proc = self.run_cmd([sys.executable, "-I", "-c", code, ROOT, chrome], env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertTrue((self.cfg / "extension.json").is_file())
        self.assertEqual(list(chrome.iterdir()), [])

    def test_the_home_specifier_is_expanded(self):
        text = self.unit.read_text()
        text = re.sub(r"^ReadWritePaths=.*$", "ReadWritePaths=%h/.config/kiply %h/.local/share/kiply -%h/x",
                      text, flags=re.M)
        unit = self.sh.root / "specifier.service"
        unit.write_text(text)
        proc = self.verify("--run", unit=unit)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        call = self.systemd_run_calls()[0]
        self.assertEqual(self.props(call)["ReadWritePaths"], f"{self.cfg} {self.data} -{self.sh.home}/x")
        self.assertNotIn("%h", " ".join(call))
        self.assertIn(str(self.cfg), call)

    def test_a_failing_probe_is_exit_1_with_a_hint(self):
        self.sh.set_state("fail-systemd-run")
        proc = self.verify("--run")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("probe failed", proc.stderr)
        self.assertIn("documented reason", proc.stderr)

    def test_a_missing_directive_is_refused_before_anything_runs(self):
        for key in SANDBOX_KEYS:
            text = "\n".join(ln for ln in self.unit.read_text().splitlines() if not ln.startswith(f"{key}="))
            unit = self.sh.root / f"no-{key}.service"
            unit.write_text(text + "\n")
            proc = self.verify("--run", unit=unit)
            self.assertEqual(proc.returncode, 2, key)
            self.assertIn(key, proc.stderr)
        self.assertEqual(self.sh.calls(), [])

    def test_a_directive_in_the_wrong_section_does_not_count(self):
        text = self.unit.read_text().replace("NoNewPrivileges=yes", "")
        unit = self.sh.root / "wrong-section.service"
        unit.write_text(text + "\n[X-Other]\nNoNewPrivileges=yes\n")
        self.assertEqual(self.verify("--run", unit=unit).returncode, 2)
        self.assertEqual(self.sh.calls(), [])

    def test_optional_paths_cannot_stand_in_for_the_private_dirs(self):
        text = re.sub(r"^ReadWritePaths=.*$", "ReadWritePaths=-/a -/b", self.unit.read_text(), flags=re.M)
        unit = self.sh.root / "optional.service"
        unit.write_text(text)
        proc = self.verify("--run", unit=unit)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(self.sh.calls(), [])

    def test_refusals(self):
        self.assertEqual(self.verify("--run", runtime=False).returncode, 2)  # no desktop session
        self.assertEqual(self.verify("--bogus").returncode, 2)
        self.assertEqual(self.verify("--run", unit=self.sh.root / "absent.service").returncode, 2)
        shutil.rmtree(self.data)
        proc = self.verify("--run")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("does not exist", proc.stderr)
        self.assertEqual(self.sh.calls(), [])

    def test_missing_systemd_run_is_a_refusal(self):
        (self.sh.bin / "systemd-run").unlink()
        proc = self.verify("--run")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("systemd-run not found", proc.stderr)

    def test_the_default_unit_location_is_the_user_config_dir(self):
        target = self.sh.home / ".config" / "systemd" / "user"
        target.mkdir(parents=True)
        shutil.copy2(self.unit, target / "kiply.service")
        proc = self.run_cmd([BASH, VERIFY], env=self.sh.env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"ReadWritePaths={self.cfg} {self.data}", proc.stdout.replace("\\ ", " "))

    def test_every_hardening_directive_of_the_template_is_probed(self):
        template = service_section(TEMPLATE.read_text())
        sandbox = {key for key in template if key not in NOT_SANDBOX}
        self.assertEqual(sandbox, set(SANDBOX_KEYS), "a hardening directive was added to or removed from the unit: "
                         "update DIRECTIVES in packaging/verify-sandbox.sh and the probe")
        listed = re.search(r"readonly DIRECTIVES=\(([^)]*)\)", VERIFY.read_text())
        self.assertIsNotNone(listed)
        self.assertEqual(set(listed.group(1).split()), set(SANDBOX_KEYS))

    def test_the_directives_match_the_specification(self):
        unit = service_section(TEMPLATE.read_text())
        self.assertEqual({k: unit[k] for k in ("UMask", "NoNewPrivileges", "PrivateTmp", "ProtectSystem",
                                               "RestrictAddressFamilies", "LockPersonality", "RestrictNamespaces")},
                         {"UMask": "0077", "NoNewPrivileges": "yes", "PrivateTmp": "yes", "ProtectSystem": "strict",
                          "RestrictAddressFamilies": "AF_UNIX AF_INET AF_INET6", "LockPersonality": "yes",
                          "RestrictNamespaces": "yes"})


class HygieneTest(unittest.TestCase):
    def test_scripts_are_executable_and_parse(self):
        for path in (VERIFY, PROBE):
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR, path)
        proc = subprocess.run([BASH, "-n", str(VERIFY)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_strict_mode_and_no_dangerous_constructs(self):
        code = [ln for ln in VERIFY.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
        self.assertTrue(code[0].startswith("set -euo pipefail"))
        for number, line in enumerate(VERIFY.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for banned in ("eval ", "`", "sudo", "curl", "wget", "| sh", "| bash", "systemctl", "kill"):
                self.assertNotIn(banned, line, f"verify-sandbox.sh:{number}")

    def test_it_never_names_the_real_service_or_uses_the_manager_beyond_one_transient_unit(self):
        text = VERIFY.read_text()
        calls = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#") and "systemd-run" in ln]
        self.assertTrue(calls)
        self.assertEqual(len(re.findall(r"^cmd=\(systemd-run ", text, flags=re.M)), 1)

    def test_the_probe_is_standard_library_only(self):
        imports = set(re.findall(r"^(?:import|from) (\w+)", PROBE.read_text(), flags=re.M))
        self.assertLessEqual(imports, set(sys.stdlib_module_names) | {"__future__"})


@unittest.skipUnless(shutil.which("make"), "make is not installed")
class MakefileTest(unittest.TestCase):
    """Only ever ``make -n`` (print, never execute): a test must not run install.sh against a real HOME."""

    def make_n(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["make", "-n", "--no-print-directory", "-C", str(ROOT), *args], capture_output=True, text=True, check=False,
                              timeout=30)

    @staticmethod
    def targets() -> list[str]:
        text = (ROOT / "Makefile").read_text()
        return re.search(r"^\.PHONY:(.*)$", text, flags=re.M).group(1).split()

    def test_every_target_is_documented_and_resolves(self):
        listing = subprocess.run(["make", "--no-print-directory", "-C", str(ROOT), "help"], capture_output=True, text=True, check=False).stdout
        for target in self.targets():
            self.assertIn(f"make {target}", listing, target)
            self.assertEqual(self.make_n(target).returncode, 0, target)

    def test_targets_run_the_scripts_and_pass_arguments_through(self):
        out = self.make_n("install", "ARGS=--yes --prefix /x").stdout
        self.assertIn("./install.sh --yes --prefix /x", out)
        self.assertIn("./install.sh --dry-run", self.make_n("dry-run").stdout)
        self.assertIn("./uninstall.sh --purge-data", self.make_n("purge").stdout)
        self.assertIn("tests/run_all.sh", self.make_n("test").stdout)
        self.assertIn("-W error::ResourceWarning -m unittest discover -s tests", self.make_n("test-python").stdout)
        self.assertEqual(self.make_n("verify-sandbox").stdout.strip(), "packaging/verify-sandbox.sh")  # never --run

    def test_nothing_dangerous_in_the_makefile(self):
        text = "\n".join(ln for ln in (ROOT / "Makefile").read_text().splitlines() if not ln.startswith("#"))
        for banned in ("sudo", "curl", "wget", "rm -rf", "systemctl", "--run", "| sh", "| bash"):
            self.assertNotIn(banned, text)


if __name__ == "__main__":
    unittest.main()
