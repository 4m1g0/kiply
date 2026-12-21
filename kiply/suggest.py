"""Work-package suggestions for time the user has not assigned yet (SPEC 7.7 and 10).

For every unassigned context of at least five minutes the module proposes candidate work packages, each with a score
and human-readable reasons. It only ever *proposes*: nothing here applies an assignment, creates a rule or writes to
OpenProject; the only writes are to caches (``cache``, ``wp_cache``).

Where the evidence comes from (strong sources first, scores in :data:`BASE`):

* the context's own facets: a branch carrying a key (``task/apex-17-x``), an OpenProject URL (``/work_packages/4217``),
  a title that mentions a key, a GitHub pull-request page (``gh`` gives the branch, the title and an ``OP#<id>`` in the
  description; OpenProject's own PR index can link the PR to a work package);
* git evidence (``evidence`` rows: the user's commits and branch checkouts) for the VS Code / terminal contexts of the
  same repository around the time of the commit;
* a work-package page open in a Chrome tab shortly before;
* Claude Code sessions (``agent_sessions``): while Claude was working in a repository, the unassigned time of a context that
  names no other repository (``VS Code · (none)``, a browser, a chat) gets the work package its branch names, with the
  reason "Claude Code worked in atlas (task/apex-17-export)", and the suggestion lists the sessions (``agent_sessions``).
  Never strong on its own (Claude may work while the user does something else);
* previously assigned similar contexts (same context, same repository / domain / meeting title), deliberately lower;
* OpenProject state when a client is given (assigned to me, In progress, time recently logged by me): it only adds to
  a work package that other evidence already points at, it is never a suggestion on its own.

Everything degrades: no OpenProject, no ``gh``, no git, an unreadable calendar or a failing resolver just means fewer
candidates (or no suggestions), never an exception into the server. Network use is budgeted per call and keys are
resolved one at a time, only for project identifiers OpenProject is known to have, and cached (hits 24 h, misses 1 h).
"""

from __future__ import annotations

import bisect
import hashlib
import importlib
import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from . import agent_sessions, calendar_ics, config, enrich, gitevidence, github, rules as rules_mod, timeutil

log = logging.getLogger("kiply.suggest")

# --------------------------------------------------------------------------- tunables

MIN_CONTEXT_S = 300            # SPEC 7.7: only unassigned contexts of at least 5 minutes
HISTORY_DAYS = 21              # how far back "previously assigned similar contexts" look
EVIDENCE_WINDOW_S = 1800       # a commit / checkout suggests its key for the repo's contexts +-30 min around it
TAB_WINDOW_S = 1800            # "work-package URL open in a tab in the last 30 minutes"
MAX_CANDIDATES = 5
NET_BUDGET_S = 8.0             # wall-clock spent on OpenProject / gh lookups in one call
MAX_RESOLVE_CALLS = 12         # distinct key / id lookups against OpenProject per call
MAX_PR_LOOKUPS = 3             # `gh` calls per request (the rest is served from the cache)
MAX_PR_INDEX_CALLS = 10        # /work_packages/<id>/github_pull_requests calls per request
OP_STATE_TTL_S = 300.0
KEY_HIT_TTL_S = 24 * 3600.0
KEY_MISS_TTL_S = 3600.0
PR_INDEX_TTL_S = 6 * 3600.0
STRONG_SCORE = 0.8             # the UI's "accept suggestions >= 0.8" threshold: only strong sources may reach it
NOT_STRONG_CAP = 0.79
OUT_OF_SCOPE_CAP = 0.5         # an assignment is allowed but a push would be blocked: never bulk-accept it
WEAK_DROP_BELOW = 0.5          # weak-only candidates below this that a push would block (out of scope / no log-time right) are noise
CLOSED_FACTOR = 0.6
RULE_CONFLICT_MIN_S = 300
RULE_SCORE = 0.95              # a suggest-only rule's own work package: the user named it (still capped when a push would block)
MIN_RULE_S = 60                # a suggest-only rule's match is listed from one minute on (the user asked for exactly this)

# Base score of one source covering the whole context; partial coverage scales it by (0.6 + 0.4 * share).
BASE = {"url": 0.95, "op_pr": 0.93, "pr": 0.92, "branch": 0.90, "pr_branch": 0.88, "commit": 0.85,
        "commit_branch": 0.80, "reflog": 0.80, "pr_title": 0.75, "title": 0.70, "agent": 0.70, "cwd": 0.60, "file": 0.55}
STRONG = frozenset({"url", "op_pr", "pr", "branch", "pr_branch", "commit", "commit_branch", "reflog"})
# (floor, slope): score = floor + slope * share, for the signals that are weak by nature.
LOW = {"tab": (0.35, 0.30), "history": (0.25, 0.30), "family": (0.15, 0.20)}
WEAK = frozenset(LOW)          # a candidate resting only on these has no explicit reference to the work package
BONUS_ASSIGNED = 0.05
BONUS_IN_PROGRESS = 0.05
BONUS_RECENT = 0.03

NOT_COUNTED = frozenset({"idle", "locked", "kiply", "private"})
# Facets scanned for work-package references. Teams chat / team / channel names are deliberately absent: SPEC 10.1
# reserves them for rules (they name people and conversations), so they never feed a suggestion.
_FACET_SOURCE = (("url", "url"), ("branch", "branch"), ("cwd", "cwd"), ("file", "file"), ("title", "title"),
                 ("page_title", "title"), ("meeting", "title"))
_WP_PATH_RE = re.compile(r"/work_packages/(?:(\d{1,9})|([A-Za-z][A-Za-z0-9]{1,9}-\d{1,7}))(?=[/?#]|$)")


# --------------------------------------------------------------------------- small helpers


def _fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def _fmt_dur(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    return f"{minutes // 60}h{minutes % 60:02d}" if minutes >= 60 else f"{minutes}m"


def _short(text: str, limit: int = 40) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _union_seconds(intervals: Iterable[tuple[float, float]]) -> float:
    total, cur_s, cur_e = 0.0, None, None
    for s, e in sorted(intervals):
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += cur_e - cur_s
    return total


def _facet_str(facets: dict, name: str) -> str | None:
    value = facets.get(name)
    return value if isinstance(value, str) and value else None


def _op_host(cfg: dict) -> str | None:
    try:
        return (urlsplit(config.get(cfg, "openproject.base_url", "") or "").hostname or "").lower() or None
    except ValueError:
        return None


def _is_op_host(host: str | None, op_host: str | None) -> bool:
    if not host or not op_host:
        return True  # nothing to compare: do not discard evidence
    host = host.lower()
    head, sep, port = host.rpartition(":")
    if sep and port.isdigit() and ":" not in head:  # the ``host`` facet carries a non-default port
        host = head
    return host == op_host or host.endswith("." + op_host)


def context_clause(facets: dict) -> dict:
    """``enrich.context_clause`` (the owner of the SPEC 3 table); facets without an app are an unknown window."""
    return dict(enrich.context_clause(facets)) or {"app": "other", "wm_class": "unknown"}


def meeting_clause(facets: dict) -> tuple[dict, bool]:
    """(clause, permanent): the clause enrich proposes for a permanent rule on a meeting (its title, dates and numbers as
    wildcards) when it offers one, else the exact context clause flagged as not suitable for a permanent rule (generic
    titles such as ``Call``)."""
    proposed = enrich.meeting_proposed_clause(facets)
    if isinstance(proposed, dict) and proposed:
        return dict(proposed), True
    return context_clause(facets), False


def _default_timeline(conn, cfg, day_from, day_to):
    resolver = importlib.import_module(f"{__package__}.resolver")
    return resolver.timeline_slices_range(conn, cfg, day_from, day_to)


# --------------------------------------------------------------------------- budgets and caches


class _Budget:
    """Wall-clock and call limits for everything that may touch the network in one request."""

    def __init__(self, seconds: float = NET_BUDGET_S, resolve_calls: int = MAX_RESOLVE_CALLS,
                 pr_calls: int = MAX_PR_LOOKUPS, index_calls: int = MAX_PR_INDEX_CALLS):
        self.deadline = time.monotonic() + seconds
        self.resolve_calls, self.pr_calls, self.index_calls = resolve_calls, pr_calls, index_calls

    def time_left(self) -> bool:
        return time.monotonic() < self.deadline

    def take(self, what: str) -> bool:
        if not self.time_left() or getattr(self, what) <= 0:
            return False
        setattr(self, what, getattr(self, what) - 1)
        return True


def _cache_get(conn, key: str, ttl: float, now: float) -> Any | None:
    try:
        row = conn.execute("SELECT value, fetched_at FROM cache WHERE key = ?", (key,)).fetchone()
        if row is not None and now - row[1] < ttl:
            return json.loads(row[0])
    except Exception:  # noqa: BLE001 - a broken cache row is a miss
        pass
    return None


def _cache_put(conn, key: str, value: Any, now: float) -> None:
    try:
        conn.execute("INSERT OR REPLACE INTO cache(key, value, fetched_at) VALUES (?,?,?)",
                     (key, json.dumps(value, separators=(",", ":")), now))
    except Exception as exc:  # noqa: BLE001 - caching is an optimisation
        log.warning("suggestion cache write failed: %s", type(exc).__name__)


def _slim_wp(wp: dict) -> dict:
    project = wp.get("project") if isinstance(wp.get("project"), dict) else {}
    return {"id": wp.get("id"), "key": wp.get("key"), "subject": wp.get("subject"), "status": wp.get("status"),
            "status_closed": bool(wp.get("status_closed")), "type": wp.get("type"),
            "project": {"id": project.get("id"), "name": project.get("name"), "identifier": project.get("identifier")},
            "in_scope": wp.get("in_scope"), "can_log_time": wp.get("can_log_time"), "due_date": wp.get("due_date")}


def _store_wp_cache(conn, wp: dict, now: float) -> None:
    """Remember a freshly fetched work package for the picker / offline use. ``assignee_me`` is left to its owner."""
    try:
        project = wp.get("project") or {}
        can_log = wp.get("can_log_time")
        closed = wp.get("status_closed")
        conn.execute(
            "INSERT INTO wp_cache(id, wp_key, subject, status, type, project_id, project_name, project_identifier, "
            "can_log_time, due_date, data, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET wp_key=excluded.wp_key, subject=excluded.subject, status=excluded.status, "
            "type=excluded.type, project_id=excluded.project_id, project_name=excluded.project_name, "
            "project_identifier=excluded.project_identifier, can_log_time=excluded.can_log_time, "
            "due_date=excluded.due_date, data=excluded.data, fetched_at=excluded.fetched_at",
            (wp["id"], wp.get("key"), wp.get("subject"), wp.get("status"), wp.get("type"), project.get("id"),
             project.get("name"), project.get("identifier"), None if can_log is None else int(bool(can_log)),
             wp.get("due_date"), json.dumps({"status_closed": closed} if isinstance(closed, bool) else {}), now))
    except Exception as exc:  # noqa: BLE001
        log.warning("work package cache write failed: %s", type(exc).__name__)


def _wp_from_cache_row(row) -> dict:
    return {"id": row["id"], "key": row["wp_key"], "subject": row["subject"], "status": row["status"],
            "status_closed": False, "type": row["type"],
            "project": {"id": row["project_id"], "name": row["project_name"], "identifier": row["project_identifier"]},
            "in_scope": None, "can_log_time": None if row["can_log_time"] is None else bool(row["can_log_time"]),
            "due_date": row["due_date"]}


class _Resolver:
    """Keys and ids -> work packages, lazily, one at a time, with the SPEC 12.1 cache (hits 24 h, misses 1 h).

    ``unknown`` collects the keys that could not be answered (no client, offline, budget spent): they are reported
    next to a suggestion but never offered as candidates, because a candidate must be assignable by id."""

    def __init__(self, conn, op, known: set[str], now: float, budget: _Budget):
        self.conn, self.op, self.known, self.now, self.budget = conn, op, known, now, budget
        self.op_ok = op is not None
        self.memo: dict[tuple[str, Any], dict | None] = {}
        self.unknown: set[str] = set()

    def _fetch(self, kind: str, value: Any) -> tuple[bool, dict | None]:
        """(answered, wp) from OpenProject; answered False when no answer could be obtained."""
        if not self.op_ok or not self.budget.take("resolve_calls"):
            return False, None
        try:
            wp = self.op.resolve_key(value) if kind == "key" else self.op.get_work_package(int(value))
        except Exception as exc:  # noqa: BLE001 - OPError family, network, anything: stop asking this request
            log.warning("work package lookup failed: %s", type(exc).__name__)
            self.op_ok = False
            return False, None
        return True, (_slim_wp(wp) if isinstance(wp, dict) and wp.get("id") is not None else None)

    def _askable(self, kind: str, value: Any) -> bool:
        """Ids are always safe to ask for; a key only when its project identifier is known to exist in OpenProject
        (fail closed: with no known identifiers nothing is sent)."""
        return kind == "id" or str(value).rsplit("-", 1)[0].upper() in self.known

    def get(self, kind: str, value: Any) -> dict | None:
        """The work package for a key / id, or None. Whatever could not be answered is added to ``unknown`` (also on
        repeated calls, so every suggestion that mentions it can report it)."""
        memo_key = (kind, value)
        if memo_key not in self.memo:
            self.memo[memo_key] = self._lookup(kind, value)
        wp, unresolved = self.memo[memo_key]
        if unresolved:
            self.unknown.add(str(value) if kind == "key" else f"OP#{value}")
        return wp

    def _lookup(self, kind: str, value: Any) -> tuple[dict | None, bool]:
        cache_key = f"opkey:{value}" if kind == "key" else f"opid:{value}"
        cached = _cache_get(self.conn, cache_key, KEY_HIT_TTL_S, self.now)
        if isinstance(cached, dict) and cached.get("wp"):
            return cached["wp"], False
        if isinstance(cached, dict) and "wp" in cached and self.now - self._cached_at(cache_key) < KEY_MISS_TTL_S:
            return None, False  # a recent definite miss
        askable = self._askable(kind, value)
        answered, wp = self._fetch(kind, value) if askable else (False, None)
        if answered:
            _cache_put(self.conn, cache_key, {"wp": wp}, self.now)
            if wp:
                _store_wp_cache(self.conn, wp, self.now)
            return wp, False
        wp = self._offline(kind, value)
        return wp, wp is None and askable

    def _cached_at(self, cache_key: str) -> float:
        try:
            row = self.conn.execute("SELECT fetched_at FROM cache WHERE key = ?", (cache_key,)).fetchone()
            return row[0] if row else 0.0
        except Exception:  # noqa: BLE001
            return 0.0

    def _offline(self, kind: str, value: Any) -> dict | None:
        """Whatever ``wp_cache`` knows (any age): better a slightly stale subject than no candidate at all."""
        try:
            if kind == "key":
                row = self.conn.execute("SELECT * FROM wp_cache WHERE wp_key = ? ORDER BY fetched_at DESC LIMIT 1", (value,)).fetchone()
            else:
                row = self.conn.execute("SELECT * FROM wp_cache WHERE id = ?", (int(value),)).fetchone()
            return _wp_from_cache_row(row) if row else None
        except Exception:  # noqa: BLE001
            return None


def known_project_identifiers(conn, op) -> set[str]:
    """Project identifiers for filtering key candidates: what ``enrich`` was told, else the client's list, else the
    identifiers seen in ``wp_cache``. Empty when nothing is known (then OpenProject is not asked about keys)."""
    known = enrich.hints.known_project_identifiers()
    if known:
        return set(known)
    fn = getattr(op, "project_identifiers", None) if op is not None else None
    if callable(fn):
        try:
            got = {str(i).upper() for i in fn()}
            if got:
                return got
        except Exception as exc:  # noqa: BLE001
            log.warning("project identifier lookup failed: %s", type(exc).__name__)
    try:
        return {str(r[0]).upper() for r in conn.execute("SELECT DISTINCT project_identifier FROM wp_cache WHERE project_identifier IS NOT NULL")}
    except Exception:  # noqa: BLE001
        return set()


# --------------------------------------------------------------------------- OpenProject state


class _OpState:
    """Assigned-to-me / recently-worked-on sets and the PR-link index, all through the client and all optional."""

    def __init__(self, conn, op, now: float, budget: _Budget):
        self.conn, self.op, self.now, self.budget = conn, op, now, budget
        self.mine: dict[int, dict] = {}
        self.recent: dict[int, dict] = {}
        self.checked: dict[int, dict] = {}   # wp id -> {"in_scope", "can_log_time"} read fresh for history-only candidates
        self._pr_urls: dict[int, list[str]] = {}
        if op is not None:
            self.mine = self._load("mine", 50)
            self.recent = self._load("recent", 25)

    def _load(self, scope: str, limit: int) -> dict[int, dict]:
        key = f"sugg:op:{scope}"
        cached = _cache_get(self.conn, key, OP_STATE_TTL_S, self.now)
        if isinstance(cached, list):
            return {w["id"]: w for w in cached if isinstance(w, dict) and w.get("id") is not None}
        if not self.budget.time_left():
            return {}
        try:
            items = self.op.search_work_packages("", scope=scope, limit=limit)
        except Exception as exc:  # noqa: BLE001 - offline / auth: simply no state signals
            log.warning("OpenProject %s lookup failed: %s", scope, type(exc).__name__)
            return {}
        slim = [_slim_wp(w) for w in items if isinstance(w, dict) and w.get("id") is not None]
        _cache_put(self.conn, key, slim, self.now)
        return {w["id"]: w for w in slim}

    @staticmethod
    def _in_progress(wp: dict) -> bool:
        return (wp.get("status") or "").strip().lower() == "in progress"

    def bonus(self, wp_id: int) -> tuple[float, list[str]]:
        total, reasons = 0.0, []
        mine = self.mine.get(wp_id)
        if mine is not None:
            total += BONUS_ASSIGNED
            status = mine.get("status")
            if self._in_progress(mine):
                total += BONUS_IN_PROGRESS
            reasons.append("assigned to me" + (f" · {status}" if status else ""))
        if wp_id in self.recent:
            total += BONUS_RECENT
            reasons.append("you logged time on it recently")
        return total, reasons

    def check_flags(self, ids: Iterable[int]) -> None:
        """Read the scope / log-time flags of work packages that only assignment history knows (no flags, and neither
        assigned to me nor recently logged) with ONE batched ``work_packages_by_ids`` call, cached for five minutes
        per package. Without a client, without that method, on any error or when the package is not returned the
        flags simply stay unknown (nothing is assumed, nothing is raised)."""
        fn = getattr(self.op, "work_packages_by_ids", None) if self.op is not None else None
        todo: list[int] = []
        for wp_id in sorted({i for i in ids if isinstance(i, int) and not isinstance(i, bool) and i > 0}):
            if wp_id in self.mine or wp_id in self.recent or wp_id in self.checked:
                continue
            cached = _cache_get(self.conn, f"sugg:opflags:{wp_id}", OP_STATE_TTL_S, self.now)
            if isinstance(cached, dict):
                self.checked[wp_id] = cached
            else:
                todo.append(wp_id)
        if not todo or not callable(fn) or not self.budget.time_left():
            return
        try:
            found = fn(todo)
        except Exception as exc:  # noqa: BLE001 - offline / auth / bad batch: the flags stay unknown
            log.warning("work package flag lookup failed: %s", type(exc).__name__)
            return
        for wp_id in todo:
            wp = found.get(wp_id) if isinstance(found, dict) else None
            if isinstance(wp, dict):
                flags = {"in_scope": wp.get("in_scope"), "can_log_time": wp.get("can_log_time")}
                self.checked[wp_id] = flags
                _cache_put(self.conn, f"sugg:opflags:{wp_id}", flags, self.now)

    def with_flags(self, wp: dict) -> dict:
        """``wp`` with the scope / log-time flags it lacks (rows rebuilt from assignment history carry none) taken from
        the assigned-to-me / recently-logged lists, which come from the client with their flags, or from
        :meth:`check_flags`."""
        known = self.mine.get(wp["id"]) or self.recent.get(wp["id"]) or self.checked.get(wp["id"])
        missing = {k: known.get(k) for k in ("in_scope", "can_log_time") if known and wp.get(k) is None}
        return {**wp, **missing} if any(v is not None for v in missing.values()) else wp

    # --- the GitHub PR index of OpenProject (/work_packages/<id>/github_pull_requests), only through the client
    def wp_for_pr(self, pr_url: str) -> dict | None:
        if self.op is None:
            return None
        direct = getattr(self.op, "work_package_for_pr", None)
        if callable(direct) and self.budget.take("index_calls"):
            try:
                wp = direct(pr_url)
                return _slim_wp(wp) if isinstance(wp, dict) and wp.get("id") is not None else None
            except Exception as exc:  # noqa: BLE001
                log.warning("PR index lookup failed: %s", type(exc).__name__)
                return None
        per_wp = getattr(self.op, "github_pull_requests", None)
        if not callable(per_wp):
            return None
        for wp in list(self.mine.values()) + list(self.recent.values()):
            urls = self._prs_of(per_wp, wp["id"])
            if pr_url in urls:
                return wp
        return None

    def _prs_of(self, fn: Callable, wp_id: int) -> list[str]:
        if wp_id in self._pr_urls:
            return self._pr_urls[wp_id]
        key = f"sugg:oppr:{wp_id}"
        cached = _cache_get(self.conn, key, PR_INDEX_TTL_S, self.now)
        if isinstance(cached, list):
            self._pr_urls[wp_id] = cached
            return cached
        urls: list[str] = []
        if self.budget.take("index_calls"):
            try:
                for pr in fn(wp_id) or []:
                    raw = (pr.get("html_url") or pr.get("htmlUrl") or pr.get("url")) if isinstance(pr, dict) else pr
                    canonical = github.normalise_pr_url(raw)
                    if canonical:
                        urls.append(canonical)
                _cache_put(self.conn, key, urls, self.now)
            except Exception as exc:  # noqa: BLE001
                log.warning("PR index lookup failed: %s", type(exc).__name__)
        self._pr_urls[wp_id] = urls
        return urls


# --------------------------------------------------------------------------- history of assigned contexts


def _base_domain(domain: str) -> str:
    parts = domain.lower().split(".")
    return ".".join(parts[-2:]) if len(parts) > 2 else domain.lower()


def family_keys(facets: dict) -> list[tuple[str, str]]:
    """What makes two contexts "similar" without being the same: the same repository, the same site, the same chat or
    channel, the same (digit-stripped) meeting title."""
    keys: list[tuple[str, str]] = []
    if _facet_str(facets, "repo_path"):
        keys.append(("repo", facets["repo_path"]))
    if _facet_str(facets, "domain") and facets.get("app") in ("chrome", "firefox"):
        keys.append(("domain", _base_domain(facets["domain"])))
    if _facet_str(facets, "chat"):
        keys.append(("chat", facets["chat"].lower()))
    if _facet_str(facets, "team") and _facet_str(facets, "channel"):
        keys.append(("channel", f"{facets['team']}/{facets['channel']}".lower()))
    if facets.get("app") == "meeting" and _facet_str(facets, "meeting"):
        sig = calendar_ics.title_signature(facets["meeting"])
        if sig:
            keys.append(("meeting", sig))
    return keys


class _History:
    """Seconds already assigned per work package, by exact context and by similarity family."""

    def __init__(self):
        self.by_ctx: dict[str, dict[int, float]] = {}
        self.by_family: dict[tuple[str, str], dict[int, float]] = {}
        self.wps: dict[int, dict] = {}

    def add(self, s: dict) -> None:
        a = s.get("assignment")
        if not a or a.get("action", "assign") != "assign" or a.get("wp_id") is None:
            return
        wp_id, secs = int(a["wp_id"]), float(s["end"]) - float(s["start"])
        # slices come oldest first, so the last write keeps the most recent subject of the work package
        self.wps[wp_id] = {"id": wp_id, "key": a.get("wp_key"), "subject": a.get("wp_subject"), "status": None,
                           "status_closed": False, "project": {"name": a.get("project")}, "in_scope": None,
                           "can_log_time": None}
        self.by_ctx.setdefault(s.get("ctx_key") or "", {}).setdefault(wp_id, 0.0)
        self.by_ctx[s.get("ctx_key") or ""][wp_id] += secs
        for fk in family_keys(s.get("facets") or {}):
            self.by_family.setdefault(fk, {}).setdefault(wp_id, 0.0)
            self.by_family[fk][wp_id] += secs

    def candidates(self, ctx_key: str, facets: dict) -> list[tuple[dict, str, float, str]]:
        """(wp, source, score, reason) tuples; ``source`` is "history" (same context / meeting title) or "family"."""
        out: list[tuple[dict, str, float, str]] = []
        exact = dict(self.by_ctx.get(ctx_key, {}))
        meeting_fk = next((fk for fk in family_keys(facets) if fk[0] == "meeting"), None)
        if meeting_fk:  # same meeting title on other days counts as "the same context"
            for wp_id, secs in self.by_family.get(meeting_fk, {}).items():
                exact[wp_id] = max(exact.get(wp_id, 0.0), secs)
        total = sum(exact.values())
        for wp_id, secs in exact.items():
            share = secs / total if total else 0.0
            wp = self.wps[wp_id]
            label = wp.get("key") or f"#{wp_id}"
            what = "meeting title" if meeting_fk and ctx_key not in self.by_ctx else "context"
            out.append((wp, "history", LOW["history"][0] + LOW["history"][1] * share,
                        f"this {what} was assigned to {label} before ({_fmt_dur(secs)} in the last {HISTORY_DAYS} days)"))
        for fk in family_keys(facets):
            if fk[0] == "meeting":
                continue
            fam = self.by_family.get(fk, {})
            ftotal = sum(fam.values())
            for wp_id, secs in fam.items():
                if wp_id in exact:
                    continue
                share = secs / ftotal if ftotal else 0.0
                wp = self.wps[wp_id]
                label = wp.get("key") or f"#{wp_id}"
                noun = {"repo": "repository", "domain": "site", "chat": "chat", "channel": "channel"}.get(fk[0], fk[0])
                out.append((wp, "family", LOW["family"][0] + LOW["family"][1] * share,
                            f"same {noun} was assigned to {label} before ({_fmt_dur(secs)})"))
        return out


# --------------------------------------------------------------------------- grouping of unassigned time


class _Group:
    def __init__(self, ctx_key: str, track: str, branch: str | None, label: str, facets: dict):
        self.ctx_key, self.track, self.branch, self.label, self.facets = ctx_key, track, branch, label, facets
        self.slices: list[tuple[float, float, dict]] = []
        self.seconds = 0.0

    def add(self, start: float, end: float, facets: dict) -> None:
        self.slices.append((start, end, facets))
        self.seconds += end - start


def _branch_has_reference(branch: str, cfg: dict) -> bool:
    return bool(gitevidence.extract_hints(branch, source="branch", cfg=cfg))


def _group_unassigned(slices: Iterable[dict], cfg: dict) -> list[_Group]:
    """Unassigned, billable, active time grouped by context; a branch that carries a work-package key splits its
    context so the proposed clause can include it (keeps rules from being too coarse, SPEC 7.7)."""
    groups: dict[tuple, _Group] = {}
    branch_ok: dict[str, bool] = {}
    for s in slices:
        facets = s.get("facets") or {}
        if (s.get("kind") != "active" or s.get("assignment") is not None or s.get("pushed")
                or s.get("billable") is False or facets.get("app") in NOT_COUNTED or s.get("app") in NOT_COUNTED):
            continue
        start, end = float(s["start"]), float(s["end"])
        if end <= start:
            continue
        branch = _facet_str(facets, "branch")
        if branch is not None:
            if branch not in branch_ok:
                branch_ok[branch] = _branch_has_reference(branch, cfg)
            branch = branch if branch_ok[branch] else None
        key = (s.get("ctx_key"), s.get("track") or "foreground", branch)
        group = groups.get(key)
        if group is None:
            group = groups[key] = _Group(s.get("ctx_key") or "", key[1], branch, s.get("label") or "", dict(facets))
        group.add(start, end, facets)
    return sorted((g for g in groups.values() if g.seconds >= MIN_CONTEXT_S), key=lambda g: -g.seconds)


# --------------------------------------------------------------------------- references found for a group


class _Ref:
    """Something that points at a work package, with the part of the group's time it covers."""

    __slots__ = ("kind", "value", "source", "reason", "intervals", "wp")

    def __init__(self, kind: str, value: Any, source: str, reason: str, wp: dict | None = None):
        self.kind, self.value, self.source, self.reason, self.wp = kind, value, source, reason, wp
        self.intervals: list[tuple[float, float]] = []


def _add_ref(refs: dict, kind: str, value: Any, source: str, reason: str, interval: tuple[float, float], wp: dict | None = None) -> None:
    ref = refs.get((kind, value, source))
    if ref is None:
        ref = refs[(kind, value, source)] = _Ref(kind, value, source, reason, wp)
    ref.intervals.append(interval)


def _facet_refs(group: _Group, cfg: dict, op_host: str | None, refs: dict, pr_urls: dict[str, list]) -> None:
    """References in the facets of the group's slices; PR pages are collected for a (budgeted) ``gh`` lookup."""
    cache: dict[tuple, list[tuple[str, str, str, str]]] = {}
    for start, end, facets in group.slices:
        sig = tuple(facets.get(name) for name, _ in _FACET_SOURCE)
        found = cache.get(sig)
        if found is None:
            found = []
            for name, source in _FACET_SOURCE:
                text = _facet_str(facets, name)
                if text is None:
                    continue
                for h in gitevidence.extract_hints(text, source=source, cfg=cfg):
                    if source == "url" and not _is_op_host(facets.get("host") or facets.get("domain"), op_host):
                        continue
                    reason = _facet_reason(name, text, h)
                    found.append((h["kind"], h["value"], _source_of(name, h), reason))
            cache[sig] = found
        for kind, value, source, reason in found:
            _add_ref(refs, kind, value if kind == "key" else int(value), source, reason, (start, end))
        url = _facet_str(facets, "url")
        if url:
            pr = github.normalise_pr_url(url)
            if pr:
                pr_urls.setdefault(pr, []).append((start, end))


def _source_of(facet: str, hint: dict) -> str:
    if facet == "url":
        return "url"
    if facet == "branch":
        return "branch"
    return {"cwd": "cwd", "file": "file"}.get(facet, "title")


def _facet_reason(facet: str, text: str, hint: dict) -> str:
    label = hint["value"] if hint["kind"] == "key" else f"#{hint['value']}"
    if facet == "branch":
        return f"branch {_short(text)} matches {label}"
    if facet == "url":
        return f"page URL references work package {label}"
    if facet == "cwd":
        return f"working directory mentions {label}"
    if facet == "file":
        return f"file name mentions {label}"
    return f"window title mentions {label}"


def _pr_refs(run: "_Run", pr_urls: dict[str, list], refs: dict) -> None:
    for url, intervals in pr_urls.items():
        state, _ = github.cached_pr_info(url, run.conn, now=run.now)
        offline = state == "miss" and not run.budget.take("pr_calls")
        info = run.pr_lookup(url, run.cfg, run.conn, now=run.now, offline=offline)
        number = url.rsplit("/", 1)[1]
        if info:
            for h in info.get("wp_hints", []):
                value = h["value"] if h["kind"] == "key" else int(h["value"])
                if h["kind"] == "id":
                    source, reason = "pr", f"PR #{number} description references OP#{value}"
                elif h["source"] == "branch":
                    source, reason = "pr_branch", f"PR #{number} branch {_short(info.get('branch', ''))} matches {value}"
                else:
                    source, reason = "pr_title", f"PR #{number} title mentions {value}"
                for iv in intervals:
                    _add_ref(refs, h["kind"], value, source, reason, iv)
        wp = run.op_state.wp_for_pr(url)
        if wp is not None:
            for iv in intervals:
                _add_ref(refs, "wp", wp["id"], "op_pr", f"PR #{number} is linked to this work package in OpenProject", iv, wp)


def _evidence_refs(group: _Group, evidence: list[dict], refs: dict) -> None:
    """Commits / checkouts of the group's repository within +-30 min of its slices."""
    repo_path, project = _facet_str(group.facets, "repo_path"), (_facet_str(group.facets, "project") or "").lower()
    if not repo_path and not project:
        return
    starts = [s for s, _, _ in group.slices]
    ends = [e for _, e, _ in group.slices]
    for ev in evidence:
        data = ev["data"]
        same = (repo_path and data.get("repo_path") == repo_path) or (
            not repo_path and project and (ev.get("repo") or "").lower() == project)
        if not same:
            continue
        lo, hi = ev["ts"] - EVIDENCE_WINDOW_S, ev["ts"] + EVIDENCE_WINDOW_S
        i = bisect.bisect_right(ends, lo)
        hits: list[tuple[float, float]] = []
        while i < len(starts) and starts[i] < hi:
            a, b = max(starts[i], lo), min(ends[i], hi)
            if b > a:
                hits.append((a, b))
            i += 1
        if not hits:
            continue
        sha = (data.get("sha") or ev.get("label") or "")[:7]
        branch = data.get("branch") or ""
        at = _fmt_time(ev["ts"])
        for h in ev["wp_hints"]:
            if not isinstance(h, dict) or h.get("kind") not in ("key", "id") or not h.get("value"):
                continue
            value = h["value"] if h["kind"] == "key" else int(h["value"])
            label = h["value"] if h["kind"] == "key" else f"#{h['value']}"
            if ev["kind"] == "reflog":
                source, reason = "reflog", f"checked out {_short(branch)} at {at}"
            elif h.get("source") == "branch":
                source, reason = "commit_branch", f"commit {sha} at {at} on branch {_short(branch)}"
            else:
                source, reason = "commit", f"commit {sha} at {at} mentions {label}"
            for iv in hits:
                _add_ref(refs, h["kind"], value, source, reason, iv)


MAX_AGENT_EVIDENCE = 5


def _agent_refs(group: _Group, spans: list[dict], refs: dict, cfg: dict) -> list[dict]:
    """Claude Code working spans that overlap the group's time: the work package their branch names becomes a reference
    (source ``agent``, never strong), and the overlap per repository and branch is returned as the suggestion's
    ``agent_sessions`` evidence. A meeting is not evidence of what Claude did, and a context that names another
    repository is not either."""
    if group.track == "meeting" or group.facets.get("app") == "meeting" or not spans:
        return []
    own_repo = _facet_str(group.facets, "repo_path")
    seen: dict[tuple, dict] = {}
    hints_of: dict[str, list[dict]] = {}
    for sp in spans:
        if own_repo and sp.get("repo_path") != own_repo:
            continue
        hits = [(max(a, sp["start"]), min(b, sp["end"])) for a, b, _f in group.slices if min(b, sp["end"]) > max(a, sp["start"])]
        if not hits:
            continue
        key = (sp.get("project"), sp.get("branch"), sp.get("repo_path"))
        ev = seen.setdefault(key, {"agent": sp.get("agent"), "project": sp.get("project"), "branch": sp.get("branch"),
                                   "repo_path": sp.get("repo_path"), "_iv": []})
        ev["_iv"].extend(hits)
        branch = sp.get("branch")
        if not branch:
            continue
        if branch not in hints_of:
            hints_of[branch] = gitevidence.extract_hints(branch, source="branch", cfg=cfg)
        reason = f"Claude Code worked in {_short(agent_sessions.describe(sp), 80)}"
        for h in hints_of[branch]:
            if not isinstance(h, dict) or h.get("kind") not in ("key", "id") or not h.get("value"):
                continue
            value = h["value"] if h["kind"] == "key" else int(h["value"])
            for iv in hits:
                _add_ref(refs, h["kind"], value, "agent", reason, iv)
    out = []
    for ev in seen.values():
        ev["seconds"] = int(round(_union_seconds(ev.pop("_iv"))))
        out.append(ev)
    out.sort(key=lambda e: (-e["seconds"], str(e["project"]), str(e["branch"])))
    return out[:MAX_AGENT_EVIDENCE]


def _tab_refs(group: _Group, tabs: list[tuple[float, float, str, Any]], refs: dict) -> None:
    """A work-package page open in a Chrome tab within the 30 minutes before the group's time."""
    for ts, te, kind, value in tabs:
        for start, end, _ in group.slices:
            a, b = max(start, ts), min(end, te + TAB_WINDOW_S)
            if b > a:
                label = value if kind == "key" else f"#{value}"
                _add_ref(refs, kind, value, "tab", f"work package {label} page was open in Chrome (within 30 min)", (a, b))


def _load_tabs(conn, cfg: dict, lo: float, hi: float) -> list[tuple[float, float, str, Any]]:
    op_host = _op_host(cfg)
    out: list[tuple[float, float, str, Any]] = []
    try:
        rows = conn.execute("SELECT start_ts, end_ts, url, domain FROM tab_spans WHERE end_ts >= ? AND start_ts <= ? "
                            "AND url IS NOT NULL AND url LIKE '%/work_packages/%'", (lo - TAB_WINDOW_S, hi)).fetchall()
    except Exception:  # noqa: BLE001
        return out
    for ts, te, url, domain in rows:
        if not _is_op_host(domain, op_host):
            continue
        m = _WP_PATH_RE.search(url or "")
        if m:
            out.append((ts, te, "id", int(m.group(1))) if m.group(1) else (ts, te, "key", enrich.hints.norm_key(m.group(2))))
    return out


# --------------------------------------------------------------------------- the run


class _Run:
    """State of one :func:`suggestions` call."""

    def __init__(self, conn, cfg: dict, op, now: float, pr_lookup: Callable | None):
        self.conn, self.cfg, self.op, self.now = conn, cfg, op, now
        self.budget = _Budget()
        self.pr_lookup = pr_lookup or github.pr_info
        self.known = known_project_identifiers(conn, op)
        self.resolver = _Resolver(conn, op, self.known, now, self.budget)
        self.op_state = _OpState(conn, op, now, self.budget)


def _contribution(source: str, share: float) -> float:
    if source in LOW:
        floor, slope = LOW[source]
        return floor + slope * share
    return BASE[source] * (0.6 + 0.4 * share)


def _candidates_for(run: _Run, group: _Group, refs: dict, history: _History) -> tuple[list[dict], bool, set[str]]:
    """(candidates best first, whether the best one rests on a strong source, keys that could not be resolved)."""
    contribs: dict[int, list[tuple[str, float, str]]] = {}
    wps: dict[int, dict] = {}
    run.resolver.unknown.clear()
    for ref in refs.values():
        share = min(1.0, _union_seconds(ref.intervals) / group.seconds) if group.seconds else 0.0
        if ref.kind == "wp":
            wp = ref.wp
        else:
            wp = run.resolver.get(ref.kind, ref.value)
        if wp is None:
            continue
        wps.setdefault(wp["id"], wp)
        contribs.setdefault(wp["id"], []).append((ref.source, _contribution(ref.source, share), ref.reason))
    for wp, source, score, reason in history.candidates(group.ctx_key, group.facets):
        wps.setdefault(wp["id"], wp)
        contribs.setdefault(wp["id"], []).append((source, score, reason))
    unresolved = set(run.resolver.unknown)

    out: list[dict] = []
    strong_ids: set[int] = set()
    for wp_id, items in contribs.items():
        wp = run.op_state.with_flags(wps[wp_id])
        miss = 1.0
        for _, c, _ in items:
            miss *= 1.0 - min(c, 0.99)
        score = evidence = 1.0 - miss
        bonus, bonus_reasons = run.op_state.bonus(wp_id)
        score += bonus
        reasons = [r for _, _, r in sorted(items, key=lambda it: -it[1])] + bonus_reasons
        sources = {s for s, _, _ in items}
        if not sources & STRONG:
            score = min(score, NOT_STRONG_CAP)
        if wp.get("status_closed"):
            score *= CLOSED_FACTOR
            reasons.append("work package is closed")
        score = _cap_blocked(wp, score, reasons)
        if (sources <= WEAK and evidence < WEAK_DROP_BELOW
                and (wp.get("in_scope") is False or wp.get("can_log_time") is False)):
            continue  # a tab / history / family guess at a package a push would block: noise, not a suggestion (the
            #           "assigned to me" bonus is no evidence, so it cannot lift the guess over the line)
        out.append(_candidate(wp, min(score, 0.99), reasons))
        if sources & STRONG:
            strong_ids.add(wp_id)

    out.sort(key=lambda c: (-c["score"], c["wp_id"]))
    out = out[:MAX_CANDIDATES]
    return out, bool(out and out[0]["wp_id"] in strong_ids), unresolved


def _cap_blocked(wp: dict, score: float, reasons: list[str]) -> float:
    """SPEC 7.7: a package a push would refuse (outside the allowed projects, or no right to log time on it) never
    reaches the bulk-accept threshold, whatever the evidence; ``reasons`` gets the warning."""
    if wp.get("in_scope") is False:
        score = min(score, OUT_OF_SCOPE_CAP)
        reasons.append("outside the allowed OpenProject projects (push would be blocked)")
    if wp.get("can_log_time") is False:  # in scope, but the role cannot log time: a push refuses it just the same
        score = min(score, OUT_OF_SCOPE_CAP)
        reasons.append("your role cannot log time on it (push would be blocked)")
    return score


def _candidate(wp: dict, score: float, reasons: list[str]) -> dict:
    project = wp.get("project") if isinstance(wp.get("project"), dict) else {}
    return {"wp_id": wp["id"], "wp_key": wp.get("key"), "subject": wp.get("subject"), "score": round(score, 2),
            "reasons": reasons, "status": wp.get("status"), "status_closed": bool(wp.get("status_closed")),
            "in_scope": wp.get("in_scope"), "can_log_time": wp.get("can_log_time"), "project": project.get("name")}


def _suggestion(group: _Group, candidates: list[dict], top_strong: bool, unresolved: set[str]) -> dict:
    app = group.facets.get("app")
    permanent = True
    if app == "meeting":
        clause, permanent = meeting_clause(group.facets)
    else:
        clause = context_clause(group.facets)
    label = group.label
    if group.branch:
        clause = {**clause, "branch": group.branch}
        label = f"{label} · {_short(group.branch, 60)}"
    ident = hashlib.sha1(json.dumps([group.ctx_key, group.track, clause], sort_keys=True).encode()).hexdigest()[:12]
    top = candidates[0] if candidates else None
    item = {"kind": "context", "id": ident, "ctx_key": group.ctx_key, "label": label, "clause": clause,
            "track": group.track, "seconds": int(round(group.seconds)), "permanent": permanent,
            "strong": bool(top and top["score"] >= STRONG_SCORE and top_strong), "candidates": candidates}
    if unresolved:
        item["unresolved_keys"] = sorted(unresolved)
    link = _branch_link(group)
    if link is not None:
        item["branch_link"] = link
    return item


def _branch_link(group: _Group) -> dict | None:
    """``{"repo_path", "branch", "wp_hint": None}`` when the group is one branch of one repository ("Link this branch")."""
    if not group.branch:
        return None
    repos = {f.get("repo_path") for _s, _e, f in group.slices}
    repo = next(iter(repos)) if len(repos) == 1 else None
    if not isinstance(repo, str) or not rules_mod.branch_linkable(repo, group.branch):
        return None
    return {"repo_path": repo, "branch": group.branch, "wp_hint": None}


# --------------------------------------------------------------------------- suggest-only rules (action "suggest")


class _RuleGroup:
    """The unassigned time of one context that a suggest-only rule wins, through one of its clauses."""

    def __init__(self, rule: dict, clause: dict, ctx_key: str, track: str, label: str, facets: dict):
        self.rule, self.clause, self.ctx_key, self.track, self.label, self.facets = rule, clause, ctx_key, track, label, facets
        self.ranges: list[dict] = []
        self.days: dict[str, float] = {}
        self.seconds = 0.0

    def add(self, start: float, end: float, day: str) -> None:
        last = self.ranges[-1] if self.ranges else None
        if last is not None and abs(last["end"] - start) < 1e-6:
            last["end"] = end
        else:
            self.ranges.append({"start": start, "end": end, "track": self.track})
        self.days[day] = self.days.get(day, 0.0) + (end - start)
        self.seconds += end - start


def _rule_clause(rule: dict, facets: dict) -> dict | None:
    """The clause of ``rule`` that wins for ``facets`` (the best-ranked matching one, as the resolver picks it)."""
    subj, best = rules_mod.subjects(facets), None
    for clause in rule.get("clauses") or []:
        cc = rules_mod._compile_clause(clause)  # noqa: SLF001 - the one clause compiler
        if cc is not None and rules_mod._clause_ok(cc, subj):  # noqa: SLF001
            key = rules_mod._winner_key(rule, cc)  # noqa: SLF001
            if best is None or key > best[0]:
                best = (key, clause)
    return best[1] if best else None


def _narrowed_clause(context: dict, rule_clause: dict) -> dict:
    """What a day assignment of this suggestion selects: the context AND the rule's clause (a rule on a branch must not
    take the context's other branches). Facets both name keep the context's condition, which the slices satisfy, and so
    the rule's too; when the result would be too long, the rule's own clause."""
    merged = dict(context)
    for facet, matcher in rule_clause.items():
        merged.setdefault(facet, matcher)
    try:
        rules_mod.validate_clauses([merged], 1)
    except ValueError:
        return dict(rule_clause)
    return merged


def _split_suggest_rules(conn, slices: list[dict], cfg: dict) -> tuple[list[dict], list[_RuleGroup]]:
    """(the slices no suggest-only rule takes, the groups of those it does). A slice whose rule winner is a suggest-only rule
    is unassigned (the resolver never assigns for it); it is offered as that rule's suggestion and not as a context of its own."""
    try:
        every = rules_mod.load_rules(conn)
    except Exception as exc:  # noqa: BLE001 - no rules: nothing to split
        log.warning("rules could not be read for suggestions: %s", type(exc).__name__)
        return slices, []
    if not any(r["enabled"] and r["action"] == "suggest" for r in every):
        return slices, []
    ruleset = rules_mod.RuleSet(every)
    winners: dict[tuple, Any] = {}
    rest: list[dict] = []
    groups: dict[tuple, _RuleGroup] = {}
    for s in slices:
        facets = s.get("facets") or {}
        if (s.get("kind") != "active" or s.get("assignment") is not None or s.get("pushed") or s.get("billable") is False
                or facets.get("app") in NOT_COUNTED or s.get("app") in NOT_COUNTED):
            rest.append(s)
            continue
        start, end = float(s["start"]), float(s["end"])
        day = s.get("day") or timeutil.local_day(start)
        fk = (json.dumps(facets, sort_keys=True, default=str), day)
        if fk not in winners:
            rule = ruleset.find(facets, day)
            winners[fk] = (rule, _rule_clause(rule, facets)) if rule is not None and rule["action"] == "suggest" else None
        hit = winners[fk]
        if hit is None or hit[1] is None or end <= start:
            rest.append(s)
            continue
        rule, clause = hit
        key = (rule["id"], json.dumps(clause, sort_keys=True), s.get("ctx_key"), s.get("track") or "foreground")
        g = groups.get(key)
        if g is None:
            g = groups[key] = _RuleGroup(rule, clause, s.get("ctx_key") or "", key[3], s.get("label") or "", dict(facets))
        g.add(start, end, day)
    return rest, [g for g in groups.values() if g.seconds >= MIN_RULE_S]


def _rule_suggestion(run: "_Run", g: _RuleGroup) -> dict:
    rule = g.rule
    wp = rule["wp"] or {}
    base = run.op_state.with_flags({"id": wp.get("id"), "key": wp.get("key"), "subject": wp.get("subject"), "status": None,
                                    "status_closed": False, "project": {"name": wp.get("project_name")},
                                    "in_scope": None, "can_log_time": None})
    name = rule.get("name") or "#%d" % rule["id"]
    reasons = [f"your suggest-only rule \"{_short(name, 60)}\" names it"]
    cand = _candidate(base, _cap_blocked(base, RULE_SCORE, reasons), reasons)
    clause = _narrowed_clause(context_clause(g.facets), g.clause)
    ident = hashlib.sha1(json.dumps(["rule", rule["id"], g.ctx_key, g.track, clause], sort_keys=True).encode()).hexdigest()[:12]
    return {"kind": "rule", "id": ident, "rule_id": rule["id"], "rule_name": rule.get("name") or "", "ctx_key": g.ctx_key,
            "label": g.label, "clause": clause, "track": g.track, "seconds": int(round(g.seconds)), "permanent": False,
            "strong": False, "candidates": [cand],
            "days": {d: round(s, 3) for d, s in sorted(g.days.items())},
            "ranges": [{"start": r["start"], "end": r["end"], "track": r["track"]} for r in g.ranges]}


def _group_suggestion(run: _Run, group: _Group, evidence: list[dict], tabs: list, history: _History,
                      op_host: str | None, agent_spans: list[dict] | None = None) -> dict:
    refs: dict = {}
    pr_urls: dict[str, list] = {}
    _facet_refs(group, run.cfg, op_host, refs, pr_urls)
    _pr_refs(run, pr_urls, refs)
    _evidence_refs(group, evidence, refs)
    _tab_refs(group, tabs, refs)
    agents = _agent_refs(group, agent_spans or [], refs, run.cfg)
    candidates, top_strong, unresolved = _candidates_for(run, group, refs, history)
    item = _suggestion(group, candidates, top_strong, unresolved)
    if agents:
        item["agent_sessions"] = agents
    return item


def suggestions(conn, cfg: dict, day_from: str, day_to: str, op=None, *, now: float | None = None,
                timeline: Callable | None = None, pr_lookup: Callable | None = None) -> list[dict]:
    """SPEC 7.7: ``[{kind, id, ctx_key, label, clause, track, seconds, permanent, strong, candidates[]}]`` for the
    unassigned contexts of at least five minutes in ``[day_from, day_to]``, plus calendar block suggestions
    (``kind: "block"``). Candidates: ``{wp_id, wp_key, subject, score, reasons[], status, status_closed, in_scope,
    can_log_time, project}`` (``in_scope`` / ``can_log_time`` are ``None`` when unknown; ``False`` caps the score at
    0.5, so a package a push would block is never "strong" nor bulk-accepted). ``op`` is an ``OpenProjectClient`` (or
    any object with its read methods) and is optional. Strong suggestions (top score >= 0.8 from a strong source)
    come first. NEVER applies anything. Never raises."""
    try:
        return _suggestions(conn, cfg, day_from, day_to, op, now, timeline, pr_lookup)
    except Exception as exc:  # noqa: BLE001 - never raise into the server
        log.warning("suggestions failed: %s", type(exc).__name__)
        return []


def _suggestions(conn, cfg, day_from, day_to, op, now, timeline, pr_lookup) -> list[dict]:
    now = time.time() if now is None else now
    timeline = timeline or _default_timeline
    lo, hi = timeutil.day_bounds(day_from)[0], timeutil.day_bounds(day_to)[1]
    hist_from = timeutil.add_days(day_from, -HISTORY_DAYS)
    all_slices = timeline(conn, cfg, hist_from, day_to)
    target = [s for s in all_slices if lo <= float(s["start"]) < hi]
    history = _History()
    for s in all_slices:
        history.add(s)

    run = _Run(conn, cfg, op, now, pr_lookup)
    op_host = _op_host(cfg)
    rest, rule_groups = _split_suggest_rules(conn, target, cfg)
    groups = _group_unassigned(rest, cfg)
    out: list[dict] = []
    rule_items: list[dict] = []
    if rule_groups:
        try:
            run.op_state.check_flags((g.rule["wp"] or {}).get("id") for g in rule_groups)
        except Exception as exc:  # noqa: BLE001 - the candidates are simply scored without the flags
            log.warning("work package flag prefetch failed: %s", type(exc).__name__)
        for g in sorted(rule_groups, key=lambda g: -g.seconds):
            try:
                rule_items.append(_rule_suggestion(run, g))
            except Exception as exc:  # noqa: BLE001 - one bad rule must not hide the others
                log.warning("suggest-only rule suggestion failed: %s", type(exc).__name__)
    if groups:
        try:  # history candidates carry no scope flags: one batched read tells which ones a push would block
            run.op_state.check_flags(wp["id"] for g in groups for wp, _s, _sc, _r in history.candidates(g.ctx_key, g.facets))
        except Exception as exc:  # noqa: BLE001 - an optimisation: the candidates are simply scored without the flags
            log.warning("work package flag prefetch failed: %s", type(exc).__name__)
        evidence = gitevidence.evidence_in_range(conn, lo - EVIDENCE_WINDOW_S, hi + EVIDENCE_WINDOW_S)
        tabs = _load_tabs(conn, cfg, lo, hi)
        spans = [] if agent_sessions.ignored(cfg) else agent_sessions.spans_between(conn, lo, hi, now=now)
        for group in groups:
            try:
                out.append(_group_suggestion(run, group, evidence, tabs, history, op_host, spans))
            except Exception as exc:  # noqa: BLE001 - one bad context must not hide the others
                log.warning("suggestion for one context failed: %s", type(exc).__name__)
                out.append(_suggestion(group, [], False, set()))
    out.sort(key=lambda s: (not s["strong"], -s["seconds"]))

    def title_candidates(title: str) -> list[dict]:
        sig = calendar_ics.title_signature(title)
        if not sig:
            return []
        found = history.candidates("", {"app": "meeting", "meeting": title})
        run.op_state.check_flags(wp["id"] for wp, _s, _sc, _r in found)
        cands = []
        for wp, _, score, reason in found:
            wp, reasons = run.op_state.with_flags(wp), [reason]
            cands.append(_candidate(wp, _cap_blocked(wp, min(score, NOT_STRONG_CAP), reasons), reasons))
        return cands

    try:
        blocks = calendar_ics.calendar_block_suggestions(conn, cfg, day_from, day_to, now=now, timeline=lambda *a: target,
                                                         candidates_for=title_candidates)
    except Exception as exc:  # noqa: BLE001 - calendar problems must not hide the context suggestions
        log.warning("calendar block suggestions failed: %s", type(exc).__name__)
        blocks = []
    return rule_items + out + blocks


# --------------------------------------------------------------------------- rule conflict warnings


def _hint_points_elsewhere(hint: dict, wp_id: int | None, wp_key: str | None, key_to_id: Callable[[str], int | None]) -> bool:
    """True when a hint certainly names a work package other than the rule's one."""
    if hint["kind"] == "key":
        if wp_key:
            return hint["value"].upper() != wp_key.upper()
        known_id = key_to_id(hint["value"])
        return known_id is not None and wp_id is not None and known_id != wp_id
    return wp_id is not None and int(hint["value"]) != wp_id


def rule_conflict_warnings(conn, cfg: dict, rules: Iterable[dict], *, day_from: str | None = None, day_to: str | None = None,
                           now: float | None = None, timeline: Callable | None = None) -> dict[int, list[str]]:
    """``{rule_id: [warning, ...]}`` (only rules that have any) for the SPEC 7.6 ``warnings`` of a rule:

    * its work package differs from a STRONG hint (branch key, OpenProject URL) on the very slices it assigns, e.g.
      branch ``apex-18`` while the rule assigns APEX-17; reported when at least five minutes disagree;
    * it matches the generic meeting title ``Call`` (text identical to ``rules.rule_warnings``, so merging the two
      lists by string never duplicates it).

    Looks at the last 30 days unless a range is given. Never raises."""
    try:
        rules = [r for r in rules if isinstance(r, dict) and r.get("id") is not None]
        out: dict[int, list[str]] = {}
        for rule in rules:
            for text in _call_warnings(rule):
                out.setdefault(rule["id"], []).append(text)
        assign_rules = [r for r in rules if r.get("action", "assign") == "assign" and r.get("enabled", True) and r.get("wp")]
        if not assign_rules:
            return out
        try:
            _branch_conflicts(conn, cfg, assign_rules, out, day_from, day_to, now, timeline)
        except Exception as exc:  # noqa: BLE001 - keep the generic-title warnings already collected
            log.warning("rule conflict check failed: %s", type(exc).__name__)
        return out
    except Exception as exc:  # noqa: BLE001 - never raise into the server
        log.warning("rule conflict check failed: %s", type(exc).__name__)
        return {}


def _branch_conflicts(conn, cfg: dict, assign_rules: list[dict], out: dict[int, list[str]], day_from: str | None,
                      day_to: str | None, now: float | None, timeline: Callable | None) -> None:
    now = time.time() if now is None else now
    day_to = day_to or timeutil.local_day(now)
    day_from = day_from or timeutil.add_days(day_to, -30)
    by_rule: dict[int, list[dict]] = {}
    for s in (timeline or _default_timeline)(conn, cfg, day_from, day_to):
        a = s.get("assignment")
        if a and a.get("source") == "rule" and a.get("rule_id") is not None:
            by_rule.setdefault(a["rule_id"], []).append(s)
    op_host = _op_host(cfg)

    def key_to_id(key: str) -> int | None:
        cached = _cache_get(conn, f"opkey:{key}", KEY_HIT_TTL_S, now)
        wp = cached.get("wp") if isinstance(cached, dict) else None
        return wp.get("id") if isinstance(wp, dict) else None

    for rule in assign_rules:
        wp = rule["wp"]
        wp_id = wp.get("id") if isinstance(wp.get("id"), int) else None
        wp_key = wp.get("key") if isinstance(wp.get("key"), str) else None
        mismatch: dict[tuple[str, str], list] = {}
        for s in by_rule.get(rule["id"], []):
            facets = s.get("facets") or {}
            secs = float(s["end"]) - float(s["start"])
            seen: set[tuple[str, str]] = set()
            for name in ("branch", "url"):
                text = _facet_str(facets, name)
                if text is None or (name == "url" and not _is_op_host(facets.get("host") or facets.get("domain"), op_host)):
                    continue
                for h in gitevidence.extract_hints(text, source=name, cfg=cfg):
                    if (h["kind"], h["value"]) in seen:
                        continue
                    seen.add((h["kind"], h["value"]))
                    if _hint_points_elsewhere(h, wp_id, wp_key, key_to_id):
                        entry = mismatch.setdefault((h["kind"], h["value"]), [0.0, name, text])
                        entry[0] += secs
        target = wp_key or (f"#{wp_id}" if wp_id else "its work package")
        for (kind, value), (secs, name, text) in sorted(mismatch.items(), key=lambda kv: -kv[1][0]):
            if secs < RULE_CONFLICT_MIN_S:
                continue
            label = value if kind == "key" else f"#{value}"
            where = f"branch {_short(text)}" if name == "branch" else "the page URL"
            out.setdefault(rule["id"], []).append(
                f"{_fmt_dur(secs)} of the time this rule assigns to {target} has {where} pointing at {label}")


def _call_warnings(rule: dict) -> list[str]:
    """Generic-title warnings: ``rules.rule_warnings`` (one source of truth)."""
    return [str(w) for w in rules_mod.rule_warnings(rule)]
