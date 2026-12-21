"""Rule health (docs/SPEC.md §7.6 "Rule health"): what each rule did over the last 30 days and what is wrong with it.

Why this exists: a rule that silently matches nothing (a typo in a project name), a rule that a stronger rule always beats, a
rule pointing at a closed work package or one outside the projects a push accepts all look fine in the Rules list. The health
pass tells them apart, per rule:

* ``matched_s``: active time its clauses match on the days it applies (whoever wins), ``last_matched_day``;
* ``won_s``: time it wins in the rule resolution; ``decided_s``: unpushed time it really decides (no day or window assignment
  over it); ``taken_s`` / ``taken_by``: unpushed matched time that a higher-ranked rule or a day/window assignment takes;
* ``overlaps``: the other rules that match the same time, and how much (informational: a detail rule over its context rule is
  the normal case);
* ``problems``: ``[{code, severity, text}]``, severity ``warn`` (the rule "needs attention") or ``info``.

Cost: ONE pass over the resolver's cached per-day results (``resolver._final``; nothing is rebuilt per rule), with the
matching rules computed once per distinct facets set of the range, and one ``wp_cache`` query. The OpenProject client is only
asked for the scope set (cached by the client) or, on request (``refresh``), for one batched read of the rules' work packages.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Iterable, Mapping

from . import config, gitevidence, resolver, rules as rules_mod, timeutil

log = logging.getLogger("kiply.rulehealth")

WINDOW_DAYS = 30
MAX_OVERLAPS = 5
MAX_TAKEN_BY = 3

WARN, INFO = "warn", "info"


def _clause_problems(rule: Mapping[str, Any]) -> list[str]:
    clauses = rule.get("clauses")
    if not isinstance(clauses, list) or not clauses:
        return ["it has no matching conditions"]
    out = []
    for i, clause in enumerate(clauses, 1):
        try:
            rules_mod.validate_clauses([clause], rules_mod.MAX_CLAUSES_APPENDED)
        except ValueError as exc:
            out.append("match %d is invalid: %s" % (i, exc))
    return out


class _Compiled:
    """The enabled rules, compiled once, with an app index (like ``rules.RuleSet``) and the best winner key per rule."""

    def __init__(self, rules: list[dict]):
        self.by_app: dict[str, list] = {}
        self.generic: list = []
        self.valid: dict[int, tuple[str | None, str | None]] = {}
        for rule in rules:
            if not rule["enabled"]:
                continue
            self.valid[rule["id"]] = (rule["applies_from"], rule["applies_until"])
            for clause in rule.get("clauses") or []:
                cc = rules_mod._compile_clause(clause)  # noqa: SLF001 - the one compiler of clauses
                if cc is None:
                    continue
                entry = (rules_mod._winner_key(rule, cc), cc, rule["id"])  # noqa: SLF001
                (self.by_app.setdefault(cc.app_equals, []) if cc.app_equals is not None else self.generic).append(entry)

    def matching(self, facets: Mapping[str, Any]) -> list[tuple[tuple, int]]:
        """``[(winner key, rule id)]`` of every rule with a clause matching ``facets``, best key first (validity ignored)."""
        subj = rules_mod.subjects(facets)
        best: dict[int, tuple] = {}
        for bucket in (self.by_app.get(subj.get("app")), self.generic):
            for key, cc, rid in bucket or ():
                if (rid not in best or key > best[rid]) and rules_mod._clause_ok(cc, subj):  # noqa: SLF001
                    best[rid] = key
        return sorted(((k, rid) for rid, k in best.items()), reverse=True)

    def applies(self, rid: int, day: str) -> bool:
        af, au = self.valid[rid]
        return (not af or af <= day) and (not au or day <= au)


class _Acc:
    __slots__ = ("matched", "won", "decided", "taken", "pushed", "last_day", "taken_by", "overlaps")

    def __init__(self):
        self.matched = self.won = self.decided = self.taken = self.pushed = 0
        self.last_day: str | None = None
        self.taken_by: dict[int | None, int] = {}
        self.overlaps: dict[int, list] = {}  # other rule id -> [ms both match, ms of it where this rule ranks first]


def _first_data_day(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT min(t) FROM (SELECT min(start_ts) AS t FROM segments UNION ALL"
                       " SELECT min(start_ts) FROM meetings)").fetchone()
    return timeutil.local_day(row[0]) if row and row[0] is not None else None


def _matching_pass(conn: sqlite3.Connection, cfg: dict, rules: list[dict], day_from: str, day_to: str) -> dict[int, _Acc]:
    comp = _Compiled(rules)
    accs = {rid: _Acc() for rid in comp.valid}
    if not accs:
        return accs
    env = resolver._Env(conn, cfg)  # noqa: SLF001 - the cached per-day results are the point
    memo: dict[str, list] = {}
    for day in timeutil.iter_days(day_from, day_to):
        groups: dict[int, list] = {}  # id(facets) -> [facets, plain ms, manual ms, pushed ms]
        for s in resolver._final(env, day).slices:  # noqa: SLF001
            if s["kind"] != "active" or s["_sys"]:
                continue
            g = groups.get(id(s["facets"]))
            if g is None:
                g = groups[id(s["facets"])] = [s["facets"], 0, 0, 0]
            a = s["assignment"]
            g[3 if s["pushed"] else 2 if (a is not None and a["source"] == "manual") else 1] += s["_ms"]
        for facets, plain, manual, pushed in groups.values():
            fk = json.dumps(facets, sort_keys=True, default=str)
            hits = memo.get(fk)
            if hits is None:
                hits = memo[fk] = comp.matching(facets)
            valid = [rid for _key, rid in hits if comp.applies(rid, day)]
            if not valid:
                continue
            total = plain + manual + pushed
            winner = valid[0]
            for i, rid in enumerate(valid):
                acc = accs[rid]
                acc.matched += total
                acc.pushed += pushed
                acc.last_day = day
                if rid == winner:
                    acc.won += total
                    acc.decided += plain
                    if manual:
                        acc.taken += manual
                        acc.taken_by[None] = acc.taken_by.get(None, 0) + manual
                else:
                    acc.taken += plain + manual
                    if plain:
                        acc.taken_by[winner] = acc.taken_by.get(winner, 0) + plain
                    if manual:
                        acc.taken_by[None] = acc.taken_by.get(None, 0) + manual
                for j, other in enumerate(valid):
                    if other != rid:
                        ov = acc.overlaps.setdefault(other, [0, 0])
                        ov[0] += total
                        if i < j:  # this rule ranks above the other one there
                            ov[1] += total
    return accs


def _wp_info(conn: sqlite3.Connection, ids: Iterable[int]) -> dict[int, dict]:
    ids = sorted({i for i in ids if isinstance(i, int)})
    out: dict[int, dict] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for row in conn.execute("SELECT id, status, project_id, can_log_time, data FROM wp_cache WHERE id IN ("
                                + ",".join("?" * len(chunk)) + ")", chunk):
            try:
                data = json.loads(row["data"] or "{}")
            except ValueError:
                data = {}
            closed = data.get("status_closed") if isinstance(data, dict) else None
            out[row["id"]] = {"status": row["status"], "project_id": row["project_id"],
                              "status_closed": closed if isinstance(closed, bool) else None, "in_scope": None}
    return out


def _scope_ids(cfg: dict, op: Any) -> tuple[set[int], set[int] | None]:
    """(allowed root project ids, every project in scope or None when unknown)."""
    roots = {int(p) for p in config.get(cfg, "openproject.allowed_project_ids", []) or []
             if isinstance(p, int) and not isinstance(p, bool)}
    scope = None
    fn = getattr(op, "scope_project_ids", None) if op is not None and roots else None
    if callable(fn):
        try:
            scope = {int(p) for p in fn()}
        except Exception as exc:  # noqa: BLE001 - unknown scope: nothing is flagged as out of scope
            log.warning("scope lookup failed: %s", type(exc).__name__)
    return roots, scope


def _rule_ref(rules_by_id: Mapping[int, dict], rid: int | None) -> str:
    if rid is None:
        return "day or window assignments"
    r = rules_by_id.get(rid)
    name = (r or {}).get("name") or ""
    return "rule #%d%s" % (rid, (" (%s)" % name[:60]) if name else "")


def rule_wp_ids(conn: sqlite3.Connection) -> tuple[list[int], list[int]]:
    """(work package ids of the rules that need one, those of them ``wp_cache`` does not hold): what a fresh read asks for."""
    ids = sorted({r["wp"]["id"] for r in rules_mod.load_rules(conn) if r.get("wp") and r["action"] != "ignore"})
    known = _wp_info(conn, ids)
    return ids, [i for i in ids if i not in known]


def rule_health(conn: sqlite3.Connection, cfg: dict, *, today: str | None = None, op: Any = None,
                fresh_wps: Mapping[int, dict] | None = None, fresh_ids: Iterable[int] = ()) -> dict:
    """The health of every rule over the ``WINDOW_DAYS`` days ending ``today`` (SPEC §7.6).

    ``op`` (optional) is an OpenProject client: only its cached ``scope_project_ids`` is used. ``fresh_wps`` (optional) is the
    answer of one ``work_packages_by_ids`` read of ``fresh_ids``: it replaces ``wp_cache`` for those ids, and an id it does not
    contain is "not found in OpenProject"."""
    fresh_ids = set(fresh_ids) if fresh_wps is not None else set()
    today = today or timeutil.today()
    day_from = timeutil.add_days(today, -(WINDOW_DAYS - 1))
    rules = rules_mod.load_rules(conn)
    by_id = {r["id"]: r for r in rules}
    accs = _matching_pass(conn, cfg, rules, day_from, today)
    first_day = _first_data_day(conn)
    wp_ids = [r["wp"]["id"] for r in rules if r.get("wp")]
    cached = _wp_info(conn, wp_ids)
    roots, scope = _scope_ids(cfg, op)
    out_rules = []
    counts: dict[str, int] = {}
    attention = 0
    for rule in rules:
        rid = rule["id"]
        acc = accs.get(rid) or _Acc()
        problems: list[dict] = []

        def add(code: str, severity: str, text: str) -> None:
            problems.append({"code": code, "severity": severity, "text": text})

        ub = rule.get("until_branch")
        expired = bool(rule["applies_until"] and rule["applies_until"] < today)
        active = rule["enabled"] and not expired
        if expired:
            if ub and ub.get("end_reason"):
                add("expired", INFO, "ended on %s: branch %s was %s" % (rule["applies_until"], ub["branch"], ub["end_reason"]))
            else:
                add("expired", INFO, "ended on %s" % rule["applies_until"])
        if active:
            for text in _clause_problems(rule):
                add("invalid_clause", WARN, text)
            if acc.matched == 0:
                start = max(filter(None, (rule["applies_from"], first_day)), default=None)
                if start is None or start >= day_from:
                    add("never_matched", WARN, "never matched any recorded time")
                else:
                    add("no_match_30d", INFO, "no match in the last %d days" % WINDOW_DAYS)
            elif acc.decided == 0 and acc.taken > 0:
                takers = sorted(acc.taken_by.items(), key=lambda kv: -kv[1])
                add("shadowed", WARN, "shadowed: everything it matches goes to %s"
                    % ", ".join(_rule_ref(by_id, t) for t, _ms in takers[:2]))
            wp = rule.get("wp")
            if wp and rule["action"] != "ignore":
                fresh = (fresh_wps or {}).get(wp["id"], False) if wp["id"] in fresh_ids else None
                add_wp_problems(add, wp, cached.get(wp["id"]), fresh, roots, scope)
            if ub and ub.get("ended_at") is None and not gitevidence.repo_watchable(cfg, ub["repo_path"]):
                add("branch_unwatched", WARN, "Kiply cannot watch %s: the repository is not a git checkout under your git "
                    "roots, so this rule will not end by itself" % ub["repo_path"])
        overlaps = sorted(acc.overlaps.items(), key=lambda kv: (-kv[1][0], kv[0]))[:MAX_OVERLAPS]
        warn = any(p["severity"] == WARN for p in problems)
        attention += warn
        for p in problems:
            counts[p["code"]] = counts.get(p["code"], 0) + 1
        out_rules.append({
            "id": rid, "status": "off" if not rule["enabled"] else "attention" if warn else "info" if problems else "ok",
            "problems": problems,
            "matched_s": resolver._sec(acc.matched), "won_s": resolver._sec(acc.won),  # noqa: SLF001
            "decided_s": resolver._sec(acc.decided), "taken_s": resolver._sec(acc.taken),  # noqa: SLF001
            "pushed_s": resolver._sec(acc.pushed), "last_matched_day": acc.last_day,  # noqa: SLF001
            "taken_by": [{"rule_id": t, "seconds": resolver._sec(ms)}  # noqa: SLF001
                         for t, ms in sorted(acc.taken_by.items(), key=lambda kv: -kv[1])[:MAX_TAKEN_BY]],
            "overlaps": [{"rule_id": other, "seconds": resolver._sec(ms), "wins_s": resolver._sec(won)}  # noqa: SLF001
                         for other, (ms, won) in overlaps],
        })
    return {"from": day_from, "to": today, "days": WINDOW_DAYS,
            "summary": {"rules": len(rules), "attention": attention, "problems": counts}, "rules": out_rules}


def add_wp_problems(add, wp: Mapping[str, Any], cached: Mapping[str, Any] | None, fresh: Any,
                    roots: set[int], scope: set[int] | None) -> None:
    """Closed, unknown and out-of-scope work packages. ``fresh`` is what a fresh read returned for it (a dict), False when
    that read did not return it, None when it was not read (then ``wp_cache`` is used)."""
    label = wp.get("key") or "#%d" % wp["id"]
    info: Mapping[str, Any] | None = cached
    if fresh is False:
        add("wp_unknown", WARN, "work package %s was not found in OpenProject (deleted, or not visible to you)" % label)
        return
    if isinstance(fresh, Mapping):
        project = fresh.get("project") if isinstance(fresh.get("project"), Mapping) else {}
        info = {"status": fresh.get("status"), "status_closed": fresh.get("status_closed"),
                "project_id": project.get("id"), "in_scope": fresh.get("in_scope")}
    if info is None:
        add("wp_unknown", WARN, "work package %s is unknown to Kiply (not seen in OpenProject lately): check it" % label)
        return
    if info.get("status_closed") is True:
        status = info.get("status")
        add("wp_closed", WARN, "work package %s is closed%s" % (label, (" (%s)" % status) if status else ""))
    in_scope = info.get("in_scope")
    if in_scope is None and roots:
        project_id = info.get("project_id") or wp.get("project_id")
        if isinstance(project_id, int):
            if project_id in roots:
                in_scope = True
            elif scope is not None:
                in_scope = project_id in scope
    if in_scope is False:
        add("wp_out_of_scope", WARN, "work package %s is outside the allowed OpenProject projects: a push would be "
            "blocked" % label)


def health_note(entry: Mapping[str, Any] | None) -> str:
    """One short line for a reader that is not the Rules view (the MCP rules answer): ``ok``, ``needs attention: ...`` or
    ``note: ...``."""
    if not entry:
        return "unknown"
    warn = [p["text"] for p in entry.get("problems", []) if p["severity"] == WARN]
    info = [p["text"] for p in entry.get("problems", []) if p["severity"] != WARN]
    if entry.get("status") == "off":
        return "disabled"
    if warn:
        return ("needs attention: " + "; ".join(warn))[:300]
    if info:
        return ("note: " + "; ".join(info))[:300]
    return "ok"
