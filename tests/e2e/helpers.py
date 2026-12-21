"""Small helpers shared by the end-to-end tests: the fake OpenProject, request bodies, arithmetic oracles, secret sweeps."""

from __future__ import annotations

import os
import re
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fake_op_server import FakeOP  # noqa: E402

WP_A, WP_B, WP_OUT, WP_NOLOG = 4217, 4218, 2001, 2100   # APEX-17, APEX-18, OTH-1 (out of scope), CUX-1 (in scope, no log-time right)
WP_OTHER = 1652                                          # DP-2: a work package of someone else the user also logs on
ACT_ENG = 116
ATLAS = {"app": "vscode", "project": "atlas"}
HARBOR = {"app": "vscode", "project": "harbor"}
GITHUB = {"app": "chrome", "domain": "github.com"}


def make_fake(test: unittest.TestCase) -> FakeOP:
    """A fake OpenProject with the default data set plus one WP in a loggable-less in-scope project and one old entry (so
    the client seeds its activity catalogue from it instead of probing 200 ids). Never contacts anything else."""
    fake = FakeOP().start()
    test.addCleanup(fake.stop)
    fake.add_time_entry(time.strftime("%Y-%m-%d", time.localtime(time.time() - 60 * 86400)), 60, WP_OTHER, activity=ACT_ENG)
    fake.add_work_package(WP_NOLOG, "CUX-1", "A package in a root project (cannot log time)", 300, assignee=42)
    return fake


def new_entries(fake: FakeOP) -> list[dict]:
    """The time entries created through POST (the seed entry and ones added by the test are not in ``fake.posts``)."""
    return list(fake.posts)


class SharedOwner(unittest.TestCase):
    """Lets a ``Daemon`` live for a whole test class: ``addCleanup`` collects until ``tearDownClass`` runs them."""

    def runTest(self) -> None:  # pragma: no cover - never run
        pass


def full_request(plan: dict, *, only: list[str] | None = None, edits: dict | None = None, confirm_days: list[str] | None = None,
                 **top) -> dict:
    """The ``POST /api/push/execute`` body a UI would send for a preview: every entry as proposed, ``only`` limits the
    included ones, ``edits`` maps an entry id to field overrides."""
    entries = []
    for e in plan["entries"]:
        row = {"id": e["id"], "include": e["include"] if only is None else e["id"] in only, "minutes": e["minutes"],
               "comment": e["comment"], "activity_id": e["activity"]["id"] if e.get("activity") else None, "overrides": [],
               "ack_language": False}
        row.update((edits or {}).get(e["id"], {}))
        entries.append(row)
    body = {"plan_id": plan["plan_id"], "confirm": True, "confirm_days": list(confirm_days or []), "entries": entries}
    body.update(top)
    return body


def quanta_minutes(seconds_by_key: dict, quantum_min: int = 15, min_entry_min: int = 15) -> dict:
    """SPEC 8.6, independently: the day total is rounded ONCE to the quantum (half-up), then handed out as multiples of the
    quantum by largest remainder (ties: the larger share first). Entries under the minimum are not pushed."""
    q = quantum_min * 60
    total = sum(seconds_by_key.values())
    n = int(total / q + 0.5)
    floors = {k: int(v // q) for k, v in seconds_by_key.items()}
    rest = n - sum(floors.values())
    order = sorted(seconds_by_key, key=lambda k: (-(seconds_by_key[k] / q - floors[k]), -seconds_by_key[k]))
    for k in order[:max(rest, 0)]:
        floors[k] += 1
    return {k: v * quantum_min for k, v in floors.items() if v * quantum_min >= min_entry_min}


def assert_close(test: unittest.TestCase, got: float, want: float, delta: float = 0.005, msg: str | None = None) -> None:
    test.assertAlmostEqual(got, want, delta=delta, msg=msg)


_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def assert_no_secrets(test: unittest.TestCase, d, *, allow_ingest_in: tuple[str, ...] = ("/api/settings/connection-info",),
                      allow_ui_in: tuple[str, ...] = ("/api/session",)) -> None:
    """No token and no API key anywhere a user, a log or another process could read it: response bodies and headers, the
    daemon's stdout/stderr, its command line and environment-free argv. ``connection-info`` legitimately returns the ingest
    token and ``POST /api/session`` the UI token; nothing else may."""
    ingest, ui = d.ingest_token, d.ui_token
    keys = [d.fake.api_key] if d.fake is not None else []
    for method, path, resp in d.responses:
        blob = resp.text + " ".join(f"{k}: {v}" for k, v in resp.headers.items())
        route = path.split("?")[0]
        if route not in allow_ingest_in:
            test.assertNotIn(ingest, blob, f"ingest token in the answer to {method} {route}")
        if route not in allow_ui_in:
            test.assertNotIn(ui, blob, f"UI token in the answer to {method} {route}")
        for key in keys:
            test.assertNotIn(key, blob, f"API key in the answer to {method} {route}")
    logs = d.stderr() + d.stdout()
    for secret in (ingest, ui, *keys):
        test.assertNotIn(secret, logs, "a secret reached the daemon log")
    if d.proc is not None:
        try:
            argv = Path(f"/proc/{d.proc.pid}/cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            argv = ""
        for secret in (ingest, ui, *keys):
            test.assertNotIn(secret, argv, "a secret is on the daemon's command line")


def wait_for(pred, timeout: float = 10.0, step: float = 0.02, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(step)
    raise AssertionError(f"timed out waiting for {what}")


def grep_files(paths: list[Path], needles: list[bytes]) -> dict[str, list[str]]:
    """Which needle (case-sensitive, raw bytes) occurs in which file."""
    hits: dict[str, list[str]] = {}
    for p in paths:
        if not p.exists():
            continue
        data = p.read_bytes()
        for n in needles:
            if n in data:
                hits.setdefault(n.decode("utf-8", "replace"), []).append(p.name)
    return hits


def sqlite_files(data_dir: Path) -> list[Path]:
    return [data_dir / n for n in ("kiply.db", "kiply.db-wal", "kiply.db-shm")]
