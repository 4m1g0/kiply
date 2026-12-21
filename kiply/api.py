"""The HTTP API (docs/SPEC.md sections 6.1, 7 and the ingest CONTRACT): one function per endpoint plus the route table.

The HTTP layer (``server.py``) authenticates, bounds and parses a request, then calls a handler here with a ``Ctx``.
Handlers return ``(status, payload)`` or a ``Download`` and signal every refusal with ``ApiError``; they never write to a
socket. Business logic lives in the modules that own it (resolver, rules, pushplan, ...): this file only validates input,
wires collaborators together and shapes the answer.

Rules the handlers follow:

* **Server-side work-package resolution.** The client may only name a work package by id. Subject, key and project are
  always fetched from OpenProject (GET) and stored from that answer; whatever the client sends in those fields is ignored.
* **Strict input.** Security-relevant flags must be exactly JSON ``true``; dates, ranges, numbers and enums are validated
  here so that a hostile body can never reach SQL or the OpenProject client in an unexpected shape.
* **Nothing secret in answers or logs.** The API key is write-only; errors from OpenProject are cut to 300 characters
  and carry no URL or header.
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import logging
import math
import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable

from . import __version__, calendar_ics, config, db, gitevidence, openproject, proposals, pushplan, resolver, retention, rules, suggest
from . import rulehealth
from . import screenshots
from . import agent_sessions, claude_code
from . import timeutil
from .app import INGEST_RETRY_AFTER_S, RECONCILE_GRACE_S, IngestUnavailable, OpNotConfigured, Tracker
from .enrich.browser import strip_browser_suffix
from .meetings import dumps_json
from .openproject import OPError

log = logging.getLogger("kiply.api")

MAX_BODY_INGEST = 1024 * 1024
MAX_BODY_API = 256 * 1024
MAX_RANGE_DAYS = 400
MAX_PUSH_DAYS = 31
MAX_RANGES = 1000
MAX_WINDOWS = 300
MAX_TABS = 100
MAX_IDLE_MS = 7 * 86400 * 1000
TS_PAST_S = 600.0
TS_FUTURE_S = 5.0
MAX_OP_MESSAGE = 300
MAX_EXPORT_ROWS = 200_000
MAX_BLOCK_S = 24 * 3600
# Ids are bound to SQLite INTEGER columns by sqlite3, which refuses anything beyond 64 bits with an OverflowError (a 500 in
# the old code). OpenProject ids are 32-bit, and so are ours: the bound is the same for every id a client can send.
MAX_ID = 2 ** 31 - 1
# ``GET /api/open?ts=`` is a Unix time in seconds: 2000-01-01 .. 2100-12-31 covers everything the tracker can hold.
OPEN_TS_MIN, OPEN_TS_MAX = 946684800.0, 4133980799.0
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_INSTANCE_RE = re.compile(r"[0-9A-Za-z_-]{1,64}")
_WP_REF_RE = re.compile(r"[0-9]{1,9}|[A-Za-z][A-Za-z0-9_]{0,9}-[0-9]{1,9}")
_CTRL_RE = re.compile("[\\x00-\\x1f\\x7f-\\x9f\u2028\u2029\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")  # control, line-break and bidi characters


# --------------------------------------------------------------------------- plumbing


class ApiError(Exception):
    """An answer ``{"error": {code, message, details}}`` with an HTTP status."""

    def __init__(self, status: int, code: str, message: str, details: dict | None = None,
                 headers: dict | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.details = details or {}
        self.headers = headers or {}


@dataclass
class Download:
    content_type: str
    body: bytes
    filename: str


@dataclass
class Inline:
    """A binary answer shown in the page (a screenshot), not saved as a file."""
    content_type: str
    body: bytes


@dataclass
class Req:
    method: str
    path: str
    query: dict = field(default_factory=dict)
    body: dict = field(default_factory=dict)
    params: tuple = ()


class Ctx:
    """What a handler may use: the tracker, the request, and a lazily opened per-request database connection."""

    def __init__(self, tracker: Tracker, req: Req) -> None:
        self.tracker = tracker
        self.req = req
        self._conn: sqlite3.Connection | None = None
        self._cfg: dict | None = None
        self.authenticated = False  # set by the server for /api/health when a valid ingest token was presented

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = self.tracker.connect()
        return self._conn

    def durable(self) -> sqlite3.Connection:
        """The request's connection with ``synchronous=FULL``, for the handlers that write the push ledger: the claim of a
        push must be on disk before the request that cannot be undone leaves the machine (SPEC 8.8 'COMMIT, and only then
        POST'). Under ``NORMAL`` in WAL mode a power cut can roll back a commit that was acknowledged."""
        if self._conn is None:
            self._conn = self.tracker.connect(durable=True)
        else:
            db.make_durable(self._conn)
        return self._conn

    @property
    def cfg(self) -> dict:
        if self._cfg is None:
            self._cfg = config.load_cached()
        return self._cfg

    @property
    def now(self) -> float:
        return self.tracker.clock()

    @property
    def body(self) -> dict:
        return self.req.body

    @property
    def query(self) -> dict:
        return self.req.query

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def op(self) -> Any:
        try:
            return self.tracker.op_client()
        except OpNotConfigured as exc:
            raise ApiError(400, "op_not_configured", exc.message) from None

    def op_call(self, client: Any, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        """Call an OpenProject client method; every OpenProject failure becomes the API error of SPEC 7.8."""
        try:
            return fn(*args, **kwargs)
        except OPError as exc:
            self.tracker.note_op_failure(client, exc)
            raise op_to_api(exc) from None
        except ValueError as exc:
            raise ApiError(400, "bad_request", _clean(exc, 200)) from None


def _clean(text: Any, limit: int = MAX_OP_MESSAGE) -> str:
    line = " ".join(_CTRL_RE.sub(" ", str(text)).split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def op_to_api(exc: OPError) -> ApiError:
    """SPEC 7.8: 502 ``op_unreachable`` / ``op_auth``, 400 ``op_not_configured``; the message is OpenProject's, cut to 300."""
    message = _clean(exc.message) if str(exc) else ""
    if isinstance(exc, openproject.OPAuthError):
        if exc.code == "not_configured":
            return ApiError(400, "op_not_configured", message or "OpenProject is not configured")
        return ApiError(502, "op_auth", message or "OpenProject rejected the API key")
    if isinstance(exc, openproject.OPPermissionError):
        return ApiError(502, "op_auth", message or "OpenProject refused this request (permission)")
    if isinstance(exc, openproject.OPNotFound):
        return ApiError(404, "wp_not_found", message or "OpenProject does not have that item or it is not visible to you")
    return ApiError(502, "op_unreachable", message or "OpenProject could not be reached")


def push_to_api(exc: pushplan.PushError) -> ApiError:
    return ApiError(exc.status, exc.code, _clean(exc, 500), exc.details)


# --------------------------------------------------------------------------- input validation


def need_day(value: Any, name: str = "date") -> str:
    if not isinstance(value, str) or not _DAY_RE.fullmatch(value):
        raise ApiError(400, "bad_range", f"{name} must be a date like 2026-12-03")
    try:
        d = timeutil.parse_day(value)
    except ValueError:
        raise ApiError(400, "bad_range", f"{name} is not a calendar date") from None
    if not 2000 <= d.year <= 2100:
        raise ApiError(400, "bad_range", f"{name} must be between the years 2000 and 2100")
    return value


def parse_range(frm: Any, to: Any, *, max_days: int = MAX_RANGE_DAYS) -> tuple[str, str]:
    frm, to = need_day(frm, "from"), need_day(to, "to")
    if frm > to:
        raise ApiError(400, "bad_range", "from must not be after to")
    span = (timeutil.parse_day(to) - timeutil.parse_day(frm)).days + 1
    if span > max_days:
        raise ApiError(400, "bad_range", f"the range may cover at most {max_days} days")
    return frm, to


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_id(v: Any) -> bool:
    return _is_int(v) and 0 < v <= MAX_ID


def _id_in_range(v: Any, name: str) -> None:
    """Refuse an integer that no id column can hold; other shapes are left to the check that owns the field."""
    if _is_int(v) and not -MAX_ID <= v <= MAX_ID:
        raise ApiError(400, "bad_request", f"{name} is out of range")


def opt_bool(body: dict, key: str) -> bool | None:
    if key not in body or body[key] is None:
        return None
    if not isinstance(body[key], bool):
        raise ApiError(400, "bad_request", f"{key} must be true or false")
    return body[key]


def opt_int(body: dict, key: str, lo: int, hi: int) -> int | None:
    v = body.get(key)
    if v is None:
        return None
    if not _is_int(v) or not lo <= v <= hi:
        raise ApiError(400, "bad_request", f"{key} must be an integer between {lo} and {hi}")
    return v


def query_int(ctx: Ctx, key: str, default: int, lo: int, hi: int) -> int:
    raw = ctx.query.get(key)
    if raw is None or raw == "":
        return default
    if not re.fullmatch(r"[0-9]{1,9}", raw):
        raise ApiError(400, "bad_request", f"{key} must be a whole number")
    return max(lo, min(hi, int(raw)))


def need_clauses(raw: Any, max_clauses: int = rules.MAX_CLAUSES_APPENDED) -> list:
    """Validate a clause list; ``max_clauses`` is the cap of a stored rule (50) unless the caller passes the per-call cap
    of an assign (``rules.MAX_CLAUSES``), so one limit answers with one error code and message."""
    if not isinstance(raw, list):
        raise ApiError(400, "bad_clauses", "clauses must be a list")
    try:
        rules.validate_clauses(raw, max_clauses)
    except ValueError as exc:
        raise ApiError(400, "bad_clauses", _clean(exc, 200)) from None
    return raw


def need_window(ctx: Ctx, raw: Any) -> dict:
    """``{start, end}``: the time window that limits what the clauses of an assign select (a few days at most)."""
    if not isinstance(raw, dict):
        raise ApiError(400, "bad_range", "window must be an object {start, end}")
    one = need_ranges(ctx, [{"start": raw.get("start"), "end": raw.get("end")}], "window")[0]
    if timeutil.local_day(one["end"] - 1e-3) > timeutil.add_days(timeutil.local_day(one["start"]), MAX_RANGE_DAYS - 1):
        raise ApiError(400, "bad_range", f"the window may cover at most {MAX_RANGE_DAYS} days")
    return {"start": one["start"], "end": one["end"]}


def need_ranges(ctx: Ctx, raw: Any, name: str = "ranges") -> list[dict]:
    """SPEC 6.1: at most 1000 ranges, finite ``start < end`` inside ``[now - retention, now + 1 day]``."""
    if not isinstance(raw, list) or len(raw) > MAX_RANGES:
        raise ApiError(400, "bad_range", f"{name} must be a list of at most {MAX_RANGES} items")
    keep = float(config.get(ctx.cfg, "tracking.retention_days", 180))
    lo, hi = ctx.now - keep * 86400, ctx.now + 86400
    out = []
    for r in raw:
        if not isinstance(r, dict):
            raise ApiError(400, "bad_range", f"each item of {name} must be an object")
        start, end = r.get("start"), r.get("end")
        if not (_is_num(start) and _is_num(end)) or not start < end:
            raise ApiError(400, "bad_range", "each range needs finite numbers with start before end")
        if start < lo or end > hi:
            raise ApiError(400, "bad_range", "a range lies outside the retained period")
        track = r.get("track", "any")
        if track is None:
            track = "any"
        if track not in rules.TRACKS:
            raise ApiError(400, "bad_range", "track must be any, foreground or meeting")
        out.append({"start": float(start), "end": float(end), "track": track})
    return out


def _value_error(exc: ValueError, code: str = "bad_request") -> ApiError:
    return ApiError(400, code, _clean(exc, 300))


# --------------------------------------------------------------------------- work package resolution (server side)


def resolve_wp(ctx: Ctx, wp_field: Any) -> tuple[dict, list[str]]:
    """The client names a work package by id only. Returns ``(wp for rules/manual assignments, warnings)`` built from
    what OpenProject answers; an out-of-scope package is allowed (an assignment is not a write) but warned about."""
    if not isinstance(wp_field, dict) or not _is_id(wp_field.get("id")):
        raise ApiError(400, "bad_request", "wp.id must be a positive integer")
    client = ctx.op()
    wp = ctx.op_call(client, client.get_work_package, wp_field["id"])
    if wp is None:
        raise ApiError(404, "wp_not_found", "That work package does not exist or is not visible to you")
    ctx.tracker.note_op_ok(client)
    remember_wps(ctx, [wp])  # rule health judges a rule's work package by what wp_cache knows of it
    project = wp.get("project") or {}
    clean = {"id": wp["id"], "key": wp.get("key"), "subject": wp.get("subject"),
             "project_id": project.get("id"), "project_name": project.get("name")}
    warnings = [] if wp.get("in_scope") is True else ["out_of_scope"]
    return clean, warnings


def remember_wps(ctx: Ctx, wps: list[dict], mine: bool = False) -> None:
    """Upsert picker results into ``wp_cache`` (a cache: failures are ignored)."""
    try:
        now = ctx.now
        for wp in wps:
            project = wp.get("project") or {}
            can = wp.get("can_log_time")
            closed = wp.get("status_closed")
            data = json.dumps({"status_closed": closed} if isinstance(closed, bool) else {})
            ctx.conn.execute(
                "INSERT INTO wp_cache(id, wp_key, subject, status, type, project_id, project_name, project_identifier,"
                " assignee_me, can_log_time, due_date, data, fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET wp_key=excluded.wp_key, subject=excluded.subject,"
                " status=excluded.status, type=excluded.type, project_id=excluded.project_id,"
                " project_name=excluded.project_name, project_identifier=excluded.project_identifier,"
                " can_log_time=excluded.can_log_time, due_date=excluded.due_date, data=excluded.data,"
                " fetched_at=excluded.fetched_at"
                + (", assignee_me=1" if mine else ""),
                (wp["id"], wp.get("key"), wp.get("subject"), wp.get("status"), wp.get("type"), project.get("id"),
                 project.get("name"), project.get("identifier"), 1 if mine else 0,
                 None if can is None else int(bool(can)), wp.get("due_date"), data, now))
    except (sqlite3.Error, KeyError, TypeError) as exc:
        log.debug("wp_cache update failed: %s", type(exc).__name__)


# --------------------------------------------------------------------------- health, session, ingest


def h_health(ctx: Ctx):
    out = {"ok": True, "version": __version__}
    if ctx.authenticated:
        out["authenticated"] = True
    return 200, out


def _clip_str(v: Any, n: int) -> Any:
    return v[:n] if isinstance(v, str) else v


def _need_ts(ctx: Ctx, body: dict) -> float:
    ts = body.get("ts")
    if not _is_num(ts):
        raise ApiError(400, "bad_payload", "ts must be a number (Unix seconds)")
    now = ctx.now
    if not now - TS_PAST_S <= ts <= now + TS_FUTURE_S:
        raise ApiError(400, "bad_ts", "ts must be within 10 minutes in the past and 5 seconds in the future of the daemon clock")
    return float(ts)


def _window(w: Any) -> dict:
    if not isinstance(w, dict):
        raise ApiError(400, "bad_payload", "a window must be an object")
    return {"id": w.get("id") if isinstance(w.get("id"), (int, str)) and not isinstance(w.get("id"), bool) else None,
            "wm_class": _clip_str(w.get("wm_class"), 256), "app_id": _clip_str(w.get("app_id"), 256),
            "title": _clip_str(w.get("title"), 512) if isinstance(w.get("title"), str) else "",
            "pid": w.get("pid") if _is_int(w.get("pid")) else None,
            "workspace": w.get("workspace") if _is_int(w.get("workspace")) else None,
            "minimized": w.get("minimized") is True}


def _unavailable() -> ApiError:
    """The sample was not stored (out of descriptors, locked or full database): the collectors retry on a 5xx and treat a
    200 as 'stored', so telling them the truth is what keeps the time from being lost without a trace."""
    return ApiError(503, "unavailable", "the sample could not be stored: try again", headers={"Retry-After": str(INGEST_RETRY_AFTER_S)})


def h_ingest_window(ctx: Ctx):
    b = ctx.body
    ts = _need_ts(ctx, b)
    idle = b.get("idle_ms")
    if idle is not None and not (_is_num(idle) and 0 <= idle <= MAX_IDLE_MS):
        raise ApiError(400, "bad_payload", "idle_ms must be null or between 0 and 7 days in milliseconds")
    windows = b.get("windows")
    if windows is not None:
        if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
            raise ApiError(400, "bad_payload", f"windows must be null or a list of at most {MAX_WINDOWS} items")
        windows = [_window(w) for w in windows]
    focus = b.get("focus")
    payload = {"v": 1, "ts": ts, "reason": _clip_str(b.get("reason"), 32) if isinstance(b.get("reason"), str) else "heartbeat",
               "locked": b.get("locked") is True, "idle_ms": idle,
               "focus": None if focus is None else _window(focus), "windows": windows}
    try:
        ctx.tracker.sessionizer.on_window_sample(payload)
    except IngestUnavailable:
        raise _unavailable() from None
    answer = {"ok": True, "server_ts": ctx.now, "paused_until": ctx.tracker.paused_until(),
              "pause_reason": ctx.tracker.pause_reason()}
    shot = ctx.tracker.screenshot_request(ctx.cfg)
    if shot is not None:
        answer["screenshot"] = shot  # the GNOME extension takes it and sends it to /api/ingest/screenshot
    return 200, answer


def h_ingest_screenshot(ctx: Ctx):
    """The screenshot the GNOME extension took for a request in a window-sample answer (``screenshots.Shooter``)."""
    try:
        result = ctx.tracker.accept_screenshot(ctx.body, ctx.cfg)
    except screenshots.Rejected as exc:
        status = 400 if exc.code == "bad_payload" else 409
        raise ApiError(status, exc.code, exc.message) from None
    return 200, {"ok": True, **result}


def h_screenshots(ctx: Ctx):
    """``{"enabled", "usage": {count, bytes, oldest_day}, "screenshots": [...]}``; the list only for ``?day=``."""
    out: dict[str, Any] = {"enabled": screenshots.settings(ctx.cfg)["enabled"], "usage": screenshots.usage(ctx.conn)}
    day = ctx.query.get("day")
    if day is not None:
        out["day"] = need_day(day, "day")
        out["screenshots"] = screenshots.list_day(ctx.conn, out["day"])
    return 200, out


def h_screenshot_image(ctx: Ctx):
    size = ctx.query.get("size", "full")
    if size not in ("full", "thumb"):
        raise ApiError(400, "bad_request", "size must be full or thumb")
    body = screenshots.image(ctx.conn, ctx.tracker.shooter.store, ctx.req.params[0], size == "thumb")
    if body is None:
        raise ApiError(404, "not_found", "no such screenshot")
    return Inline("image/jpeg", body)


def h_screenshots_delete(ctx: Ctx):
    """``{"before": "YYYY-MM-DD"}`` deletes the screenshots of the days before it, ``{"all": true}`` all of them."""
    b = ctx.body
    if b.get("all") is True:
        n = screenshots.delete_all(ctx.conn, ctx.tracker.shooter.store)
    elif b.get("all") is None and "before" in b:
        try:
            n = screenshots.delete_before(ctx.conn, ctx.tracker.shooter.store, need_day(b.get("before"), "before"))
        except ValueError as exc:
            raise _value_error(exc, "bad_request") from None
    else:
        raise ApiError(400, "bad_request", 'send {"before": "YYYY-MM-DD"} or {"all": true}')
    ctx.tracker.shooter.forget()
    return 200, {"deleted": n, "usage": screenshots.usage(ctx.conn)}


def h_ingest_browser(ctx: Ctx):
    b = ctx.body
    ts = _need_ts(ctx, b)
    instance = b.get("instance")
    if not isinstance(instance, str) or not _INSTANCE_RE.fullmatch(instance):
        raise ApiError(400, "bad_payload", "instance must be a UUID string of at most 64 characters")
    windows = b.get("windows")
    if windows is None:
        windows = []
    if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
        raise ApiError(400, "bad_payload", f"windows must be a list of at most {MAX_WINDOWS} items")
    mail_details = config.mail_details(ctx.cfg)
    teams_call = config.get(ctx.cfg, "meetings.enabled", True) is not False  # no meetings, no reason to read the call from the page
    out_windows = []
    for w in windows:
        if not isinstance(w, dict):
            raise ApiError(400, "bad_payload", "a browser window must be an object")
        tabs = w.get("tabs")
        if tabs is None:
            tabs = []
        if not isinstance(tabs, list) or len(tabs) > MAX_TABS:
            raise ApiError(400, "bad_payload", f"a browser window has at most {MAX_TABS} tabs")
        clean_tabs = []
        for t in tabs:
            if not isinstance(t, dict):
                raise ApiError(400, "bad_payload", "a tab must be an object")
            clean_tabs.append({"id": t.get("id") if _is_int(t.get("id")) else None,
                               "index": t.get("index") if _is_int(t.get("index")) else 0,
                               "active": t.get("active") is True, "pinned": t.get("pinned") is True,
                               "audible": t.get("audible") is True,
                               "url": _clip_str(t.get("url"), 2048) if isinstance(t.get("url"), str) else None,
                               "title": _clip_str(t.get("title"), 512) if isinstance(t.get("title"), str) else None,
                               # the open message of a mail page (Outlook, Gmail: subject, recipients) is accepted only while
                               # the user allows it: with the switch off it is dropped here and never reaches the sessionizer
                               "mail": t.get("mail") if mail_details and isinstance(t.get("mail"), dict) else None,
                               # likewise the state of a Teams call (in a call or not, the meeting name) while meetings are on
                               "call": t.get("call") if teams_call and isinstance(t.get("call"), dict) else None})
        out_windows.append({"id": w.get("id") if _is_int(w.get("id")) else None,
                            "type": _clip_str(w.get("type"), 16) if isinstance(w.get("type"), str) else "normal",
                            "focused": w.get("focused") is True, "incognito": w.get("incognito") is True,
                            "state": _clip_str(w.get("state"), 32) if isinstance(w.get("state"), str) else "normal",
                            "tabs": clean_tabs})
    fw = b.get("focused_window_id")
    payload = {"v": 1, "ts": ts, "reason": _clip_str(b.get("reason"), 32) if isinstance(b.get("reason"), str) else "heartbeat",
               "browser": _clip_str(b.get("browser"), 32) if isinstance(b.get("browser"), str) else "chrome",
               "instance": instance, "label": _clip_str(b.get("label"), 128) if isinstance(b.get("label"), str) else None,
               "focused_window_id": fw if _is_int(fw) else None, "windows": out_windows}
    try:
        ctx.tracker.sessionizer.on_browser_sample(payload)
    except IngestUnavailable:
        raise _unavailable() from None
    return 200, {"ok": True, "server_ts": ctx.now, "paused_until": ctx.tracker.paused_until(),
                 "pause_reason": ctx.tracker.pause_reason(),
                 "mail_details": mail_details, "teams_call": teams_call}


MAX_BODY_AGENT = 16 * 1024


def h_ingest_agent(ctx: Ctx):
    """One Claude Code hook event (``kiply hook``, CONTRACT): ``{v, ts, agent, event, cwd, session}``. Informative only
    (``agent_sessions``). Not stored while tracking is paused or when ``tracking.ignore_apps`` names the agent; the answer
    says so with ``stored``. The hook never retries, so a refusal simply drops the event."""
    b = ctx.body
    ts = _need_ts(ctx, b)
    agent = b.get("agent", "claude-code")
    if agent not in agent_sessions.AGENTS:
        raise ApiError(400, "bad_payload", "agent must be claude-code")
    event = b.get("event")
    if event not in agent_sessions.EVENTS:
        raise ApiError(400, "bad_payload", "event must be one of " + ", ".join(agent_sessions.EVENTS))
    if not agent_sessions.valid_session(b.get("session")):
        raise ApiError(400, "bad_payload", "session must be 16-64 lowercase hex characters (a hash, never the session id)")
    cwd = agent_sessions.clean_cwd(b.get("cwd"))
    if cwd is None:
        raise ApiError(400, "bad_payload", f"cwd must be an absolute path of at most {agent_sessions.MAX_CWD} characters")
    paused = ctx.tracker.paused_until()
    is_paused = paused is not None and paused > ctx.now
    stored = not is_paused and not agent_sessions.ignored(ctx.cfg, agent)
    try:
        if stored:
            agent_sessions.record(ctx.conn, agent=agent, session=b["session"], event=event, cwd=cwd, ts=ts)
            agent_sessions.note_event(agent, ctx.now)
        elif is_paused:  # the pause is a gap: a span still open ends at its last event, nothing new is recorded
            agent_sessions.record(ctx.conn, agent=agent, session=b["session"], event="SessionEnd", cwd=cwd, ts=ts)
    except sqlite3.OperationalError:
        raise _unavailable() from None
    return 200, {"ok": True, "server_ts": ctx.now, "paused_until": paused, "stored": stored}


def _pause_target(ctx: Ctx, body: dict) -> float:
    """The end of a requested pause: ``minutes`` (1-1440) or ``until: "tomorrow"`` (the next local midnight)."""
    minutes, until = body.get("minutes"), body.get("until")
    if minutes is not None:
        if not _is_int(minutes) or not 1 <= minutes <= 1440:
            raise ApiError(400, "bad_request", "minutes must be an integer between 1 and 1440")
        return ctx.now + minutes * 60
    if until == "tomorrow":
        return timeutil.next_midnight(ctx.now)
    raise ApiError(400, "bad_request", "send minutes (1-1440), until=\"tomorrow\" or resume")


def h_ingest_pause(ctx: Ctx):
    action = ctx.body.get("action")
    if action == "resume":
        until = ctx.tracker.pause(None)
    elif action == "pause":
        until = ctx.tracker.pause(_pause_target(ctx, ctx.body))
    else:
        raise ApiError(400, "bad_payload", "action must be pause or resume")
    return 200, {"ok": True, "paused_until": until, "pause_reason": ctx.tracker.pause_reason()}


def h_pause(ctx: Ctx):
    """``paused_until`` is when recording starts again: after a resume outside the tracking schedule that is the schedule's
    next start (``pause_reason: "schedule"``), not null."""
    if ctx.body.get("resume") is True:
        return 200, {"paused_until": ctx.tracker.pause(None), "pause_reason": ctx.tracker.pause_reason()}
    return 200, {"paused_until": ctx.tracker.pause(_pause_target(ctx, ctx.body)), "pause_reason": ctx.tracker.pause_reason()}


def h_session(ctx: Ctx):
    nonce = ctx.body.get("nonce")
    if not isinstance(nonce, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", nonce):
        raise ApiError(400, "bad_request", "nonce is required")
    if not config.consume_open_nonce(nonce):
        raise ApiError(401, "bad_nonce", "That pairing link was already used or has expired: run `kiply open` again")
    return 200, {"token": config.ui_token()}


# --------------------------------------------------------------------------- status, day views


def h_status(ctx: Ctx):
    status = ctx.tracker.status(ctx.conn)
    # Claude (SPEC 7.11): whether it may read, and how many of its proposals wait for the user (the Assign tab shows the number)
    pending = proposals.pending_by_kind(ctx.conn)
    status["claude"] = {"enabled": bool(config.get(ctx.cfg, "mcp.enabled", False)), "pending_proposals": sum(pending.values()),
                        "pending_assign": pending.get("assign", 0), "pending_push": pending.get("push", 0)}
    return 200, status


def h_day(ctx: Ctx):
    day = need_day(ctx.query.get("date"))
    if ctx.tracker.background:
        ctx.tracker.request_git_scan(day, day)  # evidence for the viewed day is filled in by the git worker
    return 200, resolver.build_day(ctx.conn, ctx.cfg, day, enrich=ctx.tracker.enrich)


def h_days(ctx: Ctx):
    frm, to = parse_range(ctx.query.get("from"), ctx.query.get("to"))
    return 200, {"days": resolver.days_summary(ctx.conn, ctx.cfg, frm, to)}


def h_dismiss(ctx: Ctx):
    day = need_day(ctx.req.params[0])
    flag = ctx.body.get("dismissed")
    if not isinstance(flag, bool):
        raise ApiError(400, "bad_request", "dismissed must be true or false")
    resolver.set_day_dismissed(ctx.conn, day, flag)
    return 200, {"date": day, "dismissed": flag}


def h_activities(ctx: Ctx):
    """The activities tree of a day range; ``start`` and ``end`` (epoch seconds, together) cut it to that window of time."""
    frm, to = parse_range(ctx.query.get("from"), ctx.query.get("to"))
    return 200, resolver.activities_tree(ctx.conn, ctx.cfg, frm, to, enrich=ctx.tracker.enrich, **_time_window(ctx))


def _time_window(ctx: Ctx) -> dict[str, float]:
    """``{"ts_from", "ts_to"}`` from the ``start`` and ``end`` query parameters (epoch seconds, together), or ``{}``."""
    raw_start, raw_end = ctx.query.get("start"), ctx.query.get("end")
    if raw_start is None and raw_end is None:
        return {}
    try:
        lo, hi = float(raw_start), float(raw_end)
    except (TypeError, ValueError):
        raise ApiError(400, "bad_request", "start and end must be given together, as numbers (epoch seconds)") from None
    if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
        raise ApiError(400, "bad_request", "end must be after start")
    return {"ts_from": lo, "ts_to": hi}


def h_open(ctx: Ctx):
    raw = ctx.query.get("ts")
    ts = ctx.now
    if raw not in (None, ""):
        try:
            ts = float(raw)
        except ValueError:
            raise ApiError(400, "bad_request", "ts must be a number") from None
        if not math.isfinite(ts) or not OPEN_TS_MIN <= ts <= OPEN_TS_MAX:
            raise ApiError(400, "bad_request", "ts must be a Unix time (seconds) between the years 2000 and 2100")
    snap = resolver.open_snapshot(ctx.conn, ctx.cfg, ts, enrich=ctx.tracker.enrich)
    for g in snap.get("groups", []):
        for item in g.get("items", []):
            if item.get("kind") == "window":
                item["id"] = "w:%s" % item.get("window_id")
            else:
                item["id"] = "t:%s:%s:%s" % (item.get("instance"), item.get("window_id"), item.get("domain"))
            item.setdefault("sub", "")
    return 200, snap


# --------------------------------------------------------------------------- assigning


def _first_data_day(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT min(start_ts) FROM segments").fetchone()
    return timeutil.local_day(row[0]) if row and row[0] else None


def _impact(ctx: Ctx, clauses: list, action: str, wp: dict | None, applies_from: str | None) -> dict:
    """What a persistent rule will claim (computed BEFORE it is written, against the rules as they are)."""
    today = timeutil.local_day(ctx.now)
    lo = applies_from or _first_data_day(ctx.conn) or today
    lo = max(lo, timeutil.add_days(today, -(MAX_RANGE_DAYS - 1)))
    if lo > today:
        return {"seconds": 0, "days": {}, "unpushed_days": 0}
    fields = {"clauses": clauses, "action": action, "applies_from": applies_from,
              "wp": wp if wp is not None else ({"id": 1} if action == "assign" else None)}
    try:
        return rules.rule_preview(ctx.conn, ctx.cfg, fields, lo, today)
    except ValueError as exc:
        raise _value_error(exc, "bad_rule") from None


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _rule_json(ctx: Ctx, rule_id: int) -> dict | None:
    return rules.get_rule(ctx.conn, rule_id, ctx.cfg)


def h_assign(ctx: Ctx, *, in_txn: Callable[[sqlite3.Connection, dict], None] | None = None):
    """``POST /api/assign``. ``in_txn`` (internal, for accepting a proposal) runs inside the transaction that writes the
    assignment, just before its COMMIT, with ``{created_rule_ids, created_manual_ids, affected_s}``; whatever it raises
    rolls the assignment back, so both are stored together or neither is."""
    b = ctx.body
    action = b.get("action")
    if action not in ("assign", "ignore"):
        raise ApiError(400, "bad_request", "action must be assign or ignore")
    persist = b.get("persist")
    if persist is None:
        persist = False
    if not isinstance(persist, bool):
        raise ApiError(400, "bad_request", "persist must be true or false")
    clauses = need_clauses(b["clauses"], rules.MAX_CLAUSES) if b.get("clauses") not in (None, []) else []
    ranges = need_ranges(ctx, b["ranges"]) if b.get("ranges") not in (None, []) else []
    if not clauses and not ranges:
        raise ApiError(400, "bad_request", "clauses or ranges are required")
    window = need_window(ctx, b.get("window")) if b.get("window") is not None else None
    if window is not None and (ranges or not clauses):
        raise ApiError(400, "bad_request", "window cuts the time of clauses: send clauses, and no ranges")
    applies_from = b.get("applies_from")
    if applies_from is not None:
        applies_from = need_day(applies_from, "applies_from")
    scope = None
    if not persist and clauses and not ranges and window is None:
        sc = b.get("scope")
        if not isinstance(sc, dict):
            raise ApiError(400, "bad_range", "scope {from, to} is required to assign matching time without a rule")
        scope = parse_range(sc.get("from"), sc.get("to"))
    name = b.get("name")
    if name is not None and not isinstance(name, str):
        raise ApiError(400, "bad_request", "name must be text")
    activity_id, comment = b.get("activity_id"), b.get("comment")
    if activity_id is not None and not _is_id(activity_id):
        raise ApiError(400, "bad_request", "activity_id must be a positive integer or null")
    if comment is not None and not isinstance(comment, str):
        raise ApiError(400, "bad_request", "comment must be text")
    wp, warnings = (None, [])
    if action == "assign":
        wp, warnings = resolve_wp(ctx, b.get("wp"))
    else:
        activity_id = comment = None

    impact = {"days": {}, "unpushed_days": 0}
    affected = 0.0
    if persist and clauses:
        prev = _impact(ctx, clauses, action, wp, applies_from)
        impact = {"days": prev["days"], "unpushed_days": prev["unpushed_days"]}
        affected = float(prev["seconds"])
    conn = ctx.conn
    created_rules: list[int] = []
    replaced: list = []
    replaced_ids: list[int] = []
    rule_id: int | None = None
    noop = False
    manual_ids: list[int] = []
    manual_ranges = ranges
    try:
        if window is not None:
            # the time of the clauses INSIDE the window is assigned exactly, with or without a rule (like explicit ranges)
            manual_ranges = resolver.matching_ranges(conn, ctx.cfg, clauses, timeutil.local_day(window["start"]),
                                                     timeutil.local_day(window["end"] - 1e-3),
                                                     ts_from=window["start"], ts_to=window["end"])
        elif not ranges and not persist:
            manual_ranges = resolver.matching_ranges(conn, ctx.cfg, clauses, scope[0], scope[1])
        _begin(conn)
        try:
            if persist and clauses:
                res = rules.upsert_rule_for_clauses(conn, clauses=clauses, action=action, wp=wp, name=name or None,
                                                    applies_from=applies_from, origin="manual",
                                                    activity_id=activity_id, comment=comment, now=ctx.now)
                created_rules, replaced = res["created_rule_ids"], res["replaced"]
                replaced_ids, noop = res["replaced_rule_ids"], res["noop"]
                rule_id = res["rule"]["id"]
            if manual_ranges:
                manual_ids = rules.add_manual_assignments(conn, manual_ranges, action, wp, activity_id=activity_id,
                                                          comment=comment, now=ctx.now)
            manual_s = sum(r["end"] - r["start"] for r in manual_ranges)
            affected = max(affected, manual_s) if (persist and clauses) else manual_s
            if in_txn is not None:
                in_txn(conn, {"created_rule_ids": created_rules, "created_manual_ids": manual_ids,
                              "affected_s": round(affected, 3)})
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except ValueError as exc:
        raise _value_error(exc, "bad_rule") from None
    return 200, {"rule": _rule_json(ctx, rule_id) if rule_id is not None else None, "created_rule_ids": created_rules,
                 "created_manual_ids": manual_ids, "replaced_rule_ids": replaced_ids, "replaced": replaced,
                 "manual_count": len(manual_ids), "affected_s": round(affected, 3), "impact": impact,
                 "warnings": warnings, "noop": noop}


def _id_list(body: dict, key: str) -> list[int]:
    raw = body.get(key, [])
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_RANGES or not all(_is_id(i) for i in raw):
        raise ApiError(400, "bad_request", f"{key} must be a list of at most {MAX_RANGES} positive integers")
    return raw


def h_assign_undo(ctx: Ctx):
    rule_ids = _id_list(ctx.body, "created_rule_ids")
    manual_ids = _id_list(ctx.body, "created_manual_ids")
    replaced = ctx.body.get("replaced", [])
    if replaced is None:
        replaced = []
    if not isinstance(replaced, list) or len(replaced) > MAX_RANGES:
        raise ApiError(400, "bad_request", "replaced must be a list")
    records = [r for r in replaced if isinstance(r, dict)]
    for rec in records:
        if "rule_id" in rec and not _is_id(rec["rule_id"]):
            raise ApiError(400, "bad_request", "replaced[].rule_id must be a positive integer")
    result = rules.undo(ctx.conn, rule_ids, manual_ids, records, now=ctx.now)
    return 200, dict(result, ok=True)


def h_unassign(ctx: Ctx):
    ranges = need_ranges(ctx, ctx.body.get("ranges"))
    try:
        removed = rules.remove_manual_assignments(ctx.conn, ranges)
    except ValueError as exc:
        raise _value_error(exc, "bad_range") from None
    return 200, {"removed": removed}


# --------------------------------------------------------------------------- manual blocks and meetings


def _title(raw: Any, name: str = "title") -> str:
    if not isinstance(raw, str):
        raise ApiError(400, "bad_request", f"{name} is required")
    text = " ".join(_CTRL_RE.sub(" ", raw).split())
    if not text or len(text) > 200:
        raise ApiError(400, "bad_request", f"{name} must be 1-200 characters")
    return text


def _split_by_day(start: float, end: float) -> list[tuple[float, float]]:
    """Rows never span two local days: cut at every local midnight."""
    parts = []
    cur = start
    while cur < end:
        nxt = min(timeutil.next_midnight(cur), end)
        parts.append((cur, nxt))
        cur = nxt
    return parts


def _block_range(ctx: Ctx, start: Any, end: Any) -> tuple[float, float]:
    if not (_is_num(start) and _is_num(end)) or not start < end:
        raise ApiError(400, "bad_range", "start must be before end (finite numbers)")
    rg = need_ranges(ctx, [{"start": start, "end": end}])[0]
    if rg["end"] - rg["start"] > MAX_BLOCK_S:
        raise ApiError(400, "bad_range", "a block may last at most 24 hours")
    return timeutil.q(rg["start"]), timeutil.q(rg["end"])


def _meeting_json(row: sqlite3.Row | dict) -> dict:
    return {"id": row["id"], "start": row["start_ts"], "end": row["end_ts"], "title": row["title"],
            "app": row["app"], "seconds": round(row["end_ts"] - row["start_ts"], 3)}


def _meeting_row_fields(ctx: Ctx, app: str, title: str) -> tuple[str, str, str]:
    """``(label, ctx_key, facets JSON)`` of a meeting row, from ``enrich.meeting_activity`` like the meeting tracker."""
    act = ctx.tracker.enrich.meeting_activity(app, title, ctx.cfg)
    facets = dict(act.facets)
    facets.setdefault("app", "meeting")
    facets["track"] = "meeting"
    return str(act.label)[:300], str(act.ctx_key)[:500], dumps_json(facets)


def _locked_seconds(ctx: Ctx, start: float, end: float) -> float:
    """Seconds of ``[start, end)`` that the resolver gives to LOCKED time instead of to a manual block. 0 by default (a
    block counts over locked time); the resolver decides (``MANUAL_BLOCKS_OVERRIDE_LOCKED``,
    ``meetings.count_while_locked``) and this asks it, so the number can never disagree with the totals."""
    slices = resolver.timeline_slices_range(ctx.conn, ctx.cfg, timeutil.local_day(start), timeutil.local_day(end - 0.001))
    return round(sum(max(0.0, min(end, sl["end"]) - max(start, sl["start"])) for sl in slices if sl["kind"] == "locked"), 3)


def _block_warnings(warnings: list, locked_s: float) -> list:
    return [*warnings, "block_overlaps_locked"] if locked_s > 0 else list(warnings)


def h_block_create(ctx: Ctx):
    b = ctx.body
    start, end = _block_range(ctx, b.get("start"), b.get("end"))
    title = _title(b.get("title"))
    wp, warnings = (None, [])
    if b.get("wp") is not None:
        wp, warnings = resolve_wp(ctx, b["wp"])
    label, ctx_key, facets = _meeting_row_fields(ctx, "manual", title)
    conn = ctx.conn
    rows = []
    _begin(conn)
    try:
        for s, e in _split_by_day(start, end):
            cur = conn.execute(
                "INSERT INTO meetings(day, start_ts, end_ts, app, title, label, ctx_key, facets, evidence, closed)"
                " VALUES(?,?,?,?,?,?,?,?,?,1)",
                (timeutil.local_day(s), s, e, "manual", title, label, ctx_key, facets, '["manual"]'))
            rows.append({"id": int(cur.lastrowid), "start_ts": s, "end_ts": e, "title": title, "app": "manual"})
        if wp is not None:
            rules.add_manual_assignments(conn, [{"start": r["start_ts"], "end": r["end_ts"], "track": "meeting"}
                                                for r in rows], "assign", wp, now=ctx.now)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    meetings = [_meeting_json(r) for r in rows]
    locked_s = _locked_seconds(ctx, start, end)
    return 201, {"meeting": meetings[0], "meetings": meetings, "warnings": _block_warnings(warnings, locked_s),
                 "locked_s": locked_s}


def _closed_meeting(ctx: Ctx) -> sqlite3.Row:
    row = ctx.conn.execute("SELECT * FROM meetings WHERE id = ?", (int(ctx.req.params[0]),)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "no such meeting")
    if not row["closed"]:
        raise ApiError(409, "meeting_open", "the meeting is still running: only finished meetings can be edited or deleted")
    return row


def _pushed_overlap(conn: sqlite3.Connection, start: float, end: float) -> bool:
    row = conn.execute(
        "SELECT 1 FROM pushed_intervals pi JOIN pushes p ON p.id = pi.push_id WHERE pi.track = 'meeting'"
        " AND pi.start_ts < ? AND pi.end_ts > ? AND p.status IN ('pending','created','unknown') LIMIT 1",
        (end, start)).fetchone()
    return row is not None


def h_meeting_patch(ctx: Ctx):
    row = _closed_meeting(ctx)
    b = ctx.body
    start = b.get("start", row["start_ts"])
    end = b.get("end", row["end_ts"])
    start, end = _block_range(ctx, start, end)
    if timeutil.local_day(start) != timeutil.local_day(end - 0.001):
        raise ApiError(400, "bad_range", "a meeting cannot span midnight: split it into two")
    title = _title(b["title"]) if "title" in b else row["title"]
    if _pushed_overlap(ctx.conn, row["start_ts"], row["end_ts"]) or _pushed_overlap(ctx.conn, start, end):
        raise ApiError(409, "meeting_pushed", "part of this meeting was already pushed to OpenProject")
    label, ctx_key, facets = row["label"], row["ctx_key"], row["facets"]
    if title != row["title"]:
        label, ctx_key, facets = _meeting_row_fields(ctx, row["app"], title)
    conn = ctx.conn
    _begin(conn)
    try:
        conn.execute("UPDATE meetings SET start_ts=?, end_ts=?, day=?, title=?, label=?, ctx_key=?, facets=? WHERE id=?",
                     (start, end, timeutil.local_day(start), title, label, ctx_key, facets, row["id"]))
        if row["app"] == "manual" and (start, end) != (row["start_ts"], row["end_ts"]):
            # The assignment that was created together with the block covers exactly the block's old range: it moves with
            # the block. Left behind, a shortened block would orphan the rest of it (invisible, but it would silently
            # claim the next block created there) and a lengthened block would be only partly assigned.
            conn.execute("UPDATE manual_assignments SET start_ts = ?, end_ts = ? WHERE track = 'meeting' AND start_ts = ?"
                         " AND end_ts = ?", (start, end, row["start_ts"], row["end_ts"]))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    locked_s = _locked_seconds(ctx, start, end)
    return 200, {"meeting": _meeting_json({"id": row["id"], "start_ts": start, "end_ts": end, "title": title,
                                           "app": row["app"]}),
                 "warnings": _block_warnings([], locked_s), "locked_s": locked_s}


def h_meeting_delete(ctx: Ctx):
    row = _closed_meeting(ctx)
    if _pushed_overlap(ctx.conn, row["start_ts"], row["end_ts"]):
        raise ApiError(409, "meeting_pushed", "part of this meeting was already pushed to OpenProject")
    conn = ctx.conn
    _begin(conn)
    try:
        conn.execute("DELETE FROM meetings WHERE id = ?", (row["id"],))
        if row["app"] == "manual":  # the block's own assignment goes with it
            rules.remove_manual_assignments(conn, [{"start": row["start_ts"], "end": row["end_ts"], "track": "meeting"}])
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return 200, {"deleted": row["id"]}


# --------------------------------------------------------------------------- rules


def _merge_warnings(ctx: Ctx, rule_list: list[dict]) -> list[dict]:
    """``rules.rule_warnings`` (already in each rule) plus the branch/URL conflicts of suggest, merged BY STRING."""
    try:
        extra = suggest.rule_conflict_warnings(ctx.conn, ctx.cfg, rule_list)
    except Exception as exc:  # noqa: BLE001
        log.warning("rule conflict check failed: %s", type(exc).__name__)
        return rule_list
    for r in rule_list:
        for text in extra.get(r["id"], []):
            if text not in r["warnings"]:
                r["warnings"].append(text)
    return rule_list


def h_rules_list(ctx: Ctx):
    return 200, {"rules": _merge_warnings(ctx, rules.list_rules(ctx.conn, ctx.cfg))}


_RULE_BODY_KEYS = frozenset(rules._CREATE_FIELDS)  # noqa: SLF001 - the one list of editable rule fields


def _rule_fields(ctx: Ctx, body: dict, existing: dict | None) -> dict:
    unknown = set(body) - _RULE_BODY_KEYS - {"from_day", "id"}
    if unknown:
        raise ApiError(400, "bad_rule", "unknown rule field(s): " + ", ".join(sorted(_clean(k, 40) for k in unknown)))
    fields = {k: v for k, v in body.items() if k in _RULE_BODY_KEYS}
    _id_in_range(fields.get("activity_id"), "activity_id")
    if fields.get("until_branch") is not None:
        fields["until_branch"] = _until_branch(fields["until_branch"])
        if existing is None:
            # "Link this branch": that branch of that repository in any app, unless the caller says what to match
            fields.setdefault("clauses", [rules.branch_clause(fields["until_branch"]["repo_path"],
                                                              fields["until_branch"]["branch"])])
            fields.setdefault("origin", "branch")
    if "clauses" in fields:
        need_clauses(fields["clauses"])
    action = fields.get("action", existing["action"] if existing else None)
    if "wp" in fields and fields["wp"] is not None and action != "ignore":
        wp = fields["wp"]
        stored = existing["wp"] if existing else None
        if (isinstance(wp, dict) and stored and _is_int(wp.get("id")) and wp["id"] == stored["id"]):
            fields["wp"] = stored  # unchanged: nothing to resolve
        else:
            fields["wp"], _ = resolve_wp(ctx, wp)
    elif action in ("assign", "suggest") and existing is None and fields.get("wp") is None:
        raise ApiError(400, "bad_rule", f"action '{action}' needs a work package")
    elif action == "ignore":
        fields["wp"] = None
    return fields


def _until_branch(raw: Any) -> dict:
    """``until_branch`` of a rule body: the repository path is compared as the classifier stores it (realpath)."""
    if isinstance(raw, dict) and isinstance(raw.get("repo_path"), str) and raw["repo_path"].startswith("/"):
        raw = dict(raw, repo_path=os.path.realpath(raw["repo_path"]))
    try:
        value = rules.normalize_until_branch(raw)
    except ValueError as exc:
        raise ApiError(400, "bad_rule", _clean(exc, 200)) from None
    return value or {}


def h_rule_create(ctx: Ctx):
    fields = _rule_fields(ctx, ctx.body, None)
    try:
        rule = rules.create_rule(ctx.conn, now=ctx.now, **fields)
    except ValueError as exc:
        raise _value_error(exc, "bad_rule") from None
    ub = rule.get("until_branch")
    if ub and ub.get("base_tip") is None and ub.get("ended_at") is None:
        # where the branch stands now, so that a branch made a moment ago is not taken for a merged one (read only)
        state = gitevidence.branch_baseline(ctx.cfg, ub["repo_path"], ub["branch"])
        if state is not None and state["tip"] is not None:
            rules.set_branch_baseline(ctx.conn, rule["id"], state["tip"], state["merged"])
    return 201, {"rule": rules.get_rule(ctx.conn, rule["id"], ctx.cfg)}


def h_rule_update(ctx: Ctx):
    rid = int(ctx.req.params[0])
    existing = rules.get_rule(ctx.conn, rid)
    if existing is None:
        raise ApiError(404, "not_found", "no such rule")
    fields = _rule_fields(ctx, ctx.body, existing)
    kwargs: dict = {}
    if "from_day" in ctx.body:
        fd = ctx.body["from_day"]
        kwargs["from_day"] = None if fd is None else need_day(fd, "from_day")
    try:
        out = rules.update_rule(ctx.conn, rid, now=ctx.now, **kwargs, **fields)
    except rules.RuleNotFound:
        raise ApiError(404, "not_found", "no such rule") from None
    except ValueError as exc:
        raise _value_error(exc, "bad_rule") from None
    rule = rules.get_rule(ctx.conn, out["id"], ctx.cfg)
    rule["closed_rule_id"] = out.get("closed_rule_id")
    return 200, {"rule": rule}


def h_rule_delete(ctx: Ctx):
    rid = int(ctx.req.params[0])
    if not rules.delete_rule(ctx.conn, rid):
        raise ApiError(404, "not_found", "no such rule")
    return 200, {"deleted": rid}


def h_rule_preview_get(ctx: Ctx):
    rid = int(ctx.req.params[0])
    frm, to = parse_range(ctx.query.get("from"), ctx.query.get("to"))
    try:
        return 200, rules.rule_preview(ctx.conn, ctx.cfg, rid, frm, to)
    except rules.RuleNotFound:
        raise ApiError(404, "not_found", "no such rule") from None
    except ValueError as exc:
        raise _value_error(exc, "bad_rule") from None


def h_rule_preview_post(ctx: Ctx):
    b = ctx.body
    frm, to = parse_range(b.get("from"), b.get("to"))
    fields = {"clauses": need_clauses(b.get("clauses")), "action": b.get("action", "assign")}
    if fields["action"] not in rules.RULE_ACTIONS:
        raise ApiError(400, "bad_rule", "action must be assign, ignore or suggest")
    if fields["action"] != "ignore":
        fields["wp"] = {"id": 1}  # the claim does not depend on the target; nothing is resolved or stored
    if b.get("applies_from") is not None:
        fields["applies_from"] = need_day(b["applies_from"], "applies_from")
    if b.get("applies_until") is not None:
        fields["applies_until"] = need_day(b["applies_until"], "applies_until")
    if b.get("id") is not None:
        if not _is_int(b["id"]):
            raise ApiError(400, "bad_request", "id must be an integer")
        _id_in_range(b["id"], "id")
        fields["id"] = b["id"]
    try:
        return 200, rules.rule_preview(ctx.conn, ctx.cfg, fields, frm, to)
    except rules.RuleNotFound:
        raise ApiError(404, "not_found", "no such rule") from None
    except ValueError as exc:
        raise _value_error(exc, "bad_rule") from None


def _rule_health(ctx: Ctx, refresh: bool = False) -> dict:
    """Rule health (SPEC 7.6). The work packages of the rules that ``wp_cache`` does not hold (all of them with ``refresh``) are
    read fresh from OpenProject in ONE batched call when a client is configured; any failure leaves them to the cache."""
    op = ctx.tracker.op_client_or_none()
    fresh, asked = None, []
    if op is not None:
        every, missing = rulehealth.rule_wp_ids(ctx.conn)
        asked = every if refresh else missing
        if asked:
            try:
                fresh = op.work_packages_by_ids(asked)
                remember_wps(ctx, list(fresh.values()))
                ctx.tracker.note_op_ok(op)
            except Exception as exc:  # noqa: BLE001 - health degrades to what the cache knows
                log.warning("rule health: work package read failed: %s", type(exc).__name__)
                fresh = None
    return rulehealth.rule_health(ctx.conn, ctx.cfg, today=timeutil.local_day(ctx.now), op=op, fresh_wps=fresh,
                                  fresh_ids=asked)


def h_rules_health(ctx: Ctx):
    refresh = ctx.query.get("refresh", "0")
    if refresh not in ("0", "1"):
        raise ApiError(400, "bad_request", "refresh must be 0 or 1")
    return 200, _rule_health(ctx, refresh == "1")


# --------------------------------------------------------------------------- suggestions


def h_suggestions(ctx: Ctx):
    frm, to = parse_range(ctx.query.get("from"), ctx.query.get("to"))
    try:
        gitevidence.scan_commits(ctx.conn, ctx.cfg, frm, to)  # cached per repository and day; never raises
    except Exception as exc:  # noqa: BLE001
        log.warning("git scan failed: %s", type(exc).__name__)
    op = ctx.tracker.op_client_or_none()
    return 200, {"suggestions": suggest.suggestions(ctx.conn, ctx.cfg, frm, to, op)}


# --------------------------------------------------------------------------- OpenProject helpers


def h_wp_list(ctx: Ctx):
    scope = ctx.query.get("scope", "mine")
    if scope not in ("mine", "recent", "all"):
        raise ApiError(400, "bad_request", "scope must be mine, recent or all")
    q = ctx.query.get("q", "")
    if len(q) > 200:
        raise ApiError(400, "bad_request", "q is too long")
    limit = query_int(ctx, "limit", 25, 1, 100)
    client = ctx.op()
    wps = ctx.op_call(client, client.search_work_packages, q, scope=scope, limit=limit)
    ctx.tracker.note_op_ok(client)
    remember_wps(ctx, wps, mine=(scope == "mine"))
    return 200, {"work_packages": wps}


def h_wp_get(ctx: Ctx):
    ref = ctx.req.params[0]
    if not _WP_REF_RE.fullmatch(ref):
        raise ApiError(400, "bad_request", "use a numeric id or a key like APEX-17")
    client = ctx.op()
    wp = ctx.op_call(client, client.get_work_package, int(ref) if ref.isdigit() else ref)
    if wp is None:
        raise ApiError(404, "wp_not_found", "That work package does not exist or is not visible to you")
    ctx.tracker.note_op_ok(client)
    remember_wps(ctx, [wp])
    return 200, {"work_package": wp}


def h_op_activities(ctx: Ctx):
    """``?wp_id=`` the activities that work package can be pushed with (``is_default`` marks the suggested one); without it
    every activity that is enabled in some project (Settings: the default activity)."""
    client = ctx.op()
    if "wp_id" not in ctx.query:
        return 200, {"activities": ctx.op_call(client, client.activity_catalogue)}
    raw = ctx.query.get("wp_id", "")
    if not re.fullmatch(r"[0-9]{1,9}", raw) or int(raw) <= 0:
        raise ApiError(400, "bad_request", "wp_id must be a positive number")
    acts = ctx.op_call(client, client.activities_for, int(raw))
    return 200, {"activities": acts}


_TRUST_HINT = ("That host is not trusted: only hosts listed in openproject.trusted_hosts can receive the key. Trust it in a "
               "terminal with: kiply config trust-host <host>")


def h_op_test(ctx: Ctx):
    b = ctx.body
    unknown = set(b) - {"api_key", "base_url"}
    if unknown:
        raise ApiError(400, "bad_request", "unknown field(s) in the request")
    api_key, base_url = b.get("api_key"), b.get("base_url")
    if api_key is not None and not isinstance(api_key, str):
        raise ApiError(400, "bad_request", "api_key must be text")
    if base_url is not None and not isinstance(base_url, str):
        raise ApiError(400, "bad_request", "base_url must be text")
    if base_url is not None and not (api_key and api_key.strip()):
        raise ApiError(400, "bad_request", "a base_url needs an api_key: the saved key is never sent to a different URL")
    cfg = ctx.cfg
    if api_key is None:  # the saved key against the saved URL
        try:
            client = ctx.tracker.op_client()
        except OpNotConfigured as exc:
            return 200, {"ok": False, "code": "not_configured", "message": exc.message}
        result = client.test_connection()
        if result.get("ok"):
            ctx.tracker.note_op_ok(client)
        return 200, result
    try:
        key = config._check_key(api_key.strip())  # noqa: SLF001
    except config.ConfigError:
        return 200, {"ok": False, "code": "auth", "message": "The API key has an invalid format"}
    trusted = config.get(cfg, "openproject.trusted_hosts")
    target = base_url if base_url is not None else config.get(cfg, "openproject.base_url")
    if not str(target or "").strip():
        return 200, {"ok": False, "code": "not_configured", "message": "Enter the OpenProject URL first"}
    try:
        url = config.validate_base_url(target, trusted)
    except config.ConfigError as exc:
        text = _TRUST_HINT if "trusted_hosts" in str(exc) else \
            "The URL is not acceptable: it must be https, without credentials, query or fragment"
        return 200, {"ok": False, "code": "untrusted_host", "message": text}
    try:
        client = openproject.OpenProjectClient(url, key, timeout=config.get(cfg, "openproject.request_timeout_s", 20),
                                               allowed_project_ids=config.get(cfg, "openproject.allowed_project_ids", []),
                                               trusted_hosts=trusted)
    except (config.ConfigError, OPError):
        return 200, {"ok": False, "code": "auth", "message": "The API key has an invalid format"}
    return 200, client.test_connection()  # a throw-away client: nothing is stored or remembered


# --------------------------------------------------------------------------- push


def _first_str(body: dict, key: str, allowed: tuple[str, ...]) -> str | None:
    v = body.get(key)
    if v is None:
        return None
    if v not in allowed:
        raise ApiError(400, "bad_request", f"{key} must be one of {', '.join(allowed)}")
    return v


def h_push_preview(ctx: Ctx):
    b = ctx.body
    frm, to = parse_range(b.get("from"), b.get("to"), max_days=MAX_PUSH_DAYS)
    include_today = opt_bool(b, "include_today")
    detail = _first_str(b, "comment_detail", ("none", "apps", "contexts"))
    client = ctx.op()
    try:
        plan = pushplan.build_plan(ctx.conn, ctx.cfg, client, frm, to, include_today=include_today, comment_detail=detail,
                                   clock=ctx.tracker.clock)
    except pushplan.PushError as exc:
        raise push_to_api(exc) from None
    except OPError as exc:
        ctx.tracker.note_op_failure(client, exc)
        raise op_to_api(exc) from None
    ctx.tracker.note_op_ok(client)
    return 200, plan


def h_push_execute(ctx: Ctx):
    b = ctx.body
    plan_id = b.get("plan_id")
    if not isinstance(plan_id, str) or not plan_id:
        raise ApiError(400, "bad_request", "plan_id is required")
    if b.get("confirm") is not True:
        raise ApiError(400, "confirm_required", "confirm must be exactly true")
    client = ctx.op()
    try:
        return 200, pushplan.execute_plan(ctx.durable(), ctx.cfg, client, plan_id, b, clock=ctx.tracker.clock)
    except pushplan.PushError as exc:
        raise push_to_api(exc) from None
    except OPError as exc:
        ctx.tracker.note_op_failure(client, exc)
        raise op_to_api(exc) from None


def h_pushes(ctx: Ctx):
    limit = query_int(ctx, "limit", 100, 1, 1000)
    try:
        return 200, {"pushes": pushplan.list_pushes(ctx.conn, ctx.cfg, limit)}
    except pushplan.PushError as exc:
        raise push_to_api(exc) from None


def h_pushes_verify(ctx: Ctx):
    # not the preview's 31 days: the History view audits from its oldest created push (up to 400 days back)
    frm, to = parse_range(ctx.body.get("from"), ctx.body.get("to"), max_days=pushplan.VERIFY_MAX_RANGE_DAYS)
    client = ctx.op()
    try:
        return 200, pushplan.verify_pushes(ctx.conn, ctx.cfg, client, frm, to)
    except pushplan.PushError as exc:
        raise push_to_api(exc) from None
    except OPError as exc:
        ctx.tracker.note_op_failure(client, exc)
        raise op_to_api(exc) from None


def h_push_resolve(ctx: Ctx):
    """``POST /api/pushes/<id>/resolve``: ``{"action": "confirm"|"release", "confirm": true, ...}``. ``confirm`` needs
    ``op_time_entry_id``. Refusals the user can overrule carry what the UI needs and are lifted by a second flag that must
    be exactly ``true``: 409 ``entry_may_exist`` (release; ``details.candidate_ids``) by ``acknowledge_duplicate_risk``,
    409 ``entry_mismatch`` (confirm; ``details.mismatch``) by ``acknowledge_mismatch``. 409 ``push_in_flight`` cannot be
    overruled: the row is being sent right now. Answers the ledger row."""
    pid = int(ctx.req.params[0])
    b = ctx.body
    action = b.get("action")
    if action not in ("confirm", "release"):
        raise ApiError(400, "bad_request", "action must be confirm or release")
    _id_in_range(b.get("op_time_entry_id"), "op_time_entry_id")
    client = ctx.tracker.op_client_or_none()  # releasing an unresolved push works offline
    # The two second confirmations that lift 409 ``entry_may_exist`` (release) and 409 ``entry_mismatch`` (confirm); like
    # ``confirm`` they count only as exact JSON ``true`` (a string, 1 or null is "not acknowledged": fail closed).
    try:
        row = pushplan.resolve_push(ctx.durable(), client, pid, action, op_time_entry_id=b.get("op_time_entry_id"),
                                    confirm=b.get("confirm"), clock=ctx.tracker.clock,
                                    acknowledge_duplicate_risk=b.get("acknowledge_duplicate_risk") is True,
                                    acknowledge_mismatch=b.get("acknowledge_mismatch") is True)
    except pushplan.PushError as exc:
        raise push_to_api(exc) from None
    except OPError as exc:
        raise op_to_api(exc) from None
    resolver.invalidate_caches()
    try:
        row = next((p for p in pushplan.list_pushes(ctx.conn, ctx.cfg, 1000) if p["id"] == pid), row)
    except pushplan.PushError:
        pass
    return 200, row


def h_push_recheck(ctx: Ctx):
    """``POST /api/pushes/<id>/recheck``: ask OpenProject once whether the entry of a ``pending`` or ``unknown`` ledger row
    exists. Only reads: exactly one matching entry settles the row as ``created``; none or several change nothing and the
    answer says so (``outcome``), leaving the decision (mark it created, release the time) to the user."""
    pid = int(ctx.req.params[0])
    row = ctx.conn.execute("SELECT * FROM pushes WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "no such push")
    if row["status"] not in ("pending", "unknown"):
        raise ApiError(409, "invalid_state", f"a {row['status']} push has nothing to recheck")
    if pushplan._in_flight(row) or row["created_at"] > ctx.now - RECONCILE_GRACE_S:  # noqa: SLF001
        raise ApiError(409, "push_in_progress", "this entry may be being sent right now: try again in a few minutes")
    client = ctx.op()
    outcome = pushplan._reconcile_row(ctx.conn, client, pid)  # noqa: SLF001 - the one lookup both recovery paths share
    if outcome.get("lookup_failed"):  # the lookup swallows the reason: ask something else, so a refused key is called that
        ctx.op_call(client, client.me)
        raise ApiError(502, "op_unreachable", "OpenProject could not be asked: check the connection and try again")
    ctx.tracker.note_op_ok(client)
    if outcome["status"] == "created":
        result = "created"
    elif outcome["status"] in ("pending", "unknown"):
        result = "ambiguous" if outcome.get("candidates", 0) > 1 else "not_found"
    else:
        result = outcome["status"]  # settled by someone else meanwhile: it stands
    base = config.get(ctx.cfg, "openproject.base_url")
    current = ctx.conn.execute("SELECT * FROM pushes WHERE id = ?", (pid,)).fetchone()
    return 200, {"outcome": result, "candidates": outcome.get("candidates"),
                 "push": pushplan._push_json(current, base)}  # noqa: SLF001


# --------------------------------------------------------------------------- settings, maintenance, integrations


def h_settings_get(ctx: Ctx):
    return 200, config.public_view(ctx.cfg)


def h_settings_put(ctx: Ctx):
    try:
        new_cfg = config.apply_settings_patch(ctx.body)
    except config.ConfigError as exc:
        raise ApiError(400, "bad_settings", _clean(exc, 300)) from None
    ctx.tracker.drop_op_client()
    try:
        ctx.tracker.enrich.reset_caches()
    except Exception as exc:  # noqa: BLE001
        log.debug("enrich cache reset failed: %s", type(exc).__name__)
    if isinstance(ctx.body.get("screenshots"), dict):
        # a shorter retention or a smaller cap applies now, not at the next daily maintenance
        try:
            screenshots.enforce_limits(ctx.conn, ctx.tracker.shooter.store, new_cfg, ctx.now)
            ctx.tracker.shooter.forget()
        except (sqlite3.Error, OSError) as exc:
            log.warning("screenshot cleanup failed: %s", type(exc).__name__)
    out = config.public_view(new_cfg)
    out["restart_required"] = False
    return 200, out


def h_connection_info(ctx: Ctx):
    return 200, {"url": f"http://127.0.0.1:{ctx.tracker.port}", "token": config.ingest_token()}


def _unpushed_assigned_s(conn: sqlite3.Connection, cfg: dict, before_day: str) -> float:
    """Assigned-but-unpushed seconds before ``before_day``: what a purge would destroy."""
    first = _first_data_day(conn)
    last = timeutil.add_days(before_day, -1)
    if first is None or first > last:
        return 0.0
    first = max(first, timeutil.add_days(last, -(MAX_RANGE_DAYS - 1)))
    return round(sum(d["pushable_s"] for d in resolver.days_summary(conn, cfg, first, last)), 3)


def h_purge(ctx: Ctx):
    before = need_day(ctx.body.get("before"), "before")
    confirm = ctx.body.get("confirm")
    if confirm is not None and not isinstance(confirm, bool):
        raise ApiError(400, "bad_request", "confirm must be true or false")
    try:
        result = retention.purge(ctx.conn, ctx.cfg, before_day=before, dry_run=confirm is not True, now=ctx.now,
                                 unpushed_assigned_s=_unpushed_assigned_s)
    except ValueError as exc:
        raise _value_error(exc, "bad_range") from None
    # the screenshots of the purged days go too (files, not rows of the tables above)
    if confirm is True:
        result["screenshots"] = screenshots.delete_before(ctx.conn, ctx.tracker.shooter.store, result["before"])
        ctx.tracker.shooter.forget()
        resolver.invalidate_caches()
    else:
        screenshots.ensure_schema(ctx.conn)
        result["screenshots"] = ctx.conn.execute("SELECT COUNT(*) FROM kiply_screenshots WHERE day < ?",
                                                 (result["before"],)).fetchone()[0]
    return 200, result


def h_scrub(ctx: Ctx):
    """``dry_run`` reports what a scrub would do and changes nothing (no ``confirm`` needed); a real one needs
    ``confirm: true``. ``mode``: ``text`` (default) turns the matching time into private time and deletes the matching
    inventory, evidence and cache; ``titles`` only blanks titles and URLs and keeps the app or domain as the context."""
    dry_run = opt_bool(ctx.body, "dry_run") or False
    mode = ctx.body.get("mode", "text")
    if mode not in retention.SCRUB_MODES:
        raise ApiError(400, "bad_request", "mode must be one of " + ", ".join(retention.SCRUB_MODES))
    if not dry_run and ctx.body.get("confirm") is not True:
        raise ApiError(400, "confirm_required", "confirm must be exactly true")
    match = ctx.body.get("match")
    if not isinstance(match, str):
        raise ApiError(400, "bad_request", "match must be text")
    try:
        result = ctx.tracker.run_scrub(match, mode=mode, dry_run=dry_run)
    except ValueError as exc:
        raise _value_error(exc) from None
    if not dry_run:
        ctx.tracker.enrich.clear_unclassified()
    return 200, result


def h_vscode_get(ctx: Ctx):
    return 200, ctx.tracker.vscode_setup()


def h_vscode_apply(ctx: Ctx):
    if ctx.body.get("confirm") is not True:
        raise ApiError(400, "confirm_required", "confirm must be exactly true")
    result = ctx.tracker.enrich.apply_vscode_setup()
    ctx.tracker.forget_vscode_setup()  # the status card's vscode row reads the file again
    if not result.get("applied"):
        raise ApiError(409, "vscode_not_applied", _clean(result.get("reason") or "nothing was changed", 300))
    return 200, result


def h_claude_code_get(ctx: Ctx):
    """"Set up Claude Code" (Settings, Integrations): what ``kiply hook install`` would change in ~/.claude/settings.json,
    read only. The daemon never writes that file: its systemd sandbox does not grant it, on purpose (claude_code.py), so the
    answer names the commands that do (``install_command``, ``uninstall_command``)."""
    out = claude_code.public(claude_code.plan("install"))
    out["can_uninstall"] = out["installed"] or out["partial"]
    last = agent_sessions.last_event()
    out["last_event_age_s"] = None if last is None else max(0, int(ctx.now - last))
    out["ignored"] = agent_sessions.ignored(ctx.cfg)
    return 200, out


def h_titles(ctx: Ctx):
    """The unclassified Teams / Outlook titles (in memory only, newest first) that feed the pattern editor. Each entry
    also carries ``match_text``: the text the title patterns are matched against (the browser suffix of a window title
    removed), which is what a pattern has to be written for."""
    out = []
    for entry in list(ctx.tracker.enrich.unclassified_titles())[:200]:
        item = dict(entry)
        title = item.get("title")
        item["match_text"] = strip_browser_suffix(title).strip() if isinstance(title, str) else ""
        out.append(item)
    return 200, {"titles": out}


# --------------------------------------------------------------------------- export

_CSV_COLUMNS = ("date", "start", "end", "seconds", "kind", "track", "app", "context", "wp_id", "wp_key",
                "wp_subject", "source", "pushed")


def csv_cell(value: Any) -> Any:
    """CSV formula injection: a text cell starting with ``= + - @ TAB CR`` gets a leading apostrophe (SPEC 7.10)."""
    if isinstance(value, bool) or value is None:
        return "" if value is None else str(value).lower()
    if isinstance(value, (int, float)):
        return value
    text = str(value)
    prefixed = ("'" + text) if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text
    return _CTRL_RE.sub(" ", prefixed)


def _export_rows(ctx: Ctx, frm: str, to: str) -> list[dict]:
    rows: list[dict] = []
    last: dict | None = None
    last_key: tuple | None = None
    for s in resolver.timeline_slices_range(ctx.conn, ctx.cfg, frm, to):
        a = s.get("assignment") or {}
        key = (s["day"], s["ctx_key"], s["track"], s["kind"], a.get("wp_id"), a.get("action"), a.get("source"),
               s.get("pushed"))
        if last is not None and key == last_key and abs(last["_end"] - s["start"]) < 1e-6:
            last["_end"] = s["end"]
            continue
        last = {"date": s["day"], "_start": s["start"], "_end": s["end"], "kind": s["kind"], "track": s["track"],
                "app": s["app"], "context": s["label"], "wp_id": a.get("wp_id"), "wp_key": a.get("wp_key"),
                "wp_subject": a.get("wp_subject"), "source": a.get("source") or ("ignored" if a.get("action") == "ignore" else ""),
                "pushed": bool(s.get("pushed"))}
        last_key = key
        rows.append(last)
        if len(rows) > MAX_EXPORT_ROWS:
            raise ApiError(400, "bad_range", "the export is too large: choose a shorter range")
    out = []
    for r in rows:
        start, end = r.pop("_start"), r.pop("_end")
        r["start"], r["end"] = timeutil.local_iso(start), timeutil.local_iso(end)
        r["seconds"] = round(end - start, 3)
        out.append(r)
    return out


def h_export(ctx: Ctx):
    frm, to = parse_range(ctx.query.get("from"), ctx.query.get("to"))
    fmt = ctx.query.get("format", "csv")
    if fmt not in ("csv", "json"):
        raise ApiError(400, "bad_request", "format must be json or csv")
    rows = _export_rows(ctx, frm, to)
    name = f"kiply-{frm}_{to}.{fmt}"  # built from validated dates only
    if fmt == "json":
        body = json.dumps({"from": frm, "to": to, "rows": [{k: r[k] for k in _CSV_COLUMNS} for r in rows]},
                          allow_nan=False).encode("utf-8")
        return Download("application/json; charset=utf-8", body, name)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(_CSV_COLUMNS)
    for r in rows:
        writer.writerow([csv_cell(r[c]) for c in _CSV_COLUMNS])
    return Download("text/csv; charset=utf-8", buf.getvalue().encode("utf-8"), name)


# --------------------------------------------------------------------------- route table

# --------------------------------------------------------------------------- Claude: MCP routes and proposals (SPEC 7.11)

MAX_MCP_DAYS = 62


def _mcp_gate(ctx: Ctx) -> None:
    if not config.get(ctx.cfg, "mcp.enabled", False):
        raise ApiError(403, "mcp_disabled", "Claude access is off: turn it on in Kiply, Settings, Claude")


def _mcp(handler: Callable) -> Callable:
    """An existing read handler offered to Claude: the same answer, but only while Claude access is on."""
    def run(ctx: Ctx):
        _mcp_gate(ctx)
        return handler(ctx)
    run.__name__ = "mcp_" + getattr(handler, "__name__", "handler")
    return run


def _excluded_apps(ctx: Ctx) -> set[str]:
    return {str(a).strip().lower() for a in config.get(ctx.cfg, "mcp.exclude_apps", []) if str(a).strip()}


def _clause_app_excluded(clause: Any, skip: set[str]) -> bool:
    return isinstance(clause, dict) and str(clause.get("app", "")).lower() in skip


def _mcp_range(ctx: Ctx, default_days: int = 14) -> tuple[str, str]:
    today = timeutil.local_day(ctx.now)
    frm, to = ctx.query.get("from"), ctx.query.get("to")
    if frm is None and to is None:
        return timeutil.add_days(today, -(default_days - 1)), today
    return parse_range(frm, to, max_days=MAX_MCP_DAYS)


def h_mcp_overview(ctx: Ctx):
    """Where to start: the days of the range with what is still unassigned, what is pending, and what Claude may not see."""
    _mcp_gate(ctx)
    frm, to = _mcp_range(ctx)
    days = [{k: d[k] for k in ("date", "tracked_s", "assigned_s", "unassigned_s", "ignored_s", "pushed_s", "pushable_s", "is_weekend", "dismissed")}
            for d in resolver.days_summary(ctx.conn, ctx.cfg, frm, to)]
    try:
        configured = ctx.tracker.op_client_or_none() is not None
    except Exception:  # noqa: BLE001
        configured = False
    return 200, {"today": timeutil.local_day(ctx.now), "from": frm, "to": to, "days": days,
                 "pending_proposals": proposals.pending_count(ctx.conn), "openproject_configured": configured,
                 "hidden_apps": sorted(_excluded_apps(ctx))}


def _tree_without(tree: dict, skip: set[str]) -> dict:
    if skip:
        def keep(n: dict) -> dict:   # a hidden app stays hidden when it was in front during a meeting (a nested child)
            kids = n.get("children")
            if not kids:
                return n
            return dict(n, children=[keep(c) for c in kids if not (c.get("nested") and str(c.get("app", "")).lower() in skip)])
        tree = dict(tree, groups=[dict(g, nodes=[keep(n) for n in g.get("nodes", [])]) for g in tree.get("groups", [])
                                  if str(g.get("app", "")).lower() not in skip])
    return tree


def h_mcp_activities(ctx: Ctx):
    """The activities tree of a range (optionally cut to ``start``/``end``), every node with all the work packages its time went to."""
    _mcp_gate(ctx)
    frm, to = parse_range(ctx.query.get("from"), ctx.query.get("to"), max_days=MAX_MCP_DAYS)
    window = _time_window(ctx)
    tree = resolver.activities_tree(ctx.conn, ctx.cfg, frm, to, enrich=ctx.tracker.enrich, with_outcomes=True, **window)
    return 200, _tree_without(tree, _excluded_apps(ctx))


def h_mcp_history(ctx: Ctx):
    _mcp_gate(ctx)
    frm, to = _mcp_range(ctx, default_days=30)
    floor = query_int(ctx, "min_seconds", 120, 0, 86400)
    return 200, resolver.assignment_history(ctx.conn, ctx.cfg, frm, to, min_seconds=floor, exclude_apps=_excluded_apps(ctx),
                                            enrich=ctx.tracker.enrich)


def h_mcp_rules(ctx: Ctx):
    _mcp_gate(ctx)
    skip = _excluded_apps(ctx)
    items = _merge_warnings(ctx, rules.list_rules(ctx.conn, ctx.cfg))
    try:
        health = {h["id"]: h for h in _rule_health(ctx)["rules"]}
    except Exception as exc:  # noqa: BLE001 - the rules themselves still answer
        log.warning("rule health failed: %s", type(exc).__name__)
        health = {}
    out = []
    for r in items:
        if skip and r.get("clauses") and all(_clause_app_excluded(c, skip) for c in r["clauses"]):
            continue
        r["health"] = rulehealth.health_note(health.get(r["id"]))
        out.append(r)
    return 200, {"rules": out}


def h_mcp_suggestions(ctx: Ctx):
    _mcp_gate(ctx)
    status, body = h_suggestions(ctx)
    skip = _excluded_apps(ctx)
    items = [s for s in body.get("suggestions", []) if not (skip and _clause_app_excluded(s.get("clause"), skip))]
    # the exact time ranges of a suggest-only rule's suggestion are for the UI's one-click accept, not for a reader
    body = dict(body, suggestions=[{k: v for k, v in s.items() if k != "ranges"} for s in items])
    return status, body


def _plan_view(plan: dict) -> dict:
    """A push plan as Claude may see it: what would be pushed and what blocks it. The ``plan_id`` that executes it is never shown,
    and neither are the entries' sources; the comments were built without the apps of ``mcp.exclude_apps`` (``_build_plan_view``)."""
    entries = []
    for e in plan.get("entries", []):
        wp = e.get("wp") or {}
        entries.append({"date": e.get("date"), "include": e.get("include", True),
                        "wp": {"id": wp.get("id"), "key": wp.get("key"), "subject": wp.get("subject"), "status": wp.get("status"),
                               "closed": wp.get("status_closed"), "can_log_time": wp.get("can_log_time")},
                        "minutes": e.get("minutes"), "comment": e.get("comment"),
                        "activity": (e.get("activity") or {}).get("name"), "activity_required": e.get("activity_required", False),
                        "warnings": e.get("warnings", []), "errors": e.get("errors", [])})
    keys = ("date", "tracked_minutes", "planned_minutes", "already_logged_minutes", "cap_minutes", "remaining_minutes",
            "over_cap_by_minutes", "is_weekend", "flagged", "flag_reason", "warnings")
    return {"from": plan.get("from"), "to": plan.get("to"), "entries": entries,
            "days": [{k: d.get(k) for k in keys} for d in plan.get("days", [])],
            "totals": plan.get("totals"), "unassigned": plan.get("unassigned"), "unplanned": plan.get("unplanned"),
            "blocking_errors": plan.get("blocking_errors", []), "notices": plan.get("notices", []),
            "first_push": plan.get("first_push", False)}


def _build_plan_view(ctx: Ctx, frm: str, to: str) -> dict:
    client = ctx.op()
    try:
        # a throw-away store: the plan built for Claude is never registered where POST /api/push/execute could find it
        plan = pushplan.build_plan(ctx.conn, ctx.cfg, client, frm, to, include_today=False, comment_detail=None,
                                   clock=ctx.tracker.clock, store=pushplan.PlanStore(), hide_apps=_excluded_apps(ctx))
    except pushplan.PushError as exc:
        raise push_to_api(exc) from None
    except OPError as exc:
        ctx.tracker.note_op_failure(client, exc)
        raise op_to_api(exc) from None
    ctx.tracker.note_op_ok(client)
    return _plan_view(plan)


def h_mcp_push_preview(ctx: Ctx):
    """What a push of the range would create (a read: nothing is written anywhere, and the plan cannot be executed from here)."""
    _mcp_gate(ctx)
    frm, to = parse_range(ctx.query.get("from"), ctx.query.get("to"), max_days=MAX_PUSH_DAYS)
    return 200, _build_plan_view(ctx, frm, to)


def _measure(ctx: Ctx, p: dict) -> float:
    """Seconds of unpushed active time the proposal's clause matches inside its scope (a day, or the window)."""
    window = p.get("window")
    ranges = resolver.matching_ranges(ctx.conn, ctx.cfg, [p["clause"]], p["day"], p["day"],
                                      ts_from=window["start"] if window else None, ts_to=window["end"] if window else None)
    return round(sum(r["end"] - r["start"] for r in ranges), 1)


def h_mcp_propose_assign(ctx: Ctx):
    """``{"proposals": [...]}`` (at most 50): stores each valid one as PENDING; nothing is assigned until the user accepts it in Kiply."""
    _mcp_gate(ctx)
    items = ctx.body.get("proposals")
    if not isinstance(items, list) or not items or len(items) > proposals.MAX_PER_CALL:
        raise ApiError(400, "bad_request", f"proposals must be a list of 1 to {proposals.MAX_PER_CALL} items")
    today = timeutil.local_day(ctx.now)
    skip = _excluded_apps(ctx)
    ok: list[dict] = []
    rejected: list[dict] = []
    wps: dict[int, tuple[dict | None, list[str]]] = {}
    for i, raw in enumerate(items):
        try:
            p = proposals.normalize_assign(raw, today)
            if _clause_app_excluded(p["clause"], skip):
                raise proposals.ProposalError("app_hidden", "that app is hidden from Claude in Kiply's settings")
            if p["action"] == "assign":
                if p["wp_id"] not in wps:
                    try:
                        wps[p["wp_id"]] = resolve_wp(ctx, {"id": p["wp_id"]})
                    except ApiError as exc:
                        if exc.status != 404:
                            raise
                        wps[p["wp_id"]] = (None, [])
                wp, warnings = wps[p["wp_id"]]
                if wp is None:
                    raise proposals.ProposalError("wp_not_found", f"work package {p['wp_id']} does not exist or is not visible")
                p["wp"], p["warnings"] = wp, warnings
            p["seconds"] = _measure(ctx, p)
            if p["seconds"] <= 0:
                raise proposals.ProposalError("no_matching_time", "that clause matches no unpushed active time in that scope")
            ok.append(p)
        except proposals.ProposalError as exc:
            rejected.append({"index": i, "code": exc.code, "message": _clean(exc, 200)})
    try:
        stored = proposals.create(ctx.conn, "assign", ok, ctx.now) if ok else []
    except proposals.ProposalError as exc:
        raise ApiError(409 if exc.code == "too_many" else 400, exc.code, _clean(exc, 200)) from None
    return 200, {"created": stored, "rejected": rejected, "pending": proposals.pending_count(ctx.conn)}


def h_mcp_propose_push(ctx: Ctx):
    """Ask the user to review a push of a range. It stores a pending proposal; the preview and the confirmation stay in the Push view.
    Optional ``comments`` (``[{"date", "wp_id", "comment"}]``) are filled into the matching entries when the user opens it; each
    must name an entry of the preview (day and work package), and they are never sent anywhere unless the user sends the push."""
    _mcp_gate(ctx)
    today = timeutil.local_day(ctx.now)
    try:
        p = proposals.normalize_push(ctx.body, today)
    except proposals.ProposalError as exc:
        raise ApiError(400, exc.code, _clean(exc, 200)) from None
    view = _build_plan_view(ctx, p["from"], p["to"])
    totals = view.get("totals") or {}
    if not totals.get("entries"):
        raise ApiError(400, "nothing_to_push", "a push of that range would create no entries: assign the time first")
    planned = {(e.get("date"), (e.get("wp") or {}).get("id")) for e in view.get("entries", [])}
    for c in p.get("comments", []):
        if (c["date"], c["wp_id"]) not in planned:
            raise ApiError(400, "no_such_entry", f"the push of that range has no entry for {c['date']} and work package "
                                                 f"{c['wp_id']}: comment only entries of kiply_push_preview")
    p["summary"] = {"entries": totals.get("entries"), "minutes": totals.get("minutes"),
                    "blocking_errors": view["blocking_errors"], "unassigned_s": (view.get("unassigned") or {}).get("seconds", 0)}
    try:
        stored = proposals.create(ctx.conn, "push", [p], ctx.now)
    except proposals.ProposalError as exc:
        raise ApiError(409 if exc.code == "too_many" else 400, exc.code, _clean(exc, 200)) from None
    return 200, {"created": stored, "plan": view}


def h_mcp_proposals(ctx: Ctx):
    _mcp_gate(ctx)
    status = ctx.query.get("status", "pending")
    if status not in (*proposals.STATUSES, "all"):
        raise ApiError(400, "bad_request", "status must be pending, accepted, rejected, withdrawn or all")
    return 200, {"proposals": proposals.list_proposals(ctx.conn, None if status == "all" else status, limit=100)}


def h_mcp_proposal_withdraw(ctx: Ctx):
    _mcp_gate(ctx)
    try:
        return 200, {"proposal": proposals.decide(ctx.conn, int(ctx.req.params[0]), "withdrawn", ctx.now)}
    except proposals.ProposalError as exc:
        raise ApiError(404 if exc.code == "not_found" else 409, exc.code, _clean(exc, 200)) from None


# ---- the web UI side: the user decides

def h_proposals_list(ctx: Ctx):
    status = ctx.query.get("status", "pending")
    if status not in (*proposals.STATUSES, "all"):
        raise ApiError(400, "bad_request", "status must be pending, accepted, rejected, withdrawn or all")
    items = proposals.list_proposals(ctx.conn, None if status == "all" else status)
    return 200, {"proposals": items, "pending": proposals.pending_count(ctx.conn)}


def _monday_of(day: str) -> str:
    d = timeutil.parse_day(day)
    return (d - _dt.timedelta(days=d.weekday())).isoformat()


def _assign_body(p: dict) -> dict:
    """The POST /api/assign body that applies a proposal: what a click on "Assign to work package" would send."""
    body: dict[str, Any] = {"action": p["action"], "clauses": [p["clause"]], "name": (p.get("label") or "")[:120] or None,
                            "activity_id": p.get("activity_id"), "comment": p.get("comment")}
    if p["action"] == "assign":
        body["wp"] = {"id": p["wp_id"]}
    if p["scope"] == "rule":
        body.update(persist=True, applies_from=p.get("applies_from") or _monday_of(p["day"]))
    elif p["scope"] == "day":
        body.update(persist=False, scope={"from": p["day"], "to": p["day"]})
    else:
        body.update(persist=False, window=dict(p["window"]))
    return body


def _proposal_or_error(ctx: Ctx, kind: str | None = None) -> dict:
    pid = int(ctx.req.params[0])
    p = proposals.get(ctx.conn, pid)
    if p is None:
        raise ApiError(404, "not_found", "no such proposal")
    if p["status"] != "pending":
        raise ApiError(409, "not_pending", "that proposal was already decided")
    if kind is not None and p["kind"] != kind:
        raise ApiError(400, "bad_request", f"that is not a {kind} proposal")
    return p


def _decide(conn: sqlite3.Connection, pid: int, status: str, now: float, result: Any = None) -> dict:
    """``proposals.decide`` with its refusals as answers: the proposal may have been withdrawn by Claude, or decided
    in another tab, since this request read it (404 ``not_found`` / 409 ``not_pending``)."""
    try:
        return proposals.decide(conn, pid, status, now, result)
    except proposals.ProposalError as exc:
        raise ApiError(404 if exc.code == "not_found" else 409, exc.code, _clean(exc, 200)) from None


def h_proposal_accept(ctx: Ctx):
    """Apply an assignment proposal exactly as ``POST /api/assign`` would (the answer is that call's answer, so the UI can offer Undo).

    The proposal is marked accepted inside the transaction that writes the assignment: a proposal withdrawn or decided
    by another request in the meantime makes the whole accept a 409 with nothing applied, and an assignment that fails
    leaves the proposal pending."""
    p = _proposal_or_error(ctx, "assign")
    original = ctx.req
    ctx.req = Req(original.method, original.path, original.query, _assign_body(p), ())

    def claim(conn: sqlite3.Connection, applied: dict) -> None:
        _decide(conn, p["id"], "accepted", ctx.now, applied)

    try:
        status, applied = h_assign(ctx, in_txn=claim)
    finally:
        ctx.req = original
    return status, {"proposal": proposals.get(ctx.conn, p["id"]), "assign": applied}


def h_proposal_reject(ctx: Ctx):
    _proposal_or_error(ctx)
    return 200, {"proposal": _decide(ctx.conn, int(ctx.req.params[0]), "rejected", ctx.now)}


def h_proposal_resolve(ctx: Ctx):
    """The user dealt with a proposal elsewhere (edited it in the Assign dialog, or opened the push it asks for): close it."""
    _proposal_or_error(ctx)
    status = ctx.body.get("status")
    if status not in ("accepted", "rejected"):
        raise ApiError(400, "bad_request", "status must be accepted or rejected")
    return 200, {"proposal": _decide(ctx.conn, int(ctx.req.params[0]), status, ctx.now, {"by": "user"})}



_PARAMS = {"<id>": r"([0-9]{1,12})", "<date>": r"([0-9]{4}-[0-9]{2}-[0-9]{2})", "<ref>": r"([A-Za-z0-9_-]{1,40})"}


@dataclass(frozen=True)
class Route:
    method: str
    template: str
    handler: Callable
    auth: str  # "ui" | "ingest" | "none" | "health" | "mcp" (the MCP token, /api/mcp/* only)
    regex: re.Pattern
    body_limit: int


def _route(method: str, template: str, handler: Callable, auth: str = "ui", body_limit: int | None = None) -> Route:
    pattern = re.escape(template)
    for token, rx in _PARAMS.items():
        pattern = pattern.replace(re.escape(token), rx)
    return Route(method, template, handler, auth, re.compile(pattern),
                 body_limit or (MAX_BODY_INGEST if auth == "ingest" else MAX_BODY_API))


ROUTES: tuple[Route, ...] = (
    _route("GET", "/api/health", h_health, "health"),
    _route("POST", "/api/session", h_session, "none"),
    _route("POST", "/api/ingest/window", h_ingest_window, "ingest"),
    _route("POST", "/api/ingest/browser", h_ingest_browser, "ingest"),
    _route("POST", "/api/ingest/pause", h_ingest_pause, "ingest"),
    _route("POST", "/api/ingest/screenshot", h_ingest_screenshot, "ingest", body_limit=screenshots.MAX_UPLOAD_BODY),
    _route("POST", "/api/ingest/agent", h_ingest_agent, "ingest", body_limit=MAX_BODY_AGENT),
    _route("GET", "/api/status", h_status),
    _route("GET", "/api/day", h_day),
    _route("GET", "/api/days", h_days),
    _route("POST", "/api/days/<date>/dismiss", h_dismiss),
    _route("GET", "/api/activities", h_activities),
    _route("GET", "/api/open", h_open),
    _route("POST", "/api/assign", h_assign),
    _route("POST", "/api/assign/undo", h_assign_undo),
    _route("POST", "/api/unassign", h_unassign),
    _route("POST", "/api/blocks", h_block_create),
    _route("PATCH", "/api/meetings/<id>", h_meeting_patch),
    _route("DELETE", "/api/meetings/<id>", h_meeting_delete),
    _route("POST", "/api/pause", h_pause),
    _route("GET", "/api/rules", h_rules_list),
    _route("GET", "/api/rules/health", h_rules_health),
    _route("POST", "/api/rules", h_rule_create),
    _route("POST", "/api/rules/preview", h_rule_preview_post),
    _route("PUT", "/api/rules/<id>", h_rule_update),
    _route("DELETE", "/api/rules/<id>", h_rule_delete),
    _route("GET", "/api/rules/<id>/preview", h_rule_preview_get),
    _route("GET", "/api/suggestions", h_suggestions),
    _route("GET", "/api/op/work-packages", h_wp_list),
    _route("GET", "/api/op/work-packages/<ref>", h_wp_get),
    _route("GET", "/api/op/activities", h_op_activities),
    _route("POST", "/api/op/test", h_op_test),
    _route("POST", "/api/push/preview", h_push_preview),
    _route("POST", "/api/push/execute", h_push_execute),
    _route("GET", "/api/pushes", h_pushes),
    _route("POST", "/api/pushes/verify", h_pushes_verify),
    _route("POST", "/api/pushes/<id>/resolve", h_push_resolve),
    _route("POST", "/api/pushes/<id>/recheck", h_push_recheck),
    _route("GET", "/api/settings", h_settings_get),
    _route("PUT", "/api/settings", h_settings_put),
    _route("GET", "/api/settings/connection-info", h_connection_info),
    _route("POST", "/api/maintenance/purge", h_purge),
    _route("POST", "/api/maintenance/scrub", h_scrub),
    _route("GET", "/api/integrations/vscode", h_vscode_get),
    _route("POST", "/api/integrations/vscode/apply", h_vscode_apply),
    _route("GET", "/api/integrations/claude-code", h_claude_code_get),
    _route("GET", "/api/diagnostics/titles", h_titles),
    _route("GET", "/api/export", h_export),
    _route("GET", "/api/screenshots", h_screenshots),
    _route("GET", "/api/screenshots/<ref>", h_screenshot_image),
    _route("POST", "/api/screenshots/delete", h_screenshots_delete),
    _route("GET", "/api/proposals", h_proposals_list),
    _route("POST", "/api/proposals/<id>/accept", h_proposal_accept),
    _route("POST", "/api/proposals/<id>/reject", h_proposal_reject),
    _route("POST", "/api/proposals/<id>/resolve", h_proposal_resolve),
    # Claude: its own token, only these routes
    _route("GET", "/api/mcp/overview", h_mcp_overview, "mcp"),
    _route("GET", "/api/mcp/activities", h_mcp_activities, "mcp"),
    _route("GET", "/api/mcp/history", h_mcp_history, "mcp"),
    _route("GET", "/api/mcp/rules", h_mcp_rules, "mcp"),
    _route("GET", "/api/mcp/suggestions", h_mcp_suggestions, "mcp"),
    _route("GET", "/api/mcp/work-packages", _mcp(h_wp_list), "mcp"),
    _route("GET", "/api/mcp/work-packages/<ref>", _mcp(h_wp_get), "mcp"),
    _route("GET", "/api/mcp/op-activities", _mcp(h_op_activities), "mcp"),
    _route("GET", "/api/mcp/push-preview", h_mcp_push_preview, "mcp"),
    _route("GET", "/api/mcp/proposals", h_mcp_proposals, "mcp"),
    _route("POST", "/api/mcp/proposals", h_mcp_propose_assign, "mcp"),
    _route("POST", "/api/mcp/proposals/push", h_mcp_propose_push, "mcp"),
    _route("POST", "/api/mcp/proposals/<id>/withdraw", h_mcp_proposal_withdraw, "mcp"),
)
