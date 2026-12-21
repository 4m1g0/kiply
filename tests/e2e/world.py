"""The simulated world of the end-to-end tests: which days exist, the seeded history and the independent oracles.

* Dates are relative to the real today (the daemon runs on the real clock), always in the previous calendar week or
  earlier, so the same test passes on any day of the year.
* The history is built once per test process by child processes (one per simulated day, in parallel) and merged into one
  SQLite file that every test copies. Nothing here imports the resolver or the rules: the **oracle** functions recompute
  the expected timeline straight from the ``segments`` / ``meetings`` rows following SPEC 5.4, so a test compares the
  daemon's answer with a second implementation instead of with a number copied from the daemon's own output.
"""

from __future__ import annotations

import atexit
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from e2e.daemon import TZ_NAME  # noqa: E402
from kiply import db as dbmod  # noqa: E402
from kiply import timeutil  # noqa: E402

WORKER = HERE / "seed_worker.py"
DAY_S = 86400


def use_timezone() -> str | None:
    """Switch THIS process to the daemon's timezone. Returns the previous TZ value (to restore with ``restore_timezone``)."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = TZ_NAME
    time.tzset()
    return old


def restore_timezone(old: str | None) -> None:
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def at(day: str, hour: int = 9, minute: int = 0, second: float = 0.0) -> float:
    return dt.datetime.strptime(day, "%Y-%m-%d").replace(hour=hour, minute=minute).timestamp() + second


@dataclass
class Dates:
    """Every date the tests use. ``mon..sun`` is the previous calendar week (all strictly before today)."""

    today: str
    mon: str
    tue: str
    wed: str
    thu: str
    fri: str
    sat: str
    sun: str
    quiet_fri: str          # the Friday before ``mon``: no simulated data (a day for blocks and flags)
    dst: str                # a local day with a DST change (23 h or 25 h), some Sunday in the past 13 months
    dst_start_utc: str      # the UTC minute where the 3-hour night run starts
    dst_length_s: int
    weekdays: list[str] = field(default_factory=list)

    @property
    def all_history_days(self) -> list[str]:
        return [self.mon, self.tue, self.wed, self.thu, self.fri, self.sat, self.dst]


def pick_dates(today: str | None = None) -> Dates:
    """Requires ``use_timezone()`` to be active."""
    today = today or timeutil.today()
    d0 = timeutil.parse_day(today)
    mon = d0 - dt.timedelta(days=d0.weekday() + 7)
    days = [(mon + dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
    quiet = (mon - dt.timedelta(days=3)).strftime("%Y-%m-%d")
    dst = dst_start = None
    cur = d0 - dt.timedelta(days=8)  # not inside the previous week: that week is simulated as a normal week
    for _ in range(395):
        day = cur.strftime("%Y-%m-%d")
        lo, hi = timeutil.day_bounds(day)
        if abs((hi - lo) - DAY_S) > 1:
            probe = lo
            while probe < hi:
                if dt.datetime.fromtimestamp(probe).astimezone().utcoffset() != dt.datetime.fromtimestamp(probe + 1800).astimezone().utcoffset():
                    break
                probe += 1800
            change = probe + 1800
            start = dt.datetime.fromtimestamp(change - 5400, tz=dt.timezone.utc)
            dst, dst_start = day, start.strftime("%Y-%m-%dT%H:%M")
            dst_len = int(round(hi - lo))
            break
        cur -= dt.timedelta(days=1)
    assert dst is not None, "no DST change found in the past 13 months for " + TZ_NAME
    weekdays = [d for d in days[:5]]
    return Dates(today=today, mon=days[0], tue=days[1], wed=days[2], thu=days[3], fri=days[4], sat=days[5], sun=days[6],
                 quiet_fri=quiet, dst=dst, dst_start_utc=dst_start, dst_length_s=dst_len, weekdays=weekdays)


# ----------------------------------------------------------------------------------------------- seeding


def _worker_env(root: Path) -> dict[str, str]:
    home = root / "home"
    home.mkdir(exist_ok=True)
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LANG": "C.UTF-8", "TZ": TZ_NAME,
            "KIPLY_CONFIG_DIR": str(root / "cfg"), "KIPLY_DATA_DIR": str(root / "data"),
            "KIPLY_VSCODE_DIR": str(root / "vscode"), "KIPLY_APPLICATIONS_DIR": str(root / "apps"),
            "PYTHONDONTWRITEBYTECODE": "1"}


def _run_workers(jobs: list[tuple[str, str, str, str]], root: Path) -> None:
    """``jobs``: (db file, kind, day, variant). All run at once (they are CPU bound and independent)."""
    procs = []
    for db, kind, day, variant in jobs:
        procs.append((subprocess.Popen([sys.executable, "-B", str(WORKER), db, kind, day, variant], env=_worker_env(root),
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT), kind, day))
    failures = []
    for proc, kind, day in procs:
        out, err = proc.communicate(timeout=300)
        if proc.returncode != 0:
            failures.append(f"{kind} {day}: {err[-600:]}")
    if failures:
        raise RuntimeError("seeding failed: " + " | ".join(failures))


def merge_into(dst: str, sources: list[str]) -> None:
    sys.path.insert(0, str(HERE))
    from e2e.seed_worker import _merge
    for src in sources:
        _merge(src, dst)


_lock = threading.Lock()
_cache: dict[str, "History"] = {}


@dataclass
class History:
    db: str
    dates: Dates
    root: Path


def history() -> History:
    """The shared seeded history (built on first use, removed at interpreter exit)."""
    with _lock:
        if "main" in _cache:
            return _cache["main"]
        dates = pick_dates()
        root = Path(tempfile.mkdtemp(prefix="kiply-e2e-history_"))
        atexit.register(shutil.rmtree, root, True)
        for d in ("cfg", "data", "vscode", "apps"):
            (root / d).mkdir()
        # Mon, Wed, Fri: the base titles. Tue, Thu: the very same windows with other titles (file names, page titles).
        jobs = []
        for day, variant in ((dates.mon, "base"), (dates.tue, "v2"), (dates.wed, "base"), (dates.thu, "v2"), (dates.fri, "base")):
            jobs.append((str(root / f"{day}.db"), "standard", day, variant))
        jobs.append((str(root / f"{dates.sat}.db"), "weekend", dates.sat, "base"))
        jobs.append((str(root / f"{dates.dst}.db"), "night", dates.dst_start_utc, "base"))
        _run_workers(jobs, root)
        final = str(root / "history.db")
        conn = dbmod.connect(final)
        conn.close()
        merge_into(final, [j[0] for j in jobs])
        h = History(final, dates, root)
        _cache["main"] = h
        return h


def month_history(workdays: int = 22) -> History:
    """A month of data: one simulated standard day replicated onto ``workdays`` weekdays (time of day kept across DST)."""
    with _lock:
        if "month" in _cache:
            return _cache["month"]
    base = history()
    root = Path(tempfile.mkdtemp(prefix="kiply-e2e-month_"))
    atexit.register(shutil.rmtree, root, True)
    final = str(root / "month.db")
    shutil.copyfile(base.db, final)
    d0 = timeutil.parse_day(base.dates.mon)
    targets: list[str] = []
    cur = d0 - dt.timedelta(days=1)
    while len(targets) < workdays:
        if cur.weekday() < 5 and cur.strftime("%Y-%m-%d") != base.dates.quiet_fri:
            targets.append(cur.strftime("%Y-%m-%d"))
        cur -= dt.timedelta(days=1)
    replicate(final, base.dates.mon, targets)
    result = History(final, base.dates, root)
    result.dates = base.dates
    with _lock:
        _cache["month"] = result
    return result


def replicate(db: str, src_day: str, targets: list[str]) -> None:
    """Copy every row of ``src_day`` onto each target day, shifted so the local time of day is identical."""
    conn = dbmod.connect(db)
    try:
        src0 = timeutil.day_bounds(src_day)[0]
        conn.execute("BEGIN")
        for table in ("segments", "window_spans", "tab_spans", "meetings"):
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})") if r[1] not in ("id", "day", "start_ts", "end_ts")]
            names = ", ".join(cols)
            for target in targets:
                shift = timeutil.day_bounds(target)[0] - src0
                conn.execute(f"INSERT INTO {table}(day, start_ts, end_ts, {names}) SELECT ?, start_ts + ?, end_ts + ?, {names}"
                             f" FROM {table} WHERE day = ? ORDER BY id", (target, shift, shift, src_day))
        conn.execute("COMMIT")
    finally:
        conn.close()


# ----------------------------------------------------------------------------------------------- oracles


@dataclass
class OSlice:
    start: float
    end: float
    kind: str            # active | idle | locked
    track: str           # foreground | meeting
    ctx_key: str
    facets: dict
    title: str | None
    meeting_id: int | None = None
    manual: bool = False

    @property
    def seconds(self) -> float:
        return self.end - self.start


def oracle_slices(conn: sqlite3.Connection, day: str, *, count_while_locked: bool = False) -> list[OSlice]:
    """The exclusive timeline of SPEC 5.4 recomputed from the stored rows (default settings, no rules involved)."""
    ds, de = timeutil.day_bounds(day)
    segs = [dict(r) for r in conn.execute("SELECT * FROM segments WHERE end_ts > ? AND start_ts < ? ORDER BY start_ts, id", (ds, de))]
    meets = [dict(r) for r in conn.execute("SELECT * FROM meetings WHERE end_ts > ? AND start_ts < ? ORDER BY start_ts, id", (ds, de))]
    cuts = {ds, de}
    for r in segs + meets:
        cuts.add(min(max(r["start_ts"], ds), de))
        cuts.add(min(max(r["end_ts"], ds), de))
    points = sorted(cuts)
    out: list[OSlice] = []
    for a, b in zip(points, points[1:]):
        if b - a < 0.001:
            continue
        mid = (a + b) / 2
        seg = None
        for s in segs:
            if s["start_ts"] <= mid < s["end_ts"]:
                seg = s  # the later start wins on overlap
        meeting = None
        for m in meets:
            if m["start_ts"] <= mid < m["end_ts"]:
                meeting = m
        locked = seg is not None and seg["kind"] == "locked"
        sl = None
        if locked and not count_while_locked:
            sl = OSlice(a, b, "locked", "foreground", seg["ctx_key"], json.loads(seg["facets"]), seg["title"])
        elif meeting is not None and (meeting["app"] == "manual" or seg is None or seg["kind"] in ("active", "idle", "locked")):
            sl = OSlice(a, b, "active", "meeting", meeting["ctx_key"], json.loads(meeting["facets"]), meeting["title"],
                        meeting["id"], meeting["app"] == "manual")
        elif seg is not None:
            sl = OSlice(a, b, seg["kind"], "foreground", seg["ctx_key"], json.loads(seg["facets"]), seg["title"])
        if sl is not None:
            if out and out[-1].end == sl.start and (out[-1].kind, out[-1].track, out[-1].ctx_key, out[-1].meeting_id, out[-1].title) == \
                    (sl.kind, sl.track, sl.ctx_key, sl.meeting_id, sl.title):
                out[-1].end = sl.end
            else:
                out.append(sl)
    return out


def oracle_totals(slices: list[OSlice]) -> dict:
    tracked = sum(s.seconds for s in slices)
    idle = sum(s.seconds for s in slices if s.kind == "idle")
    locked = sum(s.seconds for s in slices if s.kind == "locked")
    meeting = sum(s.seconds for s in slices if s.kind == "active" and s.track == "meeting")
    return {"tracked_s": tracked, "idle_s": idle, "locked_s": locked, "active_s": tracked - idle - locked, "meeting_s": meeting}


def clause_seconds(slices: list[OSlice], clause: dict, *, track: str = "foreground") -> float:
    """Seconds of active slices whose facets satisfy an equality-only clause (case-insensitive, like the matcher)."""
    total = 0.0
    for s in slices:
        if s.kind != "active" or s.track != track:
            continue
        if all(str(s.facets.get(k, "")).lower() == str(v).lower() for k, v in clause.items()):
            total += s.seconds
    return total
