"""The long-lived part of the daemon: ``Tracker`` owns the sessionizer, the signal poller and the helper threads, and
builds the aggregated ``GET /api/status`` document (docs/SPEC.md sections 4.5 and 7.1).

Design notes:

* **One owner.** HTTP handlers never create sessionizers, pollers or OpenProject clients themselves; they ask the
  tracker. The tracker is also the only place that turns the stored secret into an ``OpenProjectClient`` (the factory
  in ``openproject.make_client``), and it keeps no copy of the key: only a fingerprint to notice when the key, the
  URL or the scope changed.
* **Supervised helpers.** The tick, retention, calendar, git, reconcile and digest threads are small loops that catch their own
  exceptions per iteration. A supervisor thread still checks every few seconds that each one is alive and restarts a
  dead one (logged, counted, shown as a status warning): a bug in a helper must never take the daemon down or leave it
  silently half-working.
* **Nothing blocks the request path.** Network work that is not requested by the user (reconciling pending pushes,
  learning the project identifiers, refreshing calendars, scanning git) happens in worker threads with their own
  database connections.
* **Privacy.** Logs carry only counts and exception class names, never titles, URLs, tokens or keys.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__, calendar_ics, config, db, digest, enrich, gitevidence, meetings, openproject, pushplan, resolver, retention
from . import screenshots
from . import signals as signals_mod
from . import timeutil
from .enrich import vscode as enrich_vscode
from .sessionizer import Sessionizer, StorageUnavailable, reclassify_unrecognised

log = logging.getLogger("kiply.app")

TICK_INTERVAL_S = 1.5
SUPERVISE_INTERVAL_S = 5.0
MAINTENANCE_CHECK_S = 600.0
PURGE_EVERY_S = 23 * 3600.0
VACUUM_EVERY_S = 30 * 86400.0
CALENDAR_CHECK_S = 900.0
GIT_SCAN_EVERY_S = 120.0
DIGEST_CHECK_S = 60.0  # the daily digest is looked at once a minute (notifications.daily_digest)
MAINTENANCE_FIRST_DELAY_S = 120.0  # the helpers wait a little after start so the first requests are not slowed down
CALENDAR_FIRST_DELAY_S = 20.0
GIT_FIRST_DELAY_S = 5.0
GIT_COUNT_TTL_S = 300.0
VSCODE_SETUP_TTL_S = 10.0  # the status card is polled every few seconds: settings.json is not re-parsed each time
ASSIGNMENT_TTL_S = 2.0
MAX_WARNING_LEN = 300
# The ``window.title`` variables that put the workspace in a VS Code title, so that the classifier can name the project: the
# root name (the default template has it, and it is the folder of a single-folder window) and the folder name or path (the
# recommended template). A title without any of them (``${activeEditorShort}`` alone) leaves the time lumped as ``(none)``.
WORKSPACE_TITLE_VARIABLES = ("${rootName}", "${folderName}", "${folderPath}")
# Reconciling ``pending`` ledger rows (a crash between the claim and the answer): the start-up attempt is repeated while
# OpenProject is unreachable, with back-off, until every row older than the grace period is settled.
RECONCILE_FIRST_DELAY_S = 30.0
RECONCILE_MIN_S = 30.0
RECONCILE_MAX_S = 900.0
RECONCILE_IDLE_S = 600.0
RECONCILE_GRACE_S = 120.0  # a row younger than this may belong to a push that is being sent right now
# The daily purge must not trust a wall clock that has just jumped (OPE-04).
CLOCK_STEP_S = 300.0       # wall time and uptime may differ by this much between two checks (NTP slews are far smaller)
PURGE_HOLD_S = 24 * 3600.0  # no automatic purge for this long after a step was seen
INGEST_RETRY_AFTER_S = 2


class OpNotConfigured(Exception):
    """No usable OpenProject client: no key, or the base URL is not a trusted host."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _boot_time() -> float:
    """Seconds since boot, suspend included: the wall clock keeps running through a suspend too, so the two only disagree
    when someone (or NTP) steps the wall clock."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic()


class IngestUnavailable(Exception):
    """A window or browser sample could not be stored because of a resource failure (out of descriptors, locked or full
    database): a collector must be told to retry, not that the sample was accepted."""


class _TrackerSessionizer(Sessionizer):
    """The sessionizer with the one hook the daemon needs: a transient storage failure of a collector sample (out of
    descriptors, a busy or full database) surfaces as :class:`IngestUnavailable`, so the collector is told to retry. A
    poisoned sample is still swallowed and counted: it can never become a retry loop."""

    def _ingest(self, kind: str, s: dict) -> None:
        if kind not in ("w", "b"):
            return super()._ingest(kind, s)  # the signal poller must never see an exception
        previous, self._strict = self._strict, True  # called under the sessionizer lock: no other sample interleaves
        try:
            super()._ingest(kind, s)  # logs by class, counts the error and resynchronises before it re-raises
        except StorageUnavailable:
            raise IngestUnavailable("busy") from None  # the library already counted it (storage_busy) and rolled back
        except (OSError, sqlite3.OperationalError) as exc:  # no descriptors, disk full or failing: it may work later
            raise IngestUnavailable(type(exc).__name__) from None
        except Exception:  # noqa: BLE001 - a sample that can never be stored (constraint, bad value): acknowledged, counted, never retried
            pass
        finally:
            self._strict = previous



def _op_setup_missing(cfg: dict, key_set: bool) -> list[tuple[str, str]]:
    """The OpenProject setup steps still to do, in the order they can be done: ``(detail, action)``."""
    out: list[tuple[str, str]] = []
    base = str(config.get(cfg, "openproject.base_url") or "").strip()
    if not base:
        if not config.get(cfg, "openproject.trusted_hosts"):
            out.append(("OpenProject host not trusted yet", "In a terminal: kiply config trust-host <host>"))
        out.append(("OpenProject URL not set", "Settings → OpenProject → OpenProject URL"))
    if not key_set:
        out.append(("API key missing", "Settings → OpenProject → API key"))
    if not config.get(cfg, "openproject.allowed_project_ids"):
        out.append(("Allowed projects not set", "Settings → OpenProject → Allowed projects"))
    return out


def _clean(text: Any, limit: int = MAX_WARNING_LEN) -> str:
    line = "".join(ch if ch.isprintable() else " " for ch in str(text))
    return line if len(line) <= limit else line[: limit - 1] + "…"


class Tracker:
    """Owns everything with a lifetime longer than one HTTP request."""

    def __init__(self, *, host: str = "127.0.0.1", db_path: str | os.PathLike | None = None,
                 clock: Callable[[], float] = time.time, background: bool = True,
                 op_factory: Callable[[dict], Any] | None = None,
                 poller_factory: Callable[..., Any] | None = None,
                 sessionizer_kwargs: dict | None = None,
                 tick_interval: float = TICK_INTERVAL_S, supervise_interval: float = SUPERVISE_INTERVAL_S,
                 enrich_module: Any = None) -> None:
        self.host = host
        self.port: int | None = None
        self.clock = clock
        self.background = background
        self.db_path = str(db_path) if db_path else str(config.db_path())
        self.enrich = enrich_module or enrich
        self.sessionizer: Sessionizer | None = None
        self.started_at = clock()
        self.warnings: list[str] = []
        self.thread_restarts: dict[str, int] = {}
        self._op_factory = op_factory or openproject.make_client
        self._poller_factory = poller_factory or signals_mod.SignalPoller
        self._sessionizer_kwargs = dict(sessionizer_kwargs or {})
        self._tick_interval = tick_interval
        self._supervise_interval = supervise_interval
        self._stop = threading.Event()
        self._stopping = False
        self._lock = threading.RLock()
        self._workers: dict[str, dict] = {}
        self._poller: Any = None
        self._op: Any = None
        self._op_fp: tuple | None = None
        self._op_user: dict | None = None
        self._op_problem: str | None = None  # "auth" after the key was refused in this process
        self._startup: threading.Thread | None = None
        self._git_wake = threading.Event()
        self._git_requests: list[tuple[str, str]] = []
        self._git_count: tuple[float, int] | None = None
        self._vscode_row_cache: tuple[float, dict] | None = None
        self._assignment_cache: tuple[float, str, Any] | None = None
        self._cal_cache: dict[str, tuple[float, list]] = {}
        self.maintenance_clock = clock
        self._boot_clock: Callable[[], float] = _boot_time
        self._clock_seen: tuple[float, float] | None = None  # (wall, uptime) at the previous maintenance check
        self._purge_hold_until = float("-inf")  # uptime until which no automatic purge runs (a clock step was seen)
        # screenshots live next to the database (<data dir>/screenshots), so a test database brings its own directory
        self.shooter = screenshots.Shooter(screenshots.Store(Path(self.db_path).parent / "screenshots"))

    # ------------------------------------------------------------------ lifecycle
    def start(self, port: int) -> None:
        """Prepare directories, tokens and the sessionizer, then (unless ``background=False``) start the helpers."""
        self.port = int(port)
        config.ensure_dirs()
        self.warnings.extend(self._repair_dir_modes())
        self.warnings.extend(config.audit_permissions())
        config.init_tokens()
        self._reclassify_history()
        self._merge_split_meetings()
        kwargs = dict(self._sessionizer_kwargs)
        kwargs.setdefault("calendar", self._calendar_events)
        self.sessionizer = _TrackerSessionizer(self.db_path, cfg_loader=config.load_cached, clock=self.clock,
                                               enrich=self.enrich, **kwargs)
        config.write_extension_file(self.port)  # fatal when it fails: the GNOME collector cannot authenticate without it
        self.warnings.extend(w for w in config.audit_permissions() if w not in self.warnings)
        if self.background:
            self.start_workers()

    def _reclassify_history(self) -> None:
        """Before the sessionizer opens: rows of an app recorded as unrecognised that the classifier knows now move to that
        app (``sessionizer.reclassify_unrecognised``). Never fatal: the history simply stays as it was."""
        try:
            conn = self.connect()
            try:
                n = reclassify_unrecognised(conn, config.load_cached(), self.enrich)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("reclassifying the history failed: %s", type(exc).__name__)
            return
        if n:
            log.info("reclassified %d stored row(s) of apps that are recognised now", n)
            resolver.invalidate_caches()

    def _merge_split_meetings(self) -> None:
        """Before the sessionizer opens: a call that an earlier version stored as several consecutive rows becomes one
        (``meetings.merge_split_meetings``). Idempotent and cheap when there is nothing to do; never fatal."""
        try:
            conn = self.connect()
            try:
                n = meetings.merge_split_meetings(conn, config.load_cached())
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("merging split meetings failed: %s", type(exc).__name__)
            return
        if n:
            log.info("merged %d meeting row(s) that split one call", n)
            resolver.invalidate_caches()

    @staticmethod
    def _repair_dir_modes() -> list[str]:
        """The config and data directories are private (0700). ``config.ensure_dirs`` only fixes directories it creates:
        one made earlier by a tool running with a looser umask is repaired here and reported."""
        fixed: list[str] = []
        for label, path in (("the config directory", config.config_dir()), ("the data directory", config.data_dir())):
            try:
                st = path.stat()
                if st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) & 0o077:
                    os.chmod(path, 0o700)
                    fixed.append(f"repaired permissions of {label}")
            except OSError:
                fixed.append(f"cannot check permissions of {label}")
        return fixed

    def start_workers(self) -> None:
        """Start the poller and the helper threads (idempotent per name)."""
        assert self.sessionizer is not None
        self._start_poller()
        self._register("tick", self._tick_loop)
        self._register("maintenance", self._maintenance_loop)
        self._register("calendar", self._calendar_loop)
        self._register("git", self._git_loop)
        self._register("reconcile", self._reconcile_loop)
        self._register("digest", self._digest_loop)
        self._register("supervisor", self._supervisor_loop)
        self._startup = threading.Thread(target=self._startup_job, name="kiply-startup", daemon=True)
        self._startup.start()

    def stop(self) -> None:
        """Graceful shutdown: stop the helpers, flush and close the sessionizer. Safe to call twice."""
        with self._lock:
            if self._stopping:
                return
            self._stopping = True
        self._stop.set()
        self._git_wake.set()
        poller = self._poller
        if poller is not None:
            try:
                poller.stop(2.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("stopping the signal poller failed: %s", type(exc).__name__)
        for name, w in list(self._workers.items()):
            t = w.get("thread")
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(2.0)
        startup = self._startup
        if startup is not None and startup.is_alive() and startup is not threading.current_thread():
            startup.join(3.0)
        if self.sessionizer is not None:
            try:
                self.sessionizer.flush()
            except Exception as exc:  # noqa: BLE001
                log.warning("flush failed: %s", type(exc).__name__)
            self.sessionizer.close()

    def reload(self) -> None:
        """SIGHUP: re-read both tokens from disk, rewrite extension.json (the Chrome extension follows it through its
        pairing.json link) and drop the OpenProject client (the key or URL may have been replaced by the CLI)."""
        ok = False
        try:
            config.reload_tokens()
            if self.port is not None:
                config.write_extension_file(self.port)
            ok = True
        except Exception as exc:  # noqa: BLE001 - a failed reload must not kill the daemon
            log.warning("reload failed: %s", type(exc).__name__)
        self.drop_op_client()  # whatever happened above: a replaced key or URL must be picked up
        if ok:
            log.info("tokens reloaded")

    # ------------------------------------------------------------------ threads
    def _register(self, name: str, fn: Callable[[], None]) -> None:
        with self._lock:
            w = self._workers.get(name)
            if w is not None and w["thread"].is_alive():
                return
            self._spawn(name, fn)

    def _spawn(self, name: str, fn: Callable[[], None]) -> None:
        t = threading.Thread(target=self._guard, args=(name, fn), name=f"kiply-{name}", daemon=True)
        self._workers[name] = {"fn": fn, "thread": t}
        t.start()

    def _guard(self, name: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - logged, then the supervisor restarts the loop
            log.error("helper thread %s stopped: %s", name, type(exc).__name__)

    def _start_poller(self) -> None:
        assert self.sessionizer is not None
        poller = self._poller_factory(self.sessionizer.on_signals, config.load_cached)
        self._poller = poller
        poller.start()

    def supervise_once(self) -> list[str]:
        """Restart every helper that died (and the signal poller). Returns the names restarted."""
        restarted: list[str] = []
        if self._stopping:
            return restarted
        with self._lock:
            for name, w in list(self._workers.items()):
                if not w["thread"].is_alive():
                    self.thread_restarts[name] = self.thread_restarts.get(name, 0) + 1
                    log.warning("helper thread %s was dead; restarting it (%d)", name, self.thread_restarts[name])
                    self._spawn(name, w["fn"])
                    restarted.append(name)
            poller = self._poller
            if poller is not None and not poller.is_alive():
                self.thread_restarts["signals"] = self.thread_restarts.get("signals", 0) + 1
                log.warning("the signal poller was dead; restarting it (%d)", self.thread_restarts["signals"])
                try:
                    self._start_poller()
                    restarted.append("signals")
                except Exception as exc:  # noqa: BLE001
                    log.error("restarting the signal poller failed: %s", type(exc).__name__)
        return restarted

    def _supervisor_loop(self) -> None:
        while not self._stop.wait(self._supervise_interval):
            try:
                self.supervise_once()
            except Exception as exc:  # noqa: BLE001
                log.warning("supervisor iteration failed: %s", type(exc).__name__)

    def _tick_loop(self) -> None:
        assert self.sessionizer is not None
        while not self._stop.wait(self._tick_interval):
            self.sessionizer.tick()  # never raises

    # ------------------------------------------------------------------ database
    def connect(self, *, durable: bool = False) -> sqlite3.Connection:
        """A connection for the calling thread (the caller closes it). ``durable`` for the ones that write the push ledger
        (see ``db.make_durable``)."""
        return db.connect(self.db_path, durable=durable)

    # ------------------------------------------------------------------ pause
    def pause(self, until_ts: float | None) -> float | None:
        assert self.sessionizer is not None
        self.sessionizer.pause(until_ts)
        return self.sessionizer.paused_until()

    def paused_until(self) -> float | None:
        """When recording starts again (the end of a pause or the next start of the tracking schedule), None while it runs."""
        return None if self.sessionizer is None else self.sessionizer.paused_until()

    def pause_reason(self) -> str | None:
        """``"manual"``, ``"schedule"`` (outside ``tracking.schedule``) or None (``Sessionizer.pause_reason``)."""
        return None if self.sessionizer is None else self.sessionizer.pause_reason()

    # ------------------------------------------------------------------ OpenProject client
    def op_state(self) -> tuple[bool, str | None]:
        """``(configured, key source)`` without building a client or touching the network."""
        key, source = config.get_api_key(config.load_cached())
        return bool(key), source

    def op_client(self) -> Any:
        """The shared client for the saved key and URL. Raises ``OpNotConfigured`` when there is no key or the base
        URL is not trusted. The client is rebuilt when the key, URL, scope or timeout change."""
        cfg = config.load_cached()
        key, _source = config.get_api_key(cfg)
        if not key:
            raise OpNotConfigured("OpenProject is not configured: add the URL and an API key in Settings")
        fp = (config.get(cfg, "openproject.base_url"), hashlib.sha256(key.encode()).hexdigest(),
              tuple(config.get(cfg, "openproject.allowed_project_ids", [])),
              config.get(cfg, "openproject.request_timeout_s", 20), tuple(config.get(cfg, "openproject.trusted_hosts", [])))
        with self._lock:
            if self._op is not None and self._op_fp == fp:
                return self._op
        try:
            client = self._op_factory(cfg)
        except config.ConfigError:
            raise OpNotConfigured("The OpenProject base URL is not a trusted host: check Settings") from None
        except openproject.OPAuthError as exc:
            if exc.code == "not_configured":
                raise OpNotConfigured("OpenProject is not configured: add the URL and an API key in Settings") from None
            raise OpNotConfigured("The saved OpenProject API key is not usable: check Settings") from None
        with self._lock:
            self._op, self._op_fp, self._op_user, self._op_problem = client, fp, None, None
        return client

    def op_client_or_none(self) -> Any:
        try:
            return self.op_client()
        except OpNotConfigured:
            return None

    def drop_op_client(self) -> None:
        with self._lock:
            self._op = self._op_fp = self._op_user = self._op_problem = None

    def note_op_ok(self, client: Any) -> None:
        """Remember who the key belongs to after a successful call (``/api/status`` never calls OpenProject)."""
        try:
            me = client.me()
        except Exception:  # noqa: BLE001 - only a display nicety
            return
        with self._lock:
            if client is self._op:
                self._op_user = {"id": me.get("id"), "name": me.get("name")}
                self._op_problem = None

    def note_op_failure(self, client: Any, exc: Exception) -> None:
        if isinstance(exc, openproject.OPAuthError):
            with self._lock:
                if client is self._op:
                    self._op_problem = "auth"

    # ------------------------------------------------------------------ calendar callback for the sessionizer
    def _calendar_events(self, start: float, end: float) -> list[dict]:
        """The busy, timed calendar events overlapping ``[start, end]`` as ``{uid, title, start, end}`` (the meeting tracker
        NAMES a meeting after the one it overlaps most and tells back-to-back meetings apart with them). Free, transparent
        ("Lunch", "Focus") and all-day events never name a call. Reads the stored feeds with a short-lived connection and caches
        each day's events for a minute because the tracker asks while a meeting runs."""
        try:
            cfg = config.load_cached()
            if not calendar_ics.sources(cfg):
                return []
            now = self.clock()
            out: list[dict] = []
            days = list(itertools.islice(timeutil.iter_days(timeutil.local_day(start), timeutil.local_day(max(start, end))), 3))
            for day in days:
                with self._lock:
                    hit = self._cal_cache.get(day)
                if hit is None or now - hit[0] > 60:
                    conn = db.connect(self.db_path, readonly=True)
                    try:
                        events = calendar_ics.calendar_events(cfg, day, day, conn)
                    finally:
                        conn.close()
                    with self._lock:
                        self._cal_cache = {d: v for d, v in self._cal_cache.items() if d in days}
                        self._cal_cache[day] = (now, events)
                else:
                    events = hit[1]
                for e in events:
                    if (e.get("all_day") or e.get("transparent") or str(e.get("busy") or "").upper() == "FREE"
                            or not (e["start"] <= end and e["end"] > start)):
                        continue
                    item = {"uid": e.get("uid"), "title": e["title"], "start": e["start"], "end": e["end"]}
                    if item not in out:
                        out.append(item)
            return out
        except Exception as exc:  # noqa: BLE001
            log.debug("calendar lookup failed: %s", type(exc).__name__)
            return []

    # ------------------------------------------------------------------ workers
    def _startup_job(self) -> None:
        """One-shot after start: when a key is configured, settle ``pending`` pushes left by a crash and learn the
        project identifiers (so key hints are exact). Failures are logged by class only."""
        try:
            cfg = config.load_cached()
            client = self.op_client_or_none()
            if client is None:
                return
            conn = self.connect(durable=True)
            try:
                try:
                    changed = pushplan.reconcile_pending(conn, cfg, client)
                    if changed:
                        log.info("reconciled %d pending push(es)", changed)
                    left = self._pending_rows(conn, older_than=None)
                    if left:
                        log.warning("reconcile: OpenProject could not be asked about %d pending push(es); the "
                                    "reconcile worker will try again", left)
                except Exception as exc:  # noqa: BLE001
                    log.warning("reconcile failed: %s", type(exc).__name__)
                    if isinstance(exc, openproject.OPAuthError):
                        self.note_op_failure(client, exc)
            finally:
                conn.close()
            try:
                self.enrich.set_known_project_identifiers(client.project_identifiers())
                self.note_op_ok(client)
            except Exception as exc:  # noqa: BLE001
                log.warning("learning project identifiers failed: %s", type(exc).__name__)
                if isinstance(exc, openproject.OPAuthError):
                    self.note_op_failure(client, exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("startup job failed: %s", type(exc).__name__)

    @staticmethod
    def _pending_rows(conn: sqlite3.Connection, older_than: float | None) -> int:
        """Ledger rows still ``pending`` (optionally only those created at or before ``older_than``)."""
        if older_than is None:
            return int(conn.execute("SELECT COUNT(*) FROM pushes WHERE status = 'pending'").fetchone()[0])
        return int(conn.execute("SELECT COUNT(*) FROM pushes WHERE status = 'pending' AND created_at <= ?",
                                (older_than,)).fetchone()[0])

    def reconcile_once(self) -> str:
        """One pass of the reconcile worker: settle ``pending`` ledger rows left behind by a crash (SPEC 8.9). Returns
        ``"idle"`` (nothing to do, no key, or the key was refused), ``"done"`` (every eligible row settled) or ``"retry"``
        (OpenProject could not be asked: try again later).

        * Only ``pending`` rows, and only those older than ``RECONCILE_GRACE_S``: a younger one may belong to a push
          that is being sent right now. ``unknown`` rows are never touched here: matching has no upper bound in time, so
          an unattended re-check could adopt a later, unrelated entry with the same values. The user rechecks those
          (``POST /api/pushes/<id>/recheck``).
        * Nothing is ever released and no POST is ever repeated: a row without a matching entry becomes ``unknown`` and the
          user decides.
        * After ``OPAuthError`` the key is known to be refused: no request is sent until the client is rebuilt (the
          settings changed or SIGHUP)."""
        if self._op_problem == "auth":
            return "idle"
        client = self.op_client_or_none()
        if client is None:
            return "idle"
        cfg = config.load_cached()
        cutoff = self.clock() - RECONCILE_GRACE_S
        conn = self.connect(durable=True)
        try:
            if not self._pending_rows(conn, cutoff):
                return "idle"
            pushplan.reconcile_pending(conn, cfg, client)
            if not self._pending_rows(conn, cutoff):
                return "done"
        finally:
            conn.close()
        # A lookup failed (reconcile_pending leaves the row untouched and does not raise): find out whether the key is the
        # reason, so that a refused key is not retried for ever.
        try:
            client.me()
        except openproject.OPAuthError as exc:
            self.note_op_failure(client, exc)
        except Exception:  # noqa: BLE001 - unreachable, timeout...: the back-off handles it
            pass
        return "retry"

    def _reconcile_loop(self) -> None:
        if self._stop.wait(RECONCILE_FIRST_DELAY_S):
            return
        delay = RECONCILE_MIN_S
        while True:
            try:
                outcome = self.reconcile_once()
            except Exception as exc:  # noqa: BLE001
                log.warning("reconcile failed: %s", type(exc).__name__)
                outcome = "retry"
            if outcome == "retry":
                wait, delay = delay, min(delay * 2, RECONCILE_MAX_S)
            else:
                wait, delay = RECONCILE_IDLE_S, RECONCILE_MIN_S
            if self._stop.wait(wait):
                return

    def _meta_get(self, conn: sqlite3.Connection, key: str) -> float | None:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        try:
            return float(row[0]) if row else None
        except (TypeError, ValueError):
            return None

    def _meta_set(self, conn: sqlite3.Connection, key: str, value: float) -> None:
        conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, repr(float(value))))

    def _clock_stepped(self) -> bool:
        """True when the wall clock and the system uptime (suspend included) disagree by more than ``CLOCK_STEP_S`` since
        the previous check: somebody (NTP after a bad start, a VM sync, a hand) stepped the clock. A step starts the
        ``PURGE_HOLD_S`` hold, which a later step (including the one that corrects the clock) prolongs."""
        wall, up = self.maintenance_clock(), self._boot_clock()
        seen, self._clock_seen = self._clock_seen, (wall, up)
        if seen is None:
            return False
        drift = (wall - seen[0]) - (up - seen[1])
        if abs(drift) <= CLOCK_STEP_S:
            return False
        self._purge_hold_until = up + PURGE_HOLD_S
        log.warning("the wall clock moved by %+.0f s against the uptime: no automatic purge for a day", drift)
        return True

    @staticmethod
    def _would_erase_the_newest_data(conn: sqlite3.Connection, cfg: dict, now: float) -> bool:
        """The retention cutoff would be later than everything tracked: with a wall clock a year ahead (a dead RTC battery,
        a bad NTP answer) the age based purge would delete the whole history, tracked time and pushed intervals included.
        The daemon always has recent data when its clock is right, so this never holds back a legitimate purge for long."""
        newest = conn.execute("SELECT MAX(m) FROM (SELECT MAX(end_ts) AS m FROM segments UNION ALL "
                              "SELECT MAX(end_ts) FROM meetings)").fetchone()[0]
        if newest is None:
            return False
        keep = float(config.get(cfg, "tracking.retention_days", 180))
        cutoff = timeutil.day_bounds(timeutil.local_day(now - keep * 86400))[0]
        return float(newest) < cutoff

    def maintenance_once(self, now: float | None = None) -> dict | None:
        """Daily purge by the retention setting; ``VACUUM`` once a month. Returns the purge result or None when not due.

        The wall clock is not trusted blindly (OPE-04): no purge runs for a day after a clock step is seen (the wall clock
        is compared with the uptime), none that would erase the newest tracked data, and a ``last_purge`` stored in the
        future (by an earlier bad clock) is ignored instead of blocking every purge until the clock catches up. A WAL
        truncation that a purge or a scrub could not finish is retried on every call."""
        now = self.maintenance_clock() if now is None else now
        conn = self.connect()
        try:
            cfg = config.load_cached()
            stepped = self._clock_stepped()
            try:
                if retention.retry_wal_truncate(conn):
                    log.info("the write-ahead log was truncated")
            except sqlite3.Error as exc:
                log.warning("write-ahead log truncation failed: %s", type(exc).__name__)
            last = self._meta_get(conn, "maintenance:last_purge")
            if last is not None and last > now + CLOCK_STEP_S:
                last = None  # stored by a clock that was ahead: it would postpone the purge for as long as the step lasted
            if last is not None and now - last < PURGE_EVERY_S:
                return None
            if stepped or self._boot_clock() < self._purge_hold_until:
                log.warning("purge held back: the wall clock disagreed with the uptime")
                return None
            if self._would_erase_the_newest_data(conn, cfg, now):
                log.warning("purge refused: the clock is far ahead of the newest tracked data")
                return None
            last_vac = self._meta_get(conn, "maintenance:last_vacuum")
            if last_vac is not None and last_vac > now + CLOCK_STEP_S:
                last_vac = None
            vacuum = last_vac is None or now - last_vac >= VACUUM_EVERY_S
            result = retention.purge(conn, cfg, now=now, vacuum=vacuum)
            try:
                result["screenshots"] = screenshots.enforce_limits(conn, self.shooter.store, cfg, now)
                self.shooter.forget()
            except (sqlite3.Error, OSError) as exc:
                log.warning("screenshot cleanup failed: %s", type(exc).__name__)
            self._meta_set(conn, "maintenance:last_purge", now)
            if vacuum and result.get("vacuumed"):
                self._meta_set(conn, "maintenance:last_vacuum", now)
            resolver.invalidate_caches()
            log.info("purge done: %d rows", result.get("total", 0))
            return result
        finally:
            conn.close()

    # ------------------------------------------------------------------ screenshots
    def screenshot_request(self, cfg: dict) -> dict | None:
        """What to ask the GNOME extension for in the answer to a window sample (``screenshots.Shooter.want``). Never
        fails the sample: a problem here only means no screenshot this time."""
        if self.sessionizer is None or not screenshots.settings(cfg)["enabled"]:
            return None
        try:
            return self.shooter.want(self.sessionizer.capture_target(), cfg, self.clock(), self.connect)
        except (sqlite3.Error, OSError) as exc:
            log.warning("screenshot request failed: %s", type(exc).__name__)
            return None

    def accept_screenshot(self, body: dict, cfg: dict) -> dict:
        """``POST /api/ingest/screenshot``: raises ``screenshots.Rejected`` for an upload that answers no open request."""
        target = self.sessionizer.capture_target() if self.sessionizer is not None else None
        conn = self.connect()
        try:
            return self.shooter.accept(body, target, cfg, self.clock(), conn)
        finally:
            conn.close()

    def run_scrub(self, match: str, *, mode: str = "text", dry_run: bool = False) -> dict:
        """``POST /api/maintenance/scrub``. A real scrub rewrites rows that the sessionizer may hold open in memory: it
        forgets them afterwards (``forget_open_rows``; a write that still names a rewritten row is refused by the row store
        anyway), and the in-memory calendar copy, which can carry the text, is dropped too."""
        cfg = config.load_cached()
        conn = self.connect()
        try:
            # when the text was in front: read before the scrub below rewrites that time as private
            spans = retention.matching_spans(conn, match) if mode == "text" else []
            result = retention.scrub(conn, cfg, match, mode=mode, dry_run=dry_run)
            if mode == "text":
                # a screenshot of an activity, or taken while a title, that contains the text very likely shows it:
                # deleted, not rewritten
                n = screenshots.scrub(conn, self.shooter.store, retention.like_patterns(match), dry_run=dry_run,
                                      spans=spans)
                result["counts"]["screenshots"] = n
                result["deleted"] += n
        finally:
            conn.close()
        if not dry_run and mode == "text":
            self.shooter.forget()
        if not dry_run:
            if self.sessionizer is not None:
                self.sessionizer.forget_open_rows()
            with self._lock:
                self._cal_cache = {}
            resolver.invalidate_caches()
        return result

    def _maintenance_loop(self) -> None:
        if self._stop.wait(MAINTENANCE_FIRST_DELAY_S):
            return
        while True:
            try:
                self.maintenance_once()
            except Exception as exc:  # noqa: BLE001
                log.warning("maintenance failed: %s", type(exc).__name__)
            if self._stop.wait(MAINTENANCE_CHECK_S):
                return

    def digest_once(self, now: float | None = None) -> str | None:
        """The daily digest (``kiply/digest.py``): once its time has come, decide once for the day. Returns ``"sent"``,
        ``"skipped"`` (nothing tracked, or a day the tracking schedule does not include), ``"locked"`` (the session is locked:
        nothing is decided, the next check tries again) or None (off, not due yet, or already decided today)."""
        now = self.clock() if now is None else now
        cfg = config.load_cached()
        day = digest.due(cfg, now)
        if day is None or self.sessionizer is None:
            return None
        conn = self.connect()
        try:
            if digest.last_day(conn) == day:
                return None
            outcome = "skipped"
            if digest.scheduled_day(cfg, day):
                summary = digest.summary(conn, cfg, day, enrich=self.enrich)
                if summary["tracked_s"] > 0:
                    title, body = digest.message(summary)
                    if not self.sessionizer.notify_user(title, body):
                        return "locked"
                    outcome = "sent"
            digest.mark(conn, day)
            log.info("daily digest %s", outcome)
            return outcome
        finally:
            conn.close()

    def _digest_loop(self) -> None:
        while not self._stop.wait(DIGEST_CHECK_S):
            try:
                self.digest_once()
            except Exception as exc:  # noqa: BLE001
                log.warning("daily digest failed: %s", type(exc).__name__)

    def calendar_once(self) -> list[dict]:
        cfg = config.load_cached()
        if not calendar_ics.sources(cfg):
            return []
        conn = self.connect()
        try:
            return calendar_ics.refresh_calendars(cfg, conn, now=self.clock())
        finally:
            conn.close()

    def _calendar_loop(self) -> None:
        if self._stop.wait(CALENDAR_FIRST_DELAY_S):
            return
        while True:
            try:
                self.calendar_once()
            except Exception as exc:  # noqa: BLE001
                log.warning("calendar refresh failed: %s", type(exc).__name__)
            if self._stop.wait(CALENDAR_CHECK_S):
                return

    def request_git_scan(self, day_from: str, day_to: str) -> None:
        """Ask the git worker to scan a range soon (non-blocking; the scan is cached per repository and day)."""
        with self._lock:
            if len(self._git_requests) < 50:
                self._git_requests.append((day_from, day_to))
        self._git_wake.set()

    def git_once(self) -> int:
        cfg = config.load_cached()
        if not config.get(cfg, "git.enabled", True):
            return 0
        with self._lock:
            requests, self._git_requests = self._git_requests, []
        today = timeutil.local_day(self.clock())
        ranges = [(timeutil.add_days(today, -1), today)] + requests
        conn = self.connect()
        total = 0
        try:
            for lo, hi in ranges:
                total += gitevidence.scan_commits(conn, cfg, lo, hi)
            gitevidence.check_branch_rules(conn, cfg, now=self.clock())  # "Link this branch" rules end with their branch
        finally:
            conn.close()
        return total

    def _git_loop(self) -> None:
        if self._stop.wait(GIT_FIRST_DELAY_S):
            return
        first = True
        while not self._stop.is_set():
            try:
                if first:
                    first = False
                    today = timeutil.local_day(self.clock())
                    self.request_git_scan(timeutil.add_days(today, -7), today)
                self.git_once()
            except Exception as exc:  # noqa: BLE001
                log.warning("git scan failed: %s", type(exc).__name__)
            self._git_wake.wait(GIT_SCAN_EVERY_S)
            self._git_wake.clear()

    # ------------------------------------------------------------------ status
    def _current_assignment(self, conn: sqlite3.Connection, cfg: dict, current: dict | None, now: float) -> dict | None:
        """The resolved assignment of what is on screen now: the last slice of today's exclusive timeline (so pushed >
        manual > rule precedence applies). None for idle/locked or when nothing is open."""
        if not current or not current.get("clause"):
            return None
        with self._lock:
            hit = self._assignment_cache
        if hit is not None and now - hit[0] < ASSIGNMENT_TTL_S and hit[1] == current.get("ctx_key"):
            return hit[2]
        try:
            slices = resolver.timeline_slices(conn, cfg, timeutil.local_day(now))
        except Exception as exc:  # noqa: BLE001
            log.warning("current assignment failed: %s", type(exc).__name__)
            return None
        value = None
        if slices:
            last = slices[-1]
            gap = float(config.get(cfg, "tracking.max_gap_s", 20))
            if last["kind"] == "active" and now - last["end"] <= max(gap, 60.0):
                value = last.get("assignment")
        with self._lock:
            self._assignment_cache = (now, current.get("ctx_key"), value)
        return value

    def _git_repo_count(self, cfg: dict) -> int:
        now = time.monotonic()
        with self._lock:
            hit = self._git_count
        if hit is not None and now - hit[0] < GIT_COUNT_TTL_S:
            return hit[1]
        try:
            roots = gitevidence.configured_roots(cfg)
            n = len(gitevidence.discover_repos(roots, int(config.get(cfg, "git.max_depth", 2) or 2))) if roots else 0
        except Exception as exc:  # noqa: BLE001
            log.warning("repository count failed: %s", type(exc).__name__)
            n = 0
        with self._lock:
            self._git_count = (now, n)
        return n

    def forget_vscode_setup(self) -> None:
        """Drop the cached VS Code row (and the facts it was built from): called after "Set up VS Code" wrote settings.json,
        so the card flips at once."""
        with self._lock:
            self._vscode_row_cache = None
        enrich_vscode.reset_caches()

    def vscode_setup(self) -> dict:
        """``GET /api/integrations/vscode``: the "Set up VS Code" preview plus ``names_workspace``, true when the user's
        ``window.title`` holds one of ``WORKSPACE_TITLE_VARIABLES`` (``has_window_title`` only says the key exists)."""
        plan = dict(self.enrich.vscode_setup_preview())
        title = enrich_vscode.settings_info().get("window_title") if plan.get("has_window_title") is True else None
        plan["names_workspace"] = isinstance(title, str) and any(v in title for v in WORKSPACE_TITLE_VARIABLES)
        return plan

    def _vscode_row(self) -> dict:
        """The ``vscode`` setup row (G2): ``ok`` once the VS Code ``window.title`` names the workspace folder, ``optional``
        before (the opt-in is never required, but without it a workspace window is recognised by its title alone and an
        untitled multi-root workspace is lumped).  Same detection as ``kiply doctor``: ``names_workspace`` of the "Set up
        VS Code" preview.  The action is offered only when the apply can be done: it never changes a ``window.title`` that
        is set, and it refuses a missing user directory and a settings.json it cannot read.  Nothing from settings.json is
        copied into the row."""
        now = time.monotonic()
        with self._lock:
            hit = self._vscode_row_cache
        if hit is not None and now - hit[0] < VSCODE_SETUP_TTL_S:
            return dict(hit[1])
        action = "Settings → Integrations → Set up VS Code"
        try:
            plan = self.vscode_setup()
            if plan.get("names_workspace") is True:
                row = {"id": "vscode", "state": "ok", "detail": "window.title is set", "action": None}
            elif plan.get("has_window_title") is True:
                row = {"id": "vscode", "state": "optional", "action": None,
                       "detail": "window.title does not name the workspace folder"}
            elif plan.get("can_apply") is True:
                row = {"id": "vscode", "state": "optional", "action": action,
                       "detail": "window.title is not set: VS Code projects are harder to recognise"}
            else:
                row = {"id": "vscode", "state": "optional", "action": None,
                       "detail": _clean(plan.get("reason") or "VS Code settings could not be read", 120)}
        except Exception as exc:  # noqa: BLE001 - a status card must not fail because of an editor's settings file
            log.warning("vscode setup check failed: %s", type(exc).__name__)
            row = {"id": "vscode", "state": "optional", "detail": "VS Code settings could not be checked",
                   "action": action}
        with self._lock:
            self._vscode_row_cache = (now, row)
        return dict(row)

    def _setup_rows(self, conn: sqlite3.Connection, cfg: dict, tracker: dict, op_configured: bool) -> list[dict]:
        rows: list[dict] = [{"id": "daemon", "state": "ok", "detail": "", "action": None}]
        if tracker["window_source"]["connected"]:
            rows.append({"id": "window_source", "state": "ok", "detail": "GNOME extension connected", "action": None})
        else:
            rows.append({"id": "window_source", "state": "todo", "detail": "GNOME extension not connected",
                         "action": "Log out and back in once, then check this card"})
        chrome_dir = config.get(cfg, "integrations.chrome_extension_dir")
        if tracker["browser_source"]["connected"]:
            n = len(tracker["browser_source"]["instances"])
            rows.append({"id": "browser_source", "state": "ok",
                         "detail": f"{n} browser profile{'s' if n != 1 else ''} connected", "action": None})
        else:
            where = str(chrome_dir) if chrome_dir else "the chrome-extension folder of the Kiply install"
            rows.append({"id": "browser_source", "state": "optional", "detail": "Chrome extension not connected",
                         "action": f"chrome://extensions → Developer mode → Load unpacked → {where}"})
        missing = _op_setup_missing(cfg, op_configured)
        if missing:
            detail, action = missing[0]
            if len(missing) > 1:
                detail += f" (and {len(missing) - 1} more step{'s' if len(missing) > 2 else ''})"
            rows.append({"id": "openproject", "state": "todo", "detail": detail, "action": action})
        elif self._op_problem == "auth":
            rows.append({"id": "openproject", "state": "error", "detail": "OpenProject rejected the API key",
                         "action": "Settings → OpenProject → create a new key and test it"})
        else:
            user = self._op_user
            rows.append({"id": "openproject", "state": "ok",
                         "detail": f"Connected as {_clean(user['name'], 80)}" if user and user.get("name")
                         else "API key saved", "action": None})
        if not config.get(cfg, "git.enabled", True):
            rows.append({"id": "git_roots", "state": "optional", "detail": "Git evidence is disabled", "action": None})
        else:
            n = self._git_repo_count(cfg)
            if n:
                rows.append({"id": "git_roots", "state": "ok", "detail": f"{n} repo{'s' if n != 1 else ''}"})
            else:
                rows.append({"id": "git_roots", "state": "optional", "detail": "No repositories found under git.roots",
                             "action": "Settings → Git roots"})
        feeds = calendar_ics.sources(cfg)
        if not feeds:
            rows.append({"id": "calendar", "state": "optional", "detail": ""})
        else:
            try:
                status = calendar_ics.calendar_status(cfg, conn)
            except Exception:  # noqa: BLE001
                status = []
            bad = [s for s in status if s.get("error")]
            if bad:
                rows.append({"id": "calendar", "state": "error",
                             "detail": f"{len(bad)} of {len(feeds)} calendar feed(s) failed to refresh",
                             "action": "Settings → Meetings → calendar"})
            else:
                rows.append({"id": "calendar", "state": "ok",
                             "detail": f"{len(feeds)} calendar feed{'s' if len(feeds) != 1 else ''}"})
        rows.append(self._vscode_row())
        return rows

    def status(self, conn: sqlite3.Connection) -> dict:
        """The ``GET /api/status`` document. Never calls OpenProject."""
        assert self.sessionizer is not None
        now = self.clock()
        cfg = config.load_cached()
        tracker = self.sessionizer.status()
        if tracker.get("current"):
            tracker["current"]["assignment"] = self._current_assignment(conn, cfg, tracker["current"], now)
        op_configured, source = self.op_state()
        warnings = list(self.warnings)
        try:
            config.load()
        except config.ConfigError as exc:
            warnings.append(_clean(f"config.json is invalid, the last good settings stay in use: {exc}"))
        except (ValueError, OSError):
            pass
        errors = self.sessionizer.stats.get("errors", 0)
        if errors:
            warnings.append(f"the tracker recorded {errors} internal error(s) since it started (see the daemon log)")
        for name, n in sorted(self.thread_restarts.items()):
            warnings.append(f"helper thread {name} was restarted {n} time(s)")
        with self._lock:
            user = dict(self._op_user) if self._op_user else None
        return {
            "version": __version__, "now": now, "uptime_s": int(max(0, now - self.started_at)),
            "paused_until": self.sessionizer.paused_until(), "pause_reason": self.sessionizer.pause_reason(),
            "tracker": tracker,
            "openproject": {"configured": op_configured, "base_url": config.get(cfg, "openproject.base_url"),
                            "api_key_source": source, "user": user},
            "setup": self._setup_rows(conn, cfg, tracker, op_configured),
            "paths": {"config_dir": str(config.config_dir()), "data_dir": str(config.data_dir()),
                      "db": self.db_path},
            "warnings": warnings,
        }

    def web_dir(self) -> Path:
        return Path(__file__).resolve().parent / "web"
