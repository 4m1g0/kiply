"""Permanent assignment rules and one-off manual assignments (docs/SPEC.md §3, §4.3, §7.5, §7.6).

Design notes (the WHY):

* A rule is a *set of clauses* (OR); a clause is an AND of per-facet conditions. Matching is done on the
  facets that ``enrich`` produced for a window, never on window ids or timestamps: that is what makes an
  assignment *permanent* (tomorrow's new rows have the same facets, hence the same work package).
* No regular expressions anywhere: patterns are user-controlled and subjects are attacker-controlled
  (window titles), so only equality / prefix / contains / ``fnmatch`` globs exist, subjects are cut to
  300 characters and values to 200.
* Matching is compiled once per rule set (``RuleSet``): the resolver resolves every distinct context of a
  day against up to 500 rules, so the hot path avoids re-parsing clauses and indexes clauses by ``app``.
* Every write bumps a process-wide generation counter that the resolver includes in its cache keys, and
  every multi-statement change runs inside one transaction (``_txn``), so a half-applied "replace this
  clause" can never be observed.
* Rule *history is preserved*: reassigning a context "from Monday" closes the old rule the day before
  instead of rewriting the past (``update_rule`` / ``upsert_rule_for_clauses``).
"""

from __future__ import annotations

import copy
import fnmatch
import functools
import itertools
import json
import math
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterable, Mapping

from . import timeutil

# --------------------------------------------------------------------------- constants

#: Specificity rank per facet (SPEC §3). ``app_id``, ``profile`` and ``remote`` are not ranked by the SPEC
#: table: they are placed with the facets of comparable stability (see the report of deviations).
FACET_RANK: dict[str, int] = {
    "app": 0, "track": 0,
    "project": 1, "domain": 1, "chat": 1, "channel": 1, "cwd": 1, "wm_class": 1, "app_id": 1, "pwa": 1,
    "section": 1, "meeting_app": 1,
    "branch": 2, "team": 2, "repo_path": 2, "host": 2, "browser_label": 2, "profile": 2, "remote": 2,
    "url": 3, "file": 3, "page_title": 3, "title": 3, "meeting": 3, "command": 3, "subject": 3, "to": 3,
}
#: Facet names a clause may use. ``pid`` (changes at every restart) and ``wp_hints`` (not matchable) are excluded.
FACET_NAMES = frozenset(FACET_RANK)
OP_WEIGHTS: dict[str, int] = {"equals": 3, "prefix": 2, "contains": 1, "glob": 1}

MAX_VALUE_LEN = 200
MAX_CLAUSES = 20           # clauses one assign call (upsert / matching_ranges) may carry
MAX_CONDITIONS = 8
MAX_RULES = 500
MIN_PATTERN_LEN = 2
SUBJECT_MAX = 300
MAX_CLAUSES_APPENDED = 50  # cap of clauses in ONE RULE (upsert appends up to it; create/update/preview accept it)
MAX_SERVER_RANGES = 20000  # manual ranges the server itself computes from clauses + scope (clients may send 1000)
MAX_CLIENT_RANGES = 1000
MAX_COMMENT_LEN = 255
MAX_NAME_LEN = 200
ORIGINS = ("manual", "suggestion", "window-group", "branch")
TRACKS = ("any", "foreground", "meeting")
#: What a rule does with the time it wins. ``suggest`` never assigns: its time stays unassigned (and billable) and is
#: offered as a suggestion for its work package (suggest.py). Manual assignments and POST /api/assign know only the first two.
RULE_ACTIONS = ("assign", "ignore", "suggest")
ASSIGN_ACTIONS = ("assign", "ignore")
#: Branches that are never "merged into the default branch": they ARE the default branch (gitevidence watches the others).
DEFAULT_BRANCHES = ("main", "master", "dev", "develop")
END_REASONS = ("merged", "deleted")

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_GLOB_WILDCARDS = frozenset("*?")

#: Sentinel: ``update_rule(..., from_day=TODAY)`` (the default) means "start the change today".
TODAY: Any = object()

_generation = 0
_gen_lock = threading.Lock()
_sp_counter = itertools.count(1)


class RuleNotFound(KeyError):
    """No rule with that id."""


def generation() -> int:
    """Process-wide counter bumped by every rules write (the resolver keys its caches on it)."""
    return _generation


def _bump() -> None:
    global _generation
    with _gen_lock:
        _generation += 1


# --------------------------------------------------------------------------- matching


@functools.lru_cache(maxsize=4096)
def _glob_rx(pattern: str) -> re.Pattern:
    # fnmatch.translate yields a bounded, non-backtracking-explosive pattern (collapsed '*' runs).
    return re.compile(fnmatch.translate(pattern))


def _strip_scheme(value: str) -> str:
    return _SCHEME_RE.sub("", value, count=1)


def _parse_matcher(matcher: Any) -> tuple[str, str] | None:
    if isinstance(matcher, str):
        return "equals", matcher
    if isinstance(matcher, dict):
        op, value = matcher.get("op"), matcher.get("value")
        if isinstance(op, str) and op in OP_WEIGHTS and isinstance(value, str):
            return op, value
    return None


def _compile_condition(facet: str, matcher: Any):
    """-> (facet, op, value, regex|None, is_url, value+'/'|None) or None when it can never match."""
    parsed = _parse_matcher(matcher)
    if parsed is None or not isinstance(facet, str):
        return None
    op, value = parsed
    is_url = facet == "url"
    v = value.casefold()
    if is_url:
        v = _strip_scheme(v)
        if op in ("equals", "prefix"):
            v = v.rstrip("/")
    if not v:
        return None  # an empty pattern would match everything (prefix/contains) - refuse, fail closed
    rx = None
    if op == "glob":
        try:
            rx = _glob_rx(v)
        except re.error:  # pragma: no cover - fnmatch.translate output always compiles
            return None
    return (facet, op, v, rx, is_url, v + "/" if (is_url and op == "prefix") else None)


class _CClause:
    __slots__ = ("conds", "rank", "n", "weight", "vlen", "app_equals")

    def __init__(self, conds, rank, n, weight, vlen, app_equals):
        self.conds, self.rank, self.n, self.weight, self.vlen, self.app_equals = conds, rank, n, weight, vlen, app_equals


def _compile_clause(clause: Any) -> _CClause | None:
    if not isinstance(clause, dict) or not clause:
        return None
    conds = []
    rank = weight = vlen = 0
    app_equals = None
    for facet, matcher in clause.items():
        cond = _compile_condition(facet, matcher)
        if cond is None:
            return None
        conds.append(cond)
        rank = max(rank, FACET_RANK.get(facet, 3))
        weight += OP_WEIGHTS[cond[1]]
        vlen += len(cond[2])
        if facet == "app" and cond[1] == "equals":
            app_equals = cond[2]
    return _CClause(tuple(conds), rank, len(conds), weight, vlen, app_equals)


def subjects(facets: Mapping[str, Any]) -> dict[str, str]:
    """Casefolded, truncated string view of the scalar facets (``wp_hints`` and non-scalars are not matchable)."""
    out: dict[str, str] = {}
    for key, value in facets.items():
        if key == "wp_hints" or value is None or isinstance(value, (dict, list, tuple, set)):
            continue
        text = (value if isinstance(value, str) else str(value))[:SUBJECT_MAX].casefold()
        if key == "url":
            text = _strip_scheme(text)
        out[key] = text
    return out


def _cond_ok(cond, subj: Mapping[str, str]) -> bool:
    facet, op, value, rx, is_url, value_slash = cond
    text = subj.get(facet)
    if text is None:
        return False
    if op == "equals":
        return (text.rstrip("/") == value) if is_url else text == value
    if op == "prefix":
        if is_url:
            text = text.rstrip("/")
            return text == value or text.startswith(value_slash)
        return text.startswith(value)
    if op == "contains":
        return value in text
    return rx.match(text) is not None


def _clause_ok(cc: _CClause, subj: Mapping[str, str]) -> bool:
    for cond in cc.conds:
        if not _cond_ok(cond, subj):
            return False
    return True


def clause_matches(clause: Mapping[str, Any], facets: Mapping[str, Any]) -> bool:
    """True when every condition of ``clause`` holds for ``facets`` (AND). Invalid clauses never match."""
    cc = _compile_clause(clause)
    return cc is not None and _clause_ok(cc, subjects(facets))


def _truthy(value: Any) -> bool:
    return bool(value) and value not in ("0", "false", "False")


def _winner_key(rule: Mapping[str, Any], cc: _CClause) -> tuple:
    """The winner sort key of ``cc`` (a clause of ``rule``): ``(priority, max facet rank, number of conditions, sum of
    op weights, total length of the condition values, created_at, id)``.

    Everything after the op weights is *immutable*: the value length makes a longer (narrower) prefix beat a shorter
    one, and the age of the rule breaks exact ties. ``updated_at`` is deliberately NOT part of it: a rename, a toggle,
    an append or the closing half of a split rewrite it, and a key that every write can change would silently
    re-attribute time on days that overlap."""
    return (int(rule.get("priority") or 0), cc.rank, cc.n, cc.weight, cc.vlen,
            float(rule.get("created_at") or 0), int(rule.get("id") or 0))


class RuleSet:
    """Compiled rules for fast winner lookup. Build once, call :meth:`find` per distinct context.

    The winner sort key is :func:`_winner_key`; entries are pre-sorted by it so the first match in a bucket wins.
    """

    def __init__(self, rules: Iterable[Mapping[str, Any]]):
        by_app: dict[str, list] = {}
        generic: list = []
        for rule in rules:
            if not _truthy(rule.get("enabled", True)):
                continue
            af, au = rule.get("applies_from"), rule.get("applies_until")
            for clause in rule.get("clauses") or []:
                cc = _compile_clause(clause)
                if cc is None:
                    continue
                entry = (_winner_key(rule, cc), cc, rule, af, au)
                if cc.app_equals is not None:
                    by_app.setdefault(cc.app_equals, []).append(entry)
                else:
                    generic.append(entry)
        for bucket in list(by_app.values()) + [generic]:
            bucket.sort(key=lambda e: e[0], reverse=True)
        self._by_app, self._generic = by_app, generic

    def find(self, facets: Mapping[str, Any], day: str | None):
        subj = subjects(facets)
        best = None
        for bucket in (self._by_app.get(subj.get("app")), self._generic):
            if not bucket:
                continue
            for entry in bucket:
                if best is not None and entry[0] <= best[0]:
                    break
                if day is not None and ((entry[3] and day < entry[3]) or (entry[4] and day > entry[4])):
                    continue
                if _clause_ok(entry[1], subj):
                    best = entry
                    break
        return best[2] if best else None


def find_rule(rules: Iterable[Mapping[str, Any]], facets: Mapping[str, Any], day: str | None):
    """The winning enabled rule for ``facets`` on local ``day`` (``applies_from <= day <= applies_until``) or None."""
    return RuleSet(rules).find(facets, day)


# --------------------------------------------------------------------------- validation


def _validate_condition(facet: Any, matcher: Any) -> None:
    if not isinstance(facet, str) or facet not in FACET_NAMES:
        raise ValueError("unknown facet name %r" % (str(facet)[:40],))
    if isinstance(matcher, dict):
        if set(matcher) - {"op", "value"}:
            raise ValueError("condition on %s has unexpected keys" % facet)
        op, value = matcher.get("op"), matcher.get("value")
    else:
        op, value = "equals", matcher
    if not isinstance(op, str) or op not in OP_WEIGHTS:
        raise ValueError("condition on %s has an unknown operator" % facet)
    if not isinstance(value, str) or not value:
        raise ValueError("condition on %s needs a non-empty text value" % facet)
    if len(value) > MAX_VALUE_LEN:
        raise ValueError("condition value on %s is longer than %d characters" % (facet, MAX_VALUE_LEN))
    if op in ("contains", "glob") and len(value.strip()) < MIN_PATTERN_LEN:
        raise ValueError("%s values on %s need at least %d characters" % (op, facet, MIN_PATTERN_LEN))
    if op == "glob" and not (set(value) - _GLOB_WILDCARDS):
        raise ValueError("a glob on %s must contain literal characters" % facet)
    if _compile_condition(facet, {"op": op, "value": value}) is None:
        raise ValueError("condition on %s matches nothing useful" % facet)


def validate_clauses(clauses: Any, max_clauses: int = MAX_CLAUSES_APPENDED) -> None:
    """Raise ``ValueError`` unless ``clauses`` is a valid rule clause list (limits and allowlist of SPEC §3).

    ``max_clauses`` defaults to the cap of a stored rule (50: upsert grows a rule up to it, so every rule the app
    builds can be edited, previewed and restored). One assign call passes ``MAX_CLAUSES`` (20)."""
    if not isinstance(clauses, list) or not clauses:
        raise ValueError("clauses must be a non-empty list")
    if len(clauses) > max_clauses:
        raise ValueError("a rule may have at most %d clauses" % max_clauses
                         if max_clauses == MAX_CLAUSES_APPENDED else
                         "at most %d clauses per request" % max_clauses)
    for clause in clauses:
        if not isinstance(clause, dict) or not clause:
            raise ValueError("every clause must be a non-empty object")
        if len(clause) > MAX_CONDITIONS:
            raise ValueError("a clause may have at most %d conditions" % MAX_CONDITIONS)
        for facet, matcher in clause.items():
            _validate_condition(facet, matcher)


# --------------------------------------------------------------------------- clause algebra (identity / subsumption)


def clause_key(clause: Mapping[str, Any]):
    """Canonical hashable form of a clause (plain strings and ``equals`` objects are identical)."""
    cc = _compile_clause(dict(clause))
    if cc is None:
        return ("invalid", json.dumps(clause, sort_keys=True, default=str))
    return tuple(sorted((c[0], c[1], c[2]) for c in cc.conds))


def _implies(spec, gen) -> bool:
    """Does condition ``spec`` (of the narrower clause) imply condition ``gen`` (of the broader one)?"""
    _, sop, sval, _, is_url, _ = spec
    _, gop, gval, grx, _, _ = gen
    if gop == "equals":
        return sop == "equals" and sval == gval
    if gop == "prefix":
        if sop not in ("equals", "prefix"):
            return False
        return sval == gval or sval.startswith(gval + "/") if is_url else sval.startswith(gval)
    if gop == "contains":
        return sop in ("equals", "prefix", "contains") and gval in sval
    # glob
    if sop == "glob":
        return sval == gval
    if sop == "equals":
        return grx.match(sval) is not None
    return False


def clause_subsumes(general: Mapping[str, Any], specific: Mapping[str, Any]) -> bool:
    """True when every slice matched by ``specific`` is also matched by ``general`` (sound, not complete)."""
    g, s = _compile_clause(dict(general)), _compile_clause(dict(specific))
    if g is None or s is None:
        return False
    by_facet = {c[0]: c for c in s.conds}
    for gc in g.conds:
        sc = by_facet.get(gc[0])
        if sc is None or not _implies(sc, gc):
            return False
    return True


def clause_summary(clause: Mapping[str, Any]) -> str:
    """Short human text of a clause for default rule names (``app=vscode, project=atlas``)."""
    parts = []
    for facet, matcher in clause.items():
        parsed = _parse_matcher(matcher)
        if parsed is None:
            continue
        op, value = parsed
        parts.append("%s=%s" % (facet, value) if op == "equals" else "%s %s %s" % (facet, op, value))
    return ", ".join(parts)[:80]


_GENERIC_MEETING_TITLES = ("Call", "Meeting")


def rule_warnings(rule: Mapping[str, Any]) -> list[str]:
    """Non-blocking warnings shown next to a rule (SPEC §7.6)."""
    out: list[str] = []
    for title in _GENERIC_MEETING_TITLES:
        probe = {"app": "meeting", "track": "meeting", "meeting_app": "teams", "meeting": title}
        for clause in rule.get("clauses") or []:
            if isinstance(clause, dict) and clause_matches(clause, probe):
                out.append("matches generic '%s' meetings" % title)
                break
    return out


# --------------------------------------------------------------------------- storage helpers


@contextmanager
def _txn(conn: sqlite3.Connection):
    """One atomic unit: BEGIN IMMEDIATE, or a SAVEPOINT when the caller already holds a transaction."""
    if conn.in_transaction:
        name = "kiply_sp_%d" % next(_sp_counter)
        conn.execute("SAVEPOINT " + name)
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK TO " + name)
            conn.execute("RELEASE " + name)
            raise
        else:
            conn.execute("RELEASE " + name)
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")


_RULE_SQL = ("SELECT id,name,enabled,action,wp_id,wp_key,wp_subject,project_id,project_name,clauses,priority,"
             "activity_id,comment,applies_from,applies_until,origin,created_at,updated_at,until_branch FROM rules")
_ZERO_STATS = {"seconds_30d": 0, "last_matched_ts": 0}


def _row_rule(row) -> dict:
    try:
        clauses = json.loads(row["clauses"])
        if not isinstance(clauses, list):
            clauses = []
    except (TypeError, ValueError):
        clauses = []
    wp = None
    if row["wp_id"] is not None:
        wp = {"id": row["wp_id"], "key": row["wp_key"], "subject": row["wp_subject"],
              "project_id": row["project_id"], "project_name": row["project_name"]}
    return {"id": row["id"], "name": row["name"], "enabled": bool(row["enabled"]), "action": row["action"], "wp": wp,
            "clauses": clauses, "priority": row["priority"], "activity_id": row["activity_id"],
            "comment": row["comment"], "applies_from": row["applies_from"], "applies_until": row["applies_until"],
            "origin": row["origin"], "created_at": row["created_at"], "updated_at": row["updated_at"],
            "until_branch": _load_until_branch(row["until_branch"])}


def _load_until_branch(raw: Any) -> dict | None:
    """The stored ``until_branch`` JSON (None when absent or unreadable: a broken value must not hide the rule)."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("repo_path"), str) or not isinstance(value.get("branch"), str):
        return None
    return {"repo_path": value["repo_path"], "branch": value["branch"],
            "base_tip": value.get("base_tip") if isinstance(value.get("base_tip"), str) else None,
            "base_merged": value.get("base_merged") if isinstance(value.get("base_merged"), bool) else None,
            "ended_at": value.get("ended_at") if isinstance(value.get("ended_at"), (int, float)) else None,
            "end_reason": value.get("end_reason") if value.get("end_reason") in END_REASONS else None}


def _dump_until_branch(value: Mapping[str, Any] | None) -> str | None:
    return None if not value else json.dumps(dict(value), sort_keys=True)


def _decorate(rule: dict, stats: Mapping[str, Any] | None = None) -> dict:
    rule["stats"] = dict(stats) if stats else dict(_ZERO_STATS)
    rule["warnings"] = rule_warnings(rule)
    return rule


def load_rules(conn: sqlite3.Connection) -> list[dict]:
    """All rules (plain rule dicts, no stats) ordered by id."""
    return [_row_rule(r) for r in conn.execute(_RULE_SQL + " ORDER BY id")]


def rules_version(conn: sqlite3.Connection) -> tuple[float, int]:
    """``(max(updated_at), count)`` as in SPEC §5.4."""
    row = conn.execute("SELECT coalesce(max(updated_at),0), count(*) FROM rules").fetchone()
    return float(row[0]), int(row[1])


def fingerprint(conn: sqlite3.Connection) -> tuple:
    """Everything that can change a resolution, cheap to compute (cache key for the resolver)."""
    row = conn.execute(
        "SELECT coalesce(max(updated_at),0), count(*), coalesce(max(id),0), total(enabled), total(priority),"
        " total(length(clauses)), total(coalesce(wp_id,0)), total(length(coalesce(applies_from,''))),"
        " total(length(coalesce(applies_until,''))), total(length(action)) FROM rules").fetchone()
    return tuple(row) + (_generation,)


def _check_day(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _DAY_RE.match(value):
        raise ValueError("%s must be a YYYY-MM-DD date or null" % name)
    try:
        timeutil.parse_day(value)
    except ValueError as exc:
        raise ValueError("%s is not a valid date" % name) from exc
    return value


def _clean_comment(comment: Any) -> str | None:
    if comment is None:
        return None
    if not isinstance(comment, str):
        raise ValueError("comment must be text")
    text = " ".join(_CTRL_RE.sub(" ", comment).split())
    if len(text) > MAX_COMMENT_LEN:
        raise ValueError("comment is longer than %d characters" % MAX_COMMENT_LEN)
    return text or None


def _int_or_none(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("%s must be an integer or null" % name)
    return value


def _text_or_none(value: Any, name: str, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("%s must be text or null" % name)
    return value[:limit]


def normalize_wp(wp: Any, action: str) -> dict | None:
    """Work package dict -> ``{id,key,subject,project_id,project_name}``; None for ``ignore``. ``assign`` and ``suggest``
    need one."""
    if action == "ignore":
        return None
    if not isinstance(wp, Mapping):
        raise ValueError("action '%s' needs a work package" % action)
    wid = wp.get("id", wp.get("wp_id"))
    if isinstance(wid, bool) or not isinstance(wid, int) or wid <= 0:
        raise ValueError("work package id must be a positive integer")
    project = wp.get("project") if isinstance(wp.get("project"), Mapping) else {}
    return {"id": wid,
            "key": _text_or_none(wp.get("key", wp.get("wp_key")), "wp.key", 64),
            "subject": _text_or_none(wp.get("subject", wp.get("wp_subject")), "wp.subject", 500),
            "project_id": _int_or_none(wp.get("project_id", project.get("id")), "wp.project_id"),
            "project_name": _text_or_none(wp.get("project_name", project.get("name")), "wp.project_name", 200)}


def _check_action(action: Any, allowed: tuple = ASSIGN_ACTIONS) -> str:
    if action not in allowed:
        raise ValueError("action must be " + " or ".join("'%s'" % a for a in allowed))
    return action


_BRANCH_BAD = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//|/\.|\.lock(?:/|$)")


def valid_branch_name(name: Any) -> bool:
    """A conservative subset of ``git check-ref-format --branch``: what may follow ``refs/heads/`` (no leading ``-``, so a
    name can never be read as an option; no spaces, control characters, ``..``, ``@{`` or glob characters)."""
    return (isinstance(name, str) and 0 < len(name) <= MAX_VALUE_LEN and not name.startswith(("-", "/", "."))
            and not name.endswith(("/", ".")) and name != "@" and _BRANCH_BAD.search(name) is None)


def normalize_until_branch(value: Any) -> dict | None:
    """``until_branch``: ``{"repo_path", "branch"}`` (plus, when a stored rule is sent back whole, the bookkeeping the git
    scanner keeps: ``base_tip``, ``base_merged``, ``ended_at``, ``end_reason``) or None. The rule stops applying once the
    branch is merged into the repository's default branch or deleted (``gitevidence.check_branch_rules``)."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("until_branch must be an object {repo_path, branch} or null")
    if set(value) - {"repo_path", "branch", "base_tip", "base_merged", "ended_at", "end_reason"}:
        raise ValueError("until_branch has unexpected keys")
    repo, branch = value.get("repo_path"), value.get("branch")
    if (not isinstance(repo, str) or not repo.startswith("/") or len(repo) > MAX_VALUE_LEN or _CTRL_RE.search(repo)
            or "/../" in repo + "/" or "/./" in repo + "/"):
        raise ValueError("until_branch.repo_path must be an absolute, normalised path of at most %d characters"
                         % MAX_VALUE_LEN)
    if not valid_branch_name(branch):
        raise ValueError("until_branch.branch is not a valid branch name")
    if branch.casefold() in DEFAULT_BRANCHES:
        raise ValueError("%s is a default branch, which is never merged into itself: link a work branch" % branch)
    tip, merged, ended, reason = (value.get(k) for k in ("base_tip", "base_merged", "ended_at", "end_reason"))
    if tip is not None and not (isinstance(tip, str) and re.fullmatch(r"[0-9a-f]{40,64}", tip)):
        raise ValueError("until_branch.base_tip must be a commit id")
    if merged is not None and not isinstance(merged, bool):
        raise ValueError("until_branch.base_merged must be true, false or null")
    if ended is not None and (isinstance(ended, bool) or not isinstance(ended, (int, float)) or not math.isfinite(ended)):
        raise ValueError("until_branch.ended_at must be a number or null")
    if reason is not None and reason not in END_REASONS:
        raise ValueError("until_branch.end_reason must be merged, deleted or null")
    return {"repo_path": repo, "branch": branch, "base_tip": tip, "base_merged": merged,
            "ended_at": float(ended) if ended is not None else None, "end_reason": reason}


def branch_linkable(repo_path: Any, branch: Any) -> bool:
    """Can a rule be limited to this branch of this repository ("Link this branch")? Not the default branch, not a name
    git would refuse, not a path a clause cannot hold."""
    try:
        normalize_until_branch({"repo_path": repo_path, "branch": branch})
    except ValueError:
        return False
    return True


def branch_clause(repo_path: str, branch: str) -> dict:
    """The clause of a branch link: that branch in that repository, in any app (VS Code, an IDE, a terminal)."""
    return {"repo_path": repo_path, "branch": branch}


def _now(now: float | None) -> float:
    return float(now) if now is not None else time.time()


def _attrs(rule: Mapping[str, Any]) -> tuple:
    wp = rule.get("wp")
    return (rule["action"], wp["id"] if wp else None, rule.get("activity_id"), rule.get("comment"))


def _insert_rule(conn, *, name, enabled, action, wp, clauses, priority, activity_id, comment, applies_from,
                 applies_until, origin, now, created_at=None, until_branch=None) -> int:
    cur = conn.execute(
        "INSERT INTO rules(name,enabled,action,wp_id,wp_key,wp_subject,project_id,project_name,clauses,priority,"
        "activity_id,comment,applies_from,applies_until,origin,created_at,updated_at,until_branch)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (name, 1 if enabled else 0, action,
         wp["id"] if wp else None, wp["key"] if wp else None, wp["subject"] if wp else None,
         wp["project_id"] if wp else None, wp["project_name"] if wp else None,
         json.dumps(clauses, sort_keys=True), priority, activity_id, comment, applies_from, applies_until, origin,
         now if created_at is None else created_at, now, _dump_until_branch(until_branch)))
    return int(cur.lastrowid)


def _write_rule(conn, rule: Mapping[str, Any], now: float) -> None:
    wp = rule.get("wp")
    conn.execute(
        "UPDATE rules SET name=?,enabled=?,action=?,wp_id=?,wp_key=?,wp_subject=?,project_id=?,project_name=?,"
        "clauses=?,priority=?,activity_id=?,comment=?,applies_from=?,applies_until=?,origin=?,updated_at=?,until_branch=?"
        " WHERE id=?",
        (rule["name"], 1 if rule["enabled"] else 0, rule["action"],
         wp["id"] if wp else None, wp["key"] if wp else None, wp["subject"] if wp else None,
         wp["project_id"] if wp else None, wp["project_name"] if wp else None,
         json.dumps(rule["clauses"], sort_keys=True), rule["priority"], rule["activity_id"], rule["comment"],
         rule["applies_from"], rule["applies_until"], rule["origin"], now, _dump_until_branch(rule.get("until_branch")),
         rule["id"]))


def _rule_count(conn) -> int:
    return int(conn.execute("SELECT count(*) FROM rules").fetchone()[0])


def _check_capacity(conn, adding: int = 1) -> None:
    if _rule_count(conn) + adding > MAX_RULES:
        raise ValueError("too many rules (limit %d): delete some old rules first" % MAX_RULES)


def _default_name(clauses: list, action: str, wp: Mapping | None) -> str:
    base = clause_summary(clauses[0]) if clauses else ""
    return (base + (" (+%d more)" % (len(clauses) - 1) if len(clauses) > 1 else ""))[:MAX_NAME_LEN]


# --------------------------------------------------------------------------- rule CRUD


def _with_stats(conn, cfg, rules: list[dict], today: str | None) -> list[dict]:
    stats: Mapping[int, Any] = {}
    if cfg is not None and rules:
        from . import resolver  # lazy: resolver imports this module

        stats = resolver.rule_stats(conn, cfg, today=today)
    return [_decorate(r, stats.get(r["id"])) for r in rules]


def list_rules(conn: sqlite3.Connection, cfg: dict | None = None, *, today: str | None = None) -> list[dict]:
    """Rule JSON objects (SPEC §7.6). ``stats`` are real only when ``cfg`` is given (they need the timeline)."""
    return _with_stats(conn, cfg, load_rules(conn), today)


def get_rule(conn: sqlite3.Connection, rule_id: int, cfg: dict | None = None, *, today: str | None = None):
    row = conn.execute(_RULE_SQL + " WHERE id=?", (rule_id,)).fetchone()
    if row is None:
        return None
    return _with_stats(conn, cfg, [_row_rule(row)], today)[0]


_CREATE_FIELDS = {"name", "enabled", "action", "wp", "clauses", "priority", "activity_id", "comment", "applies_from",
                  "applies_until", "origin", "until_branch"}


def _prepare_fields(fields: Mapping[str, Any], trust_clauses: bool = False) -> dict:
    """Validate/normalise a full set of rule fields (used by create and by the in-place/new halves of update).

    ``trust_clauses`` skips clause validation for stored clauses that an edit did not touch: a rule emptied by an
    upsert (``[]``, disabled) must still accept a rename or a re-enable."""
    action = _check_action(fields.get("action"), RULE_ACTIONS)
    clauses = fields.get("clauses")
    if not trust_clauses:
        validate_clauses(clauses, MAX_CLAUSES_APPENDED)
    clauses = copy.deepcopy(clauses)
    applies_from = _check_day(fields.get("applies_from"), "applies_from")
    applies_until = _check_day(fields.get("applies_until"), "applies_until")
    if applies_from and applies_until and applies_until < applies_from:
        raise ValueError("applies_until is before applies_from")
    origin = fields.get("origin", "manual")
    if origin not in ORIGINS:
        raise ValueError("unknown origin")
    priority = fields.get("priority", 0)
    if isinstance(priority, bool) or not isinstance(priority, int) or not -1000 <= priority <= 1000:
        raise ValueError("priority must be an integer in [-1000, 1000]")
    enabled = fields.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    name = fields.get("name")
    if name is not None and not isinstance(name, str):
        raise ValueError("name must be text")
    return {"name": (name if name else _default_name(clauses, action, fields.get("wp")))[:MAX_NAME_LEN],
            "enabled": enabled, "action": action, "wp": normalize_wp(fields.get("wp"), action), "clauses": clauses,
            "priority": priority, "activity_id": _int_or_none(fields.get("activity_id"), "activity_id"),
            "comment": _clean_comment(fields.get("comment")), "applies_from": applies_from,
            "applies_until": applies_until, "origin": origin,
            "until_branch": normalize_until_branch(fields.get("until_branch"))}


def create_rule(conn: sqlite3.Connection, *, now: float | None = None, **fields) -> dict:
    """Create a rule. Raises ``ValueError`` for anything invalid (including the 500 rules cap)."""
    unknown = set(fields) - _CREATE_FIELDS
    if unknown:
        raise ValueError("unknown rule field(s): %s" % ", ".join(sorted(unknown)))
    values = _prepare_fields(fields)
    t = _now(now)
    with _txn(conn):
        _check_capacity(conn)
        rid = _insert_rule(conn, now=t, **values)
    _bump()
    return get_rule(conn, rid)


def delete_rule(conn: sqlite3.Connection, rule_id: int) -> bool:
    """Delete a rule (history re-resolves; pushed time is unaffected). True when something was deleted."""
    with _txn(conn):
        n = conn.execute("DELETE FROM rules WHERE id=?", (rule_id,)).rowcount
    _bump()
    return n > 0


def update_rule(conn: sqlite3.Connection, rule_id: int, *, from_day: Any = TODAY, today: str | None = None,
                now: float | None = None, **fields) -> dict:
    """Edit a rule.

    Non-semantic fields (name, enabled, priority, comment, activity, validity dates) are edited in place. A change of
    action / work package / clauses closes the old rule at ``from_day - 1`` and creates a NEW rule starting at
    ``from_day`` (default today), so history before ``from_day`` keeps its assignment. ``from_day=None`` is the
    explicit "all history" and edits in place. The returned rule is the one now in effect; ``closed_rule_id`` names
    the rule that was closed (None for an in-place edit).
    """
    unknown = set(fields) - _CREATE_FIELDS
    if unknown:
        raise ValueError("unknown rule field(s): %s" % ", ".join(sorted(unknown)))
    if from_day is not TODAY:
        _check_day(from_day, "from_day")
    t = _now(now)
    with _txn(conn):
        row = conn.execute(_RULE_SQL + " WHERE id=?", (rule_id,)).fetchone()
        if row is None:
            raise RuleNotFound(rule_id)
        old = _row_rule(row)
        merged = {k: copy.deepcopy(old[k]) for k in _CREATE_FIELDS}
        merged.update(copy.deepcopy(fields))
        if merged.get("action") == "ignore":
            merged["wp"] = None
        elif "wp" in fields and fields["wp"] is None:
            raise ValueError("action '%s' needs a work package" % merged.get("action"))
        new_vals = _prepare_fields(merged, trust_clauses="clauses" not in fields)
        old_key = {clause_key(c) for c in old["clauses"]}
        new_key = {clause_key(c) for c in new_vals["clauses"]}
        old_wp = old["wp"]["id"] if old["wp"] else None
        new_wp = new_vals["wp"]["id"] if new_vals["wp"] else None
        semantic = (old["action"] != new_vals["action"]) or (old_wp != new_wp) or (old_key != new_key)
        split_day = (timeutil.today() if today is None else today) if from_day is TODAY else from_day
        in_place = (not semantic) or split_day is None or (old["applies_from"] and split_day <= old["applies_from"])
        if in_place:
            new_vals["id"] = rule_id
            _write_rule(conn, new_vals, t)
            result_id, closed = rule_id, None
        else:
            if "applies_from" in fields:
                raise ValueError("use from_day (not applies_from) when changing what a rule does")
            if old["applies_until"] and old["applies_until"] < split_day:
                raise ValueError("the rule already ended before from_day")
            _check_capacity(conn)
            new_vals["applies_from"] = split_day
            new_vals["applies_until"] = old["applies_until"]
            old["applies_until"] = timeutil.add_days(split_day, -1)
            _write_rule(conn, old, t)
            result_id = _insert_rule(conn, now=t, **new_vals)
            closed = rule_id
    _bump()
    out = get_rule(conn, result_id)
    out["closed_rule_id"] = closed
    return out


# --------------------------------------------------------------------------- rules that end with a git branch


def branch_rules(conn: sqlite3.Connection, day: str) -> list[dict]:
    """Enabled rules with an ``until_branch`` that have not ended yet and still apply on ``day`` or later: what the git
    scanner has to watch."""
    out = []
    for rule in load_rules(conn):
        ub = rule.get("until_branch")
        if (rule["enabled"] and ub and ub.get("ended_at") is None
                and (rule["applies_until"] is None or rule["applies_until"] >= day)):
            out.append(rule)
    return out


def set_branch_baseline(conn: sqlite3.Connection, rule_id: int, tip: str | None, merged: bool | None) -> None:
    """Remember the branch tip seen when the rule was linked (and whether the default branch already contained it). A
    branch made a moment ago has no commit of its own, so its tip IS on the default branch: that alone is not a merge.
    Only the bookkeeping column is written (``updated_at`` is left alone, so an Undo record stays valid)."""
    with _txn(conn):
        row = conn.execute("SELECT until_branch FROM rules WHERE id=?", (rule_id,)).fetchone()
        ub = _load_until_branch(row[0]) if row else None
        if ub is None or ub.get("base_tip") is not None:
            return
        ub["base_tip"], ub["base_merged"] = tip, merged
        conn.execute("UPDATE rules SET until_branch=? WHERE id=?", (_dump_until_branch(ub), rule_id))


def end_branch_rule(conn: sqlite3.Connection, rule_id: int, *, reason: str, ts: float, now: float | None = None) -> bool:
    """The branch of ``rule_id`` was merged or deleted at (about) ``ts``: the rule stops applying after that local day
    (``applies_until``; the days before keep their assignment) and records why. False when there was nothing to end."""
    if reason not in END_REASONS:
        raise ValueError("reason must be merged or deleted")
    day = timeutil.local_day(ts)
    with _txn(conn):
        row = conn.execute(_RULE_SQL + " WHERE id=?", (rule_id,)).fetchone()
        if row is None:
            return False
        rule = _row_rule(row)
        ub = rule.get("until_branch")
        if not ub or ub.get("ended_at") is not None:
            return False
        until = max(day, rule["applies_from"]) if rule["applies_from"] else day
        if rule["applies_until"] is None or rule["applies_until"] > until:
            rule["applies_until"] = until
        ub["ended_at"], ub["end_reason"] = float(ts), reason
        _write_rule(conn, rule, _now(now))
    _bump()
    return True


# --------------------------------------------------------------------------- upsert (permanent assignment from the UI)


def _covers_window(rule: Mapping[str, Any], applies_from: str | None) -> bool:
    """Does the rule apply on every day from ``applies_from`` on (None = all history)?"""
    if rule["applies_until"] is not None:
        return False
    rf = rule["applies_from"]
    return rf is None or (applies_from is not None and rf <= applies_from)


def _snapshot(rule: Mapping[str, Any]) -> dict:
    return {"rule_id": rule["id"], "clauses": copy.deepcopy(rule["clauses"]), "enabled": rule["enabled"],
            "applies_until": rule["applies_until"]}


def _reaches(rule: Mapping[str, Any], applies_from: str | None) -> bool:
    """Is the rule valid on some day >= ``applies_from`` (None = any day)? A new assignment has no end."""
    until = rule["applies_until"]
    return until is None or applies_from is None or until >= applies_from


def _spec(cc: _CClause) -> tuple:
    """The specificity part of the winner key (what two clauses must share for an exact tie)."""
    return (cc.rank, cc.n, cc.weight, cc.vlen)


def _disjoint(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """True when no slice can match both clauses: equality conditions on the same facet with different values."""
    ca, cb = _compile_clause(dict(a)), _compile_clause(dict(b))
    if ca is None or cb is None:
        return True
    by_facet = {c[0]: c for c in cb.conds}
    for c in ca.conds:
        o = by_facet.get(c[0])
        if o is not None and c[1] == "equals" and o[1] == "equals" and c[2] != o[2]:
            return True
    return False


def _best_holder(rules: list[dict], clause: Mapping[str, Any], attrs: tuple, applies_from: str | None):
    """``(winner key, rule)`` of the strongest enabled rule with the same target that covers the requested days and has a
    clause subsuming ``clause``; None when there is none."""
    best = None
    for r in rules:
        if not r["enabled"] or _attrs(r) != attrs or not _covers_window(r, applies_from):
            continue
        for rc in r["clauses"]:
            if clause_subsumes(rc, clause):
                key = _winner_key(r, _compile_clause(rc))  # type: ignore[arg-type]
                if best is None or key > best[0]:
                    best = (key, r)
    return best


def _intercepted(rules: list[dict], clause: Mapping[str, Any], attrs: tuple, applies_from: str | None,
                 holder_key: tuple) -> bool:
    """Does an enabled rule with ANOTHER target, valid on some requested day, have a clause that covers ``clause`` and
    outranks the holder? Then the holder never wins for that context and a no-op would silently ignore the user."""
    for r in rules:
        if not r["enabled"] or _attrs(r) == attrs or not _reaches(r, applies_from):
            continue
        for rc in r["clauses"]:
            if clause_subsumes(rc, clause) and _winner_key(r, _compile_clause(rc)) > holder_key:  # type: ignore[arg-type]
                return True
    return False


def _loses_tie_if_appended(fresh: list[dict], target: Mapping[str, Any], clauses: list, attrs: tuple,
                           applies_from: str | None) -> bool:
    """A clause appended to ``target`` takes the age of ``target``; a new rule is the newest. Would an appended clause
    lose an exact tie (same specificity, overlapping) to a NEWER rule with another target? Then the caller creates a
    new rule instead, so the assignment the user just made wins, as it always did."""
    age = (target["created_at"], target["id"])
    for clause in clauses:
        nc = _compile_clause(dict(clause))
        if nc is None:
            continue
        for r in fresh:
            if (r["id"] == target["id"] or not r["enabled"] or _attrs(r) == attrs or r["priority"] != target["priority"]
                    or (r["created_at"], r["id"]) <= age or not _reaches(r, applies_from)):
                continue
            for rc in r["clauses"]:
                oc = _compile_clause(dict(rc))
                if oc is not None and _spec(oc) == _spec(nc) and not _disjoint(rc, clause):
                    return True
    return False


# The clauses each undoable call put into the rules it CREATED. A later assign may append to such a rule, and the
# "Undo" of the earlier toast must then take back only its own clauses (it only carries the id of the rule).
_UNDO_LOG_KEY = "rules.undo_log"
_UNDO_LOG_MAX = 64


def _undo_log_read(conn) -> dict:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (_UNDO_LOG_KEY,)).fetchone()
    try:
        data = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def _undo_log_write(conn, log: dict) -> None:
    while len(log) > _UNDO_LOG_MAX:
        log.pop(next(iter(log)))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (_UNDO_LOG_KEY, json.dumps(log)))


def upsert_rule_for_clauses(conn: sqlite3.Connection, *, clauses: list, action: str, wp: Mapping | None = None,
                            name: str | None = None, applies_from: str | None = None, origin: str = "manual",
                            activity_id: int | None = None, comment: str | None = None,
                            now: float | None = None) -> dict:
    """Make ``clauses`` resolve to (action, wp) from ``applies_from`` on, permanently (SPEC §4.3).

    1. Clauses already subsumed by an enabled rule with the same target (action, wp, activity, comment) that covers
       the requested days are dropped (``noop`` when nothing is left), unless another rule with a different target
       outranks that holder for the clause's contexts: a no-op would then leave the old target in place.
    2. An enabled rule holding an IDENTICAL clause loses it in the same transaction (disabled when it becomes empty).
       When that rule also applies *before* ``applies_from`` the clause is kept for those earlier days (the rule is
       closed the day before, or split) so history is never silently re-assigned.
    3. The rest is appended to the newest enabled open-ended manual rule with the same (action, wp, applies_from,
       activity, comment) and priority 0, up to 50 clauses, else a new rule is created. A rule that would lose an exact
       tie to a newer rule with another target is not an append target (the new clause must win, as a new rule does).

    One call carries at most ``MAX_CLAUSES`` (20) clauses.

    Returns ``{"rule", "rules", "created_rule_ids", "replaced_rule_ids", "replaced", "appended_rule_id", "noop"}``.
    ``replaced`` holds the restore records (previous clauses/enabled/validity of every rule this call modified,
    including the one appended to); pass them back to :func:`undo`.
    """
    action = _check_action(action)
    validate_clauses(clauses, MAX_CLAUSES)
    applies_from = _check_day(applies_from, "applies_from")
    if origin not in ORIGINS:
        raise ValueError("unknown origin")
    wp = normalize_wp(wp, action)
    activity_id = _int_or_none(activity_id, "activity_id")
    comment = _clean_comment(comment)
    t = _now(now)
    attrs = (action, wp["id"] if wp else None, activity_id, comment)

    unique, seen = [], set()
    for clause in clauses:
        k = clause_key(clause)
        if k not in seen:
            seen.add(k)
            unique.append(copy.deepcopy(clause))

    with _txn(conn):
        rules = load_rules(conn)
        todo, noop_rule = [], None
        for clause in unique:
            best = _best_holder(rules, clause, attrs, applies_from)
            if best is None or _intercepted(rules, clause, attrs, applies_from, best[0]):
                todo.append(clause)
            elif noop_rule is None:
                noop_rule = best[1]
        if not todo:
            return {"rule": get_rule(conn, noop_rule["id"]), "rules": [get_rule(conn, noop_rule["id"])],
                    "created_rule_ids": [], "replaced_rule_ids": [], "replaced": [], "appended_rule_id": None,
                    "noop": True}

        changed: dict[int, dict] = {}   # rule id -> mutable rule dict
        before: dict[int, dict] = {}
        hist: list[dict] = []
        by_id = {r["id"]: r for r in rules}
        for clause in todo:
            ck = clause_key(clause)
            for r in rules:
                if not r["enabled"]:
                    continue
                matching = [rc for rc in r["clauses"] if clause_key(rc) == ck]
                if not matching:
                    continue
                if r["applies_until"] is not None and applies_from is not None and r["applies_until"] < applies_from:
                    continue  # ended before the new rule starts: no conflict
                before.setdefault(r["id"], _snapshot(r))
                covers_before = r["applies_from"] is None or (applies_from is not None and r["applies_from"] < applies_from)
                if applies_from is None or not covers_before:
                    r["clauses"] = [rc for rc in r["clauses"] if clause_key(rc) != ck]
                elif len(r["clauses"]) == len(matching):
                    r["applies_until"] = timeutil.add_days(applies_from, -1)
                else:
                    h = copy.deepcopy(r)
                    h["clauses"] = [copy.deepcopy(matching[0])]
                    h["applies_until"] = timeutil.add_days(applies_from, -1)
                    hist.append(h)
                    r["clauses"] = [rc for rc in r["clauses"] if clause_key(rc) != ck]
                if not r["clauses"]:
                    r["enabled"] = False
                changed[r["id"]] = r

        created_ids: list[int] = []
        created_clauses: dict[int, list] = {}
        if hist:
            _check_capacity(conn, len(hist))
        for r in changed.values():
            _write_rule(conn, r, t)
        for h in hist:
            # the clone of the old rule keeps the OLD rule's age, so it ranks against other rules exactly as before
            rid = _insert_rule(
                conn, now=t, created_at=h["created_at"], name=h["name"], enabled=True, action=h["action"], wp=h["wp"],
                clauses=h["clauses"], priority=h["priority"], activity_id=h["activity_id"], comment=h["comment"],
                applies_from=h["applies_from"], applies_until=h["applies_until"], origin=h["origin"],
                until_branch=h.get("until_branch"))
            created_ids.append(rid)
            created_clauses[rid] = copy.deepcopy(h["clauses"])

        # (3) append to the newest eligible manual rule, else create (chunks of MAX_CLAUSES_APPENDED)
        touched: list[int] = []
        appended_id = None
        records = dict(before)
        remaining = list(todo)
        fresh = load_rules(conn)
        target = None
        if origin == "manual":
            cands = [r for r in fresh if r["enabled"] and r["origin"] == "manual" and r["applies_until"] is None
                     and r["priority"] == 0 and _attrs(r) == attrs and r["applies_from"] == applies_from
                     and len(r["clauses"]) < MAX_CLAUSES_APPENDED]
            target = max(cands, key=lambda r: (r["created_at"], r["id"])) if cands else None
            if target is not None and _loses_tie_if_appended(
                    fresh, target, remaining[:MAX_CLAUSES_APPENDED - len(target["clauses"])], attrs, applies_from):
                target = None
        if target is not None:
            records.setdefault(target["id"], _snapshot(target))
            room = MAX_CLAUSES_APPENDED - len(target["clauses"])
            target["clauses"] = target["clauses"] + remaining[:room]
            remaining = remaining[room:]
            _write_rule(conn, target, t)
            touched.append(target["id"])
            appended_id = target["id"]
        while remaining:
            chunk, remaining = remaining[:MAX_CLAUSES_APPENDED], remaining[MAX_CLAUSES_APPENDED:]
            _check_capacity(conn)
            rid = _insert_rule(conn, now=t, name=(name or _default_name(chunk, action, wp))[:MAX_NAME_LEN],
                               enabled=True, action=action, wp=wp, clauses=chunk, priority=0,
                               activity_id=activity_id, comment=comment, applies_from=applies_from,
                               applies_until=None, origin=origin)
            created_ids.append(rid)
            created_clauses[rid] = copy.deepcopy(chunk)
            touched.append(rid)
        if created_clauses:
            log = _undo_log_read(conn)
            for rid, made in created_clauses.items():
                log[str(rid)] = made
            _undo_log_write(conn, log)

        replaced_ids = sorted(rid for rid in changed if rid in by_id)
        replaced_records = []
        for rid, snap in records.items():
            if created_ids and rid in created_ids:
                continue
            snap = dict(snap)
            snap["expected_updated_at"] = t
            replaced_records.append(snap)
    _bump()
    rules_out = [get_rule(conn, rid) for rid in touched]
    return {"rule": rules_out[0], "rules": rules_out, "created_rule_ids": created_ids,
            "replaced_rule_ids": replaced_ids, "replaced": replaced_records, "appended_rule_id": appended_id,
            "noop": False}


def _delete_ids(conn: sqlite3.Connection, table: str, ids: list[int]) -> None:
    for i in range(0, len(ids), 500):  # bounded statements: SQLite limits the number of variables
        chunk = ids[i:i + 500]
        conn.execute("DELETE FROM " + table + " WHERE id IN (" + ",".join("?" * len(chunk)) + ")", chunk)


def undo(conn: sqlite3.Connection, created_rule_ids: Iterable[int] = (), created_manual_ids: Iterable[int] = (),
         replaced: Iterable[Any] = (), *, now: float | None = None) -> dict:
    """Reverse an assign call (the UI "Undo" toast).

    ``replaced`` is the list of restore records from :func:`upsert_rule_for_clauses`; a record is skipped (and
    reported) when the rule changed again since, so an undo never clobbers a later edit. Bare ids (no record) are
    ignored. A rule the call CREATED is deleted, unless a later assign appended clauses to it: then only the clauses
    this call put in are taken out and the later ones stay (the rule goes away when nothing is left).
    """
    t = _now(now)
    rule_ids = [i for i in created_rule_ids if isinstance(i, int) and not isinstance(i, bool)]
    manual_ids = [i for i in created_manual_ids if isinstance(i, int) and not isinstance(i, bool)]
    restored, skipped = 0, []
    delete_rules: list[int] = []
    with _txn(conn):
        for rec in replaced:
            if not isinstance(rec, Mapping) or not isinstance(rec.get("rule_id"), int):
                continue
            row = conn.execute(_RULE_SQL + " WHERE id=?", (rec["rule_id"],)).fetchone()
            if row is None:
                skipped.append(rec["rule_id"])
                continue
            current = _row_rule(row)
            expected = rec.get("expected_updated_at")
            if expected is not None and current["updated_at"] != expected:
                skipped.append(rec["rule_id"])
                continue
            current["clauses"] = copy.deepcopy(rec.get("clauses") or [])
            current["enabled"] = bool(rec.get("enabled", True))
            current["applies_until"] = rec.get("applies_until")
            _write_rule(conn, current, t)
            restored += 1
        if rule_ids:
            log = _undo_log_read(conn)
            for rid in rule_ids:
                made = log.pop(str(rid), None)
                if made is None:
                    delete_rules.append(rid)  # no record of what the call put in: the whole rule goes
                    continue
                row = conn.execute(_RULE_SQL + " WHERE id=?", (rid,)).fetchone()
                if row is None:
                    continue
                current = _row_rule(row)
                gone = {clause_key(c) for c in made if isinstance(c, dict)}
                keep = [c for c in current["clauses"] if clause_key(c) not in gone]
                if len(keep) == len(current["clauses"]):
                    skipped.append(rid)  # its clauses were edited away since: nothing of this call is left to undo
                elif keep:
                    current["clauses"] = keep
                    _write_rule(conn, current, t)
                    restored += 1
                else:
                    delete_rules.append(rid)
            _undo_log_write(conn, log)
            _delete_ids(conn, "rules", delete_rules)
        if manual_ids:
            _delete_ids(conn, "manual_assignments", manual_ids)
    _bump()
    return {"deleted_rules": len(delete_rules), "deleted_manual": len(manual_ids), "restored": restored,
            "skipped": skipped}


# --------------------------------------------------------------------------- manual (one-off) assignments


def _norm_range(r: Any, default_track: str = "any") -> tuple[float, float, str]:
    if not isinstance(r, Mapping):
        raise ValueError("a range must be an object {start, end, track}")
    start, end = r.get("start"), r.get("end")
    for v in (start, end):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError("range start/end must be finite numbers")
    start, end = timeutil.q(float(start)), timeutil.q(float(end))
    if not start < end:
        raise ValueError("range start must be before end")
    track = r.get("track") or default_track
    if track not in TRACKS:
        raise ValueError("range track must be any, foreground or meeting")
    return start, end, track


def add_manual_assignments(conn: sqlite3.Connection, ranges: list, action: str, wp: Mapping | None = None, *,
                           activity_id: int | None = None, comment: str | None = None, default_track: str = "any",
                           now: float | None = None, max_ranges: int = MAX_CLIENT_RANGES) -> list[int]:
    """One-off assignment of explicit ranges (each with its own track). Overrides rules, never carries over.

    ``max_ranges`` is the cap for ranges a client sent (1000); the server passes ``MAX_SERVER_RANGES`` for the ranges
    it computed itself from clauses and a scope. Nothing is written when the cap is exceeded."""
    action = _check_action(action)
    if default_track not in TRACKS:
        raise ValueError("default_track must be any, foreground or meeting")
    wp = normalize_wp(wp, action)
    activity_id = _int_or_none(activity_id, "activity_id")
    comment = _clean_comment(comment)
    if not isinstance(ranges, list):
        raise ValueError("ranges must be a list")
    if len(ranges) > max_ranges:
        raise ValueError("too many separate time ranges (%d, at most %d): narrow the scope or the selection"
                         % (len(ranges), max_ranges))
    norm = [_norm_range(r, default_track) for r in ranges]
    t = _now(now)
    ids: list[int] = []
    with _txn(conn):
        for start, end, track in norm:
            cur = conn.execute(
                "INSERT INTO manual_assignments(start_ts,end_ts,track,action,wp_id,wp_key,wp_subject,project_id,"
                "project_name,activity_id,comment,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (start, end, track, action, wp["id"] if wp else None, wp["key"] if wp else None,
                 wp["subject"] if wp else None, wp["project_id"] if wp else None,
                 wp["project_name"] if wp else None, activity_id, comment, t))
            ids.append(int(cur.lastrowid))
    _bump()
    return ids


def remove_manual_assignments(conn: sqlite3.Connection, ranges: list) -> int:
    """Remove manual assignments over ``ranges``: partial overlaps are split, remainders <= 0 s are dropped.

    A range with a ``track`` only affects that track: an ``any`` row is narrowed to the other track for the
    overlapped part. Returns the number of manual rows that were changed or removed."""
    norm = [_norm_range(r) for r in ranges]
    removed = 0
    with _txn(conn):
        for start, end, track in norm:
            rows = conn.execute("SELECT * FROM manual_assignments WHERE start_ts < ? AND end_ts > ? ORDER BY id",
                                (end, start)).fetchall()
            for row in rows:
                rtrack = row["track"]
                if track != "any" and rtrack not in ("any", track):
                    continue
                conn.execute("DELETE FROM manual_assignments WHERE id=?", (row["id"],))
                removed += 1
                pieces = []
                if timeutil.q(row["start_ts"]) < start:
                    pieces.append((row["start_ts"], start, rtrack))
                if end < timeutil.q(row["end_ts"]):
                    pieces.append((end, row["end_ts"], rtrack))
                if track != "any" and rtrack == "any":
                    pieces.append((max(start, row["start_ts"]), min(end, row["end_ts"]),
                                   "meeting" if track == "foreground" else "foreground"))
                for s, e, tr in pieces:
                    s, e = timeutil.q(s), timeutil.q(e)
                    if e - s <= 0:
                        continue
                    conn.execute(
                        "INSERT INTO manual_assignments(start_ts,end_ts,track,action,wp_id,wp_key,wp_subject,"
                        "project_id,project_name,activity_id,comment,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (s, e, tr, row["action"], row["wp_id"], row["wp_key"], row["wp_subject"], row["project_id"],
                         row["project_name"], row["activity_id"], row["comment"], row["created_at"]))
    _bump()
    return removed


# --------------------------------------------------------------------------- preview


def rule_preview(conn: sqlite3.Connection, cfg: dict, rule_or_fields: Any, day_from: str, day_to: str) -> dict:
    """What a rule would (or does) claim between two days: ``{"seconds", "days": {day: s}, "unpushed_days": n}``.

    ``rule_or_fields`` is an existing rule id, or a dict of rule fields (``clauses`` required unless ``id`` names an
    existing rule that the fields edit). Only time that would resolve BY THE RULE is counted: pushed time and time
    covered by a manual assignment are not affected by rules and are excluded."""
    from . import resolver  # lazy: resolver imports this module

    existing = None
    if isinstance(rule_or_fields, bool):
        raise ValueError("rule_or_fields must be a rule id or a dict of fields")
    if isinstance(rule_or_fields, int):
        existing = get_rule(conn, rule_or_fields)
        if existing is None:
            raise RuleNotFound(rule_or_fields)
        fields: dict = {}
    elif isinstance(rule_or_fields, Mapping):
        fields = {k: v for k, v in rule_or_fields.items() if k in _CREATE_FIELDS}
        rid = rule_or_fields.get("id")
        if rid is not None:
            existing = get_rule(conn, rid)
            if existing is None:
                raise RuleNotFound(rid)
    else:
        raise ValueError("rule_or_fields must be a rule id or a dict of fields")
    base = {k: copy.deepcopy(existing[k]) for k in _CREATE_FIELDS} if existing else {"action": "assign"}
    base.update(copy.deepcopy(fields))
    if base.get("action") == "ignore":
        base["wp"] = None
    values = _prepare_fields(base)
    values["enabled"] = True
    values["id"] = existing["id"] if existing else -1
    values["created_at"] = existing["created_at"] if existing else None  # an edit keeps its age; a new rule is newest
    return resolver.preview_rule_impact(conn, cfg, values, existing["id"] if existing else None, day_from, day_to)
