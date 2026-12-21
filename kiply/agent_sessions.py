"""Claude Code sessions, informative only: when a coding agent was working, in which folder, repository and branch.

``kiply hook`` (``claude_code.py``) runs as a Claude Code hook and posts one small event per hook call to
``POST /api/ingest/agent`` (CONTRACT): ``{v, ts, agent, event, cwd, session}``. ``session`` is a keyed hash of Claude
Code's session id (the key, ``<config dir>/agent-salt``, never leaves the machine and the daemon never needs it, so the raw
id cannot be recovered here). The prompt, the transcript and the inputs and outputs of tools are never read, sent or
stored.

Spans (table ``kiply_agent_spans``, owned by this module: SPEC 1 says a module creates its tables itself with
``CREATE TABLE IF NOT EXISTS`` and a ``kiply_`` prefix; ``db.py`` has no migration for it):

* a span is the time Claude was **working** in one session and one folder (and repository and branch): it opens at
  ``UserPromptSubmit`` and closes at ``Stop`` (the answer is finished). ``PostToolUse`` events, sent in the background,
  are heartbeats that extend the open span; a change of folder or branch closes it and opens the next one.
* Between ``Stop`` and the next prompt the session is **idle**: nothing is stored. An answer that is interrupted sends no
  ``Stop``, so ``SessionStart``, ``SessionEnd`` and the next prompt close a span left open **at its last event**, and so
  does inactivity: a span with no event for ``WORKING_TIMEOUT_S`` is closed at its last event as soon as any event
  arrives, and is read as closed there.
* ``cwd`` is resolved to ``repo_path`` / ``project`` / ``branch`` with ``enrich.gitinfo`` (file reads, no subprocess).
* ``day`` is the local day of ``start_ts``; readers clip a span to the day they show (like meetings).

The spans are evidence only (SPEC 5.7, 7.2, 7.7): they never become timeline slices, never count in a total or in
``by_app``, are never assignable and never pushed. ``retention.purge`` deletes and clips them like meetings, and
``retention.scrub`` deletes the rows whose folder, repository or branch contains the text.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from typing import Any

from . import config, timeutil

TABLE = "kiply_agent_spans"
AGENTS = {"claude-code": "Claude Code"}
# hook_event_name values the daemon accepts (CONTRACT); anything else is a 400.
EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd")
WORKING_TIMEOUT_S = 30 * 60   # an open span without any event for this long ended at its last event
LIVE_S = 10 * 60              # an open span whose last event is this recent is drawn up to now (Claude is still working)
MIN_SPAN_S = 1.0              # shorter spans (a prompt answered at once, an interrupted answer) are not shown
MAX_CWD = 1024
MAX_DAY_ROWS = 2000
_SESSION_RE = re.compile(r"[0-9a-f]{16,64}")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]")  # control, line breaks, bidi
# What a ``tracking.ignore_apps`` entry must name to turn an agent off: the start of its name, at least 6 letters, with
# case, spaces, "-" and "_" ignored ("claude", "Claude Code", "claude_code"). A short entry such as "code" (VS Code) does not.
_IGNORE_NAMES = {"claude-code": "claudecode"}
_IGNORE_MIN = 6

_last_event: dict[str, float] = {}   # agent -> server time of the last accepted event (this daemon run only)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kiply_agent_spans ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " day TEXT NOT NULL,"
        " agent TEXT NOT NULL,"
        " session TEXT NOT NULL,"         # keyed hash of the session id, never the id itself
        " cwd TEXT NOT NULL,"
        " repo_path TEXT, project TEXT, branch TEXT,"
        " start_ts REAL NOT NULL,"
        " end_ts REAL NOT NULL,"          # the last event while the span is open
        " closed INTEGER NOT NULL DEFAULT 0,"
        " CHECK (end_ts >= start_ts))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_kiply_agent_spans_time ON kiply_agent_spans (start_ts, end_ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_kiply_agent_spans_open ON kiply_agent_spans (closed, session)")


# --------------------------------------------------------------------------- validation and policy


def clean_cwd(value: Any) -> str | None:
    """An absolute path of at most ``MAX_CWD`` characters without control characters, else None."""
    if not isinstance(value, str) or not value.startswith("/") or len(value) > MAX_CWD or _CTRL_RE.search(value):
        return None
    path = os.path.normpath(value)
    return path if path.startswith("/") else None


def valid_session(value: Any) -> bool:
    return isinstance(value, str) and bool(_SESSION_RE.fullmatch(value))


def ignored(cfg: dict, agent: str = "claude-code") -> bool:
    """True when ``tracking.ignore_apps`` names the agent: ``claude``, ``claude-code``, ``Claude Code`` (never ``code``)."""
    name = _IGNORE_NAMES.get(agent, re.sub(r"[\s_-]+", "", agent.lower()))
    for entry in config.get(cfg, "tracking.ignore_apps", []) or []:
        if not isinstance(entry, str):
            continue
        key = re.sub(r"[\s_-]+", "", entry.lower())
        if len(key) >= _IGNORE_MIN and name.startswith(key):
            return True
    return False


def note_event(agent: str, now: float) -> None:
    _last_event[agent] = now


def last_event(agent: str = "claude-code") -> float | None:
    return _last_event.get(agent)


# --------------------------------------------------------------------------- recording


def _place(cwd: str) -> dict[str, str | None]:
    """``{repo_path, project, branch}`` of a folder; ``project`` is the folder name of the main working tree (a linked
    worktree is named after its repository), or of ``cwd`` itself outside a repository."""
    info = None
    try:
        from .enrich import gitinfo
        info = gitinfo.repo_info(cwd)
    except Exception:  # noqa: BLE001 - an unreadable repository only means no repository facts
        info = None
    if not info:
        return {"repo_path": None, "project": os.path.basename(cwd.rstrip("/")) or cwd, "branch": None}
    main = info.get("main_repo_path") or info.get("repo_path")
    return {"repo_path": info.get("repo_path"), "project": os.path.basename(str(main).rstrip("/")) or None,
            "branch": info.get("branch")}


def _close_stale(conn: sqlite3.Connection, ts: float) -> None:
    conn.execute("UPDATE kiply_agent_spans SET closed = 1 WHERE closed = 0 AND end_ts < ?", (ts - WORKING_TIMEOUT_S,))


def _open(conn: sqlite3.Connection, agent: str, session: str, cwd: str, place: dict, ts: float) -> None:
    conn.execute("INSERT INTO kiply_agent_spans (day, agent, session, cwd, repo_path, project, branch, start_ts, end_ts, closed)"
                 " VALUES (?,?,?,?,?,?,?,?,?,0)",
                 (timeutil.local_day(ts), agent, session, cwd, place["repo_path"], place["project"], place["branch"], ts, ts))


def _close(conn: sqlite3.Connection, span_id: int, end: float) -> None:
    conn.execute("UPDATE kiply_agent_spans SET closed = 1, end_ts = MAX(end_ts, ?) WHERE id = ?", (end, span_id))


def record(conn: sqlite3.Connection, *, agent: str, session: str, event: str, cwd: str, ts: float) -> None:
    """Apply one hook event (already validated) to the spans of its session. One short write transaction."""
    ensure_schema(conn)
    ts = timeutil.q(ts)
    place = _place(cwd) if event in ("UserPromptSubmit", "PostToolUse") else None  # file reads outside the transaction
    conn.execute("BEGIN IMMEDIATE")
    try:
        _close_stale(conn, ts)
        rows = conn.execute("SELECT id, cwd, repo_path, branch, start_ts, end_ts FROM kiply_agent_spans"
                            " WHERE closed = 0 AND session = ? AND agent = ? ORDER BY id DESC", (session, agent)).fetchall()
        for extra in rows[1:]:  # never more than one open span per session
            _close(conn, extra[0], extra[5])
        row = rows[0] if rows else None
        if row is not None and ts < row[4]:
            pass  # an event older than the open span (a late background heartbeat of the previous answer): nothing to do
        elif event == "UserPromptSubmit":
            if row is not None:
                _close(conn, row[0], row[5])  # the previous answer was interrupted: it ended at its last event
            _open(conn, agent, session, cwd, place, ts)
        elif event == "PostToolUse":
            same = row is not None and (row[1], row[2], row[3]) == (cwd, place["repo_path"], place["branch"])
            if same:
                conn.execute("UPDATE kiply_agent_spans SET end_ts = MAX(end_ts, ?) WHERE id = ?", (ts, row[0]))
            elif row is not None:
                _close(conn, row[0], ts)  # another folder or branch from here on
                _open(conn, agent, session, cwd, place, ts)
            else:
                last = conn.execute("SELECT MAX(end_ts) FROM kiply_agent_spans WHERE session = ? AND agent = ?",
                                    (session, agent)).fetchone()[0]
                if last is None or ts > last:  # not a late heartbeat of an answer that already stopped
                    _open(conn, agent, session, cwd, place, ts)
        elif event == "Stop":
            if row is not None:
                _close(conn, row[0], ts)
        elif row is not None:  # SessionStart, SessionEnd: a span still open was interrupted; it ended at its last event
            _close(conn, row[0], row[5])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# --------------------------------------------------------------------------- reading


def _effective_end(end: float, closed: int, now: float) -> float:
    """Where a span ends when it is read: an open span whose last event is recent runs up to now."""
    return max(end, now) if not closed and now - end <= LIVE_S else end


def spans_between(conn: sqlite3.Connection, lo: float, hi: float, *, now: float | None = None,
                  limit: int = 20000) -> list[dict]:
    """Working spans that overlap ``[lo, hi)``, clipped to it, oldest first: ``{id, agent, session, start, end, seconds,
    cwd, repo_path, project, branch, live}``. An open span whose last event is recent runs up to ``now``. Never raises for a
    database without the table (nothing was ever recorded)."""
    now = time.time() if now is None else now
    try:
        rows = conn.execute(
            "SELECT id, agent, session, cwd, repo_path, project, branch, start_ts, end_ts, closed FROM kiply_agent_spans"
            " WHERE start_ts < ? AND (end_ts > ? OR closed = 0) ORDER BY start_ts, id LIMIT ?",
            (hi, lo, limit)).fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for r in rows:
        end = _effective_end(r[8], r[9], now)
        s, e = max(r[7], lo), min(end, hi)
        if e - s < MIN_SPAN_S:
            continue
        out.append({"id": r[0], "agent": r[1], "label": AGENTS.get(r[1], r[1]), "session": r[2][:8],
                    "start": timeutil.q(s), "end": timeutil.q(e), "seconds": round(e - s, 3), "cwd": r[3],
                    "repo_path": r[4], "project": r[5], "branch": r[6], "live": bool(not r[9] and end > r[8])})
    return out


def day_rows(conn: sqlite3.Connection, day: str, *, now: float | None = None) -> list[dict]:
    """The ``agent_sessions`` of ``GET /api/day`` (SPEC 7.2): the working spans of the local ``day``, clipped to it."""
    ds, de = timeutil.day_bounds(day)
    return spans_between(conn, ds, de, now=now, limit=MAX_DAY_ROWS)


def describe(span: dict) -> str:
    """``atlas (task/apex-17-export)``: what the suggestions and the timeline say about a span."""
    name = span.get("project") or os.path.basename(str(span.get("cwd") or "").rstrip("/")) or "a folder"
    return f"{name} ({span['branch']})" if span.get("branch") else str(name)
