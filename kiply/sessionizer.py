"""Turns collector samples into rows: foreground segments, open-window spans, browser-tab spans and meetings.

Design notes (SPEC 5.1 to 5.3, CONTRACT "Behavioural rules for the daemon"):

* **Sampling model.** A window sample at ``t`` means "the previous state held until ``t``" when
  ``t - prev_ts <= tracking.max_gap_s``; otherwise the gap is not attributed (the previous row keeps its
  ``end_ts``, a new row starts at ``t``). Stored timestamps go through ``timeutil.q``.
* **Row identity.** ``row_key = sha1(kind, ctx_key, window_id, title_key, facets_hash)``. A *pure title change* (same
  ctx, window and facets) opens a new row only if the new title_key persists >= 3 s; a window/facets change inside
  the same ctx_key must persist >= 2 s (so a one-second flicker never makes a row); a ctx_key/kind change is
  immediate and kept however short. The new row is back-dated to when the new state first appeared.
* **Idle** trims the active row retroactively to ``t - idle_ms`` (never before the row's own start). **Locked**
  heartbeats stop attribution although ``focus`` still names a window. ``shutdown`` is a terminal heartbeat: its
  ``focus: null`` / ``windows: []`` are ignored so that GNOME's shutdown+startup pair at the first lock is continuity.
* **Out-of-order samples** (window, browser and signal events share one ts-ordered journal): every event is applied
  immediately, together with a snapshot of the in-memory state and an undo log of its SQL writes. A late event rolls
  the journal back to just before it and replays it plus the later events in ts order, so the DB ends up exactly as
  if they had arrived in order. Events older than the journal (48 events / 120 s) are dropped and counted. The
  journal keeps every report it applied, so one browser report is bounded to 300 windows, 100 tabs per window and
  3,000 tabs in all (focused window, then active / audible / pinned tabs, then the background inventory in report order).
* **Persistence.** Everything is written through ``RowStore`` (write-through, one transaction per event), so a crash
  loses nothing that was acknowledged. Open rows are re-read after a restart and continued only when the first new
  sample matches by ``row_key`` within ``max_gap_s`` (meetings: ``end_grace_s + max_gap_s``).
* **Privacy.** ``enrich`` decides what text is stored. This module stores ``facets["title"]`` only, forces
  ``title=NULL`` and strips title/url facets for redacted activities, and never logs titles or URLs.

* **A scrub under open rows.** ``RowStore`` writes name the in-memory identity of the row (``row_key``; a meeting's
  ``ctx_key``), which a scrub always rewrites, and count the rows they touched. A row that was deleted or rewritten
  under us raises ``RowGone``: the open rows and the journal are dropped (context such as the window list is kept) and
  the sample is applied once more on fresh rows, so no midnight split, title refresh or late-sample undo can write the
  scrubbed text back. Text that is still on screen is live data and is recorded again. ``forget_open_rows()`` does the
  same on demand.
* **Clock steps.** The wall clock is compared with the monotonic clock on every call; losing more than
  ``CLOCK_STEP_S`` means it was stepped back. Stored history is kept, the open rows end where they are, and the late /
  stale guards restart, so the time after the step is recorded instead of being dropped as "in the past". A step while
  the daemon was down shows as stored rows that end in the future of the clock and is handled the same way at load.
* **A locked database** raises ``StorageUnavailable`` from ``on_window_sample`` / ``on_browser_sample`` (the sender
  re-sends; a swallowed sample would be lost for good). Signal snapshots are swallowed: the next poll repeats them.

``Sessionizer`` is thread-safe (one RLock, one shared connection): called from server threads, the tick thread and
the signal poller. ``on_*`` methods never raise unless constructed with ``strict=True`` (tests) or the database is busy
(``StorageUnavailable``); any other unexpected error discards the in-memory state and the next sample re-reads the open
rows from the DB.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import importlib
import logging
import math
import os
import re
import sqlite3
import subprocess
import threading
import time
from bisect import bisect_right
from fnmatch import fnmatchcase
from typing import Any, Callable
from urllib.parse import urlsplit

from . import config, db
from . import meetings as meetings_mod
from . import schedule as schedule_mod
from .meetings import MeetingState, MeetingTracker, dumps_json
from .model import Activity, is_chromium_ident
from .timeutil import day_bounds, local_day, q

log = logging.getLogger("kiply.sessionizer")

MIN_ROW_S = 2.0               # a window/facets change inside one ctx_key must persist this long to open a row
TITLE_PERSIST_S = 3.0         # a pure title change must persist this long
PROVISIONAL_S = 3.0           # an "unmatched" Chrome window may just be the browser report lagging a tab switch
RECENT_REPO_S = 600.0         # a VS Code / terminal context stays usable for inferring a terminal's cwd this long
BROWSER_EXPIRY_S = 90.0       # browser state expires only after ~90 s (heartbeat is 30 s, alarms run late)
OUTAGE_NOTIFY_S = 300.0       # one desktop notification when no window sample arrived for this long
MAX_FUTURE_S = 300.0          # defence in depth: the server already rejects ts > now + 5
ACT_CACHE_TTL_S = 30.0
_CACHE_MAX = 1024
_JOURNAL_DEPTH = 48
_JOURNAL_HORIZON_S = 120.0
CLOCK_STEP_S = 5.0            # the wall clock lost more than this against the monotonic clock: it was stepped back
BUSY_TIMEOUT_MS = 1000        # a locked database is reported to the collector (which re-sends) instead of waiting here


class RowGone(Exception):
    """A row the sessionizer holds open was deleted or rewritten behind its back (a scrub). Its in-memory copy is stale
    and must never be written back (an update would be lost, a midnight split or an undo would re-create the text)."""


class StorageUnavailable(Exception):
    """The database is locked by another writer. The sample was NOT stored: the caller must make the sender retry."""

# The first three caps below equal the ingest API limits (api.MAX_WINDOWS, api.MAX_TABS). They are repeated here because
# api imports app, which imports this module; tests/test_sessionizer.py asserts that they stay equal.
_MAX_WINDOWS = 300
_MAX_TABS = 100
_MAX_BROWSER_WINDOWS = 300
# A third cap, daemon-side only: tabs in ONE report. The reordering journal keeps up to _JOURNAL_DEPTH reports, each with a
# state snapshot that holds a span per tab (about 1.45 KB a tab), and the sessionizer lock is held while a report is
# applied. The 1 MiB request body alone allows about 7,800 tabs (about 600 MB in the journal, four times the time under the
# lock); 3,000 tabs is what a real heavy browser sends whole and costs about 200 MB at worst.
_MAX_REPORT_TABS = 3000
_REASONS = frozenset({"heartbeat", "focus", "title", "windows", "lock", "unlock", "startup", "shutdown"})
_WINDOW_TYPES = frozenset({"normal", "popup", "app", "devtools"})
_STUB_WINDOW = {"id": None, "wm_class": "google-chrome", "app_id": None, "title": "", "pid": None,
                "workspace": None, "minimized": False}


# ------------------------------------------------------------------------------------------------ sanitising


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _str(v: Any, n: int) -> str | None:
    return v[:n] if isinstance(v, str) else None


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _clean_mail(v: Any) -> dict | None:
    """The message a mail tab (Outlook, Gmail) reported (``{"subject", "to": [...]}``), bounded. What of it survives (a bare address or a display
    name, one line of text) and whether it is stored at all is decided by the enrich layer and the user's ``tracking.mail_details`` switch."""
    if not isinstance(v, dict):
        return None
    subject = _str(v.get("subject"), 300)
    to = [a for a in (_str(x, 254) for x in (v["to"][:10] if isinstance(v.get("to"), list) else ())) if a]
    return {"subject": subject, "to": to} if subject or to else None


def _clean_call(v: Any) -> dict | None:
    """The call a Teams tab reported (``{"name", "key", "title"}``, bounded): present means the page is in a call."""
    if not isinstance(v, dict):
        return None
    return {"name": _str(v.get("name"), 300), "key": _str(v.get("key"), 64), "title": _str(v.get("title"), 512)}


# Hosts of the conferencing sites whose background tabs keep a running meeting going (a cheap test before enrich looks at the
# page; ``enrich.meeting_hint`` decides). Keep in step with ``enrich.teams.provider_hint``.
_CONFERENCING_HOSTS = ("teams.microsoft.com", "teams.cloud.microsoft", "teams.live.com", "meet.google.com", "zoom.us",
                       "webex.com", "meet.jit.si")


def _conferencing_url(url: Any) -> bool:
    if not isinstance(url, str) or "://" not in url:
        return False
    host = url.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].rsplit("@", 1)[-1].split(":", 1)[0].lower()
    return any(host == h or host.endswith("." + h) for h in _CONFERENCING_HOSTS)


def _call_cache_key(call: Any) -> tuple | bool:
    """The part of a reported call that changes its meeting hint (False: no call)."""
    return (call.get("name"), call.get("key"), call.get("title")) if isinstance(call, dict) else False


def clean_window(w: Any) -> dict | None:
    """One GNOME window dict reduced to the known, bounded fields (None when it has no usable id)."""
    if not isinstance(w, dict):
        return None
    wid = w.get("id")
    if isinstance(wid, bool) or not isinstance(wid, (int, str)):
        return None
    if isinstance(wid, str):
        wid = wid[:64]
    return {"id": wid, "wm_class": _str(w.get("wm_class"), 256), "app_id": _str(w.get("app_id"), 256),
            "title": _str(w.get("title"), 512) or "", "pid": _int(w.get("pid")), "workspace": _int(w.get("workspace")),
            "minimized": w.get("minimized") is True}


def clean_window_sample(p: Any) -> dict | None:
    """Validate a ``POST /api/ingest/window`` payload defensively (the server bounds it, but a bug or a direct call
    must still never crash the sessionizer). Returns None for a payload without a usable ``ts``."""
    if not isinstance(p, dict):
        return None
    ts = _num(p.get("ts"))
    if ts is None:
        return None
    idle = _num(p.get("idle_ms"))
    reason = p.get("reason") if isinstance(p.get("reason"), str) and p.get("reason") in _REASONS else "heartbeat"
    wl = p.get("windows")
    windows = None
    if isinstance(wl, list):
        windows = tuple(w for w in (clean_window(x) for x in wl[:_MAX_WINDOWS]) if w is not None)
    return {"ts": q(ts), "reason": reason, "locked": p.get("locked") is True,
            "idle_ms": idle if idle is not None and idle >= 0 else None,
            "focus": clean_window(p.get("focus")), "windows": windows}


def _clamp_browser_windows(wl: list, focused_id: int | None) -> list:
    """At most ``_MAX_BROWSER_WINDOWS`` windows of one report, in report order. A longer report (the API never lets one
    through; a direct call might) keeps the window named by ``focused_window_id`` first, then windows flagged focused,
    then the others in report order; entries that could not be used anyway never take a slot from a real window."""
    if len(wl) <= _MAX_BROWSER_WINDOWS:
        return wl

    def rank(w: Any) -> int:
        if not isinstance(w, dict) or _int(w.get("id")) is None:
            return 3
        if focused_id is not None and w["id"] == focused_id:
            return 0
        return 1 if w.get("focused") is True else 2

    keep = sorted(sorted(range(len(wl)), key=lambda i: (rank(wl[i]), i))[:_MAX_BROWSER_WINDOWS])
    return [wl[i] for i in keep]


def _clamp_report_tabs(windows: list[dict], focused_id: int | None) -> list[dict]:
    """At most ``_MAX_REPORT_TABS`` tabs over all windows of one cleaned report. Kept first: every tab of the focused
    window (the browser join and the meeting hints read it), then every active, audible or pinned tab of the others, then
    the background inventory in report order. Windows, their order and the order of the surviving tabs never change; a
    window may be left with no tabs but is still reported."""
    if sum(len(w["tabs"]) for w in windows) <= _MAX_REPORT_TABS:
        return windows
    ranked = []
    for wi, w in enumerate(windows):
        focused = focused_id is not None and w["id"] == focused_id
        for ti, t in enumerate(w["tabs"]):
            ranked.append((0 if focused else 1 if (t["active"] or t["audible"] or t["pinned"]) else 2, wi, ti))
    keep = {(wi, ti) for _, wi, ti in sorted(ranked)[:_MAX_REPORT_TABS]}
    return [{**w, "tabs": tuple(t for ti, t in enumerate(w["tabs"]) if (wi, ti) in keep)} for wi, w in enumerate(windows)]


def clean_browser_sample(p: Any) -> dict | None:
    """Validate a ``POST /api/ingest/browser`` payload. None when ts or instance is unusable."""
    if not isinstance(p, dict):
        return None
    ts = _num(p.get("ts"))
    inst = _str(p.get("instance"), 64)
    if ts is None or not inst:
        return None
    windows = []
    wl = p.get("windows")
    for w in (_clamp_browser_windows(wl, _int(p.get("focused_window_id"))) if isinstance(wl, list) else []):
        if not isinstance(w, dict) or _int(w.get("id")) is None:
            continue
        tabs = []
        tl = w.get("tabs")
        for t in (tl[:_MAX_TABS] if isinstance(tl, list) else []):
            if not isinstance(t, dict) or _int(t.get("id")) is None:
                continue
            tab = {"id": t["id"], "index": _int(t.get("index")) or 0, "active": t.get("active") is True,
                   "pinned": t.get("pinned") is True, "audible": t.get("audible") is True,
                   "url": _str(t.get("url"), 2048), "title": _str(t.get("title"), 512)}
            mail = _clean_mail(t.get("mail"))
            if mail:  # only an Outlook page reports one
                tab["mail"] = mail
            call = _clean_call(t.get("call"))
            if call:  # only a Teams page that is in a call reports one
                tab["call"] = call
            tabs.append(tab)
        wtype = w.get("type") if w.get("type") in _WINDOW_TYPES else "normal"
        windows.append({"id": w["id"], "type": wtype, "focused": w.get("focused") is True,
                        "incognito": w.get("incognito") is True, "state": _str(w.get("state"), 32) or "normal",
                        "tabs": tuple(tabs)})
    focused_id = _int(p.get("focused_window_id"))
    return {"ts": q(ts), "instance": inst, "label": _str(p.get("label"), 128), "browser": _str(p.get("browser"), 32) or "chrome",
            "focused_window_id": focused_id, "windows": tuple(_clamp_report_tabs(windows, focused_id))}


def clean_signals(p: Any, default_ts: float) -> dict | None:
    """Validate a SignalPoller snapshot. ``active`` stays None (unknown) unless it is a real bool."""
    if not isinstance(p, dict):
        return None
    ts = _num(p.get("ts"))
    out: dict[str, Any] = {"ts": q(ts if ts is not None else default_ts)}
    for name in ("mic", "camera", "speaker"):
        part = p.get(name)
        if not isinstance(part, dict):
            out[name] = {"active": None, "apps": ()}
            continue
        apps = []
        for a in (part.get("apps") if isinstance(part.get("apps"), list) else [])[:20]:
            if isinstance(a, dict):
                apps.append({"name": _str(a.get("name"), 80) or "", "binary": _str(a.get("binary"), 80) or "",
                             "pid": _int(a.get("pid"))})
        active = part.get("active")
        out[name] = {"active": active if isinstance(active, bool) else None, "apps": tuple(apps)}
    return out


# ------------------------------------------------------------------------------------- fallback enrichment

_SPINNERS = re.compile("[⠀-⣿✳✶✻✽●○]")
_LEAD_COUNT = re.compile(r"^\(\d+\+?\)\s*")
_TRAIL_CLOCK = re.compile(r"\s*\b\d{1,2}:\d{2}(?::\d{2})?\s*$")
_INCOGNITO = re.compile(r"incognito|inprivate|private browsing", re.I)
_TEAMS_SECTIONS = {"chat", "activity", "teams", "calendar", "calls", "files", "apps", "onedrive", "notes", "viva engage",
                   "actividad", "equipos", "calendario", "llamadas", "archivos", "aplicaciones", "notas"}
_TERMINALS = ("ptyxis", "terminal", "konsole", "kitty", "alacritty", "xterm", "tilix", "wezterm", "foot")


def _mk(app: str, label: str, ctx: str, facets: dict, redacted: bool = False) -> Activity:
    facets = dict(facets)
    facets["app"] = app
    facets.setdefault("track", "foreground")
    return Activity(app=app, label=label, facets=facets, ctx_key=ctx, redacted=redacted)


def _mask_url(url: str) -> str:
    """origin + at most 4 path segments, id-like segments replaced by '*', no query/fragment (SPEC 5.1)."""
    p = urlsplit(url)
    segs = [s for s in p.path.split("/") if s][:4]
    segs = ["*" if re.match(r"^[A-Za-z0-9_-]{20,}$", s) or re.match(r"^[0-9a-f]{16,}$", s) else s for s in segs]
    return (p.hostname or "") + ("/" + "/".join(segs) if segs else "")


class FallbackEnrich:
    """Minimal stand-in for ``kiply.enrich`` used only when that package is missing (and by unit tests that want
    no dependency on it). It follows the SPEC 3 table for the apps the day simulator uses; it is deliberately small."""

    @staticmethod
    def title_key(title: str) -> str:
        t = _SPINNERS.sub("", title or "").strip()
        t = _LEAD_COUNT.sub("", t)
        while True:
            n = _TRAIL_CLOCK.sub("", t)
            if n == t:
                break
            t = n
        return " ".join(t.split()).lower()

    @staticmethod
    def _private(cfg: dict, wm: str, aid: str, title: str) -> bool:
        wl = f"{wm} {aid}".lower()
        if any(s and s.lower() in wl for s in config.get(cfg, "tracking.ignore_apps", [])):
            return True
        if _INCOGNITO.search(title):
            return True
        return any(g and fnmatchcase(title.lower(), g.lower()) for g in config.get(cfg, "tracking.redact_title_globs", []))

    @staticmethod
    def classify(window: dict, browser_tab: dict | None, cfg: dict) -> Activity:
        wm, aid = window.get("wm_class") or "", window.get("app_id") or ""
        title = window.get("title") or ""
        wl = f"{wm} {aid}".lower()
        base = {"wm_class": wm or None, "app_id": aid or None, "pid": window.get("pid")}
        if FallbackEnrich._private(cfg, wm, aid, title) or (browser_tab and browser_tab.get("incognito")):
            return Activity("private", "Private", {"app": "private", "track": "foreground"}, "private", True)
        pwa = {k.lower(): v for k, v in config.get(cfg, "tracking.pwa_apps", {}).items()}
        pwa_app = next((v for k, v in pwa.items() if k in wl), None)
        if pwa_app == "teams" or "teams" in wl or (browser_tab and "teams." in str(browser_tab.get("url") or "")):
            return FallbackEnrich._teams(title, base)
        if pwa_app == "outlook":
            return _mk("outlook", "Outlook", "outlook|section=other", {**base, "section": "other"})
        if wm.lower() in ("code", "code-oss", "cursor", "vscodium") or title.endswith("Visual Studio Code"):
            segs = [s.strip() for s in re.sub(r"\s*-\s*Visual Studio Code$", "", title).split(" - ")]
            project = (segs[1] if len(segs) >= 2 else "") or "(none)"
            project = re.sub(r"\s*\(Workspace\)$", "", project) or "(none)"
            return _mk("vscode", f"VS Code · {project}", f"vscode|project={project}",
                       {**base, "project": project, "file": segs[0], "title": title})
        if wl.startswith(("google-chrome", "chrome", "chromium")) or "crx_" in wl:
            if browser_tab and browser_tab.get("url"):
                return FallbackEnrich._site(browser_tab, base, active=True)
            return _mk("chrome", "Chrome (unmatched)", "chrome|unmatched", base)
        if any(t in wl for t in _TERMINALS):
            m = re.search(r"[\w.-]+@[\w.-]+:\s*(\S.*)$", title)
            cwd = m.group(1).strip() if m else "(unknown)"
            return _mk("terminal", f"Terminal · {cwd}", f"terminal|cwd={cwd}", {**base, "cwd": cwd, "title": title})
        key = (wm or aid or "unknown").lower()
        facets = dict(base)
        if title and "outlook" not in key:
            facets["title"] = title
        return _mk("other", wm or aid or "Unknown", f"other|wm={key}", facets)

    @staticmethod
    def _teams(title: str, base: dict) -> Activity:
        t = _LEAD_COUNT.sub("", title)
        m = re.match(r"^Chat\s*\|\s*(?P<c>[^|]+?)(?:\s*\|\s*[^|]+?)?\s*\|\s*Microsoft Teams$", t)
        if m:
            chat = m["c"]
            return _mk("teams", f"Teams · {chat}", f"teams|chat={chat}", {**base, "section": "chat", "chat": chat})
        m = re.match(r"^(?P<a>[^|]+?)\s*\|\s*(?P<b>[^|]+?)(?:\s*\|\s*[^|]+?)?\s*\|\s*Microsoft Teams$", t)
        if m and m["a"].lower() not in _TEAMS_SECTIONS:
            team, ch = m["b"], m["a"]
            return _mk("teams", f"Teams · {team}/{ch}", f"teams|channel={team}/{ch}",
                       {**base, "section": "channel", "team": team, "channel": ch})
        m = re.match(r"^(?P<a>[^|]+?)\s*\|\s*Microsoft Teams$", t)
        if m and m["a"].lower() in _TEAMS_SECTIONS:
            sec = m["a"].lower()
            return _mk("teams", f"Teams · {sec}", f"teams|section={sec}", {**base, "section": sec})
        if m:  # a free-text part: the in-meeting window title
            return _mk("teams", "Teams · meeting", "teams|section=meeting", {**base, "section": "meeting", "meeting": m["a"]})
        return _mk("teams", "Teams · other", "teams|section=other", {**base, "section": "other"})

    @staticmethod
    def _site(tab: dict, base: dict, active: bool) -> Activity:
        url = str(tab.get("url") or "")
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            return _mk("chrome", "Chrome (unmatched)", "chrome|unmatched", base)
        facets = {**base, "domain": host, "host": host}
        if active:
            facets["url"] = _mask_url(url)
            if tab.get("title"):
                facets["page_title"] = tab["title"]
        return _mk("chrome", f"Chrome · {host}", f"chrome|domain={host}", facets)

    @staticmethod
    def classify_tab(tab: dict, window: dict | None, cfg: dict) -> Activity:
        if tab.get("incognito") or not tab.get("url"):
            if tab.get("incognito"):
                return Activity("private", "Private", {"app": "private", "track": "foreground"}, "private", True)
            return _mk("chrome", "Chrome (unmatched)", "chrome|unmatched", {})
        host = (urlsplit(str(tab["url"])).hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in config.get(cfg, "tracking.ignore_domains", [])):
            return Activity("private", "Private", {"app": "private", "track": "foreground"}, "private", True)
        return FallbackEnrich._site(tab, {}, active=bool(tab.get("active")))

    @staticmethod
    def meeting_hint(window: dict, browser_tab: dict | None, cfg: dict) -> dict | None:
        wm, aid, title = window.get("wm_class") or "", window.get("app_id") or "", window.get("title") or ""
        wl = f"{wm} {aid}".lower()
        pwa = {k.lower(): v for k, v in config.get(cfg, "tracking.pwa_apps", {}).items()}
        if "teams" in wl or any(k in wl and v == "teams" for k, v in pwa.items()):
            m = re.match(r"^(?:\(\d+\+?\)\s*)?(?P<x>[^|]+?)\s*\|\s*Microsoft Teams$", title)
            if m and m["x"].strip().lower() not in _TEAMS_SECTIONS and "|" not in m["x"]:
                if title.lower().startswith(("chat |", "chat|")):
                    return None
                x = m["x"].strip()
                return {"app": "teams", "title": x, "strength": "strong" if "meeting" in x.lower() else "weak"}
            return None
        if "zoom" in wl:
            return {"app": "zoom", "title": None, "strength": "strong" if "meeting" in title.lower() else "weak"}
        url = str((browser_tab or {}).get("url") or "")
        host = (urlsplit(url).hostname or "").lower()
        if host == "meet.google.com" and re.search(r"/[a-z]{3}-[a-z]{4}-[a-z]{3}$", url):
            return {"app": "meet", "title": None, "strength": "strong"}
        if host.startswith("teams.") and host.endswith(("microsoft.com", "cloud.microsoft")):
            return {"app": "teams", "title": None, "strength": "weak"}
        return None

    @staticmethod
    def meeting_activity(meeting_app: str, title: str, cfg: dict) -> Activity:
        facets = {"app": "meeting", "track": "meeting", "meeting_app": meeting_app, "meeting": title}
        return Activity("meeting", f"Meeting · {title}", facets, f"meeting|{meeting_app}|{title}")

    @staticmethod
    def pwa_tab_match(window: dict, tab: dict, cfg: dict) -> bool | None:
        return None

    @staticmethod
    def idle_activity() -> Activity:
        return Activity("idle", "Idle", {"app": "idle", "track": "foreground"}, "idle")

    @staticmethod
    def locked_activity() -> Activity:
        return Activity("locked", "Locked", {"app": "locked", "track": "foreground"}, "locked")

    @staticmethod
    def no_focus_activity() -> Activity:
        return Activity("other", "No focused window", {"app": "other", "track": "foreground", "wm_class": "none"},
                        "other|wm=none")

    @staticmethod
    def context_clause(facets: dict) -> dict:
        app = facets.get("app")
        if app == "vscode":
            return {"app": app, "project": facets.get("project")}
        if app in ("chrome", "firefox"):
            return {"app": app, "domain": facets["domain"]} if facets.get("domain") else {"app": app}
        if app == "teams":
            for k in ("chat", "channel", "section"):
                if facets.get(k):
                    return {"app": app, k: facets[k], **({"team": facets["team"]} if k == "channel" else {})}
        if app == "terminal":
            return {"app": app, "cwd": facets.get("cwd")}
        if app == "meeting":
            return {"app": app, "meeting_app": facets.get("meeting_app"), "meeting": facets.get("meeting")}
        if app == "private":
            return {"app": "private"}
        if app == "other":
            return {"app": app, "wm_class": facets.get("wm_class")}
        return {"app": app}


class _Enrich:
    """The enrich functions the sessionizer uses, each resolved independently (explicit > enrich module >
    fallback), so a half-written enrich package degrades function by function instead of breaking tracking."""

    NAMES = ("classify", "classify_tab", "meeting_hint", "meeting_activity", "context_clause", "title_key",
             "idle_activity", "locked_activity", "no_focus_activity", "pwa_tab_match")

    def __init__(self) -> None:
        self.idle_activity = FallbackEnrich.idle_activity
        self.locked_activity = FallbackEnrich.locked_activity
        self.no_focus_activity = FallbackEnrich.no_focus_activity
        self.classify = FallbackEnrich.classify
        self.classify_tab = FallbackEnrich.classify_tab
        self.meeting_hint = FallbackEnrich.meeting_hint
        self.meeting_activity = FallbackEnrich.meeting_activity
        self.context_clause = FallbackEnrich.context_clause
        self.title_key = FallbackEnrich.title_key
        self.pwa_tab_match = FallbackEnrich.pwa_tab_match


def resolve_enrich(enrich: Any = None, classify: Callable | None = None, meeting_hint: Callable | None = None) -> _Enrich:
    mod = enrich
    if mod is None:
        try:  # lazy: the enrich package is written by another engineer and may not exist (or may be half-written)
            mod = importlib.import_module("kiply.enrich")
        except Exception:  # noqa: BLE001
            mod = None
    out = _Enrich()
    if mod is not None:
        for name in _Enrich.NAMES:
            fn = getattr(mod, name, None)
            if callable(fn):
                setattr(out, name, fn)
    if classify is not None:
        out.classify = classify
    if meeting_hint is not None:
        out.meeting_hint = meeting_hint
    return out


# ------------------------------------------------------------------------------------------------- hashing

_HASH_EXCLUDE = frozenset({"pid", "title", "page_title", "wp_hints"})


def facets_hash(facets: dict) -> str:
    """Hash over the facets WITHOUT pid, title, page_title and wp_hints (SPEC 5.1): a changing title (a window title or a
    browser tab's page title) or pid is not a facets change."""
    d = {k: v for k, v in facets.items() if k not in _HASH_EXCLUDE}
    return hashlib.sha1(dumps_json(d).encode("utf-8")).hexdigest()


def make_row_key(kind: str, ctx_key: str, window_id: str, title_key: str, fh: str) -> str:
    return hashlib.sha1("\x1f".join((kind, ctx_key, window_id, title_key, fh)).encode("utf-8")).hexdigest()


def _norm(s: str | None) -> str:
    return " ".join((s or "").split()).casefold()


def is_chrome_family(w: dict, cfg: dict) -> bool:
    """A window whose tabs the browser extension reports: the Chromium family (the classifier's own predicate) or a PWA."""
    wm, aid = (w.get("wm_class") or "").lower(), (w.get("app_id") or "").lower()
    if is_chromium_ident(wm) or is_chromium_ident(aid):
        return True
    both = wm + " " + aid
    return any(pid and pid.lower() in both for pid in config.get(cfg, "tracking.pwa_apps", {}))


def observation(enrich: Any, kind: str, act: Activity, window: dict | None,
                title_fields: tuple[str, ...] = ("title",)) -> dict:
    """What a row stores for ``act`` (app, label, ctx_key, facets, title, the window identity) and its ``row_key``."""
    facets = dict(act.facets) if isinstance(act.facets, dict) else {}
    app = str(act.app or facets.get("app") or "other")
    facets["app"] = str(facets.get("app") or app)
    facets.setdefault("track", "foreground")
    redacted = bool(getattr(act, "redacted", False)) or app == "private"
    title = None
    if redacted:
        for k in ("title", "url", "page_title"):  # defence in depth: a redacted activity stores no text at all
            facets.pop(k, None)
    else:
        if isinstance(facets.get("title"), str):
            facets["title"] = facets["title"][:512]
        for f in title_fields:
            v = facets.get(f)
            if isinstance(v, str) and v:
                title = v[:512]
                break
    ctx = str(act.ctx_key)[:500]
    try:
        tkey = str(enrich.title_key(title or ""))
    except Exception:  # noqa: BLE001
        tkey = FallbackEnrich.title_key(title or "")
    fh = facets_hash(facets)
    wid = None if window is None or window.get("id") is None else str(window["id"])
    # an ignored app is "recorded as Private, nothing else stored" (config.py): its application identity (wm_class, app_id,
    # pid) says as much as its title would (which password manager, which banking app), so it is not stored either
    keep = window is not None and not redacted
    return {"kind": kind, "app": app[:64], "label": str(act.label)[:300], "ctx_key": ctx, "facets": facets,
            "facets_json": dumps_json(facets), "window_id": wid,
            "wm_class": window.get("wm_class") if keep else None,
            "app_id": window.get("app_id") if keep else None,
            "pid": window.get("pid") if keep else None, "title": title, "tkey": tkey, "fh": fh,
            "row_key": make_row_key(kind, ctx, wid or "", tkey, fh)}


def window_span_keys(ident: str, obs: dict) -> tuple[str, str]:
    """``(base, row_key)`` of an open-window span: the base names the window in one context, the row key adds the title."""
    base = hashlib.sha1("\x1f".join((ident, obs["ctx_key"], obs["fh"])).encode("utf-8")).hexdigest()
    return base, hashlib.sha1((base + "\x1f" + obs["tkey"]).encode("utf-8")).hexdigest()


#: Apps a reclassified row may move to: never ``private`` / ``kiply`` (removing text is the scrub's job, not this one's).
_RECLASSIFY_SKIP = frozenset({"other", "private", "kiply", "idle", "locked"})


def reclassify_unrecognised(conn: sqlite3.Connection, cfg: dict, enrich: Any = None) -> int:
    """Classify again the stored rows of an app that was recorded as unrecognised (``other``) and is recognised now.

    The classifier learns window classes over time (VS Code on Wayland reports ``com.microsoft.VSCode``, which an earlier
    version did not know), and history recorded before that would otherwise stay under "Other apps" for good. Foreground
    segments and open-window spans whose window class or app id now maps to a real app get the app, label, ``ctx_key``,
    facets, title and ``row_key`` that tracking would give them today, computed from what the row stored (window class,
    app id and title). The row's times and its window identity are kept, so assignments and pushes, which are by time,
    are unaffected. What is not known for the past is left out: the process id (it may name another process now), the
    window id (no per-window memory from today leaks into old rows) and the current branch of a repository. A row that
    would now be private is left alone. Returns the number of rows rewritten; cheap when there is nothing to do (one
    probe per distinct window class)."""
    e = resolve_enrich(enrich)
    idents = conn.execute(
        "SELECT DISTINCT wm_class, app_id FROM segments WHERE app = 'other' AND (wm_class IS NOT NULL OR app_id IS NOT NULL) "
        "UNION SELECT DISTINCT wm_class, app_id FROM window_spans WHERE app = 'other' "
        "AND (wm_class IS NOT NULL OR app_id IS NOT NULL)").fetchall()
    known = []
    for wm, aid in idents:
        probe = e.classify({"id": None, "wm_class": wm, "app_id": aid, "title": "", "pid": None}, None, cfg)
        if str(getattr(probe, "app", "other")) not in _RECLASSIFY_SKIP:
            known.append((wm, aid))
    if not known:
        return 0
    changed = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for wm, aid in known:
            for table in ("segments", "window_spans"):
                kind_col = "kind" if table == "segments" else "'window'"
                rows = conn.execute(
                    f"SELECT id, {kind_col}, window_id, title, row_key FROM {table} "
                    "WHERE app = 'other' AND wm_class IS ? AND app_id IS ? ORDER BY start_ts", (wm, aid)).fetchall()
                for rid, kind, wid, title, old_key in rows:
                    window = {"id": None, "wm_class": wm, "app_id": aid, "title": title or "", "pid": None}
                    act = e.classify(window, None, cfg)
                    if str(getattr(act, "app", "other")) in _RECLASSIFY_SKIP or getattr(act, "redacted", False):
                        continue
                    if isinstance(act.facets, dict) and "branch" in act.facets:
                        # today's branch, not the one checked out back then (and no work-package hint taken from it)
                        act.facets.pop("branch")
                        hints = act.facets.get("wp_hints")
                        if isinstance(hints, list):
                            act.facets["wp_hints"] = [h for h in hints if not (isinstance(h, dict) and h.get("source") == "branch")]
                    obs = observation(e, kind, act, {**window, "id": wid})
                    if table == "segments":
                        row_key = obs["row_key"]
                    else:
                        row_key = window_span_keys(str(wid), obs)[1]
                    cur = conn.execute(
                        f"UPDATE {table} SET app = ?, label = ?, ctx_key = ?, facets = ?, title = ?, row_key = ? "
                        "WHERE id = ? AND row_key IS ?",
                        (obs["app"], obs["label"], obs["ctx_key"], obs["facets_json"], obs["title"], row_key, rid, old_key))
                    changed += cur.rowcount
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return changed


# ------------------------------------------------------------------------------------------------ row store

COLS: dict[str, tuple[str, ...]] = {
    "segments": ("day", "start_ts", "end_ts", "kind", "app", "label", "ctx_key", "facets", "window_id", "wm_class",
                 "app_id", "pid", "title", "row_key"),
    "window_spans": ("day", "window_id", "start_ts", "end_ts", "app", "label", "ctx_key", "facets", "wm_class", "app_id",
                     "pid", "title", "row_key", "minimized"),
    "tab_spans": ("day", "instance", "browser_window_id", "tab_id", "start_ts", "end_ts", "url", "domain", "title",
                  "window_type", "incognito", "active", "window_focused", "audible", "label", "ctx_key", "facets",
                  "row_key"),
    "meetings": ("day", "start_ts", "end_ts", "app", "title", "label", "ctx_key", "facets", "evidence", "calendar_event",
                 "closed"),
}
_INSERT = {t: "INSERT INTO " + t + " (" + ",".join(c) + ") VALUES (" + ",".join("?" * len(c)) + ")" for t, c in COLS.items()}
_INSERT_ID = {t: "INSERT INTO " + t + " (id," + ",".join(c) + ") VALUES (?," + ",".join("?" * len(c)) + ")"
              for t, c in COLS.items()}
# What a scrub rewrites on every row it touches (a new random row_key; a meeting's ctx_key), so a write that names the
# in-memory value cannot land on a row that was rewritten or deleted under us (RowGone) and re-introduce its old text.
_IDENT = {"segments": "row_key", "window_spans": "row_key", "tab_spans": "row_key", "meetings": "ctx_key"}
_DELETE = {t: "DELETE FROM " + t + " WHERE id = ? AND " + _IDENT[t] + " IS ?" for t in COLS}
_DELETE_ID = {t: "DELETE FROM " + t + " WHERE id = ?" for t in COLS}


@functools.lru_cache(maxsize=256)
def _update_sql(table: str, cols: tuple[str, ...]) -> str:
    allowed = COLS[table]
    if not cols or any(c not in allowed for c in cols):
        raise ValueError("bad column set")
    return "UPDATE " + table + " SET " + ", ".join(c + " = ?" for c in cols) + " WHERE id = ? AND " + _IDENT[table] + " IS ?"


class RowStore:
    """The only writer of the tracker tables. In-memory row dicts mirror the DB columns (plus private ``_`` keys);
    every write appends its inverse to ``undo`` so the sessionizer can roll an event back (late sample replay)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.undo: list[tuple] | None = None
        self.writes = 0

    def _log(self, op: tuple) -> None:
        if self.undo is not None:
            self.undo.append(op)

    def insert(self, table: str, row: dict) -> dict:
        cur = self.conn.execute(_INSERT[table], [row.get(c) for c in COLS[table]])
        row["id"] = cur.lastrowid
        self.writes += 1
        self._log(("del", table, row["id"]))
        return row

    def update(self, table: str, row: dict, **changes: Any) -> None:
        if not changes:
            return
        cols = tuple(changes)
        old = {c: row.get(c) for c in cols}
        ident = _IDENT[table]
        cur = self.conn.execute(_update_sql(table, cols), [*changes.values(), row["id"], row.get(ident)])
        if cur.rowcount != 1:
            raise RowGone(table)
        row.update(changes)
        self.writes += 1
        self._log(("upd", table, row["id"], old, row.get(ident)))

    def delete(self, table: str, row: dict) -> None:
        full = {c: row.get(c) for c in COLS[table]}
        if self.conn.execute(_DELETE[table], (row["id"], row.get(_IDENT[table]))).rowcount != 1:
            raise RowGone(table)
        self.writes += 1
        self._log(("ins", table, row["id"], full))

    def undo_ops(self, ops: list[tuple]) -> None:
        """Revert logged writes, newest first. A row that is gone or was rewritten meanwhile (a scrub) raises RowGone
        instead of restoring old text onto it or re-inserting a row the user asked to remove."""
        for op in reversed(ops):
            kind, table = op[0], op[1]
            if kind == "del":
                n = self.conn.execute(_DELETE_ID[table], (op[2],)).rowcount
            elif kind == "upd":
                old = op[3]
                n = self.conn.execute(_update_sql(table, tuple(old)), [*old.values(), op[2], op[4]]).rowcount
            else:
                n = self.conn.execute(_INSERT_ID[table], [op[2], *[op[3][c] for c in COLS[table]]]).rowcount
            if n != 1:
                raise RowGone(table)
            self.writes += 1

    def advance(self, table: str, row: dict, t: float, head_updates: dict | None = None,
                heads: list[dict] | None = None) -> dict:
        """Extend ``row`` so it ends at ``t``, splitting at local midnights (DST days included). Returns the row that
        now ends at ``t`` (the original, or its last continuation); earlier pieces are appended to ``heads``."""
        t = q(t)
        for _ in range(400):  # a bound: never loop forever on a pathological ts
            end_of_day = row.get("_eod")
            if end_of_day is None:
                end_of_day = row["_eod"] = day_bounds(row["day"])[1]
            if t <= end_of_day or row["start_ts"] >= end_of_day:
                break
            self.update(table, row, end_ts=end_of_day, **(head_updates or {}))
            if heads is not None:
                heads.append(row)
            new = {c: row.get(c) for c in COLS[table]}
            new.update(start_ts=end_of_day, end_ts=end_of_day, day=local_day(end_of_day))
            if "closed" in new:
                new["closed"] = 0
            new.update({k: v for k, v in row.items() if k.startswith("_") and k != "_eod"})
            self.insert(table, new)
            if new["day"] == row["day"]:  # pathological timezone data: stop splitting
                row = new
                break
            row = new
        if t > row["end_ts"]:
            self.update(table, row, end_ts=t)
        return row


# ----------------------------------------------------------------------------------------------- state


class _State:
    """Everything that a late sample may need to rewind. Plain attributes so :meth:`clone` snapshots it; objects that
    are replaced wholesale and never mutated (browser reports, window list, signals, hints) are shared."""

    def __init__(self) -> None:
        self.loaded = False
        self.wm: float | None = None            # newest end_ts already stored by a previous run (duplicate guard)
        self.load_t: float | None = None
        self.prev_ts: float | None = None       # ts of the last processed window sample
        self.cur: dict | None = None            # open segment row
        self.cand: dict | None = None           # pending title / facets change
        self.ctx_id: tuple | None = None
        self.ctx_since: float | None = None
        self.focus: dict | None = None
        self.focus_active = False               # last window sample: a focused window while active (not idle/locked)
        self.last_idle_ms: float | None = None
        self.recent: dict | None = None         # last VS Code / terminal context, for inferring a terminal's cwd
        self.wlist: tuple | None = None
        self.wspans_stale = False               # open window spans were dropped: rebuild them from ``wlist`` next sample
        self.resume_seg: dict | None = None
        self.resume_wspans: dict[str, dict] = {}
        self.resume_tspans: dict[str, dict] = {}
        self.wspans: dict[Any, dict] = {}
        self.tspans: dict[Any, dict] = {}
        self.browser: dict[str, dict] = {}
        self.sig: dict | None = None
        self.hints_w: tuple = ()
        self.hints_b: tuple = ()
        self.hints_b_ts: float | None = None
        self.mt = MeetingState()

    # Attributes that are replaced wholesale and never mutated in place: a snapshot may share them.
    _SHARED = frozenset({"focus", "recent", "wlist", "resume_seg", "sig", "hints_w", "hints_b"})

    def clone(self) -> "_State":
        """A snapshot that a later in-place change cannot reach. Much cheaper than ``copy.deepcopy`` (which walked every
        span row on every event): rows are flat dicts of scalars, and the few nested containers are copied one level.
        ``tests/test_sessionizer.py`` pins this against ``deepcopy`` so a new field cannot silently be shared."""
        new = _State.__new__(_State)
        new.__dict__.update(self.__dict__)
        new.cur = None if self.cur is None else dict(self.cur)
        new.cand = None if self.cand is None else dict(self.cand)
        new.resume_wspans = dict(self.resume_wspans)
        new.resume_tspans = dict(self.resume_tspans)
        new.browser = dict(self.browser)
        for name in ("wspans", "tspans"):
            copied = {}
            for ident, sp in getattr(self, name).items():
                c = dict(sp)
                c["row"] = dict(sp["row"])
                if sp.get("cand") is not None:
                    c["cand"] = dict(sp["cand"])
                copied[ident] = c
            setattr(new, name, copied)
        new.mt = self.mt.clone()
        return new


class _JEntry:
    __slots__ = ("ts", "kind", "payload", "snap", "undo")

    def __init__(self, ts: float, kind: str, payload: dict, snap: _State, undo: list) -> None:
        self.ts, self.kind, self.payload, self.snap, self.undo = ts, kind, payload, snap, undo


# ------------------------------------------------------------------------------------- notification hooks


def _notify_send(title: str, body: str) -> None:
    """Default notifier: ``notify-send`` with a timeout. English text the daemon writes, never a window title, URL, token or
    key; the daily digest (``kiply/digest.py``) adds the labels of its top contexts, the ones the Timeline shows."""
    try:
        subprocess.run(["notify-send", "--app-name=Kiply", "--expire-time=15000", title, body],
                       capture_output=True, timeout=5, check=False, env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("notify-send failed: %s", type(exc).__name__)


def _session_locked() -> bool | None:
    """logind ``LockedHint`` of this session: True/False, or None when it cannot be determined."""
    try:
        r = subprocess.run(["loginctl", "show-session", os.environ.get("XDG_SESSION_ID") or "auto", "-p", "LockedHint",
                            "--value"], capture_output=True, text=True, timeout=3, check=False,
                           env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    v = r.stdout.strip().lower()
    return True if v == "yes" else False if v == "no" else None


# ------------------------------------------------------------------------------------------- sessionizer


class Sessionizer:
    def __init__(self, db_path: str | os.PathLike | None = None, cfg_loader: Callable[[], dict] | None = None,
                 classify: Callable | None = None, meeting_hint: Callable | None = None,
                 clock: Callable[[], float] = time.time, *, mono: Callable[[], float] = time.monotonic, enrich: Any = None,
                 notifier: Callable[[str, str], None] | None = None, lock_check: Callable[[], bool | None] | None = None,
                 calendar: Callable[[float], dict | None] | None = None, strict: bool = False,
                 journal_depth: int = _JOURNAL_DEPTH, journal_horizon_s: float = _JOURNAL_HORIZON_S) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._mono = mono
        self._clk: tuple[float, float] | None = None   # (wall, monotonic) at the previous sample, to see a clock step
        self._cfg_loader = cfg_loader or config.load_cached
        self._e = resolve_enrich(enrich, classify, meeting_hint)
        self._notifier = notifier or _notify_send
        self._lock_check = lock_check or _session_locked
        self._strict = strict
        self._depth = max(1, journal_depth)
        self._horizon = journal_horizon_s
        self._closed = False
        self._conn = self._open(db_path)
        self._store = RowStore(self._conn)
        self._tracker = MeetingTracker(self._store, self._e, calendar)
        self._st = _State()
        self._journal: list[_JEntry] = []
        self._floor_ts = float("-inf")
        self._cfg_ref: dict | None = None  # the config the caches were built with (held: an id() could be reused)
        self._act_cache: dict[tuple, tuple[float, Activity]] = {}
        self._hint_cache: dict[tuple, dict | None] = {}
        self._const: dict[str, dict] = {}
        self._started = clock()
        self._recv_w: float | None = None
        self._recv_b: dict[str, float] = {}
        self._last_sig: tuple[float, dict] | None = None
        self._outage_notified = False
        self._notify_busy = False
        self.stats = {"errors": 0, "malformed": 0, "late_dropped": 0, "stale_dropped": 0, "future_dropped": 0,
                      "reordered": 0, "rows_gone": 0, "storage_busy": 0, "clock_steps": 0}
        self._paused: float | None = None
        self._paused = self._read_paused()
        self._sched_off = False  # outside the tracking schedule at the last check (``_outside_schedule``)
        self._sched_next: tuple | None = None  # (schedule and zone, from, next start): no start lies in [from, next start)

    # ------------------------------------------------------------------------------------------ plumbing
    @staticmethod
    def _open(db_path: str | os.PathLike | None) -> sqlite3.Connection:
        """A connection usable from any thread (guarded by the sessionizer lock). ``db.connect`` is used once so the
        file is created 0600 and migrated by the foundation code."""
        path = str(db_path) if db_path else str(config.db_path())
        if path != ":memory:":
            db.connect(path).close()
        conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("PRAGMA busy_timeout=%d" % BUSY_TIMEOUT_MS)
        if path == ":memory:":
            db.init_db(conn)
        return conn

    def _cfg(self) -> dict:
        cfg = self._cfg_loader()
        if cfg is not self._cfg_ref:
            self._cfg_ref = cfg
            self._act_cache.clear()
            self._hint_cache.clear()
        return cfg

    @contextlib.contextmanager
    def _txn(self):
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            self._conn.execute("COMMIT")

    def _resync(self) -> None:
        """After an unexpected error: drop the in-memory state; the next sample re-reads the open rows from the DB."""
        self._store.undo = None
        try:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        self._st = _State()
        self._journal = []
        self._floor_ts = float("-inf")

    # What the next sample may need that no stored row can give back (it is not in the database).
    _CONTEXT = ("focus", "recent", "wlist", "sig", "hints_w", "hints_b", "hints_b_ts", "last_idle_ms", "browser")

    def _recover_rows_gone(self) -> None:
        """A row we hold open was scrubbed away (or the database refused a write and was rolled back): forget every open
        row and the journal, but keep what the sample stream told us (focus, window list, browser reports, audio), so the
        next sample opens fresh rows instead of stalling until the next full report."""
        old = self._st
        self._resync()
        new = self._st
        for name in self._CONTEXT:
            setattr(new, name, getattr(old, name))
        new.browser = dict(old.browser)
        new.wspans_stale = old.wlist is not None

    def forget_open_rows(self) -> None:
        """Drop every open row (segment, spans, meeting) and the late-sample journal without writing anything. Called
        after a scrub so no stale in-memory copy of scrubbed text can ever be written back."""
        with self._lock:
            if not self._closed:
                self._recover_rows_gone()

    def _journal_reset(self) -> None:
        """A state change that did not come from an event (tick, pause) cannot be rewound: forget the journal."""
        if self._journal:
            self._floor_ts = max(self._floor_ts, self._journal[-1].ts)
        self._journal = []

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> "Sessionizer":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def flush(self) -> None:
        """Everything is already committed per event; this only nudges the WAL so a copy of the DB file is current."""
        with self._lock:
            if self._closed:
                return
            try:
                self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass

    # ----------------------------------------------------------------------------------------- pause
    def _read_paused(self) -> float | None:
        try:
            row = self._conn.execute("SELECT value FROM meta WHERE key = 'paused_until'").fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        try:
            until = float(row[0])
        except (TypeError, ValueError):
            until = 0.0
        if not math.isfinite(until) or until <= self._clock():
            self._write_paused(None)
            return None
        return until

    def _write_paused(self, until: float | None) -> None:
        if until is None:
            self._conn.execute("DELETE FROM meta WHERE key = 'paused_until'")
        else:
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('paused_until', ?)", (repr(float(until)),))

    def _manual_paused(self, now: float) -> bool:
        """A pause the user asked for (``pause``) is running."""
        if self._paused is None:
            return False
        if now >= self._paused:  # an expired pause is cleared
            self._paused = None
            self._write_paused(None)
            return False
        return True

    def _schedule(self) -> schedule_mod.Schedule | None:
        return schedule_mod.from_value(config.get(self._cfg(), "tracking.schedule"))

    def _outside_schedule(self, now: float) -> bool:
        """The tracking schedule (``tracking.schedule``) is on and ``now`` lies outside it. Leaving the schedule is a pause
        that starts by itself: it ends the open rows the same way, so the time outside is a gap, never attributed."""
        sched = self._schedule()
        off = sched is not None and not schedule_mod.inside(sched, now)
        if off != self._sched_off:
            self._sched_off = off
            if off:
                log.info("outside the tracking schedule: nothing is recorded until it starts again")
                self._reset_open()
            else:
                log.info("the tracking schedule started: recording again")
        return off

    def _is_paused(self, now: float) -> bool:
        """Samples are dropped: a pause is running, or the tracking schedule says this is not a time to record."""
        manual = self._manual_paused(now)
        off = self._outside_schedule(now)  # always evaluated: it notices the moment the schedule ends
        return manual or off

    def _next_start(self, sched: schedule_mod.Schedule, ts: float) -> float | None:
        key = (sched, time.timezone, time.altzone, time.tzname)
        cached = self._sched_next
        if cached is not None and cached[0] == key and cached[1] <= ts < cached[2]:
            return cached[2]
        nxt = schedule_mod.next_start(sched, ts)
        if nxt is not None and nxt > ts:
            self._sched_next = (key, ts, nxt)
        return nxt

    def paused_until(self) -> float | None:
        """When recording starts again, or None while it runs: the end of a pause, or the next start of the tracking
        schedule, whichever is later (a pause that ends outside the schedule lasts until the schedule starts)."""
        with self._lock:
            now = self._clock()
            manual = self._manual_paused(now)
            off = self._outside_schedule(now)
            if not manual and not off:
                return None
            until = self._paused if manual else now
            sched = self._schedule()
            if sched is not None:
                nxt = self._next_start(sched, until)
                if nxt is not None:
                    until = nxt
            return until

    def pause_reason(self) -> str | None:
        """Why nothing is recorded now: ``"manual"`` (a pause is running), ``"schedule"`` (outside the tracking schedule) or
        None (recording)."""
        with self._lock:
            now = self._clock()
            manual = self._manual_paused(now)
            off = self._outside_schedule(now)
            return "manual" if manual else "schedule" if off else None

    def pause(self, until_ts: float | None) -> None:
        """Pause until ``until_ts`` (None or a past time = resume). Persisted in ``meta``, so it survives a restart.
        Starting a pause ends the open rows: the pause is a gap, not attributed time."""
        with self._lock:
            now = self._clock()
            if until_ts is None or not math.isfinite(until_ts) or until_ts <= now:
                self._paused = None
                self._write_paused(None)
                return
            self._paused = float(until_ts)
            self._write_paused(self._paused)
            self._reset_open()

    def _reset_open(self) -> None:
        st = self._st
        st.cur = st.cand = None
        st.ctx_id = st.ctx_since = None
        st.wspans, st.tspans, st.browser = {}, {}, {}
        st.hints_w, st.hints_b, st.prev_ts = (), (), None
        st.resume_seg, st.resume_wspans, st.resume_tspans = None, {}, {}
        try:
            self._tracker.close_open(st.mt, self._cfg())
        except Exception as exc:  # noqa: BLE001
            log.warning("closing the meeting on pause failed: %s", type(exc).__name__)
        self._journal_reset()

    def _check_clock(self, now: float) -> None:
        """The wall clock went BACK against the monotonic clock (NTP step, manual change, resume from a bad RTC): every
        later sample is older than what is stored and the late / stale guards would drop an hour of work. Stored history
        is left as it is (it was true when written); the open rows end where they are and recording restarts from the
        new time. A forward step is only a gap, which the gap rule already handles."""
        mono = self._mono()
        prev, self._clk = self._clk, (now, mono)
        if prev is None or (mono - prev[1]) - (now - prev[0]) <= CLOCK_STEP_S:
            return
        self.stats["clock_steps"] += 1
        log.warning("the system clock stepped back by about %d s: stored history is kept, recording restarts at the "
                    "new time", round((mono - prev[1]) - (now - prev[0])))
        try:
            with self._txn():
                self._reset_open()
        except sqlite3.Error as exc:
            log.warning("closing the open rows after a clock step failed: %s", type(exc).__name__)
        self._floor_ts = float("-inf")
        self._st.wm = None
        if self._recv_w is not None:
            self._recv_w = min(self._recv_w, now)
        for inst, ts in self._recv_b.items():
            self._recv_b[inst] = min(ts, now)
        if self._last_sig is not None:
            self._last_sig = (min(self._last_sig[0], now), self._last_sig[1])
        self._started = min(self._started, now)

    # ---------------------------------------------------------------------------------------- ingest
    def on_window_sample(self, payload: dict) -> None:
        with self._lock:
            if self._closed:
                return
            now = self._clock()
            self._check_clock(now)
            s = clean_window_sample(payload)
            if s is None:
                self.stats["malformed"] += 1
                return
            self._recv_w = now
            self._outage_notified = False
            if s["ts"] > now + MAX_FUTURE_S:
                self.stats["future_dropped"] += 1
                return
            if self._is_paused(now):
                return
            self._ingest("w", s)

    def on_browser_sample(self, payload: dict) -> None:
        with self._lock:
            if self._closed:
                return
            now = self._clock()
            self._check_clock(now)
            s = clean_browser_sample(payload)
            if s is None:
                self.stats["malformed"] += 1
                return
            self._recv_b[s["instance"]] = now
            if s["ts"] > now + MAX_FUTURE_S:
                self.stats["future_dropped"] += 1
                return
            if self._is_paused(now):
                return
            self._ingest("b", s)

    def on_signals(self, snap: dict) -> None:
        with self._lock:
            if self._closed:
                return
            now = self._clock()
            self._check_clock(now)
            s = clean_signals(snap, now)
            if s is None:
                self.stats["malformed"] += 1
                return
            self._last_sig = (now, s)
            if s["ts"] > now + MAX_FUTURE_S:
                self.stats["future_dropped"] += 1
                return
            if self._is_paused(now):
                return
            try:
                self._ingest("s", s)
            except StorageUnavailable:
                pass  # the next poll carries the same state; nothing to re-send

    @staticmethod
    def _is_busy(exc: sqlite3.Error) -> bool:
        code = getattr(exc, "sqlite_errorcode", None)
        if code is not None:
            return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        return "locked" in str(exc).lower() or "busy" in str(exc).lower()

    def _ingest(self, kind: str, s: dict) -> None:
        """Store one sample. Three kinds of failure, three outcomes:

        * a row we hold was scrubbed away (RowGone): drop the open rows and apply the sample once more on fresh state;
        * the database is busy (another writer holds it past the short timeout): nothing was stored and the sender can
          still re-send, so raise StorageUnavailable instead of swallowing the sample;
        * anything else is a poisoned sample: count it, resync, and return normally (a 500 would be retried forever)."""
        retried = False
        while True:
            try:
                cfg = self._cfg()
                with self._txn():
                    self._place(kind, s, cfg)
                return
            except RowGone as exc:
                self.stats["rows_gone"] += 1
                log.info("%s sample: an open %s row was removed by a scrub; starting fresh rows", kind, exc)
                self._recover_rows_gone()
                if not retried:
                    retried = True
                    continue
                failure: Exception = exc
            except sqlite3.OperationalError as exc:
                if not self._is_busy(exc):
                    failure = exc
                else:
                    self.stats["storage_busy"] += 1
                    log.warning("%s sample not stored: the database is busy", kind)
                    self._recover_rows_gone()  # the transaction was rolled back; the memory must follow
                    raise StorageUnavailable("database is busy") from exc
            except Exception as exc:  # noqa: BLE001 - a poisoned sample must not become a 500 that the collector retries forever
                failure = exc
            self.stats["errors"] += 1
            log.warning("%s sample failed: %s", kind, type(failure).__name__)
            self._resync()
            if self._strict:
                raise failure
            return

    def _place(self, kind: str, s: dict, cfg: dict) -> None:
        ts = s["ts"]
        if ts < self._floor_ts:
            self.stats["late_dropped"] += 1
            return
        if self._journal and ts < self._journal[-1].ts:
            self._place_late(kind, s, cfg)
        else:
            self._apply(kind, s, cfg)

    def _snapshot(self) -> _State:
        return self._st.clone()

    def _apply(self, kind: str, s: dict, cfg: dict, replay: bool = False) -> None:
        snap = self._snapshot()
        undo: list[tuple] = []
        self._store.undo = undo
        try:
            if kind == "w":
                if self._w_apply(s, cfg) and not replay:
                    self.stats["stale_dropped"] += 1  # a replay of the same event must not count it twice
            elif kind == "b":
                self._b_apply(s, cfg)
            else:
                self._s_apply(s, cfg)
        finally:
            self._store.undo = None
        self._journal.append(_JEntry(s["ts"], kind, s, snap, undo))
        while len(self._journal) > self._depth or (
                len(self._journal) > 1 and self._journal[-1].ts - self._journal[0].ts > self._horizon):
            ev = self._journal.pop(0)
            self._floor_ts = max(self._floor_ts, ev.ts)

    def _place_late(self, kind: str, s: dict, cfg: dict) -> None:
        """Insert an out-of-order event in ts order: undo the later events (SQL and memory), apply this one, replay."""
        j = self._journal
        idx = bisect_right([e.ts for e in j], s["ts"])
        tail = j[idx:]
        for e in reversed(tail):
            self._store.undo_ops(e.undo)
        self._st = tail[0].snap
        del j[idx:]
        self.stats["reordered"] += 1
        self._apply(kind, s, cfg)
        for e in tail:
            self._apply(e.kind, e.payload, cfg, replay=True)

    # ------------------------------------------------------------------------------------- loading
    def _ensure_loaded(self, t: float, cfg: dict) -> None:
        """Restart handling (SPEC 5.1): remember the rows a previous run left open so the first matching sample can
        continue them. Nothing is adopted here; adoption needs the first sample's row_key and ts.

        The first event after a restart may be a queued replay that is OLDER than what the previous run stored (the
        collector re-sends its queue): continuity is then judged from the stored data's own end, not from that stale ts,
        otherwise the first genuinely new sample would never find the rows to continue."""
        st = self._st
        if st.loaded:
            return
        st.loaded = True
        gap = float(config.get(cfg, "tracking.max_gap_s", 20))
        conn = self._conn
        row = conn.execute("SELECT * FROM segments ORDER BY end_ts DESC, id DESC LIMIT 1").fetchone()
        open_meeting_end = conn.execute("SELECT MAX(end_ts) FROM meetings WHERE closed = 0 AND app != 'manual'").fetchone()[0]
        newest = max(row["end_ts"] if row is not None else t, open_meeting_end if open_meeting_end is not None else t)
        # Stored data that ends in the future of the wall clock: the clock was stepped back while the daemon was down.
        # It is not a replay to deduplicate against nor a row to continue; it only has to be closed.
        stepped = newest > self._clock() + CLOCK_STEP_S
        lt = t if stepped else max(t, newest)
        st.load_t = lt
        if row is not None and not stepped:
            st.wm = row["end_ts"]
            if -1.0 <= lt - row["end_ts"] <= gap:
                st.resume_seg = dict(row)
        for table, attr, window in (("window_spans", "resume_wspans", gap), ("tab_spans", "resume_tspans", BROWSER_EXPIRY_S)):
            found: dict[str, dict] = {}
            for r in conn.execute("SELECT * FROM " + table + " WHERE end_ts >= ? ORDER BY id LIMIT 5000", (lt - window,)):
                found[r["row_key"]] = dict(r)
            setattr(st, attr, found)
        self._tracker.load(st.mt, conn, lt, cfg)

    # -------------------------------------------------------------------------- window sample logic
    def _const_obs(self, kind: str) -> dict:
        """The idle / locked / no-focus observations come from enrich (one owner of ctx_key and facets) and are built
        once. A broken enrich falls back to the built-in definition so tracking never stops."""
        obs = self._const.get(kind)
        if obs is None:
            fn_name = {"idle": "idle_activity", "locked": "locked_activity", "nofocus": "no_focus_activity"}[kind]
            act: Any = None
            try:
                act = getattr(self._e, fn_name)()
            except Exception as exc:  # noqa: BLE001
                log.warning("%s failed: %s", fn_name, type(exc).__name__)
            if not all(hasattr(act, a) for a in ("app", "label", "facets", "ctx_key")):
                act = getattr(FallbackEnrich, fn_name)()
            obs = self._obs_from_activity("active" if kind == "nofocus" else kind, act, None)
            obs["prov"] = False
            self._const[kind] = obs
        return obs

    def _classify(self, w: dict, tab: dict | None, cfg: dict) -> Activity:
        try:
            act = self._e.classify(w, tab, cfg)
            if isinstance(act, Activity) or all(hasattr(act, a) for a in ("app", "label", "facets", "ctx_key")):
                return act
        except Exception as exc:  # noqa: BLE001
            log.warning("classify failed: %s", type(exc).__name__)
        wm = (w.get("wm_class") or w.get("app_id") or "unknown").lower()
        return Activity("other", wm, {"app": "other", "track": "foreground", "wm_class": wm}, f"other|wm={wm}")

    def _obs_from_activity(self, kind: str, act: Activity, window: dict | None,
                           title_fields: tuple[str, ...] = ("title",)) -> dict:
        return observation(self._e, kind, act, window, title_fields)

    def _browser_connected(self, t: float) -> bool:
        return any(t - rep["ts"] <= BROWSER_EXPIRY_S for rep in self._st.browser.values())

    def _join(self, w: dict, t: float, focused_only: bool, cfg: dict | None = None) -> tuple[dict | None, bool]:
        """Browser join (SPEC 5.1): the active tab whose title is contained in the GNOME window title, from the most
        recent report (<= 90 s old). A Teams or Outlook PWA window has no page title (the desktop names it after the app),
        so it is joined to the active tab of a browser ``app`` window that holds a page of that app (:meth:`_join_pwa`).
        Returns (tab dict | None, browser source connected)."""
        fresh = sorted(((rep["ts"], inst, rep) for inst, rep in self._st.browser.items()
                        if t - rep["ts"] <= BROWSER_EXPIRY_S), key=lambda x: -x[0])
        if not fresh:
            return None, False
        gt = _norm(w.get("title"))
        if gt:
            for _, inst, rep in fresh:
                fw = rep["focused_window_id"]
                for bw in rep["windows"]:
                    if focused_only and (fw is None or bw["id"] != fw):
                        continue
                    for tab in bw["tabs"]:
                        tt = _norm(tab["title"])
                        if not tab["active"] or not tt:
                            continue
                        if gt.startswith(tt) or (len(tt) >= 3 and tt in gt):
                            return ({"url": tab["url"], "title": tab["title"], "window_type": bw["type"],
                                     "incognito": bw["incognito"], "audible": tab["audible"], "instance": inst,
                                     "label": rep["label"], "active": True, "mail": tab.get("mail")}, True)
        if cfg is not None:
            return self._join_pwa(w, fresh, focused_only, cfg), True
        return None, True

    def _join_pwa(self, w: dict, fresh: list, focused_only: bool, cfg: dict) -> dict | None:
        """The tab of a Teams / Outlook PWA window. For the focused window only the browser window that has focus counts (the
        desktop's focused window and the browser's are the same window); for the others, the first ``app`` window whose
        active page belongs to that app. Nothing here looks at a title: the decision is the window type and the page's host."""
        for _, inst, rep in fresh:
            fw = rep["focused_window_id"]
            for bw in rep["windows"]:
                if bw["type"] != "app" or (focused_only and (fw is None or bw["id"] != fw)):
                    continue
                tab = next((tb for tb in bw["tabs"] if tb["active"]), None)
                if tab is None or self._e.pwa_tab_match(w, tab, cfg) is not True:
                    continue
                return {"url": tab["url"], "title": tab["title"], "window_type": bw["type"], "incognito": bw["incognito"],
                        "audible": tab["audible"], "instance": inst, "label": rep["label"], "active": True,
                        "mail": tab.get("mail")}
        return None

    def _classify_focus(self, w: dict, t: float, cfg: dict) -> tuple[Activity, bool]:
        """Classify the focused window. The second value is True for a *provisional* result: a Chrome window of a
        connected browser whose tab could not be joined yet. GNOME reports the new title before the extension reports
        the tab switch, so for a moment every tab switch looks "unmatched"."""
        st = self._st
        tab = None
        connected = False
        w = dict(w)
        chrome = is_chrome_family(w, cfg)
        if chrome:
            tab, connected = self._join(w, t, True, cfg)
            w["_browser_connected"] = connected  # enrich decides: unmatched while connected => no title stored
        rec = st.recent
        if rec is not None and 0 <= t - rec["ts"] <= RECENT_REPO_S:
            w["_recent_repo"] = {k: v for k, v in rec.items() if k != "ts"} | {"age_s": t - rec["ts"]}
        act = self._classify(w, tab, cfg)
        prov = chrome and connected and tab is None and str(act.ctx_key).endswith("|unmatched")
        return act, prov

    def _note_recent(self, act: Activity, t: float) -> None:
        """Remember the last real VS Code / IDE / terminal context: a terminal whose working directory cannot be read is
        attributed to it for up to RECENT_REPO_S. A context that was itself inferred is never passed on."""
        facets = act.facets if isinstance(act.facets, dict) else {}
        if act.app not in ("vscode", "ide", "terminal") or getattr(act, "redacted", False):
            return
        if str(act.label).endswith("(inferred)"):
            return
        cwd = facets.get("cwd") if act.app == "terminal" else None
        if isinstance(cwd, str) and cwd.startswith("("):  # "(unknown)"
            cwd = None
        repo = facets.get("repo_path")
        if not isinstance(cwd, str) and not isinstance(repo, str):
            return
        rec: dict[str, Any] = {"ts": t}
        if isinstance(cwd, str):
            rec["cwd"] = cwd
        if isinstance(repo, str):
            rec["repo_path"] = repo
        if isinstance(facets.get("branch"), str):
            rec["branch"] = facets["branch"]
        self._st.recent = rec

    def _observe(self, s: dict, t: float, cfg: dict) -> dict:
        st = self._st
        st.focus_active = False
        if s["locked"]:  # stops attribution even though focus still names a window
            return self._const_obs("locked")
        thr_ms = float(config.get(cfg, "tracking.idle_threshold_s", 300)) * 1000.0
        if s["idle_ms"] is not None and s["idle_ms"] > thr_ms:
            return self._const_obs("idle")
        if s["focus"] is None:
            return self._const_obs("nofocus")
        st.focus_active = True
        act, prov = self._classify_focus(s["focus"], t, cfg)
        self._note_recent(act, t)
        obs = self._obs_from_activity("active", act, s["focus"])
        obs["prov"] = prov
        return obs

    def _row_from_obs(self, obs: dict, start: float) -> dict:
        return {"day": local_day(start), "start_ts": start, "end_ts": start, "kind": obs["kind"], "app": obs["app"],
                "label": obs["label"], "ctx_key": obs["ctx_key"], "facets": obs["facets_json"],
                "window_id": obs["window_id"], "wm_class": obs["wm_class"], "app_id": obs["app_id"], "pid": obs["pid"],
                "title": obs["title"], "row_key": obs["row_key"], "_fh": obs["fh"], "_tk": obs["tkey"],
                "_facets": obs["facets"]}

    def _seg_open(self, obs: dict, start: float) -> None:
        st = self._st
        row = self._store.insert("segments", self._row_from_obs(obs, q(start)))
        st.cur = row
        if st.ctx_id != (obs["ctx_key"], obs["kind"]):
            st.ctx_id, st.ctx_since = (obs["ctx_key"], obs["kind"]), row["start_ts"]

    def _seg_close(self, row: dict, end: float) -> None:
        """Set the row's end (shrinking or extending across midnight); a row with no duration is deleted."""
        end = q(end)
        if end > row["end_ts"]:
            row = self._store.advance("segments", row, end)
        elif end < row["end_ts"]:
            self._store.update("segments", row, end_ts=max(end, row["start_ts"]))
        if row["end_ts"] - row["start_ts"] <= 0:
            self._store.delete("segments", row)

    def _seg_refresh(self, cur: dict, obs: dict) -> None:
        """Same row_key: the row keeps the latest raw allowed title (spinner glyphs, clocks and counters fold in)."""
        if (obs["title"] != cur["title"] or obs["pid"] != cur["pid"] or obs["facets_json"] != cur["facets"]
                or obs["label"] != cur["label"]):
            self._store.update("segments", cur, title=obs["title"], pid=obs["pid"], facets=obs["facets_json"],
                               label=obs["label"])
            cur["_facets"] = obs["facets"]

    def _seg_confirm(self, cand: dict, obs: dict, t: float) -> None:
        """A pending change persisted long enough: the new row starts when the new state FIRST appeared."""
        st = self._st
        cur = st.cur
        assert cur is not None
        since = max(cand["since"], cur["start_ts"])
        self._seg_close(cur, since)
        st.cur = None
        self._seg_open(obs, since)
        st.cur = self._store.advance("segments", st.cur, t)  # type: ignore[arg-type]

    def _seg_step(self, obs: dict, t: float, cfg: dict, idle_ms: float | None) -> None:
        st = self._st
        gap = float(config.get(cfg, "tracking.max_gap_s", 20))
        cur = st.cur
        if cur is None:
            r = st.resume_seg
            if r is not None and r["row_key"] == obs["row_key"] and 0 <= t - r["end_ts"] <= gap:
                cur = dict(r)  # restart: continue the stored row
                cur.update(_fh=obs["fh"], _tk=obs["tkey"], _facets=obs["facets"])
                st.cur = self._store.advance("segments", cur, t)
                st.ctx_id, st.ctx_since = (obs["ctx_key"], obs["kind"]), cur["start_ts"]
                self._seg_refresh(st.cur, obs)
            else:
                self._seg_open(obs, t)
            st.cand = None
            return
        cand = st.cand
        t_change = t  # when the new state began; earlier than t only for a provisional candidate that was resolved
        if cand is not None:
            if obs["row_key"] == cand["row_key"]:
                if t - cand["since"] >= cand["thr"]:
                    self._seg_confirm(cand, obs, t)
                    st.cand = None
                    return
                cand["obs"] = obs
                st.cur = self._store.advance("segments", cur, t)  # a flicker so far: folds into the current row
                return
            if t - cand["since"] >= cand["thr"]:
                self._seg_confirm(cand, cand["obs"], t)  # it lasted until now, so it was a real state
                st.cand = None
                cur = st.cur
                assert cur is not None
            else:
                if (cand.get("prov") and not obs.get("prov") and obs["window_id"] is not None
                        and obs["window_id"] == cand["obs"]["window_id"]):
                    t_change = cand["since"]  # the browser report resolved it: the new tab began at the title change
                st.cand = None
        if obs["row_key"] == cur["row_key"]:
            self._seg_refresh(cur, obs)
            st.cur = self._store.advance("segments", cur, t)
            return
        if obs["kind"] == "idle" and cur["kind"] == "active":
            # Retroactive trim: the user's last input was idle_ms ago. Never before this row's own start.
            trim = min(max(t - (idle_ms or 0.0) / 1000.0, cur["start_ts"]), t)
            self._seg_close(cur, trim)
            st.cur = None
            self._seg_open(obs, trim)
            st.cur = self._store.advance("segments", st.cur, t)  # type: ignore[arg-type]
            return
        if obs["kind"] == cur["kind"] and obs["ctx_key"] == cur["ctx_key"]:
            pure_title = obs["window_id"] == cur["window_id"] and obs["fh"] == cur["_fh"]
            st.cand = {"row_key": obs["row_key"], "since": t_change,
                       "thr": TITLE_PERSIST_S if pure_title else MIN_ROW_S, "obs": obs}
            st.cur = self._store.advance("segments", cur, t)
            return
        if obs.get("prov") and cur["kind"] == "active" and obs["kind"] == "active":
            # Probably the browser report lagging a tab switch: keep the old row until it resolves (or PROVISIONAL_S
            # passes, when "unmatched" is confirmed from the moment it appeared).
            st.cand = {"row_key": obs["row_key"], "since": t, "thr": PROVISIONAL_S, "obs": obs, "prov": True}
            st.cur = self._store.advance("segments", cur, t)
            return
        # ctx_key or kind changed: immediate, and kept however short
        self._seg_close(cur, t_change)
        st.cur = None
        self._seg_open(obs, t_change)
        if t_change < t:
            st.cur = self._store.advance("segments", st.cur, t)  # type: ignore[arg-type]

    def _extend_open(self, t: float, segment: bool = True) -> None:
        """The previous state held until t (shutdown heartbeat, or a sample that changes nothing)."""
        st = self._st
        if segment and st.cur is not None:
            st.cur = self._store.advance("segments", st.cur, t)
        for sp in st.wspans.values():
            sp["row"] = self._store.advance("window_spans", sp["row"], t)

    def _w_break(self) -> None:
        """A gap longer than max_gap_s: open rows keep their end_ts (the last sample); nothing more is attributed."""
        st = self._st
        st.cur = st.cand = None
        st.ctx_id = st.ctx_since = None
        st.wspans = {}
        st.hints_w = ()
        st.prev_ts = None

    def _w_apply(self, s: dict, cfg: dict) -> bool:
        """Returns True when the sample was dropped as a stale duplicate of a previous run."""
        st = self._st
        t = s["ts"]
        self._ensure_loaded(t, cfg)
        gap = float(config.get(cfg, "tracking.max_gap_s", 20))
        if st.prev_ts is None and st.wm is not None and t <= st.wm:
            return True  # already stored by a previous run (a replayed duplicate)
        if st.prev_ts is not None and t - st.prev_ts > gap:
            self._w_break()
        if s["reason"] == "shutdown":
            # The collector is going away. Its focus:null / windows:[] describe nothing real, so ignore them: a
            # startup right after it (GNOME's first-lock rebase) is continuity, a real shutdown ends via the gap rule.
            if s["locked"]:
                # GNOME rebases extensions at the first lock of a session and says goodbye with locked=true: the user
                # locked the screen now, so attribution stops here (and a locked row simply carries on).
                st.focus_active = False
                self._seg_step(self._const_obs("locked"), t, cfg, s["idle_ms"])
                self._extend_open(t, segment=False)
            else:
                self._extend_open(t)
            st.prev_ts = t
            st.wm = max(st.wm if st.wm is not None else t, t)
            return False
        if s["windows"] is not None:
            st.wlist = s["windows"]
        st.focus = s["focus"]
        st.last_idle_ms = s["idle_ms"]
        obs = self._observe(s, t, cfg)
        self._seg_step(obs, t, cfg, s["idle_ms"])
        self._spans_w(s, t, cfg)
        st.prev_ts = t
        st.wm = max(st.wm if st.wm is not None else t, t)
        st.resume_seg = None
        if s["windows"] is not None:
            st.resume_wspans = {}
        self._hints_w(t, cfg)
        self._mt_step(t, cfg)
        return False

    # ------------------------------------------------------------------------------------- spans
    def _classify_cached(self, w: dict, tab: dict | None, connected: bool, t: float, cfg: dict) -> Activity:
        # Everything classify can see is part of the key. In particular ``incognito``: a private tab that shares its URL
        # and title with an earlier normal one must not be served that tab's (storable) classification.
        key = (w["id"], w["wm_class"], w["app_id"], w["title"], w["pid"], connected,
               None if tab is None else tuple(sorted(tab.items())))
        hit = self._act_cache.get(key)
        if hit is not None and abs(t - hit[0]) <= ACT_CACHE_TTL_S:
            return hit[1]
        w2 = w
        if is_chrome_family(w, cfg):
            w2 = dict(w)
            w2["_browser_connected"] = connected
        act = self._classify(w2, tab, cfg)
        if len(self._act_cache) >= _CACHE_MAX:
            self._act_cache.clear()
        self._act_cache[key] = (t, act)
        return act

    def _wspan_obs(self, w: dict, t: float, cfg: dict) -> dict:
        tab, connected = (None, False)
        if is_chrome_family(w, cfg):
            tab, connected = self._join(w, t, False, cfg)
            if tab is not None and "mail" in tab:  # the inventory of open windows keeps an Outlook window's section, not its message
                tab = {k: v for k, v in tab.items() if k != "mail"}
        obs = self._obs_from_activity("window", self._classify_cached(w, tab, connected, t, cfg), w)
        ident = str(w["id"])
        base, row_key = window_span_keys(ident, obs)
        cols = {"window_id": ident, "app": obs["app"], "label": obs["label"], "ctx_key": obs["ctx_key"],
                "facets": obs["facets_json"], "wm_class": obs["wm_class"], "app_id": obs["app_id"], "pid": obs["pid"],
                "title": obs["title"], "row_key": row_key, "minimized": 1 if w["minimized"] else 0}
        return {"ident": ident, "base": base, "tkey": obs["tkey"], "row_key": row_key, "cols": cols,
                "mutable": {k: cols[k] for k in ("label", "facets", "pid", "title", "minimized", "wm_class", "app_id")}}

    def _span_row(self, table: str, o: dict, start: float) -> dict:
        row = dict(o["cols"])
        row.update(day=local_day(start), start_ts=q(start), end_ts=q(start))
        return self._store.insert(table, row)

    def _span_cut(self, table: str, row: dict, end: float) -> None:
        end = q(end)
        if end < row["end_ts"]:
            self._store.update(table, row, end_ts=max(end, row["start_ts"]))
        if row["end_ts"] - row["start_ts"] <= 0:
            self._store.delete(table, row)

    def _sync_spans(self, table: str, spans: dict, items: dict, t: float, in_scope: Callable[[Any], bool] | None,
                    resume: dict[str, dict], resume_window: float) -> None:
        """Make the open spans of ``table`` equal to ``items`` at time ``t``: vanished ones are closed at ``t``, new
        ones opened (or continued after a restart), a changed identity closes + reopens, and a pure title change
        needs to persist 3 s (same hysteresis as segments)."""
        store = self._store
        for ident in [i for i in spans if (in_scope is None or in_scope(i)) and i not in items]:
            sp = spans.pop(ident)
            sp["row"] = store.advance(table, sp["row"], t)
        for ident, o in items.items():
            sp = spans.get(ident)
            if sp is not None and sp["base"] != o["base"]:
                sp["row"] = store.advance(table, sp["row"], t)
                del spans[ident]
                sp = None
            if sp is None:
                old = resume.pop(o["row_key"], None)
                if old is not None and 0 <= t - old["end_ts"] <= resume_window:
                    row = dict(old)
                else:
                    row = self._span_row(table, o, t)
                sp = spans[ident] = {"row": row, "base": o["base"], "tkey": o["tkey"], "cand": None}
            elif o["tkey"] == sp["tkey"]:
                sp["cand"] = None
            else:
                c = sp["cand"]
                if c is not None and c["tkey"] == o["tkey"]:
                    if t - c["since"] >= TITLE_PERSIST_S:
                        old_row = sp["row"]
                        since = max(c["since"], old_row["start_ts"])
                        self._span_cut(table, old_row, since)
                        sp.update(row=self._span_row(table, o, since), tkey=o["tkey"], cand=None)
                else:
                    sp["cand"] = {"tkey": o["tkey"], "since": t}
            if sp["tkey"] == o["tkey"]:
                changed = {k: v for k, v in o["mutable"].items() if sp["row"].get(k) != v}
                if changed:
                    store.update(table, sp["row"], **changed)
            sp["row"] = store.advance(table, sp["row"], t)

    def _spans_w(self, s: dict, t: float, cfg: dict) -> None:
        st = self._st
        if not config.get(cfg, "tracking.track_open_windows", True):
            st.wspans = {}  # stop tracking: rows keep their end_ts
            return
        windows = s["windows"]
        if windows is None and st.wspans_stale and st.wlist is not None:
            windows = st.wlist  # the open spans were dropped (scrub, storage error): rebuild them from the last list
        if windows is None:  # unchanged list: the open windows are still open
            for sp in st.wspans.values():
                sp["row"] = self._store.advance("window_spans", sp["row"], t)
            return
        st.wspans_stale = False
        gap = float(config.get(cfg, "tracking.max_gap_s", 20))
        items = {}
        for w in windows:
            o = self._wspan_obs(w, t, cfg)
            items[o["ident"]] = o
        self._sync_spans("window_spans", st.wspans, items, t, None, st.resume_wspans, gap)

    def _tab_obs(self, inst: str, label: str | None, bw: dict, tab: dict, focused_id: int | None, t: float,
                 cfg: dict) -> dict:
        tab_in = {"url": tab["url"], "title": tab["title"], "window_type": bw["type"], "incognito": bw["incognito"],
                  "audible": tab["audible"], "instance": inst, "label": label, "active": tab["active"],
                  "id": tab["id"], "pinned": tab["pinned"]}
        key = ("tab", inst, bw["id"], tab["id"], tab["url"], tab["title"], tab["active"], bw["incognito"], bw["type"])
        hit = self._act_cache.get(key)
        if hit is not None and abs(t - hit[0]) <= ACT_CACHE_TTL_S:
            act = hit[1]
        else:
            try:
                act = self._e.classify_tab(tab_in, None, cfg)
            except Exception as exc:  # noqa: BLE001
                log.warning("classify_tab failed: %s", type(exc).__name__)
                act = Activity("other", "Chrome", {"app": "chrome", "track": "foreground"}, "chrome|unmatched")
            if len(self._act_cache) >= _CACHE_MAX:
                self._act_cache.clear()
            self._act_cache[key] = (t, act)
        obs = self._obs_from_activity("tab", act, None, ("title", "page_title"))
        focused = 1 if bw["id"] == focused_id else 0
        ident = (inst, bw["id"], tab["id"])
        base = hashlib.sha1("\x1f".join((inst, str(bw["id"]), str(tab["id"]), obs["ctx_key"], obs["fh"],
                                         str(int(tab["active"])), str(focused), str(int(tab["audible"])), bw["type"],
                                         str(int(bw["incognito"])))).encode("utf-8")).hexdigest()
        row_key = hashlib.sha1((base + "\x1f" + obs["tkey"]).encode("utf-8")).hexdigest()
        facets = obs["facets"]
        redacted = facets.get("app") == "private"
        cols = {"instance": inst, "browser_window_id": bw["id"], "tab_id": tab["id"],
                "url": None if redacted or not isinstance(facets.get("url"), str) else facets["url"][:2048],
                "domain": facets.get("domain") if isinstance(facets.get("domain"), str) else None,
                "title": obs["title"], "window_type": bw["type"], "incognito": 1 if bw["incognito"] else 0,
                "active": 1 if tab["active"] else 0, "window_focused": focused, "audible": 1 if tab["audible"] else 0,
                "label": obs["label"], "ctx_key": obs["ctx_key"], "facets": obs["facets_json"], "row_key": row_key}
        return {"ident": ident, "base": base, "tkey": obs["tkey"], "row_key": row_key, "cols": cols,
                "mutable": {k: cols[k] for k in ("title", "facets", "label")}}

    def _tabs_forget(self, inst: str) -> None:
        st = self._st
        for ident in [i for i in st.tspans if i[0] == inst]:
            del st.tspans[ident]

    def _rejoin(self, t: float, cfg: dict) -> None:
        """A browser report can arrive after the window sample that named its tab (GNOME reports the title first).
        Re-classify the focused Chrome window against the report, so a tab switch is not recorded as "unmatched"."""
        st = self._st
        focus = st.focus
        gap = float(config.get(cfg, "tracking.max_gap_s", 20))
        if (not st.focus_active or focus is None or st.cur is None or st.prev_ts is None or t < st.prev_ts
                or t - st.prev_ts > gap or not is_chrome_family(focus, cfg)):
            return
        act, prov = self._classify_focus(focus, t, cfg)
        obs = self._obs_from_activity("active", act, focus)
        obs["prov"] = prov
        self._seg_step(obs, t, cfg, st.last_idle_ms)
        st.prev_ts = t
        st.wm = max(st.wm if st.wm is not None else t, t)

    def _b_apply(self, s: dict, cfg: dict) -> None:
        st = self._st
        t = s["ts"]
        self._ensure_loaded(t, cfg)
        inst = s["instance"]
        prev = st.browser.get(inst)
        if prev is not None and t - prev["ts"] > BROWSER_EXPIRY_S:
            self._tabs_forget(inst)  # the source was away for longer than the expiry: spans were closed at the last report
        if prev is not None and t < prev["ts"]:
            return  # superseded by a newer report of the same instance
        st.browser[inst] = s
        self._rejoin(t, cfg)
        if config.get(cfg, "tracking.track_tabs", True):
            items = {}
            for bw in s["windows"]:
                for tab in bw["tabs"]:
                    o = self._tab_obs(inst, s["label"], bw, tab, s["focused_window_id"], t, cfg)
                    items[o["ident"]] = o
            self._sync_spans("tab_spans", st.tspans, items, t, lambda i: i[0] == inst, st.resume_tspans,
                             BROWSER_EXPIRY_S)
        else:
            self._tabs_forget(inst)
        self._hints_b(t, cfg)
        self._mt_step(t, cfg)

    # ----------------------------------------------------------------------------------- meetings
    def _hint(self, w: dict, tab: dict | None, connected: bool, cfg: dict) -> dict | None:
        key = (w.get("id"), w.get("wm_class"), w.get("app_id"), w.get("title"), connected,
               None if tab is None else (tab.get("instance"), tab.get("url"), tab.get("title"), tab.get("active"),
                                         _call_cache_key(tab.get("call"))))
        if key in self._hint_cache:
            return self._hint_cache[key]
        w2 = w
        if is_chrome_family(w, cfg):
            w2 = dict(w)
            w2["_browser_connected"] = connected
        try:
            h = self._e.meeting_hint(w2, tab, cfg)
        except Exception as exc:  # noqa: BLE001
            log.warning("meeting_hint failed: %s", type(exc).__name__)
            h = None
        if not isinstance(h, dict) or h.get("strength") not in ("strong", "weak"):
            h = None
        else:
            h = {"app": h.get("app"), "title": h.get("title") if isinstance(h.get("title"), str) else None,
                 "strength": h["strength"], **({"call": True} if h.get("call") is True else {}),
                 **({"key": h["key"][:64]} if isinstance(h.get("key"), str) and h["key"] else {}),
                 **({"weak_name": True} if h.get("weak_name") is True else {})}
        if len(self._hint_cache) >= _CACHE_MAX:
            self._hint_cache.clear()
        self._hint_cache[key] = h
        return h

    def _hints_w(self, t: float, cfg: dict) -> None:
        """Title evidence from the focused window and the LAST non-null windows list (the list is null in samples
        where nothing changed, but those windows are still open)."""
        st = self._st
        focus = st.focus
        wins = list(st.wlist or ())
        if focus is not None:
            wins = [focus if w["id"] == focus["id"] else w for w in wins]
            if not any(w["id"] == focus["id"] for w in wins):
                wins.append(focus)
        connected = self._browser_connected(t)
        out = []
        for w in wins:
            h = self._hint(w, None, connected, cfg)
            if h is not None:
                item = {**h, "focused": focus is not None and w["id"] == focus["id"]}
                # A page title in a browser needs corroboration (meetings.evaluate). A Teams window whose title says
                # "meeting" is the Teams app's own statement and keeps counting without it (SPEC 5.2 strong evidence).
                if is_chrome_family(w, cfg) and not (h["app"] == "teams" and h["strength"] == "strong"):
                    item["room"] = True
                out.append(item)
        st.hints_w = tuple(out)

    def _hints_b(self, t: float, cfg: dict) -> None:
        """Hints of the browser pages: the active or audible tabs, and a tab whose page reports a call wherever it is (a Teams
        tab in the background while the user shares the screen or works in another tab is still in the call). Any other
        tab of a conferencing site is a ``background`` hint: it only says that the call's tab is still open, which keeps a
        running meeting going while the call still uses the microphone or the camera (``meetings.evaluate``)."""
        st = self._st
        out = []
        for inst, rep in st.browser.items():
            if t - rep["ts"] > BROWSER_EXPIRY_S:
                continue
            for bw in rep["windows"]:
                if bw["incognito"]:
                    continue
                for tab in bw["tabs"]:
                    background = not (tab["active"] or tab["audible"] or tab.get("call"))
                    if background and not _conferencing_url(tab["url"]):
                        continue
                    tab_in = {"url": tab["url"], "title": tab["title"], "window_type": bw["type"],
                              "incognito": bw["incognito"], "audible": tab["audible"], "instance": inst,
                              "label": rep["label"], "active": tab["active"], "call": tab.get("call")}
                    h = self._hint(_STUB_WINDOW, tab_in, True, cfg)
                    if h is not None:
                        # a room page needs corroboration (meetings.evaluate); a page that says it is in a call does not
                        out.append({**h, "focused": bw["id"] == rep["focused_window_id"], "room": h.get("call") is not True,
                                    "audible": bool(tab["audible"]), **({"background": True} if background else {})})
        st.hints_b = tuple(out)
        st.hints_b_ts = t

    def _current_hints(self, t: float, cfg: dict) -> list[dict]:
        st = self._st
        gap = float(config.get(cfg, "tracking.max_gap_s", 20))
        w = st.hints_w if st.prev_ts is not None and t - st.prev_ts <= gap else ()
        b = st.hints_b if st.hints_b_ts is not None and t - st.hints_b_ts <= BROWSER_EXPIRY_S else ()
        return [*w, *b]

    def _mt_step(self, t: float, cfg: dict) -> None:
        st = self._st
        ev = meetings_mod.evaluate(self._current_hints(t, cfg), st.sig, now=t)
        self._tracker.observe(st.mt, t, ev, cfg)

    def _s_apply(self, s: dict, cfg: dict) -> None:
        self._ensure_loaded(s["ts"], cfg)
        self._st.sig = s
        self._mt_step(s["ts"], cfg)

    # ------------------------------------------------------------------------------------------ tick
    def tick(self) -> None:
        """Every 1-2 s: forget rows of a vanished source, run the meeting grace timer, and send at most one desktop
        notification per outage. Never raises."""
        try:
            notify = self._tick()
        except RowGone:
            self.stats["rows_gone"] += 1  # a scrub removed an open row: not an error, start from fresh rows
            self.forget_open_rows()
            return
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            log.warning("tick failed: %s", type(exc).__name__)
            return
        if notify:
            self._notify_outage()

    def _tick(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            now = self._clock()
            self._check_clock(now)
            cfg = self._cfg()
            paused = self._is_paused(now)
            st = self._st
            gap = float(config.get(cfg, "tracking.max_gap_s", 20))
            writes0 = self._store.writes
            forgot = False
            # Window source gone: the open row keeps end_ts = its last sample (nothing is attributed to the gap).
            if st.prev_ts is not None and self._recv_w is not None and now - self._recv_w > gap:
                self._w_break()
                forgot = True
            for inst in [i for i in st.browser if now - self._recv_b.get(i, -1e18) > BROWSER_EXPIRY_S]:
                del st.browser[inst]
                self._tabs_forget(inst)
                forgot = True
            if st.loaded and not paused:
                self._mt_step(now, cfg)
            if forgot or self._store.writes != writes0:
                self._journal_reset()
            ref = max(self._recv_w if self._recv_w is not None else 0.0, self._started)
            if paused or now - ref <= OUTAGE_NOTIFY_S:
                self._outage_notified = False
                return False
            if self._outage_notified or self._notify_busy:
                return False
            self._notify_busy = True
            return True

    def _notify_outage(self) -> None:
        """Runs outside the lock (loginctl and notify-send are subprocesses). Only when the session is unlocked."""
        sent = False
        try:
            if self._lock_check() is False:
                self._notifier("Kiply", "No window data has been received for more than 5 minutes, so time is not "
                                            "being tracked. Check that the GNOME extension is enabled.")
                sent = True
        except Exception as exc:  # noqa: BLE001
            log.warning("outage notification failed: %s", type(exc).__name__)
        finally:
            with self._lock:
                self._notify_busy = False
                if sent:
                    self._outage_notified = True

    def notify_user(self, title: str, body: str) -> bool:
        """A desktop notification through the same notifier as the outage one (``notify-send``), for other parts of the
        daemon (the daily digest). Not while the session is locked: answers False so the caller can try again later; True
        once the notifier ran (a failing notifier is logged, not retried). Call it without holding the lock."""
        try:
            if self._lock_check() is True:
                return False
        except Exception as exc:  # noqa: BLE001
            log.warning("lock check failed: %s", type(exc).__name__)
        try:
            self._notifier(title, body)
        except Exception as exc:  # noqa: BLE001
            log.warning("notification failed: %s", type(exc).__name__)
        return True

    # --------------------------------------------------------------------------------------- screenshots
    def capture_target(self) -> dict | None:
        """The activity in front that a screenshot may be taken of (``screenshots.Shooter`` decides when), or None: no
        focused window, idle, locked, paused, a ``private`` activity, or a change that has not settled yet (a pending title
        or tab change, a browser tab not joined yet)."""
        with self._lock:
            st = self._st
            cur = st.cur
            if (cur is None or st.cand is not None or not st.focus_active or cur["kind"] != "active"
                    or cur["app"] == "private" or cur["window_id"] is None or self._is_paused(self._clock())):
                return None
            facets = cur.get("_facets") or {}
            return {"window_id": cur["window_id"], "app": cur["app"], "label": cur["label"], "ctx_key": cur["ctx_key"],
                    "wm_class": cur["wm_class"], "app_id": cur["app_id"], "domain": facets.get("domain"),
                    "since": st.ctx_since if st.ctx_since is not None else cur["start_ts"],
                    "idle_ms": st.last_idle_ms, "meeting": st.mt.cur is not None}

    # --------------------------------------------------------------------------------------- status
    def status(self) -> dict:
        """The ``tracker`` object of ``GET /api/status`` (SPEC 7.1). ``current.assignment`` is a placeholder the
        server fills; ``current.clause`` is None for idle/locked (not assignable)."""
        with self._lock:
            now = self._clock()
            cfg = self._cfg()
            st = self._st
            gap = float(config.get(cfg, "tracking.max_gap_s", 20))
            w_age = None if self._recv_w is None else max(0.0, now - self._recv_w)
            connected = w_age is not None and w_age <= gap
            insts = []
            for inst, recv in self._recv_b.items():
                rep = st.browser.get(inst)
                age = max(0.0, now - recv)
                if age <= BROWSER_EXPIRY_S:
                    insts.append({"instance": inst, "label": rep["label"] if rep else None, "age_s": round(age, 1)})
            b_age = min((i["age_s"] for i in insts), default=None)
            paused = self._is_paused(now)
            sig = self._last_sig[1] if self._last_sig and now - self._last_sig[0] <= meetings_mod.SIGNALS_STALE_S else None

            def names(part: str) -> dict:
                p = sig.get(part) if sig else None
                if not p or p["active"] is not True:
                    return {"active": False, "apps": []}
                seen: list[str] = []
                for a in p["apps"]:
                    n = a["name"] or a["binary"]
                    if n and n not in seen:
                        seen.append(n)
                return {"active": True, "apps": seen}

            cur = st.cur if connected and not paused else None
            current = None
            if cur is not None:
                clause = None
                if cur["kind"] == "active":
                    try:
                        clause = self._e.context_clause(cur.get("_facets") or {})
                    except Exception:  # noqa: BLE001
                        clause = None
                current = {"label": cur["label"], "app": cur["app"], "ctx_key": cur["ctx_key"], "clause": clause,
                           "since": st.ctx_since if st.ctx_since is not None else cur["start_ts"], "assignment": None}
            m = st.mt.cur
            meeting = None
            if m is not None and not paused:
                first = st.mt.chain[0] if st.mt.chain else m
                meeting = {"title": m["title"], "app": m["app"], "since": first["start_ts"]}
            return {"window_source": {"connected": connected, "last_sample_age_s": None if w_age is None else round(w_age, 1)},
                    "browser_source": {"connected": bool(insts), "last_sample_age_s": b_age, "instances": insts},
                    "mic": names("mic"), "camera": names("camera"),
                    "idle": cur is not None and cur["kind"] == "idle",
                    "locked": cur is not None and cur["kind"] == "locked",
                    "current": current, "meeting": meeting}
