"""The end-to-end daemon harness (tests/e2e/daemon.py) must leave nothing running when a test ends.

Found by the verification run: under load, a ``pactl`` shim forked by the daemon just before the SIGKILL of the cleanup
outlived it, appended to ``shim.log`` after the temp tree had been removed and made the teardown of
``FirstRunTest.test_fresh_install_reports_what_is_left_to_do`` fail with "Directory not empty".
"""

from __future__ import annotations

import os
import signal
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e.daemon import Daemon  # noqa: E402

SLOW_PACTL = """#!/bin/sh
echo $$ > "${SLOW_PACTL_PID:?}"
exec sleep 300
"""


def _running(pid: int) -> bool:
    """True while the process exists and is not a zombie (a killed orphan is a zombie until init reaps it)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


class DaemonCleanupTest(unittest.TestCase):
    def test_stopping_the_daemon_also_ends_the_tools_it_spawned(self):
        d = Daemon(self, bare=True)
        marker = d.root / "slow-pactl.pid"
        slow = d.sh.bin / "pactl"
        slow.unlink()  # the logging shim is a symlink; replace it with a tool that is still running when the daemon dies
        slow.write_text(SLOW_PACTL)
        slow.chmod(0o755)
        d.extra_env["SLOW_PACTL_PID"] = str(marker)
        d.start()
        pid = 0
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not pid:
            try:
                pid = int(marker.read_text().strip() or 0)
            except (OSError, ValueError):
                time.sleep(0.05)
        self.assertTrue(pid, "the daemon never ran the audio probe")

        def reap() -> None:  # never leave the sleeper behind, whatever the outcome
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.addCleanup(reap)
        self.assertTrue(_running(pid))

        d.stop(signal.SIGKILL, timeout=5)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _running(pid):
            time.sleep(0.05)
        self.assertFalse(_running(pid), "a tool spawned by the daemon outlived it")


if __name__ == "__main__":
    unittest.main()
