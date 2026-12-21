"""The daily digest (``notifications.daily_digest``, docs/SPEC.md section 5.6): one desktop notification a day that sums the day up.

Off by default. At ``notifications.daily_digest_time`` (local, ``HH:MM``) the tracker's ``digest`` helper (``Tracker.digest_once``,
checked every minute) decides once for the day: send, or skip. It is skipped when nothing was tracked (no active time) and, while
the tracking schedule is on, on a day the schedule does not include (no period starts on it). While the session is locked nothing
is decided: the next check tries again, until midnight. The decision is stored in ``meta`` (``digest:last_day``), so a restart
never sends a second one. It goes through the sessionizer's notifier (``notify-send``, the one the outage notification uses).

What it says (English, a few lines): the active time tracked, how much of it is assigned, unassigned and ignored, the three
contexts with the most time (app and context, as the Timeline lists them, cut to 40 characters) and whether assigned time is waiting
to be pushed (the 31 days up to and including that day; the Push view's own range starts the same way but leaves today out).
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from . import config, resolver, schedule, timeutil

TITLE = "Kiply: your day"
TOP_CONTEXTS = 3
LABEL_MAX = 40
READY_DAYS = 31
META_KEY = "digest:last_day"


def due(cfg: dict, now: float) -> str | None:
    """The local day whose digest is due at ``now``: the setting is on and the time of day has come. None otherwise."""
    if config.get(cfg, "notifications.daily_digest", False) is not True:
        return None
    try:
        at = schedule.hhmm_minutes(config.get(cfg, "notifications.daily_digest_time", "18:00"))
    except schedule.ScheduleError:
        return None
    lt = time.localtime(now)
    if lt.tm_hour * 60 + lt.tm_min < at:
        return None
    return timeutil.local_day(now)


def scheduled_day(cfg: dict, day: str) -> bool:
    """False only when the tracking schedule is on and no period of it starts on ``day``."""
    sched = schedule.from_value(config.get(cfg, "tracking.schedule"))
    return sched is None or schedule.covers_day(sched, day)


def last_day(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (META_KEY,)).fetchone()
    return str(row[0]) if row else None


def mark(conn: sqlite3.Connection, day: str) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (META_KEY, day))


def _clip(text: Any) -> str:
    out = " ".join(str(text or "").split())
    return out if len(out) <= LABEL_MAX else out[:LABEL_MAX - 1].rstrip() + "…"


def _context_label(app: Any, ctx: Any) -> str:
    """``VS Code · atlas``: the app, then the context, as the Timeline lists them."""
    app, ctx = str(app or "").strip(), str(ctx or "").strip()
    if not app or not ctx or ctx.startswith(app):
        return ctx or app
    return f"{app} · {ctx}"


def summary(conn: sqlite3.Connection, cfg: dict, day: str, *, enrich: Any = None) -> dict:
    """The figures of ``day``: ``tracked_s`` (active time: assigned + unassigned + ignored), ``assigned_s``, ``unassigned_s``,
    ``ignored_s``, ``top`` (``[{"label", "seconds"}]``, the largest contexts), ``ready_s`` / ``ready_days`` (assigned time not
    pushed yet, over the last :data:`READY_DAYS` days, dismissed days left out)."""
    d = resolver.days_summary(conn, cfg, day, day)[0]
    tracked = d["assigned_s"] + d["unassigned_s"] + d["ignored_s"]
    tree = resolver.activities_tree(conn, cfg, day, day, enrich=enrich)
    nodes = [(n.get("seconds") or 0, _clip(_context_label(g.get("label"), n.get("label")))) for g in tree.get("groups", [])
             for n in g.get("nodes", []) if not n.get("residual")]
    top = [{"label": label, "seconds": secs} for secs, label in sorted(nodes, key=lambda x: (-x[0], x[1])) if secs > 0][:TOP_CONTEXTS]
    recent = resolver.days_summary(conn, cfg, timeutil.add_days(day, -(READY_DAYS - 1)), day)
    ready = [r for r in recent if r["pushable_s"] > 0]
    return {"day": day, "tracked_s": tracked, "assigned_s": d["assigned_s"], "unassigned_s": d["unassigned_s"],
            "ignored_s": d["ignored_s"], "top": top, "ready_s": sum(r["pushable_s"] for r in ready), "ready_days": len(ready)}


def fmt(seconds: float) -> str:
    """``7 h 45 min``, ``2 h``, ``25 min``, ``0 min`` (rounded to the minute)."""
    minutes = int(round(max(0.0, float(seconds)) / 60))
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h} h {m} min"
    return f"{h} h" if h else f"{m} min"


def message(s: dict) -> tuple[str, str]:
    """(title, body) of the notification."""
    parts = f"{fmt(s['assigned_s'])} assigned, {fmt(s['unassigned_s'])} unassigned"
    if s.get("ignored_s", 0) >= 30:
        parts += f", {fmt(s['ignored_s'])} ignored"
    lines = [f"Tracked {fmt(s['tracked_s'])}: {parts}."]
    if s["top"]:
        lines.append("Most time: " + "; ".join(f"{t['label']} {fmt(t['seconds'])}" for t in s["top"]) + ".")
    if s["ready_s"] >= 30:
        over = f" over {s['ready_days']} days" if s["ready_days"] > 1 else ""
        lines.append(f"Ready to push: {fmt(s['ready_s'])} assigned and not pushed yet{over}.")
    else:
        lines.append("Nothing is waiting to be pushed.")
    return TITLE, "\n".join(lines)
