"""Screenshots of the activity in front, to remember what it was (SPEC 5.5). Off unless ``screenshots.enabled``.

Who does what:

* **The daemon decides when.** Every window sample is answered; when :meth:`Shooter.want` says so, the answer carries
  ``"screenshot": {"id", "window_id", ...}``. It asks only for the focused window of an activity that has been in front
  for ``SETTLE_S`` (not the moment of an Alt+Tab), then again every ``screenshots.interval_min`` while that activity
  stays in front, never twice within ``MIN_GAP_S``, and never for a ``private`` activity (ignored app or domain, private
  window, title matching a redaction pattern), an excluded app or domain, idle or locked time, a pause, a change that has
  not settled yet, or (unless ``screenshots.in_meetings``) while a meeting is running.
* **The GNOME extension takes it** (it is the only program that may read the screen on Wayland without asking every
  time): the focused window only, and only if it is still the window and the title the request was made for. It scales
  it down and sends two JPEGs (``POST /api/ingest/screenshot``): one at most ``MAX_WIDTH`` pixels wide and a thumbnail.
* **The daemon checks and keeps it** (:meth:`Shooter.accept`): the request must be the open one (single use, at most
  ``REQUEST_TTL_S`` old) and the activity in front must still be the one it was made for; the images must be JPEGs of the
  announced size within the bounds. They are written as files (0600 in 0700 directories) under
  ``<data dir>/screenshots/<day>/`` and listed in ``kiply_screenshots`` with the activity's app, label and context.

What is kept is bounded twice: ``screenshots.retention_days`` (daily maintenance) and ``screenshots.max_total_mb`` (after
every new screenshot, the oldest go first). A scrub deletes every screenshot whose activity contains the text or that was
taken while a window whose title contains it was in front, a purge every screenshot before its day. Screenshots never leave the machine: they are not in the export, the MCP routes or
anything pushed to OpenProject.
"""

from __future__ import annotations

import base64
import binascii
import bisect
import os
import re
import secrets
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Any

from . import config
from .timeutil import local_day

SETTLE_S = 30.0          # an activity is in front this long before its first screenshot
MIN_GAP_S = 120.0        # two screenshots are never closer than this, whatever the activities
MAX_IDLE_MS = 60_000     # the keyboard or the mouse was used within the last minute
REQUEST_TTL_S = 30.0     # an upload answers a request issued at most this long ago
MAX_WIDTH = 1280
THUMB_WIDTH = 320
QUALITY = 70
THUMB_QUALITY = 60
MAX_FULL_BYTES = 2 * 1024 * 1024
MAX_THUMB_BYTES = 160 * 1024
MAX_HEIGHT = 8192
# base64 of both images plus the JSON around them
MAX_UPLOAD_BODY = (MAX_FULL_BYTES + MAX_THUMB_BYTES) * 4 // 3 + 16 * 1024

MIN_INTERVAL_MIN = 1.0
MIN_RETENTION_DAYS = 1.0
MIN_TOTAL_MB = 20.0

_ID_RE = re.compile(r"^[0-9a-f]{24}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LIST_LIMIT = 2000


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS kiply_screenshots ("
                 " id TEXT PRIMARY KEY, day TEXT NOT NULL, ts REAL NOT NULL, app TEXT NOT NULL, label TEXT NOT NULL,"
                 " ctx_key TEXT NOT NULL, window_id TEXT, width INTEGER NOT NULL, height INTEGER NOT NULL,"
                 " bytes INTEGER NOT NULL, thumb_bytes INTEGER NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_kiply_screenshots_day ON kiply_screenshots (day, ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_kiply_screenshots_ctx ON kiply_screenshots (ctx_key, ts)")


# --------------------------------------------------------------------------- settings


def settings(cfg: dict) -> dict[str, Any]:
    """The ``screenshots.*`` settings with the floors applied (a hand-edited 0 must not mean "every second")."""
    def num(key: str, default: float, floor: float) -> float:
        v = config.get(cfg, "screenshots." + key, default)
        return max(float(v), floor) if isinstance(v, (int, float)) and not isinstance(v, bool) else default

    def strs(key: str) -> list[str]:
        v = config.get(cfg, "screenshots." + key, [])
        return [s.strip().lower() for s in v if isinstance(s, str) and s.strip()] if isinstance(v, list) else []

    return {"enabled": config.get(cfg, "screenshots.enabled", False) is True,
            "interval_s": num("interval_min", 15, MIN_INTERVAL_MIN) * 60,
            "retention_days": num("retention_days", 30, MIN_RETENTION_DAYS),
            "max_total_bytes": int(num("max_total_mb", 1000, MIN_TOTAL_MB) * 1024 * 1024),
            "exclude_apps": strs("exclude_apps"), "exclude_domains": strs("exclude_domains"),
            "in_meetings": config.get(cfg, "screenshots.in_meetings", False) is True}


def _excluded(target: dict, s: dict) -> bool:
    names = [str(target.get(k) or "").lower() for k in ("app", "wm_class", "app_id")]
    if any(pat == names[0] or any(pat in n for n in names[1:] if n) for pat in s["exclude_apps"]):
        return True
    domain = str(target.get("domain") or "").lower().rstrip(".")
    return bool(domain) and any(domain == d or domain.endswith("." + d) for d in s["exclude_domains"])


# --------------------------------------------------------------------------- JPEG checks


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) of a baseline or progressive JPEG, or None when ``data`` is not one (start and end markers, a frame
    header before the image data). Only the markers are read: nothing is decoded."""
    if len(data) < 4 or data[:3] != b"\xff\xd8\xff" or data[-2:] != b"\xff\xd9":
        return None
    i = 2
    n = len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if length < 2 or i + 2 + length > n:
            return None
        if marker in (0xC0, 0xC1, 0xC2):  # SOF0 baseline, SOF1 extended, SOF2 progressive
            if length < 7:
                return None
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            return (width, height) if width > 0 and height > 0 else None
        if marker == 0xDA:  # start of scan before any frame header
            return None
        i += 2 + length
    return None


def _decode(value: Any, limit: int) -> bytes | None:
    if not isinstance(value, str) or not value or len(value) > limit * 4 // 3 + 4:
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw if len(raw) <= limit else None


class Rejected(Exception):
    """An upload that is malformed or answers no open request (``code``: the API error code)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- storage


class Store:
    """The files and the ``kiply_screenshots`` rows. ``root`` is ``<data dir>/screenshots`` (next to the database)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _dir(self, day: str) -> Path:
        if not _DAY_RE.match(day):
            raise ValueError("bad day")
        return self.root / day

    def paths(self, day: str, sid: str) -> tuple[Path, Path]:
        if not _ID_RE.match(sid):
            raise ValueError("bad id")
        d = self._dir(day)
        return d / f"{sid}.jpg", d / f"{sid}.thumb.jpg"

    def write(self, day: str, sid: str, full: bytes, thumb: bytes) -> None:
        for p in (self.root, self._dir(day)):
            p.mkdir(mode=0o700, exist_ok=True)
            os.chmod(p, 0o700)
        for path, data in zip(self.paths(day, sid), (full, thumb)):
            tmp = path.with_name(path.name + ".part")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            os.replace(tmp, path)

    def read(self, day: str, sid: str, thumb: bool) -> bytes | None:
        full_path, thumb_path = self.paths(day, sid)
        try:
            return (thumb_path if thumb else full_path).read_bytes()
        except OSError:
            return None

    def remove(self, day: str, sid: str) -> None:
        for p in self.paths(day, sid):
            p.unlink(missing_ok=True)
        try:
            self._dir(day).rmdir()  # only when it is empty
        except OSError:
            pass

    def remove_all(self) -> None:
        if self.root.is_dir():
            shutil.rmtree(self.root, ignore_errors=True)


def _delete(conn: sqlite3.Connection, store: Store, where: str, params: tuple | list) -> int:
    ensure_schema(conn)
    rows = conn.execute("SELECT id, day FROM kiply_screenshots WHERE " + where, params).fetchall()
    for sid, day in rows:
        conn.execute("DELETE FROM kiply_screenshots WHERE id = ?", (sid,))
        store.remove(day, sid)
    return len(rows)


def delete_before(conn: sqlite3.Connection, store: Store, day: str) -> int:
    """Every screenshot of a day before ``day`` (exclusive)."""
    if not _DAY_RE.match(day):
        raise ValueError("before must be a YYYY-MM-DD date")
    return _delete(conn, store, "day < ?", (day,))


def delete_all(conn: sqlite3.Connection, store: Store) -> int:
    n = _delete(conn, store, "1 = 1", ())
    store.remove_all()  # strays too (a file whose row was lost)
    return n


def enforce_limits(conn: sqlite3.Connection, store: Store, cfg: dict, now: float) -> int:
    """Retention days, then the size cap (oldest first). Returns the number deleted."""
    s = settings(cfg)
    # ``retention_days`` days are kept, today included: with 1 only today's screenshots stay
    n = delete_before(conn, store, local_day(now - (s["retention_days"] - 1) * 86400))
    return n + enforce_cap(conn, store, s["max_total_bytes"])


def enforce_cap(conn: sqlite3.Connection, store: Store, max_bytes: int) -> int:
    ensure_schema(conn)
    total = conn.execute("SELECT COALESCE(SUM(bytes + thumb_bytes), 0) FROM kiply_screenshots").fetchone()[0]
    deleted = 0
    while total > max_bytes:
        rows = conn.execute("SELECT id, day, bytes + thumb_bytes FROM kiply_screenshots ORDER BY ts LIMIT 50").fetchall()
        if not rows:
            break
        for sid, day, size in rows:
            if total <= max_bytes:
                break
            conn.execute("DELETE FROM kiply_screenshots WHERE id = ?", (sid,))
            store.remove(day, sid)
            total -= size
            deleted += 1
    return deleted


def _taken_during(shots: list[tuple[str, str, float, str | None]],
                  spans: list[tuple[float, float, str | None]]) -> set[str]:
    """Ids of the screenshots taken during one of ``spans`` (``(start, end, window id)``) of the same window. The end of
    a row that is still open is written with the next sample, which can come after the upload: up to ``REQUEST_TTL_S``
    later is still the same stretch."""
    if not spans:
        return set()
    spans = sorted(spans)
    starts = [a for a, _, _ in spans]
    longest = max(b - a for a, b, _ in spans)
    out = set()
    for sid, _day, ts, wid in shots:
        i = bisect.bisect_right(starts, ts) - 1
        while i >= 0 and spans[i][0] >= ts - longest - REQUEST_TTL_S:
            a, b, w = spans[i]
            if a <= ts <= b + REQUEST_TTL_S and (w is None or wid is None or str(w) == str(wid)):
                out.add(sid)
                break
            i -= 1
    return out


def scrub(conn: sqlite3.Connection, store: Store, like_patterns: list[str], dry_run: bool = False,
          spans: list[tuple[float, float, str | None]] = ()) -> int:
    """Screenshots that very likely show the scrubbed text: deleted, not rewritten. Those whose activity (label or
    context) contains it, and those taken while a window whose title contains it was in front (``spans``: the matching
    foreground time, ``retention.matching_spans`` read before the scrub rewrote it). ``like_patterns`` are retention's
    escaped LIKE patterns."""
    ensure_schema(conn)
    where = "(" + " OR ".join("COALESCE(" + c + ", '') LIKE ? ESCAPE '\\'" for c in ("label", "ctx_key")
                              for _ in like_patterns) + ")"
    params = [p for _ in ("label", "ctx_key") for p in like_patterns]
    shots = conn.execute("SELECT id, day, ts, window_id FROM kiply_screenshots").fetchall()
    ids = {r[0] for r in conn.execute("SELECT id FROM kiply_screenshots WHERE " + where, params)}
    ids |= _taken_during(shots, list(spans))
    if not dry_run:
        for sid, day, _ts, _wid in shots:
            if sid in ids:
                conn.execute("DELETE FROM kiply_screenshots WHERE id = ?", (sid,))
                store.remove(day, sid)
    return len(ids)


def usage(conn: sqlite3.Connection) -> dict[str, Any]:
    ensure_schema(conn)
    n, size, oldest = conn.execute("SELECT COUNT(*), COALESCE(SUM(bytes + thumb_bytes), 0), MIN(day) "
                                   "FROM kiply_screenshots").fetchone()
    return {"count": n, "bytes": size, "oldest_day": oldest}


def list_day(conn: sqlite3.Connection, day: str) -> list[dict]:
    if not _DAY_RE.match(day):
        raise ValueError("day must be YYYY-MM-DD")
    ensure_schema(conn)
    rows = conn.execute("SELECT id, ts, app, label, ctx_key, width, height FROM kiply_screenshots WHERE day = ? "
                        "ORDER BY ts LIMIT ?", (day, _LIST_LIMIT)).fetchall()
    return [{"id": r[0], "ts": r[1], "app": r[2], "label": r[3], "ctx_key": r[4], "width": r[5], "height": r[6]}
            for r in rows]


def image(conn: sqlite3.Connection, store: Store, sid: str, thumb: bool) -> bytes | None:
    if not _ID_RE.match(sid):
        return None
    ensure_schema(conn)
    row = conn.execute("SELECT day FROM kiply_screenshots WHERE id = ?", (sid,)).fetchone()
    return None if row is None else store.read(row[0], sid, thumb)


# --------------------------------------------------------------------------- when


class Shooter:
    """When to ask for a screenshot and whether an upload answers the request. One per daemon (thread-safe)."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._pending: dict | None = None
        self._last_any = float("-inf")
        self._last_ctx: dict[str, float] | None = None  # ctx_key -> ts of its newest screenshot

    def _seed(self, conn: sqlite3.Connection, now: float) -> dict[str, float]:
        if self._last_ctx is None:
            ensure_schema(conn)
            rows = conn.execute("SELECT ctx_key, MAX(ts) FROM kiply_screenshots WHERE ts > ? GROUP BY ctx_key",
                                (now - 86400,)).fetchall()
            self._last_ctx = {k: float(t) for k, t in rows}
            newest = max(self._last_ctx.values(), default=None)
            if newest is not None:
                self._last_any = max(self._last_any, newest)
        return self._last_ctx

    def forget(self) -> None:
        """Screenshots were deleted: re-read what is left next time."""
        with self._lock:
            self._last_ctx = None

    def want(self, target: dict | None, cfg: dict, now: float, conn_factory: Any) -> dict | None:
        """The request to put in the answer to a window sample, or None. ``target``: ``Sessionizer.capture_target()``."""
        s = settings(cfg)
        if not s["enabled"] or target is None:
            return None
        idle = target.get("idle_ms")
        if idle is None or idle > MAX_IDLE_MS or (target.get("meeting") and not s["in_meetings"]) or _excluded(target, s):
            return None
        if now - float(target["since"]) < SETTLE_S:
            return None
        with self._lock:
            p = self._pending
            if p is not None and now - p["ts"] < REQUEST_TTL_S:
                return None  # one at a time
            if self._last_ctx is None:
                conn = conn_factory()
                try:
                    self._seed(conn, now)
                finally:
                    conn.close()
            assert self._last_ctx is not None
            if now - self._last_any < MIN_GAP_S:
                return None
            last = self._last_ctx.get(target["ctx_key"])
            if last is not None and now - last < s["interval_s"]:
                return None
            sid = secrets.token_hex(12)
            self._pending = {"id": sid, "ts": now, "window_id": str(target["window_id"]), "ctx_key": target["ctx_key"],
                             "app": target["app"], "label": target["label"]}
            self._last_any = now  # also when nothing comes back: an extension that cannot take it is not asked every 5 s
        return {"id": sid, "window_id": str(target["window_id"]), "max_width": MAX_WIDTH, "quality": QUALITY,
                "thumb_width": THUMB_WIDTH, "thumb_quality": THUMB_QUALITY}

    def accept(self, body: dict, target: dict | None, cfg: dict, now: float, conn: sqlite3.Connection) -> dict:
        """Check and store an upload. Raises :class:`Rejected` for one that is malformed or answers no open request;
        returns ``{"stored": False, "reason"}`` when the activity in front changed since the request (nothing kept)."""
        s = settings(cfg)
        if not s["enabled"]:
            raise Rejected("screenshots_off", "screenshots are turned off")
        sid = body.get("id")
        with self._lock:
            p = self._pending
            if not isinstance(sid, str) or p is None or sid != p["id"]:
                raise Rejected("no_request", "this screenshot answers no open request")
            self._pending = None  # single use, whatever happens next
        if now - p["ts"] > REQUEST_TTL_S:
            raise Rejected("no_request", "the request expired")
        if str(body.get("window_id")) != p["window_id"]:
            raise Rejected("bad_payload", "window_id is not the one requested")
        full = _decode(body.get("full"), MAX_FULL_BYTES)
        thumb = _decode(body.get("thumb"), MAX_THUMB_BYTES)
        if full is None or thumb is None:
            raise Rejected("bad_payload", "full and thumb must be base64 JPEG images within the size bounds")
        fsize, tsize = jpeg_size(full), jpeg_size(thumb)
        if fsize is None or tsize is None:
            raise Rejected("bad_payload", "full and thumb must be JPEG images")
        if fsize[0] > MAX_WIDTH or fsize[1] > MAX_HEIGHT or tsize[0] > THUMB_WIDTH or tsize[1] > MAX_HEIGHT:
            raise Rejected("bad_payload", "an image is larger than requested")
        if (target is None or str(target["window_id"]) != p["window_id"] or target["ctx_key"] != p["ctx_key"]
                or _excluded(target, s)):
            return {"stored": False, "reason": "changed"}
        day = local_day(now)
        ensure_schema(conn)
        self.store.write(day, p["id"], full, thumb)
        try:
            conn.execute("INSERT INTO kiply_screenshots (id, day, ts, app, label, ctx_key, window_id, width, height, bytes,"
                         " thumb_bytes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (p["id"], day, now, str(p["app"])[:64], str(p["label"])[:300], str(p["ctx_key"])[:500],
                          p["window_id"], fsize[0], fsize[1], len(full), len(thumb)))
        except BaseException:
            self.store.remove(day, p["id"])
            raise
        with self._lock:
            if self._last_ctx is not None:
                self._last_ctx[p["ctx_key"]] = now
        enforce_cap(conn, self.store, s["max_total_bytes"])
        return {"stored": True, "id": p["id"]}
