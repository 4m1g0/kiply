"""Proposals from Claude (docs/SPEC.md section 7.11): assignments and a push that a model suggests and the user decides.

Claude reaches Kiply only through ``kiply mcp`` and the /api/mcp/* routes, which can read and PROPOSE but never change an
assignment or write to OpenProject. A proposal is a stored suggestion (this table); the user accepts it in the web UI, which
then runs the very same ``POST /api/assign`` a click on "Assign to work package" runs (with its Undo), or rejects it. A push
proposal only pre-selects a range in the Push view (and may fill in the comments of its entries, which the user edits and which
are sent only with a push the user confirms): the preview and the confirmation stay the user's (SPEC 8).

This module is storage and validation only (no HTTP, no OpenProject): ``api.py`` resolves the work package and measures the time.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from typing import Any

from . import pushplan, rules, timeutil

SCOPES = ("rule", "day", "window")
ACTIONS = ("assign", "ignore")
KINDS = ("assign", "push")
STATUSES = ("pending", "accepted", "rejected", "withdrawn")

MAX_PER_CALL = 50       # proposals one call may carry
MAX_PENDING = 300       # pending proposals at any time
MAX_LABEL = 160
MAX_RATIONALE = 600
MAX_COMMENT = 500
MAX_NOTE = 600
MAX_PUSH_DAYS = 31
MAX_PUSH_COMMENTS = 200  # comments one push proposal may carry (one per day and work package)
KEEP_DECIDED_DAYS = 90  # decided proposals older than this are deleted when a new one is created

_CTRL = re.compile(r"[\x00-\x1f\x7f]")


class ProposalError(ValueError):
    """A proposal that cannot be stored. ``code`` is a short snake_case reason for the caller."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kiply_proposals ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " kind TEXT NOT NULL CHECK (kind IN ('assign','push')),"
        " status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','accepted','rejected','withdrawn')),"
        " day TEXT NOT NULL,"
        " dedupe TEXT NOT NULL,"
        " payload TEXT NOT NULL,"
        " result TEXT,"
        " created_at REAL NOT NULL,"
        " decided_at REAL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_kiply_proposals_status ON kiply_proposals (status, day)")


# --------------------------------------------------------------------------- validation


def text(value: Any, limit: int, name: str, *, required: bool = False) -> str | None:
    """One line of plain text: control characters become spaces, runs of blanks one space, at most ``limit`` characters."""
    if value is None:
        if required:
            raise ProposalError("bad_proposal", f"{name} is required")
        return None
    if not isinstance(value, str):
        raise ProposalError("bad_proposal", f"{name} must be text")
    out = " ".join(_CTRL.sub(" ", value).split())
    if required and not out:
        raise ProposalError("bad_proposal", f"{name} is required")
    if len(out) > limit:
        raise ProposalError("bad_proposal", f"{name} may have at most {limit} characters")
    return out or None


def _day(value: Any, name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ProposalError("bad_proposal", f"{name} must be a date like 2026-12-03")
    try:
        d = timeutil.parse_day(value)
    except ValueError:
        raise ProposalError("bad_proposal", f"{name} is not a calendar date") from None
    if not 2000 <= d.year <= 2100:
        raise ProposalError("bad_proposal", f"{name} must be between the years 2000 and 2100")
    return value


def _num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def normalize_assign(item: Any, today: str) -> dict:
    """The validated form of one assignment proposal (a new dict). Raises :class:`ProposalError`.

    Fields: ``day``; ``scope`` rule | day | window (a rule is permanent, ``day`` assigns the matching time of that one day, ``window``
    only the time inside ``window``); ``clause`` (exactly the one the activities tree gave); ``label``; ``action``; ``wp_id`` (for
    assign); ``window`` {start, end} (scope window, inside the day); ``applies_from`` (scope rule, optional); ``activity_id``;
    ``comment``; ``confidence`` 0-1; ``rationale``."""
    if not isinstance(item, dict):
        raise ProposalError("bad_proposal", "each proposal must be an object")
    day = _day(item.get("day"), "day")
    if day > today:
        raise ProposalError("bad_proposal", "day must not be in the future")
    scope = item.get("scope")
    if scope not in SCOPES:
        raise ProposalError("bad_proposal", "scope must be rule, day or window")
    action = item.get("action", "assign")
    if action not in ACTIONS:
        raise ProposalError("bad_proposal", "action must be assign or ignore")
    clause = item.get("clause")
    if not isinstance(clause, dict) or not clause:
        raise ProposalError("bad_clauses", "clause must be the clause of a node of the activities tree")
    try:
        rules.validate_clauses([clause], rules.MAX_CLAUSES)
    except ValueError as exc:
        raise ProposalError("bad_clauses", str(exc)[:200]) from None
    wp_id = item.get("wp_id")
    if action == "assign":
        if isinstance(wp_id, bool) or not isinstance(wp_id, int) or not 0 < wp_id <= 2**31 - 1:
            raise ProposalError("bad_proposal", "wp_id must be a positive integer (the id of a work package)")
    else:
        wp_id = None
    window = None
    if scope == "window":
        w = item.get("window")
        if not isinstance(w, dict) or not (_num(w.get("start")) and _num(w.get("end"))) or not w["start"] < w["end"]:
            raise ProposalError("bad_proposal", "window needs start and end (epoch seconds) with start before end")
        lo, hi = timeutil.day_bounds(day)
        if w["start"] < lo or w["end"] > hi:
            raise ProposalError("bad_proposal", "the window must lie inside the day")
        window = {"start": float(w["start"]), "end": float(w["end"])}
    elif item.get("window") is not None:
        raise ProposalError("bad_proposal", "window is only for scope window")
    applies_from = item.get("applies_from")
    if applies_from is not None:
        if scope != "rule":
            raise ProposalError("bad_proposal", "applies_from is only for scope rule")
        applies_from = _day(applies_from, "applies_from")
    activity_id = item.get("activity_id")
    if activity_id is not None and (isinstance(activity_id, bool) or not isinstance(activity_id, int) or not 0 < activity_id <= 2**31 - 1):
        raise ProposalError("bad_proposal", "activity_id must be a positive integer or null")
    confidence = item.get("confidence")
    if not _num(confidence) or not 0 <= confidence <= 1:
        raise ProposalError("bad_proposal", "confidence must be a number between 0 and 1")
    return {
        "day": day, "scope": scope, "action": action, "clause": clause,
        "label": text(item.get("label"), MAX_LABEL, "label", required=True),
        "wp_id": wp_id, "window": window, "applies_from": applies_from, "activity_id": activity_id,
        "comment": text(item.get("comment"), MAX_COMMENT, "comment") if action == "assign" else None,
        "confidence": round(float(confidence), 2),
        "rationale": text(item.get("rationale"), MAX_RATIONALE, "rationale", required=True),
    }


def entry_comment(value: Any, name: str = "comment") -> str:
    """A time entry comment written for the user (a push proposal's ``comments``), held to the rules of a comment the user
    types in the Push view (SPEC 8.2, 8.11): text of at most ``pushplan.COMMENT_INPUT_LIMIT`` characters, made one line by
    ``pushplan.normalize_comment`` (control, format and bidi characters removed, blanks collapsed), and then refused when it
    is empty, longer than ``pushplan.COMMENT_LIMIT`` (where the Push view would cut it) or does not look English
    (``pushplan.looks_non_english``: the user would have to acknowledge it). Returns the normalised text."""
    if not isinstance(value, str) or len(value) > pushplan.COMMENT_INPUT_LIMIT:
        raise ProposalError("bad_comment", f"{name} must be text of at most {pushplan.COMMENT_LIMIT} characters")
    out = pushplan.normalize_comment(value, limit=pushplan.COMMENT_INPUT_LIMIT)
    if not out:
        raise ProposalError("bad_comment", f"{name} is empty: leave the entry out to keep its own comment")
    if len(out) > pushplan.COMMENT_LIMIT:
        raise ProposalError("bad_comment", f"{name} may have at most {pushplan.COMMENT_LIMIT} characters")
    if pushplan.looks_non_english(out):
        raise ProposalError("comment_not_english", f"{name} must be in English (OpenProject comments are English only)")
    return out


def _push_comments(value: Any, frm: str, to: str) -> list[dict]:
    """``[{"date", "wp_id", "comment"}]`` keyed like the preview's entries (day and work package), sorted; [] when absent."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_PUSH_COMMENTS:
        raise ProposalError("bad_comment", f"comments must be a list of at most {MAX_PUSH_COMMENTS} items")
    out: dict[tuple[str, int], dict] = {}
    for i, c in enumerate(value):
        where = f"comments[{i}]"
        if not isinstance(c, dict) or set(c) - {"date", "wp_id", "comment"}:
            raise ProposalError("bad_comment", f"{where} must be an object with date, wp_id and comment")
        try:
            day = _day(c.get("date"), f"{where}.date")
        except ProposalError as exc:
            raise ProposalError("bad_comment", str(exc)) from None
        if not frm <= day <= to:
            raise ProposalError("bad_comment", f"{where}.date must lie inside the range")
        wp_id = c.get("wp_id")
        if isinstance(wp_id, bool) or not isinstance(wp_id, int) or not 0 < wp_id <= 2**31 - 1:
            raise ProposalError("bad_comment", f"{where}.wp_id must be the id of a work package of the preview")
        if (day, wp_id) in out:
            raise ProposalError("bad_comment", f"{where}: there is already a comment for {day} and work package {wp_id}")
        out[(day, wp_id)] = {"date": day, "wp_id": wp_id, "comment": entry_comment(c.get("comment"), f"{where}.comment")}
    return [out[k] for k in sorted(out)]


def normalize_push(item: Any, today: str) -> dict:
    """The validated form of a push proposal: a range to review in the Push view, why, and optionally ``comments`` for its
    entries (``[{"date", "wp_id", "comment"}]``, one per day and work package; see :func:`entry_comment`). The comments are
    stored as they are: no origin is recorded with them, and the Push view fills them in like text the user typed."""
    if not isinstance(item, dict):
        raise ProposalError("bad_proposal", "the proposal must be an object")
    frm, to = _day(item.get("from"), "from"), _day(item.get("to"), "to")
    if frm > to:
        raise ProposalError("bad_proposal", "from must not be after to")
    if (timeutil.parse_day(to) - timeutil.parse_day(frm)).days + 1 > MAX_PUSH_DAYS:
        raise ProposalError("bad_proposal", f"the range may cover at most {MAX_PUSH_DAYS} days")
    if to > today:
        raise ProposalError("bad_proposal", "to must not be in the future")
    out = {"day": frm, "from": frm, "to": to, "note": text(item.get("note"), MAX_NOTE, "note", required=True)}
    comments = _push_comments(item.get("comments"), frm, to)
    if comments:
        out["comments"] = comments
    return out


def dedupe_key(kind: str, payload: dict) -> str:
    """Two proposals with the same key propose the same thing: the newer replaces the older one."""
    if kind == "push":
        basis: dict[str, Any] = {"kind": kind, "from": payload["from"], "to": payload["to"]}
    else:
        basis = {"kind": kind, "day": payload["day"], "scope": payload["scope"], "clause": payload["clause"],
                 "window": payload.get("window")}
    return json.dumps(basis, sort_keys=True, separators=(",", ":"), default=str)


# --------------------------------------------------------------------------- storage


def _row(r: sqlite3.Row | tuple) -> dict:
    rid, kind, status, day, payload, result, created, decided = r
    try:
        data = json.loads(payload)
    except ValueError:
        data = {}
    out = dict(data) if isinstance(data, dict) else {}
    try:
        res = json.loads(result) if result else None
    except ValueError:
        res = None
    out.update({"id": rid, "kind": kind, "status": status, "day": day, "created_at": created, "decided_at": decided, "result": res})
    return out


_COLS = "id, kind, status, day, payload, result, created_at, decided_at"


def _read(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list:
    """A read that never creates the table (the status poll runs it every few seconds): no table yet means no proposals."""
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise


def pending_count(conn: sqlite3.Connection) -> int:
    rows = _read(conn, "SELECT COUNT(*) FROM kiply_proposals WHERE status = 'pending'")
    return rows[0][0] if rows else 0


def pending_by_kind(conn: sqlite3.Connection) -> dict[str, int]:
    """``{"assign": n, "push": m}`` of the pending proposals (what the navigation badges show)."""
    return {kind: n for kind, n in _read(conn, "SELECT kind, COUNT(*) FROM kiply_proposals WHERE status = 'pending' GROUP BY kind")}


def create(conn: sqlite3.Connection, kind: str, payloads: list[dict], now: float) -> list[dict]:
    """Store the (already validated) payloads as pending proposals in one transaction. A pending proposal that proposes the same
    thing is withdrawn first. Raises :class:`ProposalError` ``too_many`` when that would pass :data:`MAX_PENDING`."""
    if kind not in KINDS:
        raise ProposalError("bad_proposal", "unknown kind")
    ensure_schema(conn)
    out: list[dict] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM kiply_proposals WHERE status != 'pending' AND decided_at IS NOT NULL AND decided_at < ?",
                     (now - KEEP_DECIDED_DAYS * 86400,))
        for payload in payloads:
            key = dedupe_key(kind, payload)
            conn.execute("UPDATE kiply_proposals SET status='withdrawn', decided_at=?, result=? WHERE status='pending' AND kind=? AND dedupe=?",
                         (now, json.dumps({"superseded": True}), kind, key))
            if conn.execute("SELECT COUNT(*) FROM kiply_proposals WHERE status='pending'").fetchone()[0] >= MAX_PENDING:
                raise ProposalError("too_many", f"there are already {MAX_PENDING} pending proposals: accept, reject or withdraw some first")
            cur = conn.execute("INSERT INTO kiply_proposals (kind, status, day, dedupe, payload, created_at) VALUES (?,?,?,?,?,?)",
                               (kind, "pending", payload["day"], key, json.dumps(payload, sort_keys=True, default=str), now))
            out.append(get(conn, cur.lastrowid))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return out


def get(conn: sqlite3.Connection, pid: int) -> dict | None:
    rows = _read(conn, f"SELECT {_COLS} FROM kiply_proposals WHERE id = ?", (pid,))
    return _row(rows[0]) if rows else None


def list_proposals(conn: sqlite3.Connection, status: str | None = "pending", kind: str | None = None, limit: int = 300) -> list[dict]:
    """Newest day first, then in the order they were made."""
    where, args = [], []
    if status is not None:
        where.append("status = ?")
        args.append(status)
    if kind is not None:
        where.append("kind = ?")
        args.append(kind)
    sql = f"SELECT {_COLS} FROM kiply_proposals" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY day DESC, id ASC LIMIT ?"
    return [_row(r) for r in _read(conn, sql, (*args, limit))]


def decide(conn: sqlite3.Connection, pid: int, status: str, now: float, result: Any = None) -> dict:
    """Move a PENDING proposal to ``accepted``, ``rejected`` or ``withdrawn``. Raises ``not_found`` / ``not_pending``."""
    if status not in STATUSES or status == "pending":
        raise ProposalError("bad_proposal", "status must be accepted, rejected or withdrawn")
    ensure_schema(conn)
    cur = conn.execute("UPDATE kiply_proposals SET status=?, decided_at=?, result=? WHERE id=? AND status='pending'",
                       (status, now, None if result is None else json.dumps(result, default=str), pid))
    if cur.rowcount == 0:
        if get(conn, pid) is None:
            raise ProposalError("not_found", "no such proposal")
        raise ProposalError("not_pending", "that proposal was already decided")
    return get(conn, pid)  # type: ignore[return-value]
