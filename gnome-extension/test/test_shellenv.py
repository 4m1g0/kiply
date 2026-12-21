"""The environment the throw-away GNOME Shell (and the processes it starts) gets: no GNOME Shell needed.

The "Open Kiply" menu item runs whatever `kiply` the shell finds in its PATH. The harness puts a
stand-in first and its "missing launcher" scenario renames the stand-in away, so NOTHING ELSE in the
shell's PATH may be called `kiply`: a real installation there (~/.local/bin/kiply) would run
`kiply open` against the user's real daemon and open a browser window on the throw-away compositor.

    python3 -I -W error::ResourceWarning -m unittest discover -s gnome-extension/test -p 'test_*.py' -v

The "caller's launcher" in these tests is a script in a temp directory that only writes a marker file; the
real launcher is never reached, with or without the fix.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # python -I does not add the script directory
ROOT = os.path.dirname(os.path.dirname(HERE))

try:
    import shellenv
except ImportError:  # PyGObject is not installed: the harness cannot run here either
    shellenv = None


def make_launcher(directory, marker):
    """An executable `kiply` in `directory` that records that it ran (stands for a real installation)."""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "kiply")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"#!/bin/sh\n: > '{marker}'\n")
    os.chmod(path, 0o755)
    return path


@unittest.skipIf(shellenv is None, "PyGObject is required by shellenv")
class SandboxEnvironment(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kiply-gext-envtest-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.marker = os.path.join(self.tmp, "real-launcher-ran")
        self.caller_bin = os.path.join(self.tmp, "caller-bin")
        make_launcher(self.caller_bin, self.marker)
        # The caller's PATH: a directory with a "real" launcher FIRST, then whatever this session has.
        caller_path = self.caller_bin + os.pathsep + os.environ.get("PATH", "")
        patcher = mock.patch.dict(os.environ, {"PATH": caller_path})
        patcher.start()
        self.addCleanup(patcher.stop)

    def sandbox(self, **kw):
        sb = shellenv.Sandbox(**kw)
        self.addCleanup(shutil.rmtree, sb.root, True)
        return sb

    def test_the_callers_path_does_not_reach_the_shell(self):
        sb = self.sandbox()
        entries = sb.env()["PATH"].split(os.pathsep)
        self.assertNotIn(self.caller_bin, entries)
        self.assertEqual(entries[0], sb.fake_bin, "the stand-in directory comes first")
        self.assertEqual(entries[1:], shellenv.SYSTEM_PATH.split(os.pathsep), "followed by the fixed system directories only")

    def test_the_stand_in_is_the_only_launcher_on_the_path(self):
        sb = self.sandbox()
        self.assertEqual(shutil.which("kiply", path=sb.env()["PATH"]), sb.fake_kiply)

    def test_a_missing_stand_in_means_no_launcher_at_all(self):
        """The 'missing launcher' scenario renames the stand-in: the spawn must fail, not find another one."""
        sb = self.sandbox()
        os.rename(sb.fake_kiply, sb.fake_kiply + ".off")
        self.assertIsNone(shutil.which("kiply", path=sb.env()["PATH"]))
        with self.assertRaises(FileNotFoundError):
            subprocess.run(["kiply", "open"], env=sb.env(), capture_output=True, timeout=10, check=False)
        self.assertFalse(os.path.exists(self.marker), "the caller's launcher was run from the sandbox")

    def test_the_stand_in_records_its_arguments_and_nothing_else_runs(self):
        sb = self.sandbox()
        subprocess.run(["kiply", "open"], env=sb.env(), capture_output=True, timeout=10, check=True)
        self.assertEqual(sb.open_calls(), ["open"])
        self.assertFalse(os.path.exists(self.marker))

    def test_a_launcher_in_the_system_directories_is_refused(self):
        """A machine that has `kiply` in /usr/bin or /bin could not be told apart from the stand-in's
        absence: refuse to start rather than run a real launcher."""
        system_bin = os.path.join(self.tmp, "system-bin")
        make_launcher(system_bin, os.path.join(self.tmp, "system-launcher-ran"))
        with mock.patch.object(shellenv, "SYSTEM_PATH", system_bin), \
                mock.patch.object(shellenv.tempfile, "mkdtemp") as mkdtemp:
            with self.assertRaises(shellenv.HarnessError) as ctx:
                shellenv.Sandbox()
        self.assertIn("kiply", str(ctx.exception))
        mkdtemp.assert_not_called()  # refused before anything was created: no temp tree to leak

    def test_the_children_do_not_need_the_callers_path(self):
        """The tools are looked up in the caller's PATH once and started by absolute path."""
        for name in ("gnome-shell", "dbus-daemon"):
            found = shutil.which(name)
            if found:
                self.assertEqual(shellenv.tool(name), found)
        self.assertEqual(shellenv.tool("no-such-tool-for-kiply"), "no-such-tool-for-kiply")


@unittest.skipIf(shellenv is None, "PyGObject is required by shellenv")
class DaemonPortPin(unittest.TestCase):
    """`kiply` reads server.port from <config dir>/config.json (default 8731 = the user's real daemon)."""

    def setUp(self):
        self.sb = shellenv.Sandbox()
        self.addCleanup(shutil.rmtree, self.sb.root, True)

    def port_seen_by_the_product(self, sb):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from kiply import config; "
                "print(config.load()['server']['port'])")
        env = {"PATH": "/usr/bin:/bin", "HOME": sb.home, "KIPLY_CONFIG_DIR": sb.cfg, "LANG": "C.UTF-8"}
        proc = subprocess.run([sys.executable, "-I", "-c", code, ROOT], env=env, capture_output=True, text=True,
                              timeout=30, check=False, cwd=sb.root)
        self.assertEqual(proc.returncode, 0, proc.stderr[-300:])
        return int(proc.stdout.strip())

    def test_a_fresh_sandbox_never_points_at_the_default_port(self):
        port = self.port_seen_by_the_product(self.sb)
        self.assertNotEqual(port, 8731)
        self.assertTrue(1 <= port <= 65535)

    def test_the_port_can_be_pinned_to_the_mock_daemon(self):
        self.sb.pin_daemon_port(45123)
        self.assertEqual(self.port_seen_by_the_product(self.sb), 45123)
        path = os.path.join(self.sb.cfg, "config.json")
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"server": {"port": 45123}})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_the_default_config_dir_is_pinned_too(self):
        sb = shellenv.Sandbox(default_config=True)
        self.addCleanup(shutil.rmtree, sb.root, True)
        self.assertEqual(sb.cfg, os.path.join(sb.home, ".config", "kiply"))
        self.assertNotEqual(self.port_seen_by_the_product(sb), 8731)

    def test_an_invalid_port_is_refused(self):
        for bad in (0, 65536, -1, True, "8731", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.sb.pin_daemon_port(bad)


if __name__ == "__main__":
    unittest.main()
