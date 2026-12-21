"""Push plans: preview (``build_plan``), the only path that writes to OpenProject (``execute_plan``), the ledger
audit (``verify_pushes``, ``resolve_push``, ``list_pushes``) and crash recovery (``reconcile_pending``).

Reading guide (docs/SPEC.md section 8, every rule is numbered there):

* A plan is built from FRESH OpenProject data (scope, permission, hours already logged, holidays) and frozen: each
  entry keeps the exact interval list it was computed from, cut at ``plan.created``.
* ``execute_plan`` trusts nothing from the request except the few editable fields.  It validates them against fresh
  data, re-checks the frozen intervals against the database, and then, per entry and serialised by one process-wide
  write lock: re-reads the day total, commits a ``pending`` ledger row together with the consumed intervals, and only
  then POSTs.  The ledger is therefore always at least as pessimistic as reality: an interval is "used" before the
  request leaves the machine, and it is released only when OpenProject definitively refused it.
* An outcome that cannot be proven (timeout, dropped connection, 5xx, unparsable answer) is ``unknown``: the
  intervals stay consumed, the POST is never retried, and a lookup tries to find the entry that may have been created.
* A row that this process is sending (``_INFLIGHT``, registered before its ``pending`` row is committed) cannot be
  released or confirmed by hand, and a late outcome only ever updates a row that is still ``pending|unknown``: the
  entry may exist in OpenProject while the same time is offered (and pushed) again otherwise.
* Everything that cannot be verified blocks (never allows): hours already logged, project scope, log permission,
  working-day calendar.

All arithmetic is integer: minutes for entries, milliseconds for tracked time; rounding is half-up written out by
hand (never Python's ``round``).
"""

from __future__ import annotations

import copy
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Iterable

from . import config, timeutil
from . import openproject as opmod
from .openproject import OPAmbiguousError, OPError

log = logging.getLogger("kiply.pushplan")

PLAN_TTL_S = 2 * 3600.0  # of wall-clock-like time: suspended time counts (see _boot_clock)
MAX_PLANS = 10
MAX_RANGE_DAYS = 31  # the PREVIEW's span; verify has its own, wider limit
VERIFY_MAX_RANGE_DAYS = 400  # the History view audits oldest created push .. today (clamped to today - 399)
LOW_TRACKED_MINUTES = 60
COMMENT_LIMIT = 255
COMMENT_INPUT_LIMIT = 2000
EPS = 0.0015  # timestamps are quantised to 1 ms; this absorbs float noise
OVERRIDES = ("cap", "scope", "weekend")
ENTRY_EDITABLE_KEYS = frozenset({"id", "include", "minutes", "comment", "activity_id", "overrides", "ack_language"})
REQUEST_KEYS = frozenset({"plan_id", "confirm", "entries", "confirm_days"})
RECONCILE_SLACK_S = 60.0  # SPEC 8.9: ignore entries created before the push row minus this
RECONCILE_MAX_ROWS = 200
VERIFY_MAX_CHECKS = 500

_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,98}")
_PROJECT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,39}")

# App display names allowed in generated comments (SPEC 8.11): nothing else about a window ever leaves the machine.
_APP_NAMES = {"vscode": "VS Code", "chrome": "Chrome", "firefox": "Firefox", "teams": "Teams", "outlook": "Outlook",
              "terminal": "Terminal", "files": "Files", "ide": "IDE", "gmail": "Gmail", "thunderbird": "Thunderbird",
              "evolution": "Evolution", "geary": "Geary"}
_WM_CLASS_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,39}")
_NEVER_IN_COMMENTS = {"private", "idle", "locked"}

# Words that are Spanish and (almost) never plain English: two of them mark a comment as "not English".
_SPANISH_STOPWORDS = frozenset(
    "de la el los las que y en un una por para con del se es su al lo como pero sus ya fue este ha porque esta entre "
    "cuando muy sin sobre tambien hasta hay donde desde todo nos durante todos reunion revision tarea trabajo "
    "proyecto cambios arreglar correccion pruebas llamada".split())


# --------------------------------------------------------------------------- errors


class PushError(Exception):
    """Raised by the public entry points.  ``status`` is the HTTP status the server should answer with
    (400 validation, 404 unknown id, 409 state conflicts, 5xx internal), ``code`` the snake_case error code."""

    def __init__(self, code: str, message: str, *, status: int = 400, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": str(self), "details": self.details}}


# --------------------------------------------------------------------------- schema


def ensure_schema(conn: sqlite3.Connection) -> None:
    """The audit table (docs/SPEC.md section 8.5: overrides are recorded and never persisted in config)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kiply_push_audit ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " push_id INTEGER NOT NULL,"
        " ts REAL NOT NULL,"
        " plan_id_hash TEXT,"
        " batch_id TEXT,"
        " entry_id TEXT,"
        " wp_id INTEGER NOT NULL,"
        " spent_on TEXT NOT NULL,"
        " minutes INTEGER NOT NULL,"
        " overrides_requested TEXT NOT NULL DEFAULT '[]',"
        " overrides_used TEXT NOT NULL DEFAULT '[]',"
        " ack_language INTEGER NOT NULL DEFAULT 0,"
        " comment_edited INTEGER NOT NULL DEFAULT 0,"
        " day_confirmed INTEGER NOT NULL DEFAULT 0)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_kiply_push_audit_push ON kiply_push_audit (push_id)")
    # Created rows whose entry OpenProject stored with other values than the ones sent (or that the user linked
    # although they differ).  ``fields`` is a comma list of fixed field names, never user data.  A row listed here is not
    # a verified entry: it does not lift the first-push guard.  No foreign key: the ledger table belongs to db.py.
    conn.execute("CREATE TABLE IF NOT EXISTS kiply_push_mismatch ("
                 " push_id INTEGER PRIMARY KEY,"
                 " fields TEXT NOT NULL)")


# --------------------------------------------------------------------------- pure helpers


def half_up_div(n: int, d: int) -> int:
    """round(n / d) with halves rounding up, for non-negative integers (never Python's banker's ``round``)."""
    return (2 * n + d) // (2 * d)


def round_day_minutes(ms_list: list[int], quantum: int, mode: str) -> list[int]:
    """Day-level largest-remainder rounding (SPEC 8.6).

    The day's tracked total (milliseconds) is rounded ONCE to a multiple of ``quantum`` minutes (``nearest`` is
    half-up, ``up``, ``down``), then distributed over the entries as multiples of the quantum: every entry gets the
    floor of its own share and the leftover quanta go to the entries with the largest remainders (ties: larger
    entry, then earlier).  The returned minutes therefore sum to the rounded tracked total of the day."""
    if quantum < 1:
        raise ValueError("quantum must be >= 1")
    if mode not in ("nearest", "up", "down"):
        raise ValueError("round mode must be nearest, up or down")
    qm = quantum * 60000
    total = sum(ms_list)
    floor_units, rem = divmod(total, qm)
    if mode == "up":
        units = floor_units + (1 if rem else 0)
    elif mode == "down":
        units = floor_units
    else:
        units = floor_units + (1 if 2 * rem >= qm else 0)
    base = [m // qm for m in ms_list]
    frac = [m % qm for m in ms_list]
    extra = units - sum(base)
    out = base[:]
    order = sorted(range(len(ms_list)), key=lambda i: (-frac[i], -ms_list[i], i))
    for i in order[:max(0, extra)]:
        out[i] += 1
    return [u * quantum for u in out]


def normalize_comment(text: str, limit: int = COMMENT_LIMIT) -> str:
    """Single line, control/format characters stripped, whitespace collapsed, truncated with an ellipsis."""
    if not isinstance(text, str):
        return ""
    chars = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in "\r\n\t\v\f\x85" or cat in ("Zl", "Zp", "Zs"):
            chars.append(" ")
        elif cat in ("Cc", "Cf", "Cs", "Co", "Cn"):
            continue
        else:
            chars.append(ch)
    out = " ".join("".join(chars).split())
    if len(out) > limit:
        out = out[:limit - 1].rstrip() + "…"
    return out


def looks_non_english(text: str) -> bool:
    """Heuristic of SPEC 8.2: a non-ASCII letter, or at least two Spanish stopwords.  Deliberately blunt: a false
    positive only asks the user to tick "this is fine"."""
    if not text:
        return False
    if any(ch.isalpha() and ord(ch) > 127 for ch in text):
        return True
    words = [unicodedata.normalize("NFKD", w).encode("ascii", "ignore").decode().lower() for w in _WORD_RE.findall(text)]
    return sum(1 for w in words if w in _SPANISH_STOPWORDS) >= 2


def cap_minutes(hours: Any) -> int:
    """Whole minutes of the daily cap (``8.5`` -> 510).  Decimal arithmetic: ``7.1 * 60`` must not become 425."""
    return int(Decimal(str(hours)) * 60)


def _project_name(value: Any) -> str | None:
    """A VS Code project / repository folder name, only if it is a plain ASCII name (no path, no markup)."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if _PROJECT_RE.fullmatch(value) and ".." not in value else None


def _app_display(facets: dict) -> str | None:
    app = facets.get("app")
    if not isinstance(app, str) or app in _NEVER_IN_COMMENTS:
        return None
    if app == "other":
        # a window class is an application identifier (org.gnome.Nautilus, slack); anything that looks like free
        # text is never printed
        wm = facets.get("wm_class")
        if not isinstance(wm, str) or not _WM_CLASS_RE.fullmatch(wm):
            return "Other"
        name = wm.rsplit(".", 1)[-1].replace("-", " ").replace("_", " ").strip()
        return name[:1].upper() + name[1:] if name else "Other"
    return _APP_NAMES.get(app)


def generated_comment(parts: list[tuple[dict, str, float]], detail: str) -> str:
    """The comment generated for an entry (SPEC 8.11).  ``parts`` = (facets, track, seconds) of its intervals.
    Only an allowlist of facts is ever used: app display names, the VS Code / IDE project, the browser domain and the literal
    ``Meeting (Teams)``; never chat, channel, person or meeting names, titles, file/branch names, URL paths."""
    if detail == "none":
        return ""
    apps: dict[str, dict] = {}
    meetings: dict[str, float] = {}
    for facets, track, seconds in parts:
        if not isinstance(facets, dict):
            continue
        if track == "meeting" or facets.get("app") == "meeting":
            label = "Meeting (Teams)" if facets.get("meeting_app") == "teams" else "Meeting"
            meetings[label] = meetings.get(label, 0.0) + seconds
            continue
        name = _app_display(facets)
        if name is None:
            continue
        slot = apps.setdefault(name, {"seconds": 0.0, "contexts": {}})
        slot["seconds"] += seconds
        context = None
        if detail == "contexts":
            app = facets.get("app")
            if app in ("vscode", "ide"):
                context = _project_name(facets.get("project"))
                if context is None:
                    context = _project_name(str(facets.get("repo_path") or "").rstrip("/").rsplit("/", 1)[-1])
            elif app in ("chrome", "firefox"):
                domain = str(facets.get("domain") or "")
                context = domain.lower() if _HOST_RE.fullmatch(domain) else None
        if context:
            slot["contexts"][context] = slot["contexts"].get(context, 0.0) + seconds
    items: list[tuple[float, str]] = []
    for name, slot in apps.items():
        text = name
        if slot["contexts"]:
            top = sorted(slot["contexts"], key=lambda c: (-slot["contexts"][c], c))[:3]
            text = f"{name}: {', '.join(top)}"
        items.append((slot["seconds"], text))
    items.extend((s, label) for label, s in meetings.items())
    items.sort(key=lambda it: (-it[0], it[1]))
    sep = "; " if detail == "contexts" else ", "
    return normalize_comment(sep.join(text for _, text in items))


def _check_range(day_from: Any, day_to: Any, max_days: int = MAX_RANGE_DAYS,
                 what: str = "push preview") -> tuple[str, str]:
    for d in (day_from, day_to):
        if not isinstance(d, str) or not _DAY_RE.fullmatch(d):
            raise PushError("bad_range", "dates must be YYYY-MM-DD")
        try:
            timeutil.parse_day(d)
        except ValueError:
            raise PushError("bad_range", "not a calendar date") from None
    if day_from > day_to:
        raise PushError("bad_range", "from must not be after to")
    span = (timeutil.parse_day(day_to) - timeutil.parse_day(day_from)).days + 1
    if span > max_days:
        raise PushError("bad_range", f"the {what} covers at most {max_days} days")
    return day_from, day_to


def _fmt_minutes(m: int) -> str:
    h, mm = divmod(abs(m), 60)
    return (f"{h}h " if h else "") + f"{mm:02d}m" if h else f"{mm}m"


# --------------------------------------------------------------------------- settings


@dataclass
class _Settings:
    round_minutes: int
    round_mode: str
    min_entry_minutes: int
    cap_minutes: int
    cap_hours: Any
    allow_weekends: bool
    include_today: bool
    comment_detail: str
    activity_by_project: dict[int, int]
    default_activity_id: int | None
    first_push_guard: bool


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value <= 0 or value > 100000:
        raise PushError("bad_config", f"{name} must be a positive number", status=500)
    return int(value) if float(value).is_integer() else int(value) + 1  # a fractional quantum rounds UP (safer)


def _settings(cfg: dict, include_today: bool | None, comment_detail: str | None) -> _Settings:
    detail = comment_detail if comment_detail is not None else config.get(cfg, "push.comment_detail", "apps")
    if detail not in ("none", "apps", "contexts"):
        raise PushError("bad_request", "comment_detail must be none, apps or contexts")
    mode = config.get(cfg, "push.round_mode", "nearest")
    if mode not in ("nearest", "up", "down"):
        raise PushError("bad_config", "push.round_mode must be nearest, up or down", status=500)
    cap_hours = config.get(cfg, "push.max_hours_per_day", config.SAFE_MAX_HOURS)
    if isinstance(cap_hours, bool) or not isinstance(cap_hours, (int, float)) or not (0 < cap_hours <= 24):
        raise PushError("bad_config", "push.max_hours_per_day must be in (0, 24]", status=500)
    inc = include_today if include_today is not None else config.get(cfg, "push.include_today", False)
    if not isinstance(inc, bool):
        raise PushError("bad_request", "include_today must be a boolean")
    by_project: dict[int, int] = {}
    for key, value in (config.get(cfg, "openproject.activity_by_project", {}) or {}).items():
        try:
            if isinstance(value, int) and not isinstance(value, bool):
                by_project[int(key)] = value
        except (TypeError, ValueError):
            continue
    default_act = config.get(cfg, "openproject.default_activity_id", None)
    return _Settings(
        round_minutes=_positive_int(config.get(cfg, "push.round_minutes", 15), "push.round_minutes"),
        round_mode=mode,
        min_entry_minutes=_positive_int(config.get(cfg, "push.min_entry_minutes", 15), "push.min_entry_minutes"),
        cap_minutes=cap_minutes(cap_hours),
        cap_hours=cap_hours,
        allow_weekends=config.get(cfg, "push.allow_weekends", False) is True,
        include_today=inc,
        comment_detail=detail,
        activity_by_project=by_project,
        default_activity_id=default_act if isinstance(default_act, int) and not isinstance(default_act, bool) else None,
        first_push_guard=config.get(cfg, "push.first_push_single_entry", True) is not False,
    )


# --------------------------------------------------------------------------- plan model


@dataclass
class _Iv:
    start: float
    end: float
    track: str
    wp_id: int
    label: str = ""
    activity_id: int | None = None
    comment: str | None = None
    facets: dict = field(default_factory=dict)
    wp_key: str | None = None
    wp_subject: str | None = None

    @property
    def seconds(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class PlanEntry:
    id: str
    day: str
    wp_id: int
    activity_id: int | None
    intervals: list[tuple[float, float, str]]
    ms: int
    available_s: float
    minutes: int
    include: bool
    comment: str
    comment_origin: str  # "generated" | "rule"
    sources: list[dict]
    wp: dict | None  # fresh snapshot at preview
    allowed_overrides: list[str] = field(default_factory=list)
    activity_name: str | None = None
    # what the user can pick for this work package ([{"id", "name"}]); None: OpenProject could not tell (the UI offers a retry)
    activity_options: list[dict] | None = None
    label: str = ""
    display_key: str | None = None
    display_subject: str | None = None
    warnings: list[str] = field(default_factory=list)
    issues: list = field(default_factory=list)  # _Issue list from the preview (informational)
    already_on_wp: int = 0


@dataclass
class Plan:
    plan_id: str
    created: float
    created_mono: float  # the store's clock at build time (suspend-aware by default, see PlanStore)
    public: dict
    entries: "OrderedDict[str, PlanEntry]"
    days: dict[str, dict]
    flagged_days: set
    st: _Settings
    state: str = "open"  # open -> executing -> done | failed
    results: dict | None = None
    touched: bool = False  # a ledger row was committed: the plan can no longer be reopened
    stale_reasons: list[dict] = field(default_factory=list)


def _boot_clock() -> float:
    """Seconds since boot INCLUDING time spent suspended (``CLOCK_BOOTTIME``).  ``time.monotonic`` stops while the machine
    sleeps, so a plan built before a laptop's night in a bag would still look minutes old the next morning.  Falls back
    to the monotonic clock where ``CLOCK_BOOTTIME`` does not exist."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic()


class PlanStore:
    """Process-wide registry of plans: at most ``max_plans``, ``ttl_s`` seconds on a clock that keeps running through a
    suspend (:func:`_boot_clock`; tests inject their own), every state change under one lock (SPEC 8.8)."""

    def __init__(self, *, max_plans: int = MAX_PLANS, ttl_s: float = PLAN_TTL_S,
                 clock: Callable[[], float] = _boot_clock):
        self.lock = threading.RLock()
        self.max_plans = max_plans
        self.ttl_s = ttl_s
        self.clock = clock
        self._plans: "OrderedDict[str, Plan]" = OrderedDict()

    def __len__(self) -> int:
        with self.lock:
            self._purge()
            return len(self._plans)

    def _purge(self) -> None:
        now = self.clock()
        for pid in [p for p, plan in self._plans.items()
                    if plan.state != "executing" and now - plan.created_mono > self.ttl_s]:
            del self._plans[pid]

    def add(self, plan: Plan) -> None:
        with self.lock:
            self._purge()
            while len(self._plans) >= self.max_plans:
                victim = next((p for p, pl in self._plans.items() if pl.state != "executing"), None)
                if victim is None:
                    raise PushError("too_many_plans", "too many plans are executing at the same time", status=429)
                del self._plans[victim]
            self._plans[plan.plan_id] = plan

    def get(self, plan_id: Any) -> Plan | None:
        with self.lock:
            self._purge()
            return self._plans.get(plan_id) if isinstance(plan_id, str) else None

    def claim(self, plan_id: Any) -> tuple[Plan, bool]:
        """Atomically take a plan for execution.  Returns ``(plan, replay)``; ``replay`` is True for a finished plan
        whose stored results must be returned as they are.  Errors are the 409s of SPEC 8.8."""
        with self.lock:
            plan = self.get(plan_id)
            if plan is None:
                raise PushError("plan_expired", "this plan expired or does not exist: preview again", status=409)
            if plan.state == "executing":
                raise PushError("plan_in_progress", "this plan is being executed", status=409)
            if plan.state == "done":
                return plan, True
            if plan.state == "failed":
                raise PushError("plan_consumed", "this plan was already used and cannot run again: preview again",
                                status=409)
            plan.state = "executing"
            return plan, False

    def settle(self, plan: Plan, state: str) -> None:
        with self.lock:
            plan.state = state


STORE = PlanStore()
_WRITE_LOCK = threading.Lock()  # serialises "re-read the day total -> commit ledger -> POST" across all plans
_INFLIGHT: set[int] = set()
_INFLIGHT_LOCK = threading.Lock()


# --------------------------------------------------------------------------- interval loading


def _default_provider() -> Callable:
    try:
        from . import resolver
    except ImportError as exc:  # pragma: no cover - the resolver is another module
        raise PushError("resolver_unavailable", "the resolver module is not available", status=500) from exc
    return resolver.assigned_intervals


def _load_intervals(conn, cfg, day_from: str, day_to: str, created: float, provider: Callable) -> dict[str, list[_Iv]]:
    """Assigned, unpushed intervals per local day: cut at ``created`` (no later time is ever included), split at
    local midnights and made disjoint (a defensive pass: the resolver's timeline is exclusive already)."""
    by_day: dict[str, list[_Iv]] = {}
    for raw in provider(conn, cfg, day_from, day_to):
        wp_id = getattr(raw, "wp_id", None)
        if isinstance(wp_id, bool) or not isinstance(wp_id, int):
            continue
        start, end = float(raw.start_ts), min(float(raw.end_ts), created)
        track = raw.track if raw.track in ("foreground", "meeting") else "foreground"
        cur = start
        while cur < end - EPS / 3:
            day = timeutil.local_day(cur)
            nxt = min(end, timeutil.next_midnight(cur))
            if day_from <= day <= day_to and nxt - cur > EPS / 3:
                by_day.setdefault(day, []).append(_Iv(
                    cur, nxt, track, wp_id, label=str(raw.label or ""), activity_id=raw.activity_id,
                    comment=raw.comment, facets=dict(raw.facets or {}), wp_key=raw.wp_key, wp_subject=raw.wp_subject))
            cur = nxt
    for day, ivs in by_day.items():
        ivs.sort(key=lambda i: (i.start, i.end))
        clean: list[_Iv] = []
        last_end = float("-inf")
        for iv in ivs:
            if iv.start < last_end:
                iv.start = last_end
            if iv.end - iv.start > EPS / 3:
                clean.append(iv)
                last_end = iv.end
        by_day[day] = clean
    return by_day


def _ms(iv: _Iv) -> int:
    return int((iv.end - iv.start) * 1000 + 0.5)


def _day_credit_ms(conn, day: str) -> int:
    """Milliseconds the day's earlier pushes were rounded UP beyond the time they consumed.

    A push of ``M`` minutes that consumed ``C`` seconds (``C < M * 60``: the rounding or a manual edit asked for more
    than the intervals held) has already "paid" ``M * 60 - C`` seconds of the day's remaining time.  Without netting
    that surplus out of the next preview of the same day the leftover would be rounded and pushed a second time:
    pushing after every few minutes would inflate the day by up to a quantum each time.  With it, the day's pushed
    total stays within half a quantum of its tracked total however many times the day is pushed:
    ``remaining - credit == tracked - pushed`` (all in the same unit)."""
    total = 0
    for row in conn.execute("SELECT hours, seconds FROM pushes WHERE spent_on = ? "
                            "AND status IN ('pending', 'created', 'unknown')", (day,)):
        total += max(0, _row_minutes(row) * 60000 - int(float(row["seconds"]) * 1000 + 0.5))
    return total


def _net_credit(ms_list: list[int], credit_ms: int) -> list[int]:
    """Take ``credit_ms`` off the day's entries, largest first (deterministic), never below zero."""
    out = list(ms_list)
    left = credit_ms
    for i in sorted(range(len(out)), key=lambda i: (-out[i], i)):
        if left <= 0:
            break
        cut = min(out[i], left)
        out[i] -= cut
        left -= cut
    return out


def _is_dismissed(conn, day: str) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", ("dismissed:" + day,)).fetchone()
    return bool(row) and str(row[0]).strip().lower() not in ("", "0", "false", "null", "none")


def _merge(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1] + EPS:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _covered(spans: list[tuple[float, float]], start: float, end: float) -> bool:
    return any(s <= start + EPS and e >= end - EPS for s, e in spans)


# --------------------------------------------------------------------------- ledger helpers


def _row_minutes(row) -> int:
    return int(float(row["hours"]) * 60 + 0.5)


def _match_ledger_row(row, entries: list[dict], claimed: set[int], *, use_created_at: bool = True) -> list[dict]:
    """OpenProject entries that could be the one a ledger row created: same day, same work package, same minutes,
    created no earlier than the row minus 60 s, not already linked to another ledger row.  ``use_created_at=False``
    drops the creation-time test (and its need for a timestamp): that is the question "is there ANY look-alike?" asked
    before the user frees the time, where a clock difference between this machine and OpenProject must not hide one."""
    minutes = _row_minutes(row)
    out = []
    for e in entries:
        if e["ongoing"] or e["id"] in claimed or e["spent_on"] != row["spent_on"] or e["wp_id"] != row["wp_id"]:
            continue
        if e["minutes"] != minutes or (use_created_at and e["created_ts"] is None):
            continue
        if row["activity_id"] is not None and e["activity_id"] is not None and row["activity_id"] != e["activity_id"]:
            continue
        if use_created_at and e["created_ts"] < float(row["created_at"]) - RECONCILE_SLACK_S:
            continue
        out.append(e)
    return out


def _claimed_ids(conn) -> set[int]:
    return {r[0] for r in conn.execute("SELECT op_time_entry_id FROM pushes WHERE op_time_entry_id IS NOT NULL")}


def _unseen_ledger_minutes(conn, entries: list[dict] | None, day_from: str, day_to: str) -> dict[str, int]:
    """Minutes of ``pending|unknown`` ledger rows that are NOT yet visible in OpenProject's own figure, per day.
    ``created`` rows are never added (they are in OpenProject's number already).  When the entry list is unavailable
    every such row counts (pessimistic)."""
    rows = conn.execute(
        "SELECT id, spent_on, wp_id, hours, created_at, op_time_entry_id, activity_id FROM pushes "
        "WHERE spent_on >= ? AND spent_on <= ? AND status IN ('pending', 'unknown') ORDER BY created_at, id",
        (day_from, day_to)).fetchall()
    claimed = _claimed_ids(conn)
    out: dict[str, int] = {}
    for row in rows:
        if row["op_time_entry_id"] is not None:
            continue
        if entries is not None:
            matches = _match_ledger_row(row, entries, claimed)
            if matches:
                claimed.add(matches[0]["id"])
                continue
        out[row["spent_on"]] = out.get(row["spent_on"], 0) + _row_minutes(row)
    return out


@dataclass
class _DayLedger:
    logged: dict[str, int]  # OpenProject figure per day (empty when failed)
    pending: dict[str, int]
    failed: bool
    entries: list[dict] | None  # my OpenProject entries in the range (ongoing included), None if unavailable


def _read_ledger(conn, op, day_from: str, day_to: str) -> _DayLedger:
    try:
        logged = op.logged_minutes_by_day(day_from, day_to)
    except (OPError, ValueError):
        return _DayLedger({}, {}, True, None)
    try:
        entries = op.time_entries(day_from, day_to, include_ongoing=True)
    except (OPError, ValueError):
        entries = None
    return _DayLedger(dict(logged), _unseen_ledger_minutes(conn, entries, day_from, day_to), False, entries)


# --------------------------------------------------------------------------- issues (shared by preview and execute)


@dataclass
class _Issue:
    code: str
    message: str
    override: str | None = None  # the per-entry override that can clear it ("cap" | "scope" | "weekend")
    fixable: bool = False  # the user clears it by editing the entry itself (activity, minutes, language tick)


@dataclass
class _EntryValues:
    include: bool
    minutes: int
    comment: str
    activity_id: int | None
    overrides: frozenset
    ack_language: bool
    comment_edited: bool


@dataclass
class _Fresh:
    wp: dict | None
    scope_ok: bool
    activity_ids: set[int] | None  # None: could not be verified
    scope_set: bool = True  # False while ``openproject.allowed_project_ids`` is empty: nothing may be pushed


@dataclass
class _DayCtx:
    day: str
    is_weekend: bool
    ledger_failed: bool
    logged: int  # OpenProject's figure plus pending/unknown ledger minutes that OpenProject does not show yet
    planned: int  # sum of the included minutes of the day
    flagged: bool
    confirmed: bool  # the day is in ``confirm_days`` (always False at preview)


# NOTE for maintainers: the web UI classifies entry error TEXT with regular expressions (web/views/push.js,
# ``errorOverride``): a message that mentions "cannot verify", "log time", "permission" or "ledger" is shown as
# not overridable, one with "scope"/"outside"/"project" as the scope override, "weekend" as the weekend override and
# "daily cap" as the cap one.  The wording below is chosen to match the override each issue really has.
def _issues(pe: PlanEntry, v: _EntryValues, fresh: _Fresh, st: _Settings, ctx: _DayCtx, today: str,
            *, execute: bool) -> list[_Issue]:
    out: list[_Issue] = []
    wp = fresh.wp
    if wp is None:
        return [_Issue("wp_not_found", "Work package not found, or you are not allowed to see it")]
    can_log = wp.get("can_log_time")
    if not fresh.scope_set:  # no override: an unset scope is not "outside" it, it is a setup step still to do
        out.append(_Issue("scope_not_set", "No allowed projects are set yet: choose them in Settings, OpenProject"))
    elif not fresh.scope_ok:
        out.append(_Issue("scope_unverified", "Cannot verify the project scope: OpenProject could not be reached"))
    elif not wp.get("in_scope"):
        # the scope override is pointless (and not offered) when the permission itself is a definite no
        out.append(_Issue("out_of_scope", "Work package is outside the allowed project scope",
                          None if can_log is False else "scope"))
    if can_log is False:
        out.append(_Issue("cannot_log_time", "Time cannot be logged on this work package: your role does not allow it"))
    elif can_log is not True:
        out.append(_Issue("log_permission_unknown", "Project scope not confirmed: OpenProject did not say whether "
                                                    "time can be logged here", "scope"))
    if fresh.activity_ids is None:
        # the lookup failed: say so (an entry without an activity would otherwise show a misleading "required")
        out.append(_Issue("activity_unverified", "Cannot verify the activities of this work package"))
    elif v.activity_id is None:
        out.append(_Issue("activity_required", "An activity is required", fixable=True))
    elif v.activity_id not in fresh.activity_ids:
        out.append(_Issue("activity_invalid", "This activity is not enabled for this work package", fixable=True))
    if ctx.is_weekend and not st.allow_weekends:
        out.append(_Issue("weekend", "Weekend day: logging time on weekends is blocked", "weekend"))
    if pe.day > today:
        out.append(_Issue("future_date", "Time cannot be logged for a future date"))
    if v.minutes < st.min_entry_minutes:
        out.append(_Issue("min_entry", f"Below the minimum entry of {st.min_entry_minutes} minutes", fixable=True))
    if ctx.ledger_failed:
        out.append(_Issue("cannot_verify_hours", "Cannot verify hours already logged in OpenProject"))
    elif ctx.logged + ctx.planned > st.cap_minutes:
        over = ctx.logged + ctx.planned - st.cap_minutes
        out.append(_Issue("over_cap", f"Over the daily cap of {_fmt_minutes(st.cap_minutes)} by {_fmt_minutes(over)}",
                          "cap"))
    if execute:
        # language and per-day confirmations are asked for at execute (the preview only warns / flags the day)
        if (v.comment_edited or pe.comment_origin == "rule") and looks_non_english(v.comment) and not v.ack_language:
            out.append(_Issue("language_ack", "The comment does not look English: edit it or confirm that it is "
                                              "intended", fixable=True))
        if ctx.flagged and not ctx.confirmed:
            out.append(_Issue("day_unconfirmed", "This day looks like a holiday, leave or a very short day: confirm "
                                                 "that it is a normal working day", fixable=True))
    return out


def _allowed_overrides(issues: list[_Issue], ctx: _DayCtx) -> list[str]:
    """Overrides the entry may carry at execute.  ``cap`` is allowed whenever the day's hours could be verified (the
    user may edit the minutes upwards after the preview; the web UI offers the tick then); ``scope`` and ``weekend``
    only when the preview showed that very problem.  ``can_log_time: false``, unverifiable scope and unverifiable
    hours have no override."""
    allowed = {i.override for i in issues if i.override in ("scope", "weekend")}
    if not ctx.ledger_failed:
        allowed.add("cap")
    return sorted(allowed)


# --------------------------------------------------------------------------- build_plan


def _resolve_activity(explicit: int | None, wp: dict | None, acts: list[dict] | None,
                      st: _Settings) -> tuple[int | None, str | None]:
    """SPEC 8.12: the interval's own activity (rule/manual) -> ``activity_by_project`` -> ``default_activity_id`` ->
    the ``is_default`` entry of the work package's activities.  A candidate that is not enabled for the work package's
    project is skipped (the explicit one with a warning).  None: the user must pick one."""
    if wp is None or acts is None:
        return None, None
    allowed = {a["id"] for a in acts}
    project_id = (wp.get("project") or {}).get("id")
    warning = None
    candidates = (explicit, st.activity_by_project.get(project_id), st.default_activity_id)
    for n, cand in enumerate(candidates):
        if cand is None:
            continue
        if cand in allowed:
            return cand, warning
        if n == 0:
            warning = "The activity set by the rule is not enabled for this work package"
    for a in acts:
        if a.get("is_default"):
            return a["id"], warning
    return None, warning


def _day_summaries(conn, cfg, day_from: str, day_to: str, provider: Callable | None) -> dict[str, dict]:
    """The resolver's per-day summary (optional extra: it only feeds ``unassigned`` and ``dismissed_s``)."""
    if provider is None:
        try:
            from . import resolver
            provider = getattr(resolver, "days_summary", None)
        except ImportError:  # pragma: no cover
            provider = None
    if provider is None:
        return {}
    try:
        return {d["date"]: d for d in provider(conn, cfg, day_from, day_to) if isinstance(d, dict) and "date" in d}
    except Exception:  # an optional extra must never break the preview
        log.warning("days_summary unavailable: the unassigned figure is left out")
        return {}


def build_plan(conn, cfg: dict, op, day_from: str, day_to: str, *, include_today: bool | None = None,
               comment_detail: str | None = None, clock: Callable[[], float] = time.time,
               store: PlanStore | None = None, assigned_intervals: Callable | None = None,
               days_summary: Callable | None = None, hide_apps: Iterable[str] | None = None) -> dict:
    """Preview.  Read-only towards OpenProject.  Returns the JSON of SPEC 7.9 (plus the extras ``error_codes`` per
    entry, ``blocking_error_codes``, ``notices``, ``first_push``, ``unplanned.small_items`` and
    ``days[].carry_credit_minutes``) and registers the frozen plan in the store.  ``assigned_intervals`` / ``days_summary`` default to the resolver's functions (imported
    lazily) and are injectable for tests.  Raises ``PushError`` (bad range / config) or ``OPError`` (OpenProject
    unreachable or the key refused: nothing can be previewed without fresh data).

    ``hide_apps`` (app ids, compared case-insensitively with ``facets.app``) is for a reader that must not see those
    apps (Claude, ``mcp.exclude_apps``): the comment of every entry, generated or from a rule, is built from the time
    of the other apps only, so it never names them. Such a plan is a view: build it into a throw-away store, never
    the one ``execute`` reads."""
    ensure_schema(conn)
    hidden = {str(a).strip().lower() for a in hide_apps or () if str(a).strip()}
    st = _settings(cfg, include_today, comment_detail)
    day_from, day_to = _check_range(day_from, day_to)
    store = store if store is not None else STORE
    created = float(clock())
    today = timeutil.local_day(created)
    by_day = _load_intervals(conn, cfg, day_from, day_to, created, assigned_intervals or _default_provider())
    summary = _day_summaries(conn, cfg, day_from, day_to, days_summary)

    unplanned: dict[str, Any] = {"small_s": 0, "weekend_s": 0, "blocked_s": 0, "excluded_s": 0, "dismissed_s": 0,
                                 "today_s": 0}
    plan_days: list[str] = []
    for day in sorted(by_day):
        secs = sum(i.seconds for i in by_day[day])
        if day > today:
            unplanned["blocked_s"] += secs
        elif _is_dismissed(conn, day):
            unplanned["dismissed_s"] += secs
        elif day == today and not st.include_today:
            unplanned["today_s"] += secs
        else:
            plan_days.append(day)
    for day, row in summary.items():  # the real resolver drops dismissed days: take their figure from its summary
        if row.get("dismissed") and day not in by_day:
            unplanned["dismissed_s"] += max(0, (row.get("assigned_s") or 0) - (row.get("pushed_s") or 0))

    entries: "OrderedDict[str, PlanEntry]" = OrderedDict()
    day_info: dict[str, dict] = {}
    flagged_days: set[str] = set()
    small_items: list[dict] = []
    blocking: list[dict] = []
    notices: list[str] = []
    first_push = _first_push(conn)

    if plan_days:
        first_day, last_day = plan_days[0], plan_days[-1]
        op.me()  # an unreachable or refused OpenProject fails the whole preview (OPError)
        wp_ids = sorted({iv.wp_id for d in plan_days for iv in by_day[d]})
        wps = op.work_packages_by_ids(wp_ids)
        scope_ok = _scope_ok(op)
        scope_set = _scope_set(cfg)
        acts: dict[int, list[dict] | None] = {}
        for wid in wp_ids:
            wp = wps.get(wid)
            pid = ((wp or {}).get("project") or {}).get("id")
            acts[wid] = None
            if wp is None or pid is None:
                continue
            extras = {i.activity_id for d in plan_days for i in by_day[d] if i.wp_id == wid and i.activity_id}
            extras.update(st.activity_by_project.values())
            if st.default_activity_id:
                extras.add(st.default_activity_id)
            try:
                acts[wid] = op.activities_for(wid, project_id=pid, extra_ids=sorted(extras))
            except (OPError, ValueError):
                acts[wid] = None
        ledger = _read_ledger(conn, op, first_day, last_day)
        calendar, calendar_failed = None, False
        try:
            calendar = op.calendar(first_day, last_day)
        except (OPError, ValueError):
            calendar_failed = True

        # ---- group into entries (day, work package, activity), round each day once, carry over the small ones
        groups: dict[tuple[str, int, int | None], list[_Iv]] = {}
        group_warn: dict[tuple[str, int, int | None], list[str]] = {}
        for day in plan_days:
            for iv in by_day[day]:
                aid, warn = _resolve_activity(iv.activity_id, wps.get(iv.wp_id), acts.get(iv.wp_id), st)
                key = (day, iv.wp_id, aid)
                groups.setdefault(key, []).append(iv)
                if warn and warn not in group_warn.setdefault(key, []):
                    group_warn[key].append(warn)
        seq = 0
        day_entries: dict[str, list[PlanEntry]] = {}
        day_tracked_ms: dict[str, int] = {}
        day_credit: dict[str, int] = {}
        for day in plan_days:
            keys = sorted((k for k in groups if k[0] == day), key=lambda k: (k[1], -1 if k[2] is None else k[2]))
            ms_list = [sum(_ms(i) for i in groups[k]) for k in keys]
            day_tracked_ms[day] = sum(ms_list)
            credit_ms = _day_credit_ms(conn, day)
            day_credit[day] = credit_ms
            ms_list = _net_credit(ms_list, credit_ms)  # earlier push rounding is not pushed a second time
            minutes_list = round_day_minutes(ms_list, st.round_minutes, st.round_mode) if keys else []
            weekend = timeutil.is_weekend(day)
            for key, ms, minutes in zip(keys, ms_list, minutes_list):
                ivs = groups[key]
                secs = sum(i.seconds for i in ivs)
                if minutes < st.min_entry_minutes:
                    unplanned["small_s"] += secs
                    small_items.append({"date": day, "wp_id": key[1], "seconds": int(secs + 0.5)})
                    continue
                seq += 1
                wp = wps.get(key[1])
                shown = ivs if not hidden else [i for i in ivs
                                                if str((i.facets or {}).get("app") or "").lower() not in hidden]
                comments: list[str] = []
                for i in sorted(shown, key=lambda i: -i.seconds):
                    if i.comment and i.comment.strip() and i.comment not in comments:
                        comments.append(i.comment)
                if comments:
                    comment, origin = normalize_comment("; ".join(comments)), "rule"
                else:
                    comment = generated_comment([(i.facets, i.track, i.seconds) for i in shown], st.comment_detail)
                    origin = "generated"
                by_src: dict[tuple[str, str], float] = {}
                for i in ivs:
                    sk = (i.label or "(unlabelled)", i.track)
                    by_src[sk] = by_src.get(sk, 0.0) + i.seconds
                sources = [{"label": lbl, "track": trk, "seconds": int(s + 0.5)}
                           for (lbl, trk), s in sorted(by_src.items(), key=lambda kv: (-kv[1], kv[0]))[:10]]
                pe = PlanEntry(
                    id=f"e{seq}", day=day, wp_id=key[1], activity_id=key[2],
                    intervals=[(i.start, i.end, i.track) for i in ivs], ms=ms, available_s=secs, minutes=minutes,
                    include=not (weekend and not st.allow_weekends), comment=comment, comment_origin=origin,
                    sources=sources, wp=wp,
                    activity_name=next((a["name"] for a in (acts.get(key[1]) or []) if a["id"] == key[2]), None),
                    activity_options=(None if acts.get(key[1]) is None
                                      else [{"id": a["id"], "name": a["name"]} for a in acts[key[1]]]),
                    label=ivs[0].label, display_key=ivs[0].wp_key, display_subject=ivs[0].wp_subject)
                pe.warnings.extend(group_warn.get(key, []))
                entries[pe.id] = pe
                day_entries.setdefault(day, []).append(pe)

        # ---- per day: OpenProject's figures, flags, issues
        logged_on_wp: dict[tuple[str, int], int] = {}
        for e in ledger.entries or []:
            if not e["ongoing"] and e["wp_id"] is not None:
                k = (e["spent_on"], e["wp_id"])
                logged_on_wp[k] = logged_on_wp.get(k, 0) + e["minutes"]
        for day in plan_days:
            des = day_entries.get(day, [])
            planned = sum(pe.minutes for pe in des if pe.include)
            pending = 0 if ledger.failed else ledger.pending.get(day, 0)
            logged = 0 if ledger.failed else ledger.logged.get(day, 0) + pending
            tracked_min = half_up_div(day_tracked_ms[day], 60000)
            weekend = timeutil.is_weekend(day)
            flagged, reason = (False, None) if weekend else _flag_day(day, tracked_min, calendar, calendar_failed)
            if flagged:
                flagged_days.add(day)
            dwarn: list[str] = []
            if ledger.failed:
                dwarn.append("Cannot verify hours already logged in OpenProject: entries on this day are blocked")
            elif ledger.entries is None:
                dwarn.append("Could not read the existing OpenProject entries: overlap and duplicate warnings "
                             "are missing")
            if any(e["ongoing"] and e["spent_on"] == day for e in ledger.entries or []):
                dwarn.append("A running timer exists on this day in OpenProject; it is not counted")
            sched = ((calendar or {}).get(day) or {}).get("scheduled_hours")
            if sched and not ledger.failed and logged + planned > sched * 60:
                dwarn.append(f"More than your scheduled {sched:g} h for this day (soft hint; the cap is "
                             f"{st.cap_hours:g} h)")
            ctx = _DayCtx(day, weekend, ledger.failed, logged, planned, flagged, False)
            over = 0 if ledger.failed else max(0, logged + planned - st.cap_minutes)
            day_info[day] = {
                "date": day, "tracked_minutes": tracked_min, "planned_minutes": planned,
                "already_logged_minutes": logged, "pending_ledger_minutes": pending,
                "carry_credit_minutes": half_up_div(day_credit.get(day, 0), 60000),
                "cap_minutes": st.cap_minutes,
                "remaining_minutes": 0 if ledger.failed else max(0, st.cap_minutes - logged - planned),
                "over_cap_by_minutes": over, "is_weekend": weekend, "is_today": day == today, "flagged": flagged,
                "flag_reason": reason, "dismissed": False, "ledger_fetch_failed": ledger.failed, "warnings": dwarn}
            day_issue_codes: set[str] = set()
            for pe in des:
                v = _EntryValues(pe.include, pe.minutes, pe.comment, pe.activity_id, frozenset(), False, False)
                fresh = _Fresh(pe.wp, scope_ok, None if acts.get(pe.wp_id) is None
                               else {a["id"] for a in acts[pe.wp_id]}, scope_set)
                pe.issues = _issues(pe, v, fresh, st, ctx, today, execute=False)
                pe.allowed_overrides = _allowed_overrides(pe.issues, ctx)
                pe.already_on_wp = logged_on_wp.get((day, pe.wp_id), 0)
                if pe.already_on_wp:
                    pe.warnings.append(f"Already logged on this work package that day: {_fmt_minutes(pe.already_on_wp)}")
                if pe.wp and pe.wp.get("status_closed"):
                    pe.warnings.append(f"Work package is closed ({pe.wp.get('status') or 'closed'})")
                if ledger.entries is not None and _overlaps_timed_entry(pe, ledger.entries):
                    pe.warnings.append("An existing OpenProject entry with start and end times overlaps this period")
                if pe.comment_origin == "rule" and looks_non_english(pe.comment):
                    pe.warnings.append("The comment does not look English: OpenProject text must be English")
                if not pe.include:
                    continue
                # plan-level blockers: only what the user cannot clear by editing the entry or ticking an override
                # (the web UI recomputes the rest from the edited values and would otherwise stay blocked forever)
                for issue in pe.issues:
                    if issue.code in ("over_cap", "cannot_verify_hours"):
                        if issue.code in day_issue_codes:
                            continue
                        day_issue_codes.add(issue.code)
                        text = (f"{day} is over the daily cap by {_fmt_minutes(over)}" if issue.code == "over_cap"
                                else f"{day}: cannot verify the hours already logged in OpenProject")
                        blocking.append({"code": issue.code, "entry_id": None, "date": day, "message": text})
                    elif issue.override is None and not issue.fixable:
                        blocking.append({"code": issue.code, "entry_id": pe.id, "date": day,
                                         "message": f"{day} · #{pe.wp_id}: {issue.message}"})
        for pe in entries.values():
            if pe.include:
                unplanned["excluded_s"] += max(0.0, pe.available_s - pe.minutes * 60)  # rounding residual
                if pe.issues:
                    unplanned["blocked_s"] += pe.available_s  # listed, but cannot be sent as it stands
            elif timeutil.is_weekend(pe.day) and not st.allow_weekends:
                unplanned["weekend_s"] += pe.available_s
    if first_push and st.first_push_guard and entries:
        if _first_push_mismatched(conn):
            notices.append("The last entry Kiply created in OpenProject came back with different values than were "
                           "sent: check it in OpenProject. Until one entry is created exactly as sent, a push is "
                           "limited to a single entry.")
        else:
            notices.append("Nothing has been pushed to OpenProject by Kiply yet: the first push is limited to a "
                           "single entry. Send one small entry, inspect it in OpenProject, then push the rest.")

    unplanned["small_items"] = small_items
    public = _public_plan(entries, day_info, unplanned, blocking, notices, st, day_from, day_to, created, summary,
                          first_push and st.first_push_guard)
    plan_id = "p_" + secrets.token_urlsafe(24)
    public["plan_id"] = plan_id
    plan = Plan(plan_id=plan_id, created=created, created_mono=store.clock(), public=public, entries=entries,
                days=day_info, flagged_days=flagged_days, st=st)
    store.add(plan)
    log.info("plan built: %d entries over %d days", len(entries), len(day_info))
    return copy.deepcopy(public)


def _scope_set(cfg: dict) -> bool:
    """Has the user chosen the allowed projects? Until then nothing is in scope and no override can change that."""
    return bool(config.get(cfg, "openproject.allowed_project_ids", []))


def _scope_ok(op) -> bool:
    try:
        op.scope_project_ids()
        return True
    except (OPError, ValueError):
        return False


def _first_push(conn) -> bool:
    """True while no entry has ever been created in OpenProject through Kiply with the values that were sent (the
    POST body is unverified against the real instance: the first push must be a single entry the user inspects).  A
    created row that OpenProject stored differently (``kiply_push_mismatch``) does not count: some entry existing proves
    nothing about the body."""
    return conn.execute("SELECT 1 FROM pushes p WHERE p.status = 'created' AND p.op_time_entry_id IS NOT NULL "
                        "AND NOT EXISTS (SELECT 1 FROM kiply_push_mismatch m WHERE m.push_id = p.id) "
                        "LIMIT 1").fetchone() is None


def _first_push_mismatched(conn) -> bool:
    """Only meaningful while :func:`_first_push` is True: some entry WAS created but OpenProject stored it differently
    (the preview then says why the guard is still on)."""
    return conn.execute("SELECT 1 FROM pushes p JOIN kiply_push_mismatch m ON m.push_id = p.id "
                        "WHERE p.status = 'created' AND p.op_time_entry_id IS NOT NULL LIMIT 1").fetchone() is not None


def _record_mismatch(conn, push_id: int, fields: list[str]) -> None:
    """Inside the transaction that settles the row as ``created``: remember that the entry is not what was sent."""
    conn.execute("INSERT OR REPLACE INTO kiply_push_mismatch (push_id, fields) VALUES (?, ?)",
                 (push_id, ",".join(str(f) for f in fields)[:200]))


def _flag_day(day: str, tracked_min: int, calendar: dict | None, calendar_failed: bool) -> tuple[bool, str | None]:
    """SPEC 8.3: a weekday that is non-working, inside a leave range, has fewer than 60 tracked minutes, or whose
    calendar could not be read needs the user's per-day confirmation (fail closed)."""
    if calendar_failed or calendar is None:
        return True, "Cannot verify whether this is a working day (calendar unavailable)"
    info = calendar.get(day)
    if info is None or info.get("working") is None:
        return True, "Cannot verify whether this is a working day"
    if info.get("leave"):
        return True, "Looks like leave: you have time off registered for this day"
    if info.get("working") is False or info.get("holiday_name"):
        name = opmod._clean_text(info.get("holiday_name") or "non-working day", 100)
        return True, f"Looks like a holiday: {name}"
    if tracked_min < LOW_TRACKED_MINUTES:
        return True, f"Only {tracked_min} min tracked on a weekday"
    return False, None


def _overlaps_timed_entry(pe: PlanEntry, op_entries: list[dict]) -> bool:
    for e in op_entries:
        if e["spent_on"] != pe.day or e["start_ts"] is None or e["end_ts"] is None or e["ongoing"]:
            continue
        if any(e["start_ts"] < iv_end and e["end_ts"] > iv_start for iv_start, iv_end, _ in pe.intervals):
            return True
    return False


def _entry_wp_json(pe: PlanEntry) -> dict:
    wp = pe.wp
    if wp is None:
        return {"id": pe.wp_id, "key": pe.display_key, "subject": pe.display_subject or "(not found in OpenProject)",
                "project": {"id": None, "name": None}, "status": None, "status_closed": False,
                "in_scope": False, "can_log_time": False}
    return {"id": wp["id"], "key": wp["key"], "subject": wp["subject"],
            "project": {"id": wp["project"]["id"], "name": wp["project"]["name"]},
            "status": wp["status"], "status_closed": wp["status_closed"],
            "in_scope": wp["in_scope"], "can_log_time": wp["can_log_time"]}


def _public_plan(entries, day_info, unplanned, blocking, notices, st, day_from, day_to, created, summary,
                 first_push) -> dict:
    out_entries = []
    matrix_rows: dict[int, dict] = {}
    for pe in entries.values():
        out_entries.append({
            "id": pe.id, "date": pe.day, "include": pe.include, "wp": _entry_wp_json(pe),
            "seconds": int(pe.available_s + 0.5), "minutes": pe.minutes, "hours": pe.minutes / 60,
            "comment": pe.comment, "comment_origin": pe.comment_origin,
            "activity": ({"id": pe.activity_id, "name": pe.activity_name} if pe.activity_id is not None else None),
            "activity_required": pe.activity_id is None,
            "activity_options": pe.activity_options,
            "sources": pe.sources,
            "already_on_wp_hours": pe.already_on_wp / 60,
            "warnings": list(pe.warnings),
            "errors": [i.message for i in pe.issues],
            "error_codes": [i.code for i in pe.issues],
            "allowed_overrides": list(pe.allowed_overrides),
        })
        if pe.include:
            row = matrix_rows.setdefault(pe.wp_id, {
                "wp_id": pe.wp_id,
                "label": f"#{pe.wp_id} {(pe.wp or {}).get('subject') or pe.display_subject or ''}".strip(),
                "minutes": {}})
            row["minutes"][pe.day] = row["minutes"].get(pe.day, 0) + pe.minutes
    unassigned: dict[str, Any] = {"seconds": 0, "by_day": {}}
    for day in sorted(summary):
        secs = summary[day].get("unassigned_s") or 0
        if secs > 0:
            unassigned["by_day"][day] = secs
            unassigned["seconds"] += secs
    included = [e for e in entries.values() if e.include]
    return {
        "plan_id": None, "created": created, "from": day_from, "to": day_to, "entries": out_entries,
        "days": [dict(day_info[d]) for d in sorted(day_info)],
        "unassigned": unassigned,
        "unplanned": {k: (v if k == "small_items" else int(v + 0.5)) for k, v in unplanned.items()},
        "matrix": {"days": sorted({d for r in matrix_rows.values() for d in r["minutes"]}),
                   "rows": sorted(matrix_rows.values(), key=lambda r: r["wp_id"])},
        "totals": {"entries": len(included), "minutes": sum(e.minutes for e in included)},
        "blocking_errors": [b["message"] for b in blocking],
        "blocking_error_codes": [b["code"] for b in blocking],
        "notices": list(notices),
        "first_push": bool(first_push),
        "settings": {"round_minutes": st.round_minutes, "round_mode": st.round_mode, "cap_hours": st.cap_hours,
                     "allow_weekends": st.allow_weekends, "comment_detail": st.comment_detail},
    }


# --------------------------------------------------------------------------- execute: request validation


def _bad(field_name: str, message: str) -> PushError:
    return PushError("bad_request", f"{field_name}: {message}", details={"field": field_name})


def _parse_request(plan: Plan, request: Any) -> tuple[dict[str, _EntryValues], set[str]]:
    if not isinstance(request, dict):
        raise _bad("request", "must be a JSON object")
    unknown = set(request) - REQUEST_KEYS
    if unknown:
        raise _bad(sorted(map(str, unknown))[0], "unknown field")
    if "plan_id" in request and request["plan_id"] != plan.plan_id:
        raise _bad("plan_id", "does not match the plan")
    if request.get("confirm") is not True:
        raise PushError("confirm_required", "confirm must be exactly true", details={"field": "confirm"})
    items = request.get("entries")
    if not isinstance(items, list):
        raise _bad("entries", "must be a list")
    values: dict[str, _EntryValues] = {}
    for n, item in enumerate(items):
        where = f"entries[{n}]"
        if not isinstance(item, dict):
            raise _bad(where, "must be an object")
        bad_keys = set(item) - ENTRY_EDITABLE_KEYS
        if bad_keys:
            raise _bad(f"{where}.{sorted(map(str, bad_keys))[0]}", "this field cannot be set")
        eid = item.get("id")
        if not isinstance(eid, str) or eid not in plan.entries:
            raise _bad(f"{where}.id", "unknown entry id")
        if eid in values:
            raise _bad(f"{where}.id", "duplicate entry id")
        pe = plan.entries[eid]
        include = item.get("include", pe.include)
        if not isinstance(include, bool):
            raise _bad(f"{where}.include", "must be true or false")
        minutes = item.get("minutes", pe.minutes)
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not (1 <= minutes <= 1440):
            raise _bad(f"{where}.minutes", "must be an integer between 1 and 1440")
        comment_raw = item.get("comment", pe.comment)
        if not isinstance(comment_raw, str) or len(comment_raw) > COMMENT_INPUT_LIMIT:
            raise _bad(f"{where}.comment", f"must be text of at most {COMMENT_INPUT_LIMIT} characters")
        comment = normalize_comment(comment_raw)
        activity = item.get("activity_id", pe.activity_id)
        if activity is not None and (isinstance(activity, bool) or not isinstance(activity, int) or activity <= 0):
            raise _bad(f"{where}.activity_id", "must be a positive integer or null")
        overrides = item.get("overrides", [])
        if not isinstance(overrides, list) or len(overrides) > len(OVERRIDES):
            raise _bad(f"{where}.overrides", "must be a list")
        for o in overrides:
            if not isinstance(o, str) or o not in OVERRIDES:
                raise _bad(f"{where}.overrides", "unknown override")
            if o not in pe.allowed_overrides:
                raise PushError("override_not_allowed", f"the override '{o}' is not allowed for entry {eid}",
                                details={"entry_id": eid, "override": o})
        if len(set(overrides)) != len(overrides):
            raise _bad(f"{where}.overrides", "duplicate override")
        ack = item.get("ack_language", False)
        if not isinstance(ack, bool):
            raise _bad(f"{where}.ack_language", "must be true or false")
        values[eid] = _EntryValues(include, minutes, comment, activity, frozenset(overrides), ack,
                                   comment != pe.comment)
    missing = [eid for eid in plan.entries if eid not in values]
    if missing:
        raise _bad("entries", f"missing entry {missing[0]} (list every entry; use include:false to skip one)")
    confirm_days = request.get("confirm_days", [])
    if not isinstance(confirm_days, list):
        raise _bad("confirm_days", "must be a list of dates")
    days: set[str] = set()
    for d in confirm_days:
        if not isinstance(d, str) or not _DAY_RE.fullmatch(d) or d not in plan.days:
            raise _bad("confirm_days", "every item must be a date of the plan")
        if d in days:
            raise _bad("confirm_days", "duplicate date")
        days.add(d)
    return values, days


# --------------------------------------------------------------------------- execute: database checks


def _consume(intervals: list[tuple[float, float, str]], budget_s: float) -> list[tuple[float, float, str]]:
    """The EARLIEST ``budget_s`` seconds of the frozen intervals (the last piece split when needed)."""
    out = []
    remaining = budget_s
    for start, end, track in sorted(intervals):
        if remaining <= EPS / 3:
            break
        length = end - start
        if length <= remaining + EPS / 3:
            out.append((start, end, track))
            remaining -= length
        else:
            cut = min(end, timeutil.q(start + remaining))
            if cut - start > EPS / 3:
                out.append((start, cut, track))
            remaining = 0
    return out


def _db_stale_reasons(conn, cfg, pe: PlanEntry, provider: Callable) -> list[dict]:
    """SPEC 8.7 (a) a frozen interval now overlaps pushed time of a pending|created|unknown push, (b) the resolution of
    the frozen intervals changed (another work package, or no longer assigned).  Growth of the open tail is ignored."""
    for start, end, _track in pe.intervals:
        hit = conn.execute(
            "SELECT p.id FROM pushed_intervals pi JOIN pushes p ON p.id = pi.push_id "
            "WHERE p.status IN ('pending', 'created', 'unknown') AND pi.start_ts < ? AND pi.end_ts > ? LIMIT 1",
            (end - EPS, start + EPS)).fetchone()
        if hit:
            return [{"code": "interval_pushed", "entry_id": pe.id,
                     "message": f"Part of {pe.day} #{pe.wp_id} was already pushed by another push"}]
    fresh = [(float(i.start_ts), float(i.end_ts)) for i in provider(conn, cfg, pe.day, pe.day)
             if getattr(i, "wp_id", None) == pe.wp_id]
    merged = _merge(fresh)
    for start, end, _track in pe.intervals:
        if not _covered(merged, start, end):
            return [{"code": "resolution_changed", "entry_id": pe.id,
                     "message": f"The assignment of {pe.day} #{pe.wp_id} changed since the preview"}]
    return []


class _Conflict(Exception):
    def __init__(self, reasons: list[dict]):
        super().__init__("stale")
        self.reasons = reasons


def _claim(conn, cfg, plan: Plan, pe: PlanEntry, v: _EntryValues, wp: dict, activity_name: str | None,
           batch_id: str, used: list[str], day_confirmed: bool, provider: Callable,
           clock: Callable) -> tuple[int, list[tuple[float, float, str]]]:
    """ONE ``BEGIN IMMEDIATE`` transaction: re-resolve, verify the frozen intervals are free, insert the ``pending``
    ledger row AND the consumed intervals (the earliest ``min(minutes x 60, seconds)``), audit row, COMMIT.  Returns the
    push id and the consumed pieces.  The id is in ``_INFLIGHT`` from before the COMMIT until ``_push_one`` is done
    with it (the caller discards it); on any failure here it is discarded again."""
    if conn.in_transaction:
        raise RuntimeError("execute_plan needs a connection that is not inside a transaction")
    push_id = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        reasons = _db_stale_reasons(conn, cfg, pe, provider)
        if reasons:
            raise _Conflict(reasons)
        pieces = _consume(pe.intervals, v.minutes * 60)
        consumed = sum(e - s for s, e, _t in pieces)
        now = float(clock())
        cur = conn.execute(
            "INSERT INTO pushes (batch_id, created_at, spent_on, wp_id, wp_key, wp_subject, project_id, hours, seconds, "
            "comment, activity_id, activity_name, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
            (batch_id, now, pe.day, pe.wp_id, wp.get("key"), wp.get("subject"), (wp.get("project") or {}).get("id"),
             v.minutes / 60, consumed, v.comment, v.activity_id, activity_name))
        push_id = cur.lastrowid
        # in flight BEFORE the row becomes visible as pending: resolve_push refuses rows of this process (LED-1)
        with _INFLIGHT_LOCK:
            _INFLIGHT.add(push_id)
        conn.executemany("INSERT INTO pushed_intervals (push_id, start_ts, end_ts, track) VALUES (?, ?, ?, ?)",
                         [(push_id, s, e, t) for s, e, t in pieces])
        conn.execute(
            "INSERT INTO kiply_push_audit (push_id, ts, plan_id_hash, batch_id, entry_id, wp_id, spent_on, minutes, "
            "overrides_requested, overrides_used, ack_language, comment_edited, day_confirmed) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (push_id, now, _hash_id(plan.plan_id), batch_id, pe.id, pe.wp_id, pe.day, v.minutes,
             json.dumps(sorted(v.overrides)), json.dumps(sorted(set(used))), int(v.ack_language),
             int(v.comment_edited), int(day_confirmed)))
        conn.execute("COMMIT")
        return push_id, pieces
    except BaseException:
        if push_id is not None:
            with _INFLIGHT_LOCK:
                _INFLIGHT.discard(push_id)
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _hash_id(plan_id: str) -> str:
    import hashlib
    return hashlib.sha256(plan_id.encode()).hexdigest()[:16]  # the plan id is a capability: never stored in clear


def _finish_row(conn, push_id: int, status: str, op_id: int | None = None, error: str | None = None,
                release_intervals: bool = False, mismatch: list[str] | None = None) -> bool:
    """Record the outcome of a send, but only on a row that is still ``pending|unknown`` (compare-and-swap, like
    ``_settle_row``).  Returns False, changing nothing, when the row was settled meanwhile (released or confirmed by
    the user): a late outcome must never overwrite that or resurrect a row whose intervals were freed (LED-1).
    ``mismatch`` (the fields OpenProject stored differently) is written in the same transaction as the row it describes."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute("UPDATE pushes SET status = ?, op_time_entry_id = ?, error = ? "
                           "WHERE id = ? AND status IN ('pending', 'unknown')", (status, op_id, error, push_id))
        changed = cur.rowcount == 1
        if changed and release_intervals:
            conn.execute("DELETE FROM pushed_intervals WHERE push_id = ?", (push_id,))
        if changed and mismatch:
            _record_mismatch(conn, push_id, mismatch)
        conn.execute("COMMIT")
        return changed
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _restore_created(conn, push_id: int, op_id: int, pieces: list[tuple[float, float, str]], note: str | None,
                     mismatch: list[str] | None = None) -> str:
    """The entry EXISTS in OpenProject but the ledger row was settled (released) while the POST was in flight: put the
    row back to ``created`` with its consumed intervals so the time is not offered, and pushed, a second time.  Returns
    the note to show (never silent)."""
    text = ("the push was released while it was being sent; the entry exists in OpenProject, so the row was "
            "restored to created")
    if note:
        text += " (" + note + ")"
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("UPDATE pushes SET status = 'created', op_time_entry_id = ?, error = ?, released_at = NULL "
                     "WHERE id = ?", (op_id, text[:500], push_id))
        conn.execute("DELETE FROM pushed_intervals WHERE push_id = ?", (push_id,))
        conn.executemany("INSERT INTO pushed_intervals (push_id, start_ts, end_ts, track) VALUES (?, ?, ?, ?)",
                         [(push_id, s, e, t) for s, e, t in pieces])
        if mismatch:
            _record_mismatch(conn, push_id, mismatch)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    log.warning("push %d was settled while it was being sent: restored to created", push_id)
    return text[:500]


def _error_text(exc: OPError) -> str:
    text = str(exc)
    details = getattr(exc, "details", None)
    if isinstance(details, list) and details:
        text += " [" + "; ".join(f"{d.get('attribute') or '?'}: {d.get('message') or ''}" for d in details[:3]) + "]"
    return text[:500]


# --------------------------------------------------------------------------- execute


def execute_plan(conn, cfg: dict, op, plan_id: str, request: dict, *, clock: Callable[[], float] = time.time,
                 store: PlanStore | None = None, assigned_intervals: Callable | None = None) -> dict:
    """THE ONLY PATH THAT WRITES TO OPENPROJECT.  See the module docstring and SPEC 8.1, 8.7-8.9.

    Raises ``PushError``: 400 ``bad_request`` / ``validation_failed`` / ``confirm_required`` / ``override_not_allowed``
    (the plan stays open and can be fixed and re-sent), 409 ``plan_stale`` (``details.stale_reasons``),
    ``plan_in_progress``, ``plan_expired``, ``plan_consumed``.  A finished plan replays its stored results."""
    ensure_schema(conn)
    store = store if store is not None else STORE
    plan, replay = store.claim(plan_id)
    if replay:
        return copy.deepcopy(plan.results)
    try:
        results = _run(conn, cfg, op, plan, request, clock, assigned_intervals or _default_provider())
    except PushError:
        store.settle(plan, "failed" if plan.touched else "open")
        raise
    except BaseException:
        store.settle(plan, "failed" if plan.touched else "open")
        raise
    plan.results = results
    store.settle(plan, "done")
    return copy.deepcopy(results)


def _run(conn, cfg: dict, op, plan: Plan, request: Any, clock: Callable, provider: Callable) -> dict:
    st = _settings(cfg, plan.st.include_today, plan.st.comment_detail)  # fresh safety settings, not the preview's
    values, confirm_days = _parse_request(plan, request)
    today = timeutil.local_day(float(clock()))
    included = [pe for pe in plan.entries.values() if values[pe.id].include]
    batch_id = "b_" + secrets.token_urlsafe(9)
    results: dict[str, dict] = {}
    for pe in plan.entries.values():
        if not values[pe.id].include:
            results[pe.id] = {"id": pe.id, "status": "skipped", "op_time_entry_id": None, "minutes": values[pe.id].minutes,
                              "error": None, "push_id": None}
    if not included:
        return _summary(batch_id, plan, results)

    # ---- fresh data and re-validation on the EDITED values
    op.me()
    wps = op.work_packages_by_ids(sorted({pe.wp_id for pe in included}), refresh_scope=True)
    scope_ok = _scope_ok(op)
    scope_set = _scope_set(cfg)
    fresh: dict[str, _Fresh] = {}
    acts_by_wp: dict[int, list[dict] | None] = {}
    for pe in included:
        wp = wps.get(pe.wp_id)
        pid = ((wp or {}).get("project") or {}).get("id")
        if pe.wp_id not in acts_by_wp:
            acts_by_wp[pe.wp_id] = None
            if wp is not None and pid is not None:
                try:
                    extras = {values[e.id].activity_id for e in included if e.wp_id == pe.wp_id and values[e.id].activity_id}
                    acts_by_wp[pe.wp_id] = op.activities_for(pe.wp_id, project_id=pid, extra_ids=sorted(extras))
                except (OPError, ValueError):
                    acts_by_wp[pe.wp_id] = None
        acts = acts_by_wp[pe.wp_id]
        fresh[pe.id] = _Fresh(wp=wp, scope_ok=scope_ok, activity_ids=None if acts is None else {a["id"] for a in acts},
                              scope_set=scope_set)
    days = sorted({pe.day for pe in included})
    ledger = _read_ledger(conn, op, days[0], days[-1])
    ctx: dict[str, _DayCtx] = {}
    for day in days:
        planned = sum(values[pe.id].minutes for pe in included if pe.day == day)
        logged = 0 if ledger.failed else ledger.logged.get(day, 0) + ledger.pending.get(day, 0)
        ctx[day] = _DayCtx(day, timeutil.is_weekend(day), ledger.failed, logged, planned,
                           day in plan.flagged_days, day in confirm_days)

    stale: list[dict] = []
    errors: list[dict] = []
    used_by_entry: dict[str, list[str]] = {}
    for pe in included:
        v = values[pe.id]
        snap, now_wp = pe.wp, fresh[pe.id].wp
        issues = _issues(pe, v, fresh[pe.id], st, ctx[pe.day], today, execute=True)
        covered = [i for i in issues if i.override and i.override in v.overrides]
        used_by_entry[pe.id] = [i.override for i in covered]
        for i in issues:
            if i in covered:
                continue
            reason_stale = False
            if i.code in ("out_of_scope", "scope_unverified", "cannot_log_time", "log_permission_unknown", "wp_not_found"):
                reason_stale = _wp_changed(snap, now_wp)
            elif i.code == "over_cap":
                reason_stale = ctx[pe.day].logged > int(plan.days[pe.day]["already_logged_minutes"])
            if reason_stale:
                stale.append({"code": "wp_changed" if i.code != "over_cap" else "day_total_changed",
                              "entry_id": pe.id, "message": i.message})
            else:
                errors.append({"code": i.code, "entry_id": pe.id, "date": pe.day, "message": i.message})
        if not stale:
            stale.extend(_db_stale_reasons(conn, cfg, pe, provider))
    if stale:
        plan.stale_reasons = stale
        raise PushError("plan_stale", "the plan is out of date: preview again", status=409,
                        details={"stale_reasons": stale})
    if errors:
        raise PushError("validation_failed", f"{len(errors)} problem(s) must be fixed before sending", status=400,
                        details={"errors": errors})
    if len(included) > 1 and st.first_push_guard and _first_push(conn):
        raise PushError("first_push_single_entry", "the first entry ever pushed must be sent alone: push one entry, "
                        "inspect it in OpenProject, then push the rest", status=400,
                        details={"errors": [{"code": "first_push_single_entry", "message": "send one entry first"}]})

    # ---- per entry, strictly serialised: day total -> ledger commit -> POST -> outcome
    me_id = op.me()["id"]
    day_state = {d: {"base": ctx[d].logged, "added": 0, "aborted": None} for d in days}
    halted: str | None = None
    for pe in included:
        v = values[pe.id]
        wp = fresh[pe.id].wp
        act_name = next((a["name"] for a in (acts_by_wp.get(pe.wp_id) or []) if a["id"] == v.activity_id), None)
        base = {"id": pe.id, "op_time_entry_id": None, "minutes": v.minutes, "error": None, "push_id": None}
        if halted:
            results[pe.id] = dict(base, status="skipped", error=halted)
            continue
        ds = day_state[pe.day]
        if ds["aborted"]:
            results[pe.id] = dict(base, status="skipped", error=ds["aborted"])
            continue
        with _WRITE_LOCK:
            res = _push_one(conn, cfg, op, plan, pe, v, wp, act_name, batch_id, used_by_entry[pe.id], pe.day in confirm_days,
                            ds, st, me_id, provider, clock)
        results[pe.id] = dict(base, **res)
        if res.get("halt"):
            halted = res["halt"]
        results[pe.id].pop("halt", None)
        results[pe.id].pop("abort_day", None)
        if res.get("abort_day"):
            ds["aborted"] = res["abort_day"]
    ordered = {pe.id: results[pe.id] for pe in plan.entries.values()}
    return _summary(batch_id, plan, ordered)


def _wp_changed(snapshot: dict | None, now: dict | None) -> bool:
    """True when what the preview showed about the work package no longer holds (it moved, left the scope, lost
    the permission or disappeared)."""
    if snapshot is None:
        return False
    if now is None:
        return True
    return ((snapshot["project"]["id"], snapshot["in_scope"], snapshot["can_log_time"])
            != (now["project"]["id"], now["in_scope"], now["can_log_time"]))


def _summary(batch_id: str, plan: Plan, results: dict[str, dict]) -> dict:
    rows = [results[eid] for eid in plan.entries]
    return {"batch_id": batch_id, "results": rows,
            "created": sum(1 for r in rows if r["status"] == "created"),
            "failed": sum(1 for r in rows if r["status"] == "failed"),
            "unknown": sum(1 for r in rows if r["status"] == "unknown")}


def _fresh_day_total(conn, op, day: str) -> int:
    """OpenProject's own figure for the day plus ledger rows (pending|unknown) it does not show yet.  Raises OPError."""
    logged = op.logged_minutes_by_day(day, day)[day]
    entries = None
    if conn.execute("SELECT 1 FROM pushes WHERE spent_on = ? AND status IN ('pending', 'unknown') LIMIT 1", (day,)).fetchone():
        try:
            entries = op.time_entries(day, day, include_ongoing=True)
        except (OPError, ValueError):
            entries = None
    return logged + _unseen_ledger_minutes(conn, entries, day, day).get(day, 0)


def _push_one(conn, cfg, op, plan: Plan, pe: PlanEntry, v: _EntryValues, wp: dict, act_name: str | None, batch_id: str,
              used: list[str], day_confirmed: bool, ds: dict, st: _Settings, me_id: int, provider: Callable,
              clock: Callable) -> dict:
    try:
        total = _fresh_day_total(conn, op, pe.day)
    except (OPError, ValueError):
        # fail closed; "override cap" never bypasses "cannot verify"
        msg = "cannot verify hours already logged: entry not sent"
        return {"status": "skipped", "error": msg, "abort_day": msg}
    expected = max(total, ds["base"] + ds["added"])  # never "added on top": the larger of two estimates
    if "cap" not in v.overrides and expected + v.minutes > st.cap_minutes:
        msg = (f"the daily cap of {_fmt_minutes(st.cap_minutes)} would be exceeded "
               f"({_fmt_minutes(expected)} already logged)")
        return {"status": "skipped", "error": msg, "abort_day": msg}
    try:
        push_id, pieces = _claim(conn, cfg, plan, pe, v, wp, act_name, batch_id, used, day_confirmed, provider, clock)
    except _Conflict as c:
        return {"status": "skipped", "error": "plan_stale: " + c.reasons[0]["message"]}
    except sqlite3.Error as exc:
        log.error("ledger commit failed (%s): nothing was sent", type(exc).__name__)
        return {"status": "skipped", "error": "the local ledger could not be written: nothing was sent"}
    try:  # the id is already in _INFLIGHT (registered by _claim); this block always discards it
        plan.touched = True
        try:
            approval = opmod.mint_approval(plan_id=plan.plan_id, entry_id=pe.id, push_id=push_id, wp_id=pe.wp_id,
                                           project_id=wp["project"]["id"], user_id=me_id, spent_on=pe.day,
                                           minutes=v.minutes, activity_id=v.activity_id)
            created = op.create_time_entry(approval, pe.wp_id, pe.day, v.minutes, v.comment, v.activity_id)
        except OPAmbiguousError as exc:
            ds["added"] += v.minutes
            return _after_unknown(conn, op, push_id, _error_text(exc))
        except opmod.DEFINITIVE_POST_FAILURES as exc:
            text = _error_text(exc)
            try:
                if not _finish_row(conn, push_id, "failed", None, text, release_intervals=True):
                    log.warning("push %d was settled while it was being sent: the user's decision stands", push_id)
            except sqlite3.Error:
                log.error("OpenProject refused the entry but the ledger update failed: reconcile will settle it")
                text += " (the local ledger update failed and will be reconciled)"
            res = {"status": "failed", "error": text, "push_id": push_id}
            if isinstance(exc, opmod.OPAuthError):
                res["halt"] = "authentication failed: remaining entries were not sent"
            return res
        except Exception as exc:  # outcome unknowable: keep the intervals consumed, never retry
            log.error("unexpected %s while sending: marked unknown", type(exc).__name__)
            ds["added"] += v.minutes
            return _after_unknown(conn, op, push_id, "unexpected error while sending")
        ds["added"] += v.minutes
        note = None
        mismatch = list(created.get("mismatch") or [])
        if mismatch:
            note = ("OpenProject stored different values than requested (" + ", ".join(mismatch)
                    + "): check the entry")
        try:
            if not _finish_row(conn, push_id, "created", created["id"], note, mismatch=mismatch):
                note = _restore_created(conn, push_id, created["id"], pieces, note, mismatch)  # LED-1: never lose the time
        except sqlite3.Error:
            log.error("entry created in OpenProject but the ledger update failed: reconcile will fix it")
            note = "created in OpenProject; the local ledger update failed and will be reconciled"
        res = {"status": "created", "op_time_entry_id": created["id"], "error": note, "push_id": push_id}
        if mismatch:  # the body is not doing what it should: nothing more goes out on this plan
            res["halt"] = ("OpenProject stored different values than requested for an earlier entry: remaining "
                           "entries were not sent")
        return res
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.discard(push_id)


def _after_unknown(conn, op, push_id: int, text: str) -> dict:
    """The POST outcome is unknown: record it, then look for the entry that may exist (SPEC 8.9)."""
    try:
        _finish_row(conn, push_id, "unknown", None, text)
    except sqlite3.Error:
        pass  # the row stays pending: reconcile_pending handles it
    try:
        outcome = _reconcile_row(conn, op, push_id)
    except Exception as exc:  # the lookup is best effort: the row stays unknown/pending for the user or reconcile
        log.warning("reconcile lookup failed (%s)", type(exc).__name__)
        outcome = {"status": "unknown"}
    if outcome["status"] == "created":
        return {"status": "created", "op_time_entry_id": outcome["op_time_entry_id"], "error": None, "push_id": push_id}
    return {"status": "unknown", "error": text + " (the entry may or may not exist in OpenProject: check it, then "
            "mark it as created or release the time)", "push_id": push_id}


def _reconcile_row(conn, op, push_id: int) -> dict:
    """One lookup for the entry a ``pending|unknown`` row may have created.  Exactly one match -> ``created``."""
    row = conn.execute("SELECT * FROM pushes WHERE id = ?", (push_id,)).fetchone()
    if row is None or row["status"] not in ("pending", "unknown"):
        return {"status": row["status"] if row else "missing", "op_time_entry_id": row["op_time_entry_id"] if row else None}
    try:
        entries = op.time_entries(row["spent_on"], row["spent_on"])
    except (OPError, ValueError):
        return {"status": row["status"], "op_time_entry_id": None, "lookup_failed": True}
    matches = _match_ledger_row(row, entries, _claimed_ids(conn))
    if len(matches) == 1:
        if not _finish_row(conn, push_id, "created", matches[0]["id"], None):
            now = conn.execute("SELECT status, op_time_entry_id FROM pushes WHERE id = ?", (push_id,)).fetchone()
            return {"status": now["status"] if now else "missing",
                    "op_time_entry_id": now["op_time_entry_id"] if now else None}  # settled meanwhile: it stands
        return {"status": "created", "op_time_entry_id": matches[0]["id"]}
    return {"status": "unknown", "op_time_entry_id": None, "candidates": len(matches)}


# --------------------------------------------------------------------------- ledger: list, verify, resolve, reconcile


def _in_flight(row) -> bool:
    """True while THIS process is sending the row (POST or reconcile lookup running): it cannot be settled by hand."""
    if row["status"] not in ("pending", "unknown"):
        return False
    with _INFLIGHT_LOCK:
        return row["id"] in _INFLIGHT


def _push_json(row, base_url: str | None) -> dict:
    out = {k: row[k] for k in row.keys()}
    out["in_flight"] = _in_flight(row)
    out["minutes"] = _row_minutes(row)
    out["wp_link"] = f"{base_url}/work_packages/{row['wp_id']}" if base_url else None
    out["entry_link"] = (f"{base_url}/time_entries/{row['op_time_entry_id']}"
                         if base_url and row["op_time_entry_id"] else None)
    return out


def list_pushes(conn, cfg: dict | None = None, limit: int = 100) -> list[dict]:
    """Ledger rows, newest first, with links to the work package (and to the entry once created)."""
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise PushError("bad_request", "limit must be an integer")
    limit = max(1, min(limit, 1000))
    base = config.get(cfg, "openproject.base_url") if cfg is not None else None
    rows = conn.execute("SELECT * FROM pushes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_push_json(r, base) for r in rows]


def verify_pushes(conn, cfg: dict, op, day_from: str, day_to: str) -> dict:
    """GET only: audit the ``created`` pushes of the range against OpenProject (SPEC 8.10) and flag the ones that
    are ``missing_in_op``.  Rows that need a decision (``pending``, ``unknown``) are listed too.  The range may cover up
    to ``VERIFY_MAX_RANGE_DAYS`` (not the preview's 31 days: the History view audits from its oldest created push).
    At most ``VERIFY_MAX_CHECKS`` entries are looked up, the NEWEST rows first; the result is listed oldest first."""
    day_from, day_to = _check_range(day_from, day_to, VERIFY_MAX_RANGE_DAYS, "push verification")
    base = config.get(cfg, "openproject.base_url")
    rows = conn.execute(
        "SELECT * FROM pushes WHERE spent_on >= ? AND spent_on <= ? AND status IN ('created', 'unknown', 'pending') "
        "ORDER BY id DESC", (day_from, day_to)).fetchall()
    checked = 0
    pushes = []
    for row in rows:
        item = _push_json(row, base)
        item["verified"], item["missing_in_op"] = None, False
        if row["status"] == "created" and row["op_time_entry_id"] is not None and checked < VERIFY_MAX_CHECKS:
            checked += 1
            exists = op.time_entry_exists(row["op_time_entry_id"])
            item["verified"] = exists
            item["missing_in_op"] = exists is False
        pushes.append(item)
    pushes.reverse()
    return {"from": day_from, "to": day_to, "checked": checked, "pushes": pushes,
            "missing_in_op": [p["id"] for p in pushes if p["missing_in_op"]],
            "unverified": [p["id"] for p in pushes if p["status"] == "created" and p["verified"] is None],
            "needs_resolution": [p["id"] for p in pushes if p["status"] in ("pending", "unknown")]}


def resolve_push(conn, op, push_id: int, action: str, *, op_time_entry_id: int | None = None, confirm: bool = False,
                 clock: Callable[[], float] = time.time, acknowledge_duplicate_risk: bool = False,
                 acknowledge_mismatch: bool = False) -> dict:
    """The user settles a ledger row (SPEC 8.10).  ``release`` is LOCAL ONLY (it frees the consumed time; nothing is
    ever deleted in OpenProject); releasing a ``created`` push needs a verified 404, an ``unknown``/``pending`` one an
    explicit ``confirm``.  ``confirm`` marks the row created with the given OpenProject entry id.  A row that this
    process is sending right now cannot be settled (409 ``push_in_flight``); a row left by a crashed run can.

    Two checks protect the user from a double entry (LED-5), each lifted by an explicit second flag that must be exactly
    ``True``: releasing a ``pending|unknown`` row when OpenProject holds an entry that looks like it (same day, work
    package, minutes; creation time ignored, so a clock difference cannot hide it) is refused with 409
    ``entry_may_exist`` unless ``acknowledge_duplicate_risk``; confirming with an entry whose day, work package, minutes
    or owner differ is refused with 409 ``entry_mismatch`` unless ``acknowledge_mismatch``.  When OpenProject cannot be
    asked (no client, unreachable) both stay possible, as before: an offline recovery must not be blocked."""
    if isinstance(push_id, bool) or not isinstance(push_id, int):
        raise PushError("bad_request", "push id must be an integer")
    if action not in ("confirm", "release"):
        raise PushError("bad_request", "action must be confirm or release")
    ensure_schema(conn)
    row = conn.execute("SELECT * FROM pushes WHERE id = ?", (push_id,)).fetchone()
    if row is None:
        raise PushError("not_found", "no such push", status=404)
    if _in_flight(row):  # LED-1: the outcome of this very send is about to be recorded; wait for it
        raise PushError("push_in_flight", "this entry is being sent to OpenProject right now: wait for the result "
                        "before marking it", status=409)
    if action == "confirm":
        if confirm is not True:
            raise PushError("confirm_required", "confirm must be exactly true")
        if row["status"] not in ("unknown", "pending"):
            raise PushError("invalid_state", f"a {row['status']} push cannot be marked as created", status=409)
        if isinstance(op_time_entry_id, bool) or not isinstance(op_time_entry_id, int) or op_time_entry_id <= 0:
            raise PushError("bad_request", "op_time_entry_id must be a positive integer")
        taken = conn.execute("SELECT id FROM pushes WHERE op_time_entry_id = ? AND id != ?",
                             (op_time_entry_id, push_id)).fetchone()
        if taken:
            raise PushError("entry_already_linked", "that OpenProject entry belongs to another push", status=409)
        note, wrong = _check_confirm_target(row, op, op_time_entry_id, acknowledge_mismatch is True)
        _settle_row(conn, push_id, ("unknown", "pending"), "created", op_time_entry_id, note, False, None, wrong)
    else:
        status = row["status"]
        note = None
        if status in ("unknown", "pending"):
            if confirm is not True:
                raise PushError("confirm_required", "releasing an unresolved push needs confirm: true")
            note = _check_release(conn, op, row, acknowledge_duplicate_risk is True)
        elif status == "created":
            if op is None:
                raise PushError("cannot_verify", "cannot verify the entry without OpenProject", status=409)
            exists = op.time_entry_exists(row["op_time_entry_id"])
            if exists is True:
                raise PushError("entry_still_exists", "the entry still exists in OpenProject: delete it there first, "
                                "then release", status=409)
            if exists is None:
                raise PushError("cannot_verify", "could not verify in OpenProject whether the entry exists", status=409)
        else:
            raise PushError("invalid_state", f"a {status} push cannot be released", status=409)
        _settle_row(conn, push_id, (status,), "released", row["op_time_entry_id"], note, True, float(clock()))
    return _push_json(conn.execute("SELECT * FROM pushes WHERE id = ?", (push_id,)).fetchone(), None)


def _check_release(conn, op, row, acknowledged: bool) -> str | None:
    """Before the user frees the time of a ``pending|unknown`` row: does OpenProject already hold an entry that looks like
    the one this row sent?  If so (and nobody acknowledged the risk) refuse with the candidate ids; the usual way out is
    to link one of them with ``confirm``.  Returns the note to keep on the released row (None when the lookup found
    nothing) and never blocks when OpenProject cannot be asked."""
    if op is None:
        return "released; OpenProject could not be checked for an existing entry (not connected)"
    try:
        entries = op.time_entries(row["spent_on"], row["spent_on"])
    except (OPError, ValueError):
        return "released; OpenProject could not be checked for an existing entry (not reachable)"
    ids = sorted(e["id"] for e in _match_ledger_row(row, entries, _claimed_ids(conn), use_created_at=False))
    if not ids:
        return None
    shown = ", ".join(f"#{i}" for i in ids[:5])
    if not acknowledged:
        raise PushError(
            "entry_may_exist", f"OpenProject already has {'an entry' if len(ids) == 1 else 'entries'} that look"
            f"{'s' if len(ids) == 1 else ''} like this one ({shown}): if one of them is it, mark this push as created "
            "with that id; releasing the time would offer it, and push it, a second time", status=409,
            details={"candidate_ids": ids})
    return f"released although OpenProject holds look-alike entries ({shown})"


def _check_confirm_target(row, op, op_id: int, acknowledged: bool) -> tuple[str | None, list[str]]:
    """A manual "mark as created" must point at THIS push's entry: same day, work package and minutes, and mine.  A
    missing entry is refused; one OpenProject cannot be asked about is accepted (the user vouches for it).  A mismatch
    is refused unless acknowledged, and then kept as a note on the row.  Returns ``(note, differing fields)``: both
    empty when the entry matches or could not be checked."""
    if op is None:
        return None, []
    try:
        entry = op.get_time_entry(op_id)
        my_id = op.me()["id"]
    except (OPError, ValueError):
        return None, []
    if entry is None:
        raise PushError("entry_not_found", "OpenProject has no time entry with that id", status=409)
    wrong = []
    if entry["spent_on"] != row["spent_on"]:
        wrong.append("day")
    if entry["wp_id"] != row["wp_id"]:
        wrong.append("work package")
    if entry["minutes"] != _row_minutes(row):
        wrong.append("minutes")
    if entry["user_id"] is not None and entry["user_id"] != my_id:
        wrong.append("owner")
    if not wrong:
        return None, []
    if not acknowledged:
        raise PushError("entry_mismatch", "that OpenProject entry does not look like this push (" + ", ".join(wrong)
                        + " differ): check the entry id, or confirm anyway if you are sure", status=409,
                        details={"mismatch": wrong})
    return "marked as created although the OpenProject entry differs (" + ", ".join(wrong) + ")", wrong


def _settle_row(conn, push_id: int, from_states: tuple, status: str, op_id: int | None, error: str | None,
                release: bool, released_at: float | None, mismatch: list[str] | None = None) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT status FROM pushes WHERE id = ?", (push_id,)).fetchone()
        if row is None or row["status"] not in from_states:
            raise PushError("invalid_state", "the push changed in the meantime", status=409)
        conn.execute("UPDATE pushes SET status = ?, op_time_entry_id = ?, error = ?, released_at = ? WHERE id = ?",
                     (status, op_id, error, released_at, push_id))
        if release:
            conn.execute("DELETE FROM pushed_intervals WHERE push_id = ?", (push_id,))
        if mismatch:
            _record_mismatch(conn, push_id, mismatch)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def reconcile_pending(conn, cfg: dict, op, *, include_unknown: bool = False) -> int:
    """At daemon start: settle ``pending`` rows left behind by a crash (SPEC 8.9).  One lookup per row; exactly one
    matching OpenProject entry -> ``created``; otherwise ``unknown`` (the intervals stay consumed until the user
    decides).  A failed lookup leaves the row untouched.  Rows of pushes running in THIS process are skipped.
    Returns the number of rows that changed state."""
    ensure_schema(conn)
    states = ("pending", "unknown") if include_unknown else ("pending",)
    rows = conn.execute(
        "SELECT id, status FROM pushes WHERE status IN (" + ",".join("?" * len(states)) + ") ORDER BY id LIMIT ?",
        (*states, RECONCILE_MAX_ROWS)).fetchall()
    changed = 0
    for row in rows:
        with _INFLIGHT_LOCK:
            if row["id"] in _INFLIGHT:
                continue
        outcome = _reconcile_row(conn, op, row["id"])
        if outcome.get("lookup_failed"):
            continue
        if outcome["status"] == "created":
            changed += 1
        elif row["status"] == "pending" and outcome["status"] == "unknown":
            _settle_row(conn, row["id"], ("pending",), "unknown", None,
                        "interrupted before the outcome was known: check OpenProject, then mark it as created "
                        "or release the time", False, None)
            changed += 1
    return changed
