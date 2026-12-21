"""Seed ONE simulated day into a private SQLite file (run as a child process so several days are built in parallel).

    python3 seed_worker.py <db file> <kind> <day> [variant]

``kind`` is one of ``standard`` (the full working day of ``tests/day_simulator.py``), ``weekend`` (one hour of VS Code on a
Saturday) or ``night`` (3 real hours across a DST change, started at a UTC instant given as ``day`` = ``YYYY-MM-DDTHH:MM``
UTC). ``variant`` ``v2`` renames files and page titles before classification (the same windows with other titles).

The environment (HOME, TZ, KIPLY_*) is prepared by the parent so the real VS Code / PWA directories are never read.
Prints one JSON line with the number of rows.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

if os.environ.get("TZ"):
    time.tzset()

from day_simulator import Rig, simulate_day, window  # noqa: E402
from kiply.sessionizer import resolve_enrich  # noqa: E402

RENAMES = {"main.c": "csv_writer.c", "report_export.cpp": "ring_buffer.cpp", "report_export.h": "ring_buffer.h",
           "setup.cfg": "schema.sql", "README.md": "CHANGELOG.md", "settings_store.cpp": "http_client.cpp"}


def retitle(text: str | None) -> str | None:
    """Same window, other title: another file in the editor, a re-worded page title in the browser."""
    if not text:
        return text
    for old, new in RENAMES.items():
        text = text.replace(old, new)
    return text.replace("Add CSV export to reports", "Rework the CSV export of reports").replace(
        "Reference page", "Reference chapter")


def variant_classifier(base):
    def classify(win: dict, tab: dict | None, cfg: dict):
        win = dict(win, title=retitle(win.get("title")))
        if tab is not None:
            tab = dict(tab, title=retitle(tab.get("title")))
        return base(win, tab, cfg)

    return classify


def run_standard(db: str, day: str, variant: str) -> dict:
    classify = variant_classifier(resolve_enrich(None).classify) if variant == "v2" else None
    return simulate_day(db, day, classify=classify)


def run_weekend(db: str, day: str) -> dict:
    """Saturday 10:00-11:00 local: VS Code on ``atlas``, heartbeats every 5 s (exactly 720 intervals of 5 s)."""
    with tempfile.TemporaryDirectory() as tmp:
        rig = Rig(tmp, enrich=None, day=day, hour=10)
        win = window(101, "main.c - atlas - atlas - Visual Studio Code", "code", "code", 4242)
        rig.run(0, 3600, 5, win, [win])
        rig.tick(3600 + 1)
        rig.close()
        _merge(rig.path, db)
    return {"kind": "weekend"}


def run_night(db: str, start_utc: str) -> dict:
    """Three real hours of VS Code (``atlas``) starting at the given UTC instant, heartbeats every 5 s, exactly 2160 intervals.
    Placed so that it spans a DST change: the local wall clock moves by one hour more or less than the real time."""
    start = dt.datetime.strptime(start_utc, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
    with tempfile.TemporaryDirectory() as tmp:
        rig = Rig(tmp, enrich=None)
        rig.t0 = start
        rig.clock.now = start
        win = window(101, "main.c - atlas - atlas - Visual Studio Code", "code", "code", 4242)
        rig.run(0, 3 * 3600, 5, win, [win])
        rig.tick(3 * 3600 + 1)
        rig.close()
        _merge(rig.path, db)
    return {"kind": "night"}


def _merge(src: str, dst: str) -> None:
    """Copy every simulated row of ``src`` into ``dst`` (ids are re-assigned: nothing references them)."""
    from kiply import db as dbmod

    conn = dbmod.connect(dst)
    try:
        conn.execute("ATTACH DATABASE ? AS src", (src,))
        for table in ("segments", "window_spans", "tab_spans", "meetings", "evidence"):
            cols = [r[1] for r in conn.execute(f"PRAGMA main.table_info({table})") if r[1] != "id"]
            names = ", ".join(cols)
            conn.execute(f"INSERT INTO main.{table}({names}) SELECT {names} FROM src.{table} ORDER BY id")
        conn.execute("DETACH DATABASE src")
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    db, kind, day = argv[1], argv[2], argv[3]
    variant = argv[4] if len(argv) > 4 else "base"
    if kind == "standard":
        run_standard(db, day, variant)
    elif kind == "weekend":
        run_weekend(db, day)
    elif kind == "night":
        run_night(db, day)
    else:
        raise SystemExit(f"unknown kind {kind}")
    conn = sqlite3.connect(db)
    try:
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("segments", "meetings")}
    finally:
        conn.close()
    print(json.dumps(counts))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
