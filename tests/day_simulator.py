"""Deterministic fake-clock simulation of a working day, driving a REAL Sessionizer into a given DB file.

Other test suites use it to seed realistic data (segments, window spans, tab spans, meetings, idle/locked rows, a
daemon outage and a private window) without any real collector::

    from day_simulator import simulate_day
    summary = simulate_day("/tmp/x/kiply.db", "2026-12-02")        # scenario "standard"

CLI (never writes to the real default database)::

    python3 tests/day_simulator.py --db /tmp/x/kiply.db --day 2026-12-02 [--scenario standard] [--heartbeat 5]

Scenario "standard", local times of ``--day`` (a working day):

* 08:25 VS Code on project ``atlas`` (branch ``main``; ``git checkout task/apex-17-add-csv-export-to-reports`` at 08:27:30)
* 08:30-08:45 Teams stand-up call: mic + speaker active, a Teams window titled "Daily stand-up meeting | Microsoft Teams"
  exists in the background while VS Code stays focused (a strong title with the fallback enrich, a weak one with the
  real enrich: either way the audio makes it a meeting)
* 10:00 the daemon restarts for a few seconds (open rows must continue)
* 10:30-11:15 long Chrome stretch, 40 tabs: a GitHub PR review (pull/482), the OpenProject work package page, docs
* 11:15-11:35 Teams chats with two people; 11:35-12:00 VS Code on project ``harbor`` (checkout at 11:50)
* 12:00-12:02 a window of an ignored (private) app; 12:02-12:30 a terminal session; more VS Code and docs until 14:00
* 14:00-15:00 lunch: idle (the last input is at 14:00:00, so the idle row is trimmed back to it); 15:00-15:10 locked
* 15:35-15:55 the daemon is down (no samples at all); restart at 15:55
* 16:00-17:00 weekly review: mic + speaker active, Teams window titled "Weekly review | Microsoft Teams"
  (no strong title: a weak meeting named from the title); ends 17:10

Classification uses the real ``kiply.enrich`` when it exists, otherwise the sessionizer's built-in fallback; the
``classify`` argument overrides the classifier. The git branch of the VS Code project is scripted (a facet injected
after classification) because the simulated repositories do not exist on disk.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import random
import sys
from pathlib import Path
from typing import Any, Callable, NamedTuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kiply import config, timeutil  # noqa: E402
from kiply.sessionizer import Sessionizer, resolve_enrich  # noqa: E402

TEAMS_PWA = "ompifgpmddkgmclendfeacglnodjjndh"
TASK_BRANCH = "task/apex-17-add-csv-export-to-reports"
HARBOR_BRANCH = "task/apex-18-sync-refactor"


# ------------------------------------------------------------------------------------------ shared helpers


class FakeClock:
    """Injectable clock: ``clock()`` returns ``clock.now``."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, dt_s: float) -> float:
        self.now += dt_s
        return self.now


def window(wid: int, title: str, wm_class: str = "code", app_id: str | None = None, pid: int | None = 4242,
           minimized: bool = False) -> dict:
    return {"id": wid, "wm_class": wm_class, "app_id": app_id if app_id is not None else wm_class, "title": title,
            "pid": pid, "workspace": 0, "minimized": minimized}


def window_sample(ts: float, focus: dict | None, windows: list[dict] | None = None, *, reason: str = "heartbeat",
                  locked: bool = False, idle_ms: float | None = 500) -> dict:
    return {"v": 1, "ts": ts, "reason": reason, "locked": locked, "idle_ms": idle_ms, "focus": focus, "windows": windows}


def tab(tid: int, url: str | None, title: str | None, active: bool = False, audible: bool = False,
        index: int = 0, pinned: bool = False) -> dict:
    return {"id": tid, "index": index, "active": active, "pinned": pinned, "audible": audible, "url": url, "title": title}


def browser_window(bid: int, tabs: list[dict], focused: bool = False, wtype: str = "normal",
                   incognito: bool = False) -> dict:
    return {"id": bid, "type": wtype, "focused": focused, "incognito": incognito, "state": "normal", "tabs": tabs}


def browser_sample(ts: float, windows: list[dict], focused_window_id: int | None = None, *,
                   instance: str = "7f6c1d0e-0000-4000-8000-000000000001", label: str | None = "Work",
                   reason: str = "heartbeat") -> dict:
    return {"v": 1, "ts": ts, "reason": reason, "browser": "chrome", "instance": instance, "label": label,
            "focused_window_id": focused_window_id, "windows": windows}


def signals_snapshot(ts: float, *, mic: bool = False, speaker: bool = False, camera: bool = False,
                     mic_binary: str = "chrome", speaker_binary: str = "chrome", unknown: bool = False) -> dict:
    """What ``SignalPoller`` hands to ``Sessionizer.on_signals``."""
    if unknown:
        part: Callable[[bool, str, str], dict] = lambda on, name, binary: {"active": None, "apps": []}
    else:
        part = lambda on, name, binary: {"active": on, "apps": [{"name": name, "binary": binary, "pid": 4711}] if on else []}
    return {"ts": ts, "mic": part(mic, "Google Chrome input", mic_binary),
            "camera": part(camera, "Google Chrome", "chrome"), "speaker": part(speaker, "Google Chrome", speaker_binary)}


# ------------------------------------------------------------------------------------------------- test rig


class Rig:
    """A real ``Sessionizer`` on a database file in ``tmp_dir``, a fake clock and a captured notifier, for unit tests.

    Times are given in seconds relative to ``t0`` (2026-12-02 10:00:00 local), so a test reads like a timeline. The clock
    models the daemon's *arrival* time; by default every sender moves it to the sample's own ts, so a test that needs
    the two to differ (late delivery) passes ``at=``. ``enrich`` defaults to the sessionizer's built-in fallback so a
    unit test never depends on the real enrich package, git repositories or ``/proc``.
    """

    def __init__(self, tmp_dir: str | os.PathLike, *, cfg: dict | None = None, enrich: Any = "fallback",
                 classify: Callable | None = None, day: str = "2026-12-02", hour: int = 10, **kwargs: Any) -> None:
        from kiply.sessionizer import FallbackEnrich
        self.path = str(Path(tmp_dir) / "kiply.db")
        self.t0 = _at(day, hour, 0)
        self.clock = FakeClock(self.t0)
        self.mono = FakeClock(self.t0)  # the monotonic clock follows the intended arrival time, never a clock step
        self.skew = 0.0                 # how far the wall clock (and the collectors) were stepped, see step_clock()
        self.cfg = config.deep_merge(config.DEFAULTS, cfg or {})
        self.notes: list[tuple[str, str]] = []
        self.lock_state: bool | None = False  # what the injected lock check answers
        self.enrich = FallbackEnrich if enrich == "fallback" else enrich
        self.classify = classify
        self.kwargs = kwargs
        self.s = self.open()

    def open(self) -> Sessionizer:
        return Sessionizer(self.path, cfg_loader=lambda: self.cfg, classify=self.classify, clock=self.clock,
                           mono=self.mono, enrich=self.enrich,
                           notifier=lambda title, body: self.notes.append((title, body)),
                           lock_check=lambda: self.lock_state, **self.kwargs)

    def restart(self) -> Sessionizer:
        """Close the sessionizer and open a new one on the same file (a daemon restart)."""
        self.s.close()
        self.s = self.open()
        return self.s

    def close(self) -> None:
        self.s.close()

    # -- time
    def ts(self, rel: float) -> float:
        return self.t0 + rel + self.skew

    def step_clock(self, delta_s: float) -> None:
        """An NTP step / manual change: the wall clock of the daemon AND of the collectors jumps by ``delta_s`` while the
        monotonic clock does not. Every later ``ts(rel)`` carries the step."""
        self.skew += delta_s
        self.clock.now += delta_s

    def rel(self, ts: float | None) -> float | None:
        return None if ts is None else round(ts - self.t0, 3)

    def at(self, rel: float) -> None:
        self.mono.now = self.t0 + rel
        self.clock.now = self.t0 + rel + self.skew

    def _arrive(self, rel: float, at: float | None) -> None:
        self.at(rel if at is None else at)

    # -- senders
    def w(self, rel: float, focus: dict | None = None, windows: list[dict] | None = None, *, at: float | None = None,
          **kw: Any) -> None:
        self._arrive(rel, at)
        self.s.on_window_sample(window_sample(self.ts(rel), focus, windows, **kw))

    def b(self, rel: float, windows: list[dict], focused: int | None = None, *, at: float | None = None,
          **kw: Any) -> None:
        self._arrive(rel, at)
        self.s.on_browser_sample(browser_sample(self.ts(rel), windows, focused, **kw))

    def sig(self, rel: float, *, at: float | None = None, **kw: Any) -> None:
        self._arrive(rel, at)
        self.s.on_signals(signals_snapshot(self.ts(rel), **kw))

    def tick(self, rel: float) -> None:
        self.at(rel)
        self.s.tick()

    def run(self, start: float, stop: float, step: float, focus: dict | Callable[[float], dict | None] | None,
            windows: Any = None, **kw: Any) -> None:
        """Heartbeats from ``start`` to ``stop`` inclusive. ``focus``/``windows`` may be callables of the rel time."""
        n = int(round((stop - start) / step))
        for i in range(n + 1):
            t = start + i * step
            self.w(t, focus(t) if callable(focus) else focus, windows(t) if callable(windows) else windows, **kw)

    # -- reading (a short-lived connection, so a test never leaves a handle open)
    def rows(self, table: str, order: str = "start_ts, id") -> list[dict]:
        import sqlite3
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM " + table + " ORDER BY " + order)]
        finally:
            conn.close()

    def segs(self) -> list[tuple]:
        """``(start, end, kind, ctx_key)`` of every segment, times relative to ``t0``."""
        return [(self.rel(r["start_ts"]), self.rel(r["end_ts"]), r["kind"], r["ctx_key"]) for r in self.rows("segments")]

    def meetings(self) -> list[dict]:
        out = []
        for r in self.rows("meetings"):
            r["start"], r["end"] = self.rel(r["start_ts"]), self.rel(r["end_ts"])
            out.append(r)
        return out


# ---------------------------------------------------------------------------------------------- scenario


class Event(NamedTuple):
    ts: float
    kind: str            # "w" | "b" | "s" | "tick"
    payload: Any
    branches: dict
    restart: bool = False  # restart the Sessionizer (daemon restart) before delivering this event


def _at(day: str, h: int, m: int, s: float = 0.0) -> float:
    return dt.datetime.combine(timeutil.parse_day(day), dt.time(h, m)).timestamp() + s


_FILES = ["main.c", "report_export.cpp", "report_export.h", "setup.cfg", "README.md", "settings_store.cpp"]
_TAB_POOL = [
    ("https://github.com/AcmeLabs/atlas/pull/482", "Add CSV export to reports by robin-l · Pull Request #482 · AcmeLabs/atlas"),
    ("https://openproject.acme.example/work_packages/4217/activity", "APEX-17: Add CSV export to reports - OpenProject"),
    ("https://docs.djangoproject.com/en/5.1/topics/db/queries/", "Making queries | Django documentation | Django"),
    ("https://docs.python.org/3/library/sqlite3.html", "sqlite3 - DB-API 2.0 interface for SQLite databases"),
    ("https://github.com/AcmeLabs/harbor/issues/58", "Sync manager restarts under load · Issue #58 · AcmeLabs/harbor"),
    ("https://wiki.acme.example/en/backend/atlas", "Atlas backend - Acme Wiki"),
    ("https://pypi.org/project/requests/", "requests - PyPI"),
    ("https://stackoverflow.com/questions/1234567/csv-writer-quoting", "python - CSV writer quoting - Stack Overflow"),
]
_DOMAINS = ["developer.mozilla.org", "stackoverflow.com", "github.com", "docs.djangoproject.com", "wiki.acme.example",
            "docs.python.org", "pypi.org", "en.wikipedia.org"]
CHROME_ROTATION = [0, 1, 2, 0, 3, 1, 4, 0, 5, 1, 6, 0]  # indexes into the tab list: PR review comes back often


def _tabs() -> list[tuple[str, str]]:
    out = list(_TAB_POOL)
    i = 0
    while len(out) < 40:
        d = _DOMAINS[i % len(_DOMAINS)]
        out.append((f"https://{d}/guide/section-{i}/page", f"Reference page {i} - {d}"))
        i += 1
    return out


# (start, end, mode, arg); times are local HH:MM on the simulated day
_STANDARD = [
    ((8, 25), (10, 30), "code", "atlas"), ((10, 30), (11, 15), "chrome", None), ((11, 15), (11, 25), "teams", "Ana Torres"),
    ((11, 25), (11, 35), "teams", "Luis Navarro"), ((11, 35), (12, 0), "code", "harbor"), ((12, 0), (12, 2), "private", None),
    ((12, 2), (12, 30), "terminal", None), ((12, 30), (13, 15), "code", "atlas"), ((13, 15), (13, 45), "chrome", None),
    ((13, 45), (14, 0), "code", "atlas"), ((14, 0), (15, 0), "idle", None), ((15, 0), (15, 10), "locked", None),
    ((15, 10), (15, 35), "code", "harbor"), ((15, 35), (15, 55), "down", None), ((15, 55), (16, 0), "code", "harbor"),
    ((16, 0), (16, 50), "meeting", None), ((16, 50), (17, 10), "code", "atlas"),
]
_STANDUP = ((8, 30), (8, 45))
_WEEKLY = ((16, 0), (17, 0))


def _build_standard(day: str, heartbeat_s: float, seed: int) -> list[Event]:
    rnd = random.Random(seed)
    phases = [(_at(day, *a), _at(day, *b), mode, arg) for a, b, mode, arg in _STANDARD]
    start, end = phases[0][0], phases[-1][1]
    standup = (_at(day, *_STANDUP[0]), _at(day, *_STANDUP[1]))
    weekly = (_at(day, *_WEEKLY[0]), _at(day, *_WEEKLY[1]))
    checkout_atlas, checkout_harbor = _at(day, 8, 27, 30), _at(day, 11, 50)
    restart_at = _at(day, 10, 0)
    tabs = _tabs()

    def phase(t: float) -> tuple[float, float, str, Any]:
        for p in phases:
            if p[0] <= t < p[1]:
                return p
        return phases[-1]

    # Exact change instants: phase boundaries, file rotations, tab switches, checkouts, call start/end.
    bounds = {p[0] for p in phases} | {checkout_atlas, checkout_harbor, standup[0], standup[1], weekly[0], weekly[1]}
    switches: list[tuple[float, int]] = []
    for p0, p1, mode, _arg in phases:
        if mode == "code":
            bounds.update(t for t in (p0 + 420 * k for k in range(1, int((p1 - p0) // 420) + 1)) if t < p1)
        if mode == "chrome":
            t, k = p0, 0
            while t < p1:
                switches.append((t, CHROME_ROTATION[k % len(CHROME_ROTATION)]))
                t, k = t + 150, k + 1
    bounds.update(t for t, _ in switches)

    def active_tab(t: float) -> int:
        idx = 0
        for ts, i in switches:
            if ts <= t:
                idx = i
        return idx

    def branches(t: float) -> dict:
        return {"atlas": TASK_BRANCH if t >= checkout_atlas else "main", "harbor": HARBOR_BRANCH if t >= checkout_harbor else "main"}

    def in_call(t: float) -> bool:
        return standup[0] <= t < standup[1] or weekly[0] <= t < weekly[1]

    def teams_title(t: float) -> str:
        who = "Luis Navarro" if t >= _at(day, 11, 25) else "Ana Torres"
        return f"Chat | {who} | Microsoft Teams"

    def code_phase(t: float) -> tuple[float, float, str]:
        """The VS Code window keeps the title of the last coding phase while another app has focus."""
        found = (phases[0][0], phases[0][1], "atlas")
        for q0, q1, qmode, qarg in phases:
            if qmode == "code" and q0 <= t:
                found = (q0, q1, qarg)
        return found

    def state(t: float) -> dict:
        p0, p1, mode, arg = phase(t)
        c0, c1, project = code_phase(t)
        fi = int((min(t, c1 - 1) - c0) // 420) % len(_FILES)
        vs_title = f"{_FILES[fi]} - {project} - {project} - Visual Studio Code"
        tidx = active_tab(t)
        chrome_title = f"{tabs[tidx][1]} - Google Chrome"
        wins = [window(101, vs_title, "code", "code", 4242), window(201, chrome_title, "google-chrome", "google-chrome", 5100),
                window(301, teams_title(t), f"crx_{TEAMS_PWA}", f"chrome-{TEAMS_PWA}-Default", 5100),
                window(401, "robin@localhost: /home/robin/projects/atlas", "org.gnome.Ptyxis", "org.gnome.Ptyxis", 6200),
                window(701, "Documents", "org.gnome.Nautilus", "org.gnome.Nautilus", 7300)]
        focus = None
        if mode in ("code", "idle", "locked"):
            focus = wins[0]
        elif mode == "chrome":
            focus = wins[1]
        elif mode == "teams":
            focus = wins[2]
        elif mode == "terminal":
            focus = wins[3]
        elif mode == "private":
            vault = window(501, "Bitwarden", "bitwarden", "com.bitwarden.desktop", 7400)
            wins.append(vault)
            focus = vault
        if standup[0] <= t < standup[1]:
            wins.append(window(302, "Daily stand-up meeting | Microsoft Teams", f"crx_{TEAMS_PWA}", f"chrome-{TEAMS_PWA}-Default", 5100))
        if weekly[0] <= t < weekly[1]:
            meet = window(303, "Weekly review | Microsoft Teams", f"crx_{TEAMS_PWA}", f"chrome-{TEAMS_PWA}-Default", 5100)
            wins.append(meet)
            if mode == "meeting":
                focus = meet
        idle_ms: float | None
        locked = mode == "locked"
        if mode in ("idle", "locked"):
            idle_ms = max(0.0, (t - p0) * 1000.0) if mode == "idle" else (t - _at(day, 14, 0)) * 1000.0
        else:
            idle_ms = float(rnd.randint(200, 3000))
        return {"mode": mode, "focus": focus, "windows": wins, "locked": locked, "idle_ms": idle_ms,
                "tab": tidx, "title_sig": tuple((w["id"], w["title"]) for w in wins), "chrome_title": chrome_title,
                "call": in_call(t)}

    def browser_payload(t: float, st: dict) -> dict:
        tab_list = [tab(100 + i, u, ttl, active=(i == st["tab"]), index=i, audible=False) for i, (u, ttl) in enumerate(tabs)]
        focused_bw = 12 if st["mode"] == "chrome" else (13 if st["mode"] in ("teams", "meeting") else None)
        wins = [browser_window(12, tab_list, focused=focused_bw == 12),
                browser_window(13, [tab(500, "https://teams.microsoft.com/v2/", st["focus"]["title"] if st["mode"] in ("teams", "meeting") and st["focus"] else teams_title(t), active=True,
                                   audible=st["call"])],  # Chrome flags a tab that plays a call's audio as audible
                               focused=focused_bw == 13, wtype="app")]
        return browser_sample(t, wins, focused_bw)

    events: list[Event] = []
    grid_t = start
    times = set()
    while grid_t < end:
        times.add(round(grid_t + rnd.uniform(0.0, 0.3), 3))
        grid_t += heartbeat_s
    times.update(round(b + 0.01, 3) for b in bounds if start <= b < end)
    last_list_t = -1e9
    last_sig: tuple | None = None
    last_browser_t = -1e9
    last_browser_sig: tuple | None = None
    last_poll_t = -1e9
    restarted = False
    prev_gap = False
    for t in sorted(times):
        p0, p1, mode, arg = phase(t)
        if mode == "down":
            prev_gap = True
            continue
        restart = prev_gap or (not restarted and t >= restart_at)
        if t >= restart_at:
            restarted = True
        st = state(t)
        change = st["title_sig"] != last_sig
        include_list = restart or change or t - last_list_t >= 30.0
        reason = "startup" if restart else ("windows" if change else "heartbeat")
        if mode == "locked" and t - p0 < heartbeat_s + 0.5:
            reason = "lock"
        events.append(Event(t, "w", window_sample(t, st["focus"], st["windows"] if include_list else None, reason=reason,
                                                  locked=st["locked"], idle_ms=st["idle_ms"]), branches(t), restart))
        if include_list:
            last_list_t, last_sig = t, st["title_sig"]
        prev_gap = False
        bsig = (st["tab"], st["mode"] in ("chrome",), st["mode"] in ("teams", "meeting"), st["call"])  # audible changes are reported at once
        if t - last_browser_t >= 30.0 or bsig != last_browser_sig:
            events.append(Event(t + 0.2, "b", browser_payload(t + 0.2, st), branches(t)))
            last_browser_t, last_browser_sig = t, bsig
        if t - last_poll_t >= heartbeat_s - 0.5:
            events.append(Event(t + 1.0, "s", signals_snapshot(t + 1.0, mic=st["call"], speaker=st["call"]), branches(t)))
            last_poll_t = t
        events.append(Event(t + 2.0, "tick", None, branches(t)))
    events.sort(key=lambda e: e.ts)
    return events


_SCENARIOS: dict[str, Callable[[str, float, int], list[Event]]] = {"standard": _build_standard}


def build_events(day: str, scenario: str = "standard", heartbeat_s: float = 5.0, seed: int = 1234) -> list[Event]:
    """The full, deterministic, time-ordered event list of a scenario (inspectable by tests)."""
    if scenario not in _SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r} (available: {', '.join(sorted(_SCENARIOS))})")
    timeutil.parse_day(day)
    return _SCENARIOS[scenario](day, heartbeat_s, seed)


# ----------------------------------------------------------------------------------------------- driver


class ScriptedBranch:
    """Wraps a classifier and injects the scripted git branch of the VS Code project (no repository exists on disk)."""

    def __init__(self, base: Callable) -> None:
        self.base = base
        self.branches: dict[str, str] = {}

    def __call__(self, window: dict, browser_tab: dict | None, cfg: dict):
        act = self.base(window, browser_tab, cfg)
        if getattr(act, "app", None) == "vscode":
            project = act.facets.get("project")
            if project in self.branches:
                act.facets["branch"] = self.branches[project]
                act.facets.setdefault("repo_path", f"/home/user/projects/{project}")
        return act


def _refuse_real_db(db_path: str | os.PathLike) -> None:
    real = {Path.home() / ".local" / "share" / "kiply" / "kiply.db", Path(config.db_path())}
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        real.add(Path(xdg) / "kiply" / "kiply.db")
    target = Path(db_path).expanduser().resolve()
    if target in {p.resolve() for p in real}:
        raise SystemExit("refusing to write simulated data into the real Kiply database")


def simulate_day(db_path: str | os.PathLike, day: str, scenario: str = "standard", classify: Callable | None = None, *,
                 enrich: Any = None, cfg: dict | None = None, heartbeat_s: float = 5.0, seed: int = 1234) -> dict:
    """Run ``scenario`` for local date ``day`` into the SQLite file ``db_path`` and return a summary. Deterministic:
    the same arguments give the same rows. ``classify`` overrides ``enrich.classify`` (default: the real enrich package
    if importable, else the sessionizer's fallback)."""
    _refuse_real_db(db_path)
    events = build_events(day, scenario, heartbeat_s, seed)
    clock = FakeClock(events[0].ts - 1.0)
    conf = cfg if cfg is not None else config.deep_merge(config.DEFAULTS, {})
    base_enrich = resolve_enrich(enrich)
    classify_fn = ScriptedBranch(classify or base_enrich.classify)

    def make() -> Sessionizer:
        return Sessionizer(db_path, cfg_loader=lambda: conf, classify=classify_fn, clock=clock, enrich=enrich,
                           notifier=lambda title, body: None, lock_check=lambda: True)

    sess = make()
    counts = {"w": 0, "b": 0, "s": 0, "tick": 0, "restarts": 0}
    try:
        for ev in events:
            if ev.restart and counts["w"]:
                sess.close()
                sess = make()
                counts["restarts"] += 1
            clock.now = ev.ts + 0.05
            classify_fn.branches = ev.branches
            if ev.kind == "w":
                sess.on_window_sample(ev.payload)
            elif ev.kind == "b":
                sess.on_browser_sample(ev.payload)
            elif ev.kind == "s":
                sess.on_signals(ev.payload)
            else:
                sess.tick()
            counts[ev.kind] += 1
        stats = dict(sess.stats)
    finally:
        sess.close()
    import sqlite3
    conn = sqlite3.connect(str(db_path))
    try:
        rows = {t: conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                for t in ("segments", "window_spans", "tab_spans", "meetings")}
    finally:
        conn.close()
    return {"db": str(db_path), "day": day, "scenario": scenario, "events": counts, "rows": rows, "stats": stats,
            "first_ts": events[0].ts, "last_ts": events[-1].ts}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Simulate a Kiply working day into a SQLite file.")
    ap.add_argument("--db", required=True,
                    help="database file to write (never the real default database)")
    ap.add_argument("--day", required=True, help="local date YYYY-MM-DD")
    ap.add_argument("--scenario", default="standard", choices=sorted(_SCENARIOS))
    ap.add_argument("--heartbeat", type=float, default=5.0, help="seconds between window heartbeats (default 5; max 15, so every sample is inside max_gap_s)")
    args = ap.parse_args(argv)
    if not 0.5 <= args.heartbeat <= 15:
        ap.error("--heartbeat must be between 0.5 and 15 seconds")
    summary = simulate_day(args.db, args.day, args.scenario, heartbeat_s=args.heartbeat)
    print(f"simulated {summary['day']} ({summary['scenario']}) into {summary['db']}: {summary['rows']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
