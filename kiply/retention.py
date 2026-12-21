"""Retention: ``purge`` (age based, with a dry run) and ``scrub`` (content based). SPEC 7.10 and review item X10.

What may be deleted by ``purge`` is an allowlist, not "everything except": segments, window_spans, tab_spans,
meetings, evidence, the Claude Code spans (``kiply_agent_spans``, informative only), cache (TTL 7 d), wp_cache (TTL 30 d)
and pushed_intervals (only with the same cutoff as the segments). The ledger (``pushes``), ``rules`` and ``manual_assignments`` are never touched. ``pushed_intervals`` rows
hang off a push by a foreign key, but deleting an interval never deletes the push. A segment, meeting or Claude Code span that runs
across the cutoff (a call from 23:30 to 00:30) is not deleted but CLIPPED: it keeps only its part after the cutoff. Its older
part is purged like everything else before the cutoff, together with the pushed intervals that covered it, so time
that was already pushed can never come back as pushable (and be pushed twice).

``scrub`` removes TEXT, not time. Segments and meetings are rewritten in place as the ``private`` activity (same id,
day, start, end and kind), exactly what the classifier would have stored for an ignored app, so every total of every day
stays the same. The inventory (window and tab spans), evidence, the Claude Code spans and the generic ``cache`` are deleted:
they are never summed into a total, and so are the copies of the text kept by other modules: Claude's proposals
(``kiply_proposals``) and the records the "Undo" of an assignment keeps of the rule clauses it created (meta
``rules.undo_log``). Rules, manual assignments and the push ledger are user data and are not rewritten; the answer reports
which of them contain the text so the user can edit them. :func:`matching_spans` gives the time the text was on screen, for
the screenshots.

Both functions are given a connection by the caller (the server owns the connection policy) and take no part in
ingestion. Nothing here logs or returns the text being scrubbed. Both end with a WAL truncation whose outcome is
reported (``wal_truncated``): a checkpoint that could not finish leaves the old page images, i.e. the text, on disk.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Callable

from . import agent_sessions, config
from .meetings import dumps_json
from .timeutil import day_bounds, local_day

CACHE_TTL_S = 7 * 86400
WP_CACHE_TTL_S = 30 * 86400
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# (table, WHERE clause, which cutoff the clause takes). The SQL text is assembled from these constants only.
_AGE_RULES: tuple[tuple[str, str, str], ...] = (
    ("segments", "end_ts <= ?", "cutoff"),
    ("meetings", "end_ts <= ?", "cutoff"),
    ("evidence", "ts < ?", "cutoff"),
    ("kiply_agent_spans", "end_ts <= ?", "cutoff"),
    ("pushed_intervals", "end_ts <= ?", "cutoff"),
    ("window_spans", "end_ts <= ?", "inventory"),
    ("tab_spans", "end_ts <= ?", "inventory"),
    ("cache", "fetched_at < ?", "cache"),
    ("wp_cache", "fetched_at < ?", "wp_cache"),
)
PURGE_TABLES = tuple(r[0] for r in _AGE_RULES)
# Rows of TIME that may run across the cutoff: their older part goes (see the module docstring). ``day`` is the local
# day of ``start_ts``, so it moves with it.
_CLIP_TABLES = ("segments", "meetings", "kiply_agent_spans")

# Columns that can hold user text. Broad on purpose: a scrub that leaves the same string in the label or the facets
# JSON of a row whose title column is NULL would leak exactly what the user asked to remove.
_SCRUB_COLUMNS: dict[str, tuple[str, ...]] = {
    "segments": ("title", "label", "ctx_key", "facets"),
    "window_spans": ("title", "label", "ctx_key", "facets"),
    "tab_spans": ("title", "url", "domain", "label", "ctx_key", "facets"),
    "meetings": ("title", "label", "ctx_key", "facets", "calendar_event"),
    "evidence": ("label", "ref", "repo", "data"),
    # PR titles and URLs (gh:pr:<url>), calendar event titles (ics:feed:*) and git scan marks (git:scan:<repo path>:*)
    "cache": ("key", "value"),
    # Claude Code spans: the folder, repository and branch an agent worked in (agent_sessions; never the prompt)
    "kiply_agent_spans": ("cwd", "repo_path", "project", "branch"),
}
SCRUB_TABLES = tuple(_SCRUB_COLUMNS)
SCRUB_MODES = ("text", "titles")
# What a scrub does to each table. ``text`` mode removes the text itself: rows that are TIME (segments, meetings) are
# rewritten in place as the ``private`` activity so every total stays, the rest (inventory, hints, caches) is deleted.
# ``titles`` mode (no_title_apps / no_title_domains: the app or domain stays as the context) only blanks titles and URLs.
_NEUTRALISE = {"text": ("segments", "meetings"), "titles": ("segments", "meetings", "window_spans", "tab_spans")}
_DELETE = {"text": ("window_spans", "tab_spans", "evidence", "cache", "kiply_agent_spans"), "titles": ("cache",)}
_PRIVATE_FACETS = dumps_json({"app": "private", "track": "foreground"})
_MEETING_FACETS = dumps_json({"app": "meeting", "track": "meeting"})
# Tables of the user's own data that are never rewritten, with the columns that can hold the text.
_USER_DATA_COLUMNS = {"rules": ("name", "clauses", "comment", "until_branch"), "manual_assignments": ("comment", "wp_subject"),
                      "pushes": ("comment", "wp_subject", "error")}
# Copies of the text kept by other modules, deleted in both modes (they are suggestions and an undo memo, like the cache):
# Claude's proposals (clause, label, rationale; kiply/proposals.py) and, per rule an assignment created, the clauses its
# "Undo" takes back (kiply/rules.py ``_UNDO_LOG_KEY``: a JSON object {rule id: [clause, ...]} in ``meta``). Without its
# record, the Undo of that assignment removes the whole rule it created.
_PROPOSAL_COLUMNS = ("dedupe", "payload", "result")
UNDO_LOG_KEY = "rules.undo_log"
MAX_REPORTED_RULES = 100

# ``PRAGMA wal_checkpoint(TRUNCATE)`` does not raise when another connection holds a read snapshot: it waits for the
# busy timeout and returns busy=1. A few short attempts, so a request never waits 5 s per attempt.
WAL_ATTEMPTS = 3
WAL_BUSY_MS = 250
WAL_RETRY_S = 0.1
WAL_PENDING_KEY = "maintenance:wal_truncate_pending"


def _cutoffs(cfg: dict, now: float, before_day: str | None) -> tuple[str, dict[str, float]]:
    today = local_day(now)
    if before_day is None:
        keep = float(config.get(cfg, "tracking.retention_days", 180))
        before_day = local_day(now - keep * 86400)
    else:
        if not isinstance(before_day, str) or not _DAY_RE.match(before_day):
            raise ValueError("before must be a YYYY-MM-DD date")
        if before_day >= today:
            raise ValueError("before must be yesterday or earlier: today's data is never purged")
    cutoff = day_bounds(before_day)[0]
    inv_keep = float(config.get(cfg, "tracking.inventory_retention_days", 30))
    inventory = max(cutoff, day_bounds(local_day(now - inv_keep * 86400))[0])
    return before_day, {"cutoff": cutoff, "inventory": inventory, "cache": now - CACHE_TTL_S,
                        "wp_cache": now - WP_CACHE_TTL_S}


def purge(conn: sqlite3.Connection, cfg: dict, *, before_day: str | None = None, dry_run: bool = False,
          now: float | None = None, unpushed_assigned_s: Callable[[sqlite3.Connection, dict, str], float] | None = None,
          vacuum: bool = True) -> dict:
    """Delete (or, with ``dry_run``, count) data older than ``before_day`` (exclusive; default: today minus
    ``tracking.retention_days``). Window and tab inventory use ``max(cutoff, inventory_retention_days)``.

    ``unpushed_assigned_s(conn, cfg, before_day)`` is an injected callable (the resolver knows what is assigned) that
    returns the seconds assigned to work packages but not pushed that the purge would destroy; the result is None when
    absent or when it fails. A real purge ends with ``PRAGMA wal_checkpoint(TRUNCATE)`` and ``VACUUM`` (skippable
    with ``vacuum=False`` for the cheap daily run).

    Returns ``{"dry_run", "before", "counts": {table: n}, "total", "unpushed_assigned_s", "vacuumed"}``."""
    import time as _time
    now = _time.time() if now is None else now
    day, cut = _cutoffs(cfg, now, before_day)
    agent_sessions.ensure_schema(conn)  # a module table (SPEC 1): it may not exist yet in this database
    counts: dict[str, int] = {}
    lost: Any = None
    if unpushed_assigned_s is not None:
        try:
            lost = unpushed_assigned_s(conn, cfg, day)
        except Exception:  # noqa: BLE001 - the figure is advisory; a failing resolver must not block maintenance
            lost = None
    if dry_run:
        for table, where, which in _AGE_RULES:
            counts[table] = conn.execute("SELECT COUNT(*) FROM " + table + " WHERE " + where, (cut[which],)).fetchone()[0]
        return {"dry_run": True, "before": day, "counts": counts, "total": sum(counts.values()),
                "unpushed_assigned_s": lost, "vacuumed": False}
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for table, where, which in _AGE_RULES:
            counts[table] = conn.execute("DELETE FROM " + table + " WHERE " + where, (cut[which],)).rowcount
        # pushed_intervals ending at the cutoff are gone now: a row still reaching back before it would make that
        # already-pushed time pushable again
        for table in _CLIP_TABLES:
            conn.execute("UPDATE " + table + " SET start_ts = ?, day = ? WHERE start_ts < ? AND end_ts > ?",
                         (cut["cutoff"], day, cut["cutoff"], cut["cutoff"]))
        if own:
            conn.execute("COMMIT")
    except BaseException:
        if own:
            conn.execute("ROLLBACK")
        raise
    vacuumed = False
    wal_truncated: bool | None = None
    if own:  # VACUUM cannot run inside the caller's transaction
        wal_truncated = truncate_wal(conn, attempts=1)  # best effort: the VACUUM below rewrites the file anyway
        ran = False
        if vacuum:
            try:
                conn.execute("VACUUM")
                ran = True
            except sqlite3.OperationalError:
                pass  # another connection is reading: the next run will compact
        if ran or not wal_truncated:
            # VACUUM writes the whole live database through the WAL: truncate it again or the file stays as large as the
            # database for as long as the daemon's long-lived connection exists
            wal_truncated = truncate_wal(conn)
        vacuumed = ran and wal_truncated
        _set_wal_pending(conn, not wal_truncated)
    return {"dry_run": False, "before": day, "counts": counts, "total": sum(counts.values()),
            "unpushed_assigned_s": lost, "vacuumed": vacuumed, "wal_truncated": wal_truncated}


def truncate_wal(conn: sqlite3.Connection, *, attempts: int | None = None) -> bool:
    """``PRAGMA wal_checkpoint(TRUNCATE)`` that reports the truth. True only when every frame was copied into the
    database file and the WAL was emptied (``busy == 0`` and ``log == checkpointed``); a checkpoint that a reader holds
    back returns ``busy = 1`` WITHOUT raising, and the old page images (scrubbed text included) stay on disk."""
    attempts = WAL_ATTEMPTS if attempts is None else attempts
    try:
        old_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    except sqlite3.Error:
        old_timeout = 5000
    try:
        conn.execute("PRAGMA busy_timeout=%d" % int(WAL_BUSY_MS))
        for attempt in range(max(1, attempts)):
            try:
                row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            except sqlite3.OperationalError:
                row = None
            if row is not None and row[0] == 0 and row[1] == row[2]:  # a database that is not in WAL mode answers (0, -1, -1)
                return True
            if attempt + 1 < attempts:
                time.sleep(WAL_RETRY_S * (attempt + 1))
        return False
    finally:
        try:
            conn.execute("PRAGMA busy_timeout=%d" % int(old_timeout))
        except sqlite3.Error:
            pass


def _set_wal_pending(conn: sqlite3.Connection, pending: bool) -> None:
    """Remember that a truncation is still owed (or that it is done) so the maintenance loop can finish it."""
    try:
        if pending:
            conn.execute("INSERT INTO meta(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value='1'",
                         (WAL_PENDING_KEY,))
        else:
            conn.execute("DELETE FROM meta WHERE key = ?", (WAL_PENDING_KEY,))
    except sqlite3.Error:
        pass  # a flag only: the next purge or scrub tries again anyway


def retry_wal_truncate(conn: sqlite3.Connection) -> bool | None:
    """Finish a truncation that a purge or a scrub could not complete. ``None`` when none is owed, else whether it
    worked now. Called by the maintenance loop; safe to call at any time."""
    if conn.in_transaction:
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (WAL_PENDING_KEY,)).fetchone()
    if row is None:
        return None
    ok = truncate_wal(conn)
    if ok:
        _set_wal_pending(conn, False)
        truncate_wal(conn, attempts=1)  # the flag's own deletion went through the WAL
    return ok


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


_NEW_ROW_KEY = "lower(hex(randomblob(20)))"  # a fresh identity: no later sample can continue the row and write text back
_VALID_FACETS = "CASE WHEN json_valid(facets) THEN facets ELSE '{}' END"
_FACET_TEXT_KEYS = ("title", "url", "page_title")  # what the classifier itself drops for a redacted activity
_STRIP_FACETS = "json_remove(" + _VALID_FACETS + ", " + ", ".join("'$.%s'" % k for k in _FACET_TEXT_KEYS) + ")"
_HAS_FACET_TEXT = " OR ".join("json_extract(%s, '$.%s') IS NOT NULL" % (_VALID_FACETS, k) for k in _FACET_TEXT_KEYS)
# ``titles`` mode: the app or domain stays as the context (ctx_key, label, domain), only titles and URLs are blanked.
_TITLES_SET = {
    "segments": "title = NULL, facets = " + _STRIP_FACETS + ", row_key = " + _NEW_ROW_KEY,
    "window_spans": "title = NULL, facets = " + _STRIP_FACETS + ", row_key = " + _NEW_ROW_KEY,
    "tab_spans": "title = NULL, url = NULL, facets = " + _STRIP_FACETS + ", row_key = " + _NEW_ROW_KEY,
}
_TITLES_HAS_TEXT = {
    "segments": "title IS NOT NULL OR " + _HAS_FACET_TEXT,
    "window_spans": "title IS NOT NULL OR " + _HAS_FACET_TEXT,
    "tab_spans": "title IS NOT NULL OR url IS NOT NULL OR " + _HAS_FACET_TEXT,
}


def _patterns(match: str) -> list[str]:
    # The text as typed, and as it looks inside a stored JSON value: quotes/backslashes escaped, and (for writers that
    # use the json module's default) non-ASCII letters as \uXXXX. A scrub that missed either form would leak.
    forms = (match, dumps_json(match)[1:-1], json.dumps(match)[1:-1])
    return list(dict.fromkeys(_like(f) for f in forms))


def like_patterns(match: str) -> list[str]:
    """The escaped ``LIKE`` patterns a scrub of ``match`` looks for (for tables kept by other modules)."""
    if not isinstance(match, str) or len(match.strip()) < 2 or len(match) > 200:
        raise ValueError("match must be 2-200 characters")
    return _patterns(match)


def _conds(cols: tuple[str, ...], patterns: list[str]) -> tuple[str, list[str]]:
    sql = " OR ".join("COALESCE(" + c + ", '') LIKE ? ESCAPE '\\'" for c in cols for _ in patterns)
    return "(" + sql + ")", [p for _ in cols for p in patterns]


def _rows_and_seconds(conn: sqlite3.Connection, table: str, where: str, params: list) -> tuple[int, float]:
    if table in ("segments", "meetings"):
        n, secs = conn.execute("SELECT COUNT(*), COALESCE(SUM(end_ts - start_ts), 0) FROM " + table + " WHERE " + where,
                               params).fetchone()
        return n, float(secs)
    return conn.execute("SELECT COUNT(*) FROM " + table + " WHERE " + where, params).fetchone()[0], 0.0


def _scrub_table(conn: sqlite3.Connection, table: str, mode: str, patterns: list[str], dry_run: bool) -> tuple[int, float]:
    """``(rows, seconds of tracked time among them)``; with ``dry_run`` nothing is changed."""
    where, params = _conds(_SCRUB_COLUMNS[table], patterns)
    if table in _DELETE[mode]:
        n, secs = _rows_and_seconds(conn, table, where, params)
        if not dry_run:
            n = conn.execute("DELETE FROM " + table + " WHERE " + where, params).rowcount
        return n, secs
    if table not in _NEUTRALISE[mode]:
        return 0, 0.0
    if table == "segments":
        where = "kind = 'active' AND " + where  # idle and locked rows hold no user text and are not "private" time
        if mode == "text":
            where += " AND ctx_key != 'private'"
    elif table == "meetings":
        pass  # the title is the identity of a meeting: it is rewritten whole in both modes
    elif mode == "titles":
        where += " AND (" + _TITLES_HAS_TEXT[table] + ")"
    n, secs = _rows_and_seconds(conn, table, where, params)
    if dry_run:
        return n, secs
    if table == "meetings":
        sql = ("UPDATE meetings SET title = NULL, label = 'Meeting', ctx_key = 'meeting|private', facets = ?,"
               " calendar_event = NULL WHERE " + where)
        n = conn.execute(sql, [_MEETING_FACETS, *params]).rowcount
    elif mode == "text":  # segments
        sql = ("UPDATE segments SET app = 'private', label = 'Private', ctx_key = 'private', facets = ?, title = NULL,"
               " window_id = NULL, wm_class = NULL, app_id = NULL, pid = NULL, row_key = " + _NEW_ROW_KEY + " WHERE " + where)
        n = conn.execute(sql, [_PRIVATE_FACETS, *params]).rowcount
    else:
        n = conn.execute("UPDATE " + table + " SET " + _TITLES_SET[table] + " WHERE " + where, params).rowcount
    return n, secs


def _left_in_user_data(conn: sqlite3.Connection, patterns: list[str]) -> dict:
    """Which of the user's own stores contain the text (rule ids only; never the text or a name)."""
    out: dict[str, Any] = {}
    where, params = _conds(_USER_DATA_COLUMNS["rules"], patterns)
    out["rules"] = [r[0] for r in conn.execute("SELECT id FROM rules WHERE " + where + " ORDER BY id LIMIT ?",
                                               [*params, MAX_REPORTED_RULES])]
    for table in ("manual_assignments", "pushes"):
        where, params = _conds(_USER_DATA_COLUMNS[table], patterns)
        out[table] = conn.execute("SELECT COUNT(*) FROM " + table + " WHERE " + where, params).fetchone()[0]
    return out


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _scrub_proposals(conn: sqlite3.Connection, patterns: list[str], dry_run: bool) -> int:
    if not _table_exists(conn, "kiply_proposals"):  # created with the first proposal
        return 0
    where, params = _conds(_PROPOSAL_COLUMNS, patterns)
    if dry_run:
        return conn.execute("SELECT COUNT(*) FROM kiply_proposals WHERE " + where, params).fetchone()[0]
    return conn.execute("DELETE FROM kiply_proposals WHERE " + where, params).rowcount


def _contains(conn: sqlite3.Connection, text: str, patterns: list[str]) -> bool:
    """SQLite's own ``LIKE`` (what every other table is matched with) on a value held in Python."""
    return any(conn.execute("SELECT ? LIKE ? ESCAPE '\\'", (text, p)).fetchone()[0] for p in patterns)


def _scrub_undo_log(conn: sqlite3.Connection, patterns: list[str], dry_run: bool) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (UNDO_LOG_KEY,)).fetchone()
    try:
        log = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        log = {}
    if not isinstance(log, dict):
        return 0
    # the form rules.py writes (json.dumps: \uXXXX escapes) and the readable one: _patterns() covers both
    hits = [k for k, v in log.items() if _contains(conn, json.dumps(v), patterns) or _contains(conn, dumps_json(v), patterns)]
    if hits and not dry_run:
        for k in hits:
            del log[k]
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (UNDO_LOG_KEY, json.dumps(log)))
    return len(hits)


def matching_spans(conn: sqlite3.Connection, match: str) -> list[tuple[float, float, str | None]]:
    """``(start, end, window id)`` of the foreground time whose text contains ``match``: the stretches a text scrub turns
    into private time, i.e. when the text was in front. Read it BEFORE the scrub (afterwards nothing matches any more):
    a screenshot taken then very likely shows the text even when its activity's label does not
    (:func:`kiply.screenshots.scrub`)."""
    where, params = _conds(_SCRUB_COLUMNS["segments"], like_patterns(match))
    return [(float(a), float(b), w) for a, b, w in conn.execute(
        "SELECT start_ts, end_ts, window_id FROM segments WHERE kind = 'active' AND ctx_key != 'private' AND " + where,
        params)]


def scrub(conn: sqlite3.Connection, cfg: dict, match: str, *, mode: str = "text", dry_run: bool = False) -> dict:
    """Remove the text ``match`` (case-insensitive for ASCII, substring) from what is stored, KEEPING THE TIME.

    ``mode="text"`` (default): ``segments`` and ``meetings`` rows that contain it become the ``private`` activity in place
    (same id, day, start, end; no title, window identity or row identity), so every total stays; window and tab spans,
    evidence and cache rows that contain it are deleted. ``mode="titles"``: for an app or domain that stays as the context
    (``no_title_*`` settings) only titles and URLs are blanked, the context is kept. ``dry_run`` changes nothing and
    reports what would happen. Manual meeting blocks are included: the user named the string explicitly. In both modes
    Claude's proposals (``counts["proposals"]``) and the undo records of created rules (``counts["undo_log"]``) that
    contain it are deleted.

    Never touches pushes, rules or manual_assignments: ``matched_not_removed`` lists the rule ids, and the number of manual
    assignments and ledger rows, that still contain the text. Idle and locked rows hold no user text and are never touched.
    Ends with a WAL truncation whose outcome is ``wal_truncated`` (False: text may still be on disk, see
    :func:`retry_wal_truncate`). Returns ``{"dry_run", "mode", "counts": {table: n}, "deleted", "neutralised",
    "neutralised_s", "wal_truncated", "matched_not_removed"}`` (the match text is not echoed)."""
    if not isinstance(match, str) or len(match.strip()) < 2 or len(match) > 200:
        raise ValueError("match must be 2-200 characters")
    if mode not in SCRUB_MODES:
        raise ValueError("mode must be one of " + ", ".join(SCRUB_MODES))
    patterns = _patterns(match)
    agent_sessions.ensure_schema(conn)
    if not dry_run:
        conn.execute("PRAGMA secure_delete=ON")  # deleted text must not linger in free pages
    own = not conn.in_transaction and not dry_run
    counts: dict[str, int] = {}
    seconds = 0.0
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for table in SCRUB_TABLES:
            counts[table], secs = _scrub_table(conn, table, mode, patterns, dry_run)
            if table in _NEUTRALISE[mode]:
                seconds += secs
        counts["proposals"] = _scrub_proposals(conn, patterns, dry_run)
        counts["undo_log"] = _scrub_undo_log(conn, patterns, dry_run)
        left = _left_in_user_data(conn, patterns)
        if own:
            conn.execute("COMMIT")
    except BaseException:
        if own:
            conn.execute("ROLLBACK")
        raise
    wal_truncated: bool | None = None
    if own:
        wal_truncated = truncate_wal(conn)
        _set_wal_pending(conn, not wal_truncated)
    return {"dry_run": dry_run, "mode": mode, "counts": counts,
            "deleted": sum(counts[t] for t in (*_DELETE[mode], "proposals", "undo_log")),
            "neutralised": sum(counts[t] for t in _NEUTRALISE[mode]),
            "neutralised_s": round(seconds, 3), "wal_truncated": wal_truncated, "matched_not_removed": left}
