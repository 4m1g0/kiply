"""Effective timeline, assignment and totals (docs/SPEC.md §5.4, §7.2-§7.4, §7.10).

The *facts* (segments, meetings) never carry an assignment: this module computes, on read, one exclusive timeline
per local day and resolves every slice to pushed > manual > rule > unassigned. Every view (``build_day``,
``days_summary``, ``activities_tree``, ``assigned_intervals``, ``rule_preview``, rule stats) is derived from the SAME
per-day resolution (``_final``), so the totals can never disagree between views.

Two cached stages per day:

* stage 1 (``_build_base``): cut the day at every boundary and pick the owner of each piece (segment / meeting /
  manual range / pushed interval). It depends on the data and two config flags only.
* stage 2 (``_resolve_final``): apply the rules (memoised per distinct facets) and aggregate. It depends on the rules too.

The split makes rule previews cheap: a hypothetical rule set is applied to the cached stage-1 slices.

Cache keys are cheap *content fingerprints* (counts, max ids, sums over the day's overlap window) instead of only
``max(id)``: the open segment of today grows in place (its ``end_ts`` changes, its id does not), and a meeting's
title is upgraded in place, so ``max(id)`` alone would serve stale data.

All durations are accumulated in integer milliseconds so that the partition identities hold exactly.
"""

from __future__ import annotations

import collections
import contextlib
import functools
import json
import os
import sqlite3
import threading
from typing import Any, Iterable

from . import agent_sessions, config, enrich as enrich_mod, rules as rules_mod, timeutil
from .model import AssignedInterval

APP_LABELS = {
    "vscode": "VS Code", "chrome": "Chrome", "firefox": "Firefox", "teams": "Teams", "outlook": "Outlook",
    "terminal": "Terminal", "files": "Files", "other": "Other apps", "private": "Private", "meeting": "Meetings",
    "idle": "Idle", "locked": "Locked", "pwa": "Web apps", "ide": "IDEs", "gmail": "Gmail", "thunderbird": "Thunderbird",
    "evolution": "Evolution", "geary": "Geary",
}
GAP_MIN_S = 60.0
MAX_DETAIL_NODES = 300
#: A block the user adds by hand (an in-person meeting, work away from the screen) counts as tracked time even while
#: the screen was locked: the user says so, the locked screen is only what the computer saw (SPEC 5.4(a), 7.5, D1).
#: Meetings the daemon detected still lose to ``locked`` unless ``meetings.count_while_locked``. Set this to False to
#: go back to "locked time is never billable, also under a manual block" (the block is then answered with a warning).
MANUAL_BLOCKS_OVERRIDE_LOCKED = True

# Slices kept across all cached days (a day is counted twice: its stage-1 and its final slices). One slice costs
# about 0.8 KB, so this is roughly 200 MB for the daemon at worst; a typical day is ~165 units, a dense one (a context
# change every 6 s for 8 hours) 9,600. It must keep a push preview / rule assignment sweep of about 22 dense days
# cached: a budget below one sweep makes every pass rebuild every day (LRU thrash).
_CACHE_BUDGET = 250_000
_cache_lock = threading.Lock()
_days: "collections.OrderedDict[tuple, dict]" = collections.OrderedDict()
_days_size = 0
_flights: dict[tuple, list] = {}  # (db, day) -> [lock, waiters]: one builder per day at a time
_rulesets: "collections.OrderedDict[tuple, _RS]" = collections.OrderedDict()


def invalidate_caches() -> None:
    """Drop every cache (tests, and after maintenance operations that rewrite history)."""
    global _days_size
    with _cache_lock:
        _days.clear()
        _rulesets.clear()
        _days_size = 0


def app_label(app: str) -> str:
    return APP_LABELS.get(app) or (app[:1].upper() + app[1:] if app else "Other apps")


def _sec(ms: int):
    """Milliseconds -> seconds (an int when whole, so JSON stays tidy)."""
    return ms // 1000 if ms % 1000 == 0 else ms / 1000


def _ms(seconds: float) -> int:
    return int(round(seconds * 1000))


#: The tracker's own web UI is stored as app/ctx_key ``kiply`` (``enrich.kiply_activity``): it is ignored (``_BS.sys``), out of
#: every total, rule, history view and the Assign tree.
_OWN_UI = "kiply"


def _enrich(override: Any = None):
    """The classifier: ``enrich`` itself, or what a test passes instead."""
    return override if override is not None else enrich_mod


# --------------------------------------------------------------------------- environment and caches


def _db_key(conn: sqlite3.Connection) -> str | None:
    try:
        for row in conn.execute("PRAGMA database_list"):
            if row[1] == "main":
                return os.path.realpath(row[2]) if row[2] else None
    except sqlite3.Error:
        pass
    return None


class _RS:
    """A compiled rule set plus the rule names (for the ``rule_name`` of an assignment)."""

    __slots__ = ("ruleset", "names")

    def __init__(self, rules: list[dict]):
        self.ruleset = rules_mod.RuleSet(rules)
        self.names = {r["id"]: r["name"] for r in rules}


class _Env:
    """Per-request context: connection, config flags and (lazily) the compiled rules."""

    def __init__(self, conn: sqlite3.Connection, cfg: dict):
        self.conn = conn
        self.cfg = cfg
        self.dbkey = _db_key(conn)
        self.overrides = bool(config.get(cfg, "meetings.meeting_overrides_foreground", True))
        self.count_locked = bool(config.get(cfg, "meetings.count_while_locked", False))
        self._rules_key: tuple | None = None
        self._rs: _RS | None = None

    @property
    def flags(self) -> tuple:
        return (self.overrides, self.count_locked, MANUAL_BLOCKS_OVERRIDE_LOCKED)

    @property
    def rules_key(self) -> tuple:
        if self._rules_key is None:
            self._rules_key = rules_mod.fingerprint(self.conn)  # BEFORE loading the rules (see _final)
        return self._rules_key

    @property
    def rs(self) -> _RS:
        if self._rs is None:
            key = (self.dbkey, self.rules_key)
            with _cache_lock:
                rs = _rulesets.get(key) if self.dbkey else None
            if rs is None:
                rs = _RS(rules_mod.load_rules(self.conn))
                if self.dbkey:
                    with _cache_lock:
                        _rulesets[key] = rs
                        while len(_rulesets) > 8:
                            _rulesets.popitem(last=False)
            self._rs = rs
        return self._rs


def _fp1(env: _Env, day: str) -> tuple:
    """Stage-1 fingerprint of the day: content of every source table within the day's overlap window."""
    ds, de = timeutil.day_bounds(day)
    c = env.conn
    seg = c.execute(
        "SELECT count(*), coalesce(max(id),0), coalesce(max(end_ts),0), total(end_ts-start_ts), total(length(facets)),"
        " total(length(label)+length(ctx_key)+length(coalesce(title,''))), total(length(kind)) FROM segments"
        " WHERE start_ts >= ? AND start_ts < ? AND end_ts > ?", (ds - 86400.0, de, ds)).fetchone()
    # Meetings are few per day and the user can edit them in place (rename, shift): hash the whole content, because
    # no sum of lengths or times can tell a same-length rename or a same-length shift from "nothing changed".
    mrows = c.execute(
        "SELECT id,start_ts,end_ts,app,title,label,ctx_key,facets,evidence,closed FROM meetings"
        " WHERE start_ts < ? AND end_ts > ?", (de, ds)).fetchall()
    mt = (len(mrows), hash(tuple(tuple(r) for r in mrows)))
    man = c.execute(
        "SELECT count(*), coalesce(max(id),0), total(start_ts), total(end_ts), coalesce(max(created_at),0),"
        " total(coalesce(wp_id,0)), total(length(action)+length(track)) FROM manual_assignments"
        " WHERE start_ts < ? AND end_ts > ?", (de, ds)).fetchone()
    push = c.execute(
        "SELECT count(*), coalesce(max(pi.id),0), total(pi.start_ts), total(pi.end_ts), total(p.id),"
        " total(coalesce(p.wp_id,0)), total(length(pi.track)) FROM pushed_intervals pi JOIN pushes p ON p.id = pi.push_id"
        " WHERE pi.start_ts < ? AND pi.end_ts > ? AND p.status IN ('pending','created','unknown')",
        (de, ds)).fetchone()
    return (tuple(seg), tuple(mt), tuple(man), tuple(push), env.flags)


class _BS:
    """Stage-1 slice: an elementary piece of the day with its owner, before any rule is applied."""

    __slots__ = ("start", "end", "ms", "track", "kind", "app", "label", "ctx_key", "title", "facets", "fj", "man",
                 "push", "mid", "sys", "inner")


class _Sweep:
    """Active-set sweep over items ``(start, end, ...)`` sorted by start; ``at`` needs non-decreasing points."""

    __slots__ = ("items", "i", "active")

    def __init__(self, items: list):
        self.items, self.i, self.active = items, 0, []

    def at(self, point: float) -> list:
        items, i, n = self.items, self.i, len(self.items)
        while i < n and items[i][0] <= point:
            self.active.append(items[i])
            i += 1
        self.i = i
        if self.active:
            self.active = [x for x in self.active if x[1] > point]
        return self.active


def _clip(rows: Iterable, ds: float, de: float, si: int = 1, ei: int = 2) -> list:
    """Quantise and clip rows (tuples with start/end at ``si``/``ei``) to the day; drop empty ones."""
    out = []
    for r in rows:
        s, e = max(timeutil.q(r[si]), ds), min(timeutil.q(r[ei]), de)
        if e - s >= 0.0005:
            out.append((s, e) + tuple(r[i] for i in range(len(r)) if i not in (si, ei)))
    return out


def _key_start_id(item):
    return (item[0], item[2])


def _key_meeting(item):
    """Which of several meetings covering a slice owns it: a manual block always outranks a detected meeting (the
    override flag must never cut a hole in a block the user drew), then the later start, then the higher id."""
    return (item[8], item[0], item[2])


def _build_base(env: _Env, day: str) -> list[_BS]:
    c = env.conn
    ds, de = timeutil.day_bounds(day)
    seg_rows = c.execute(
        "SELECT id,start_ts,end_ts,kind,app,label,ctx_key,facets,title FROM segments"
        " WHERE start_ts >= ? AND start_ts < ? AND end_ts > ? ORDER BY start_ts, id", (ds - 86400.0, de, ds)).fetchall()
    # items: (start, end, id, kind, app, label, ctx_key, facets_json, title)
    segs = _clip(((r[1], r[2], r[0], r[3], r[4], r[5], r[6], r[7], r[8]) for r in seg_rows),
                 ds, de, 0, 1)
    mt_rows = c.execute(
        "SELECT id,start_ts,end_ts,app,title,label,ctx_key,facets,evidence FROM meetings"
        " WHERE start_ts < ? AND end_ts > ? ORDER BY start_ts, id", (de, ds)).fetchall()
    mts_raw = []
    for r in mt_rows:
        try:
            evidence = json.loads(r[8] or "[]")
        except ValueError:
            evidence = []
        manual = r[3] == "manual" or (isinstance(evidence, list) and "manual" in evidence)
        mts_raw.append((r[1], r[2], r[0], r[3], r[4], r[5], r[6], r[7], manual))
    mts = _clip(mts_raw, ds, de, 0, 1)
    man_rows = c.execute(
        "SELECT id,start_ts,end_ts,track,created_at,action,wp_id,wp_key,wp_subject,project_id,project_name,"
        "activity_id,comment FROM manual_assignments WHERE start_ts < ? AND end_ts > ? ORDER BY start_ts, id",
        (de, ds)).fetchall()
    mans = _clip(((r[1], r[2], r[0], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11], r[12])
                  for r in man_rows), ds, de, 0, 1)
    push_rows = c.execute(
        "SELECT pi.id,pi.push_id,pi.start_ts,pi.end_ts,pi.track,p.wp_id,p.wp_key,p.wp_subject,p.project_id,"
        "p.activity_id,p.comment FROM pushed_intervals pi JOIN pushes p ON p.id = pi.push_id"
        " WHERE pi.start_ts < ? AND pi.end_ts > ? AND p.status IN ('pending','created','unknown')"
        " ORDER BY pi.start_ts, pi.id", (de, ds)).fetchall()
    pushes = _clip(((r[2], r[3], r[0], r[1], r[4], r[5], r[6], r[7], r[8], r[9], r[10]) for r in push_rows),
                   ds, de, 0, 1)
    # man item: (start, end, id, track, created, action, wp_id, wp_key, wp_subject, project_id, project_name, act, comment)
    # push item: (start, end, interval_id, push_id, track, wp_id, wp_key, wp_subject, project_id, act, comment)

    cuts = {ds, de}
    for items in (segs, mts, mans, pushes):
        for it in items:
            cuts.add(it[0])
            cuts.add(it[1])
    cuts = sorted(cuts)
    sw_seg, sw_mt, sw_man, sw_push = _Sweep(segs), _Sweep(mts), _Sweep(mans), _Sweep(pushes)
    parsed: dict[str, dict] = {}
    completed: dict[tuple, dict] = {}

    def facets_of(fj: str, app: str, track: str) -> dict:
        key = (fj, app, track)
        f = completed.get(key)
        if f is None:
            base = parsed.get(fj)
            if base is None:
                try:
                    base = json.loads(fj or "{}")
                except ValueError:
                    base = {}
                if not isinstance(base, dict):
                    base = {}
                parsed[fj] = base
            f = dict(base)
            f.setdefault("app", app)
            f["track"] = track
            completed[key] = f
        return f

    out: list[_BS] = []
    for i in range(len(cuts) - 1):
        a, b = cuts[i], cuts[i + 1]
        ms = _ms(b - a)
        if ms < 1:
            continue
        sa, ma = sw_seg.at(a), sw_mt.at(a)
        if not sa and not ma:
            continue  # a gap: no segment and no meeting -> no slice
        seg = (sa[0] if len(sa) == 1 else max(sa, key=_key_start_id)) if sa else None
        mt = (ma[0] if len(ma) == 1 else max(ma, key=_key_meeting)) if ma else None
        bs = _BS()
        bs.start, bs.end, bs.ms, bs.mid, bs.inner = a, b, ms, None, None
        if (seg is not None and seg[3] == "locked" and not env.count_locked
                and not (MANUAL_BLOCKS_OVERRIDE_LOCKED and mt is not None and mt[8])):
            use_meeting = False  # (a) locked wins unless meetings.count_while_locked or the slice is under a manual block
        elif mt is not None and (mt[8] or env.overrides):
            use_meeting = True   # (b)/(c) manual blocks always apply; detected meetings only when they override
        elif seg is not None:
            use_meeting = False  # (d) otherwise the segment (a detected meeting is informational)
        else:
            continue
        if use_meeting:
            bs.track, bs.kind, bs.app, bs.label, bs.ctx_key, bs.title, bs.fj = (
                "meeting", "active", "meeting", mt[5], mt[6], mt[4], mt[7])
            bs.mid = mt[2]
            bs.facets = facets_of(mt[7], "meeting", "meeting")
            if seg is not None and seg[3] == "active" and _OWN_UI not in (seg[4], seg[6]):
                # What was in front during the meeting is NESTED in it: shown inside the meeting, never assignable on its own
                # (the meeting owns this time, so it is counted, assigned and pushed once). (app, label, ctx_key)
                bs.inner = (seg[4], seg[5], seg[6])
        else:
            bs.track, bs.kind, bs.app, bs.label, bs.ctx_key, bs.title, bs.fj = (
                "foreground", seg[3], seg[4], seg[5], seg[6], seg[8], seg[7])
            bs.facets = facets_of(seg[7], seg[4], "foreground")
        bs.sys = bs.ctx_key == _OWN_UI or bs.facets.get("app") == _OWN_UI
        bs.man = bs.push = None
        if bs.kind == "active" and not bs.sys:
            pa = sw_push.at(a)
            if pa:
                bs.push = pa[0] if len(pa) == 1 else max(pa, key=lambda x: (x[3], x[2]))
            else:
                best = None
                for m in sw_man.at(a):
                    if m[3] in ("any", bs.track) and (best is None or (m[4], m[2]) > (best[4], best[2])):
                        best = m
                bs.man = best
        out.append(bs)
    return out


# --------------------------------------------------------------------------- stage 2: rules and aggregates


def _assignment(source, rule_id, rule_name, manual_id, push_id, action, wp_id, wp_key, wp_subject, project_id,
                project_name, activity_id, comment) -> dict:
    label = None
    if wp_id is not None:
        label = "#%d %s" % (wp_id, wp_subject) if wp_subject else "#%d" % wp_id
    return {"source": source, "rule_id": rule_id, "rule_name": rule_name, "manual_id": manual_id,
            "push_id": push_id, "action": action, "wp_id": wp_id, "wp_key": wp_key, "wp_label": label,
            "project": project_name, "wp_subject": wp_subject, "project_id": project_id,
            "activity_id": activity_id, "comment": comment}


class _Final:
    __slots__ = ("slices", "tot", "groups", "by_rule", "by_wp", "by_app", "mt", "chrome", "gaps", "first", "last")


def _outcome_key(a: dict | None) -> tuple:
    """What a slice's assignment means for the activities tree: unassigned, ignored or assigned (to which work package)."""
    if a is None:
        return ("U", None, None, None, None)
    if a["action"] == "ignore":
        return ("I", None, None, a["source"], a["rule_id"])
    return ("A", a["wp_id"], a["wp_label"], a["source"], a["rule_id"])


def _window_groups(fin: _Final, lo: float, hi: float) -> dict[tuple, dict]:
    """``fin.groups`` for the part of the day inside ``[lo, hi)``: the same groups, with the time of each slice clipped to the
    window (idle, locked and Kiply's own UI are not groups, as in the day's groups)."""
    groups: dict[tuple, dict] = {}
    for s in fin.slices:
        if s["kind"] != "active" or s["_sys"] or s["end"] <= lo or s["start"] >= hi:
            continue
        inside = lo <= s["start"] and s["end"] <= hi
        ms = s["_ms"] if inside else int(round((min(s["end"], hi) - max(s["start"], lo)) * 1000))
        if ms <= 0:
            continue
        gk = (s["track"], s["ctx_key"], json.dumps(s["facets"], sort_keys=True, default=str))
        g = groups.get(gk)
        if g is None:
            g = groups[gk] = {"app": s["app"], "label": s["label"], "facets": s["facets"], "out": {}}
        ok = _outcome_key(s["assignment"])
        o = g["out"].setdefault(ok, [0, 0])
        o[0] += ms
        if s["pushed"]:
            o[1] += ms
        inner = s["nested"]
        if inner is not None:
            n = g.setdefault("nested", {}).setdefault(inner["ctx_key"], {"app": inner["app"], "label": inner["label"], "out": {}})
            o = n["out"].setdefault(ok, [0, 0])
            o[0] += ms
            if s["pushed"]:
                o[1] += ms
    return groups


def _resolve_final(env: _Env, day: str, base: list[_BS], ruleset=None, names=None) -> _Final:
    if ruleset is None:
        rs = env.rs
        ruleset, names = rs.ruleset, rs.names
    rule_memo: dict[int, Any] = {}
    asg_memo: dict[tuple, dict] = {}
    slices: list[dict] = []
    tot = {"tracked": 0, "idle": 0, "locked": 0, "ignored": 0, "assigned": 0, "pushed": 0, "meeting": 0}
    groups: dict[tuple, dict] = {}
    by_rule: dict[int, list] = {}
    by_wp: dict[int, list] = {}
    by_app: dict[str, int] = {}
    mt_info: dict[int, dict] = {}
    nest_memo: dict[tuple, dict] = {}
    chrome = 0
    for bs in base:
        ms = bs.ms
        tot["tracked"] += ms
        a = None
        pushed = False
        billable = False
        rid = None
        if bs.kind == "idle":
            tot["idle"] += ms
        elif bs.kind == "locked":
            tot["locked"] += ms
        else:
            by_app_key = bs.app
            if bs.track == "meeting":
                tot["meeting"] += ms
            if bs.sys:
                tot["ignored"] += ms
            else:
                by_app[by_app_key] = by_app.get(by_app_key, 0) + ms
                fid = id(bs.facets)
                if fid in rule_memo:
                    rule = rule_memo[fid]
                else:
                    rule = rule_memo[fid] = ruleset.find(bs.facets, day)
                if rule is not None:
                    rid = rule["id"]
                    st = by_rule.get(rid)
                    if st is None:
                        by_rule[rid] = [ms, bs.end]
                    else:
                        st[0] += ms
                        if bs.end > st[1]:
                            st[1] = bs.end
                if bs.push is not None:
                    p = bs.push
                    key = ("p", p[3])
                    a = asg_memo.get(key)
                    if a is None:
                        a = asg_memo[key] = _assignment("push", None, None, None, p[3], "assign", p[5], p[6], p[7],
                                                        p[8], None, p[9], p[10])
                    pushed = True
                elif bs.man is not None:
                    m = bs.man
                    key = ("m", m[2])
                    a = asg_memo.get(key)
                    if a is None:
                        a = asg_memo[key] = _assignment("manual", None, None, m[2], None, m[5], m[6], m[7], m[8],
                                                        m[9], m[10], m[11], m[12])
                elif rule is not None and rule["action"] != "suggest":  # a suggest-only rule leaves its time unassigned
                    key = ("r", rid)
                    a = asg_memo.get(key)
                    if a is None:
                        wp = rule["wp"] or {}
                        a = asg_memo[key] = _assignment("rule", rid, names.get(rid), None, None, rule["action"],
                                                        wp.get("id"), wp.get("key"), wp.get("subject"),
                                                        wp.get("project_id"), wp.get("project_name"),
                                                        rule["activity_id"], rule["comment"])
                billable = a is None or a["action"] != "ignore"
                if not billable:
                    tot["ignored"] += ms
                if a is not None and a["action"] == "assign":
                    tot["assigned"] += ms
                    w = by_wp.get(a["wp_id"])
                    if w is None:
                        w = by_wp[a["wp_id"]] = [a["wp_label"], a["wp_key"], 0, 0]
                    w[2] += ms
                    if pushed:
                        w[3] += ms
                if pushed:
                    tot["pushed"] += ms
                if bs.ctx_key == bs.facets.get("app", "") + "|unmatched" and bs.track == "foreground":
                    chrome += ms
                # tree groups: outcome per (track, ctx_key, facets)
                gk = (bs.track, bs.ctx_key, bs.fj)
                g = groups.get(gk)
                if g is None:
                    g = groups[gk] = {"app": bs.app, "label": bs.label, "facets": bs.facets, "out": {}}
                ok = _outcome_key(a)
                o = g["out"].get(ok)
                if o is None:
                    g["out"][ok] = [ms, ms if pushed else 0]
                else:
                    o[0] += ms
                    if pushed:
                        o[1] += ms
                if bs.inner is not None:
                    # the activity nested in the meeting, with the meeting's outcome (it goes wherever the meeting goes)
                    nested = g.get("nested")
                    if nested is None:
                        nested = g["nested"] = {}
                    n = nested.get(bs.inner[2])
                    if n is None:
                        n = nested[bs.inner[2]] = {"app": bs.inner[0], "label": bs.inner[1], "out": {}}
                    o = n["out"].get(ok)
                    if o is None:
                        n["out"][ok] = [ms, ms if pushed else 0]
                    else:
                        o[0] += ms
                        if pushed:
                            o[1] += ms
                if bs.mid is not None:
                    mi = mt_info.get(bs.mid)
                    if mi is None:
                        mi = mt_info[bs.mid] = {"outcomes": {}, "pushed": 0}
                    mk = None if a is None else (a["action"], a["wp_id"])
                    mi["outcomes"].setdefault(mk, a)
                    if pushed:
                        mi["pushed"] += ms
        nested_of = None
        if bs.inner is not None:
            nested_of = nest_memo.get(bs.inner)
            if nested_of is None:
                nested_of = nest_memo[bs.inner] = {"app": bs.inner[0], "label": bs.inner[1], "ctx_key": bs.inner[2]}
        slices.append({
            "start": bs.start, "end": bs.end, "seconds": _sec(ms), "track": bs.track, "kind": bs.kind, "app": bs.app,
            "label": bs.label, "ctx_key": bs.ctx_key, "title": bs.title, "facets": bs.facets, "assignment": a,
            "pushed": pushed, "billable": billable, "_ms": ms, "_mid": bs.mid, "_sys": bs.sys,
            "_ak": tuple(a.values()) if a else None, "nested": nested_of})
    fin = _Final()
    fin.slices, fin.tot, fin.groups, fin.by_rule, fin.by_wp, fin.by_app, fin.mt, fin.chrome = (
        slices, tot, groups, by_rule, by_wp, by_app, mt_info, chrome)
    gaps = []
    for prev, cur in zip(slices, slices[1:]):
        if cur["start"] - prev["end"] >= GAP_MIN_S - 1e-6:
            gaps.append({"start": prev["end"], "end": cur["start"], "reason": "no_data"})
    fin.gaps = gaps
    fin.first = slices[0]["start"] if slices else None
    fin.last = slices[-1]["end"] if slices else None
    return fin


# Shared result for a day without any segment or meeting (read-only; nothing can be assigned there).
_EMPTY = _resolve_final(None, "", [], rules_mod.RuleSet([]), {})  # type: ignore[arg-type]


@contextlib.contextmanager
def _flight(key: tuple):
    """Single flight: concurrent readers of the same cold day wait for one builder instead of each building the day
    (a dense day costs 100+ MB and a second of CPU). The lock is dropped on any exception, so a failed build never
    blocks or poisons the next reader."""
    with _cache_lock:
        fl = _flights.get(key)
        if fl is None:
            fl = _flights[key] = [threading.Lock(), 0]
        fl[1] += 1
    try:
        with fl[0]:
            yield
    finally:
        with _cache_lock:
            fl[1] -= 1
            if fl[1] == 0:
                _flights.pop(key, None)


def _cached(key: tuple, k1: tuple, rk: tuple):
    """The cached final stage of a day when neither its data nor the rules changed, else None."""
    with _cache_lock:
        entry = _days.get(key)
        if entry is None or entry["k1"] != k1:
            return None
        _days.move_to_end(key)
    return entry["final"] if entry["rk"] == rk else None


def _final(env: _Env, day: str) -> _Final:
    k1 = _fp1(env, day)  # fingerprint BEFORE reading rows: a concurrent write only causes a recompute next time
    if not k1[0][0] and not k1[1][0]:
        return _EMPTY  # manual ranges / pushes alone never create slices; spares 400-day ranges the work
    rk = env.rules_key
    if not env.dbkey:
        return _resolve_final(env, day, _build_base(env, day))
    key = (env.dbkey, day)
    hit = _cached(key, k1, rk)
    if hit is not None:
        return hit
    with _flight(key):
        hit = _cached(key, k1, rk)  # built by the reader we waited for
        if hit is not None:
            return hit
        with _cache_lock:
            entry = _days.get(key)
        if entry is not None and entry["k1"] == k1:
            base = entry["base"]  # only the rules changed: stage 2 again
        else:
            base = _build_base(env, day)
        final = _resolve_final(env, day, base)
        global _days_size
        size = len(base) + len(final.slices) + 1
        with _cache_lock:
            old = _days.pop(key, None)
            if old is not None:
                _days_size -= old["size"]
            _days[key] = {"k1": k1, "rk": rk, "base": base, "final": final, "size": size}
            _days_size += size
            while _days_size > _CACHE_BUDGET and len(_days) > 1:
                _, ev = _days.popitem(last=False)
                _days_size -= ev["size"]
    return final


def _day(value: str) -> str:
    timeutil.parse_day(value)  # ValueError on garbage
    return value


def _pub(s: dict, day: str | None = None) -> dict:
    a = s["assignment"]
    out = {"start": s["start"], "end": s["end"], "seconds": s["seconds"], "track": s["track"], "kind": s["kind"],
           "app": s["app"], "label": s["label"], "ctx_key": s["ctx_key"], "title": s["title"],
           "facets": dict(s["facets"]), "assignment": dict(a) if a else None, "pushed": s["pushed"],
           "billable": s["billable"]}
    if s["nested"] is not None:
        out["nested"] = dict(s["nested"])   # a meeting slice: what was in front meanwhile (included in the meeting)
    if day is not None:
        out["day"] = day
    return out


# --------------------------------------------------------------------------- public: timeline


def timeline_slices(conn: sqlite3.Connection, cfg: dict, day: str) -> list[dict]:
    """The exclusive resolved timeline of one local day (elementary slices, cut at every boundary)."""
    env = _Env(conn, cfg)
    return [_pub(s) for s in _final(env, _day(day)).slices]


def timeline_slices_range(conn: sqlite3.Connection, cfg: dict, day_from: str, day_to: str) -> list[dict]:
    """Concatenated per-day timelines for an inclusive day range; each slice also carries its ``day``."""
    env = _Env(conn, cfg)
    out: list[dict] = []
    for d in timeutil.iter_days(_day(day_from), _day(day_to)):
        out.extend(_pub(s, d) for s in _final(env, d).slices)
    return out


# --------------------------------------------------------------------------- dismissed days


def is_day_dismissed(conn: sqlite3.Connection, day: str) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key=?", ("dismissed:" + day,)).fetchone()
    return _meta_true(row[0]) if row else False


def _meta_true(value: Any) -> bool:
    return value is not None and str(value).strip().lower() not in ("", "0", "false", "null", "none")


def set_day_dismissed(conn: sqlite3.Connection, day: str, dismissed: bool) -> None:
    """Persist the 'dismissed' flag of a day (meta ``dismissed:<date>``); reversible."""
    _day(day)
    if dismissed:
        conn.execute("INSERT INTO meta(key,value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value='1'",
                     ("dismissed:" + day,))
    else:
        conn.execute("DELETE FROM meta WHERE key=?", ("dismissed:" + day,))


def _dismissed_days(conn: sqlite3.Connection) -> set[str]:
    return {r[0][len("dismissed:"):] for r in conn.execute("SELECT key, value FROM meta WHERE key LIKE 'dismissed:%'")
            if _meta_true(r[1])}


# --------------------------------------------------------------------------- build_day


def _totals(fin: _Final) -> dict:
    t = fin.tot
    active = t["tracked"] - t["idle"] - t["locked"]
    billable = active - t["ignored"]
    assigned = t["assigned"]
    return {"tracked_s": _sec(t["tracked"]), "active_s": _sec(active), "billable_s": _sec(billable),
            "assigned_s": _sec(assigned), "unassigned_s": _sec(billable - assigned), "ignored_s": _sec(t["ignored"]),
            "idle_s": _sec(t["idle"]), "locked_s": _sec(t["locked"]), "meeting_s": _sec(t["meeting"]),
            "pushed_s": _sec(t["pushed"]), "pushable_s": _sec(assigned - t["pushed"])}


def _merge_slices(fin: _Final) -> list[dict]:
    out: list[dict] = []
    last_key = None
    for s in fin.slices:
        key = (s["ctx_key"], s["track"], s["kind"], s["_ak"], s["pushed"], s["title"],
               s["nested"]["ctx_key"] if s["nested"] is not None else None)
        if out and key == last_key and abs(out[-1]["end"] - s["start"]) < 1e-6:
            prev = out[-1]
            prev["end"] = s["end"]
            prev["_ms"] += s["_ms"]
            prev["seconds"] = _sec(prev["_ms"])
        else:
            out.append(_pub(s))
            out[-1]["_ms"] = s["_ms"]
            last_key = key
    for s in out:
        del s["_ms"]
    return out


def _meeting_rows(env: _Env, day: str, fin: _Final) -> list[dict]:
    ds, de = timeutil.day_bounds(day)
    rows = env.conn.execute(
        "SELECT id,start_ts,end_ts,app,title,evidence FROM meetings WHERE start_ts < ? AND end_ts > ?"
        " ORDER BY start_ts, id", (de, ds)).fetchall()
    # what was in front during each meeting that owns its time (nested in it), largest first
    inner: dict[int, dict[str, list]] = {}
    for sl in fin.slices:
        if sl["nested"] is not None and sl["_mid"] is not None:
            n = sl["nested"]
            acc = inner.setdefault(sl["_mid"], {}).setdefault(n["ctx_key"], [n["app"], n["label"], 0])
            acc[2] += sl["_ms"]
    out = []
    for r in rows:
        s, e = max(timeutil.q(r[1]), ds), min(timeutil.q(r[2]), de)
        if e - s < 0.0005:
            continue
        try:
            evidence = json.loads(r[5] or "[]")
        except ValueError:
            evidence = []
        if not isinstance(evidence, list):
            evidence = []
        manual = r[3] == "manual" or "manual" in evidence
        info = fin.mt.get(r[0])
        assignment = None
        if info is not None:
            keys = set(info["outcomes"])
            if len(keys) > 1:
                assignment = {"mixed": True}
            else:
                only = next(iter(info["outcomes"].values()), None)
                assignment = dict(only) if only else None
        out.append({"id": r[0], "start": s, "end": e, "seconds": _sec(_ms(e - s)), "title": r[4], "app": r[3],
                    "evidence": evidence, "weak": not ({"title", "manual"} & set(evidence)),
                    "assignment": assignment, "pushed_s": _sec(info["pushed"]) if info else 0,
                    "informational": (not manual) and not env.overrides,
                    "nested": [{"app": v[0], "label": v[1], "ctx_key": k, "seconds": _sec(v[2])}
                               for k, v in sorted(inner.get(r[0], {}).items(), key=lambda kv: (-kv[1][2], kv[0]))]})
    return out


def _open_windows(env: _Env, day: str, enr) -> list[dict]:
    ds, de = timeutil.day_bounds(day)
    rows = env.conn.execute(
        "SELECT window_id,app,label,ctx_key,facets,start_ts,end_ts FROM window_spans WHERE day = ?"
        " ORDER BY start_ts, id LIMIT 5000", (day,)).fetchall()
    merged: dict[tuple, dict] = {}
    for r in rows:
        app, label, ctx_key, facets = r[1], r[2], r[3], r[4]
        if ctx_key == _OWN_UI:
            continue
        s, e = max(timeutil.q(r[5]), ds), min(timeutil.q(r[6]), de)
        if e - s < 0.0005:
            continue
        key = (r[0], ctx_key)
        m = merged.get(key)
        if m is None:
            merged[key] = {"window_id": r[0], "app": app, "label": label, "start": s, "end": e, "ctx_key": ctx_key,
                           "_facets": facets}
        else:
            m["start"], m["end"] = min(m["start"], s), max(m["end"], e)
            m["label"] = label
    out = []
    for m in sorted(merged.values(), key=lambda x: (x["start"], str(x["window_id"])))[:300]:
        out.append({"window_id": m["window_id"], "app": m["app"], "label": m["label"], "start": m["start"],
                    "end": m["end"], "ctx_key": m["ctx_key"], "clause": _clause_of(enr, m["_facets"])})
    return out


def _clause_of(enr, facets_json: str | None, fallback: dict | None = None) -> dict | None:
    try:
        facets = json.loads(facets_json or "{}")
        if isinstance(facets, dict) and facets:
            return enr.context_clause(facets)
    except Exception:  # a corrupt facets value or a failing classifier must not break the day view
        return fallback
    return fallback


def _open_tabs(env: _Env, day: str) -> list[dict]:
    ds, de = timeutil.day_bounds(day)
    rows = env.conn.execute(
        "SELECT instance,browser_window_id,tab_id,start_ts,end_ts,domain,title,window_type,active,window_focused,"
        "audible FROM tab_spans WHERE day = ? ORDER BY start_ts, id LIMIT 20000", (day,)).fetchall()
    wins: dict[tuple, dict] = {}
    for r in rows:
        if not r[5]:
            continue
        s, e = max(timeutil.q(r[3]), ds), min(timeutil.q(r[4]), de)
        if e - s < 0.0005:
            continue
        w = wins.setdefault((r[0], r[1]), {"instance": r[0], "window_id": r[1], "type": r[7] or "normal",
                                           "_d": {}})
        d = w["_d"].setdefault(r[5], {"domain": r[5], "tabs": set(), "audible": False, "focused_ms": 0, "titles": []})
        d["tabs"].add(r[2] if r[2] is not None else (r[3], r[4]))
        d["audible"] = d["audible"] or bool(r[10])
        if r[8] and r[9]:
            d["focused_ms"] += _ms(e - s)
        title = r[6]
        if title and title not in d["titles"] and len(d["titles"]) < 5:
            d["titles"].append(title[:200])
    out = []
    for key in sorted(wins, key=lambda k: (str(k[0]), str(k[1]))):
        w = wins[key]
        domains = [{"domain": d["domain"], "count": len(d["tabs"]), "audible": d["audible"],
                    "focused_s": _sec(d["focused_ms"]), "titles": d["titles"]} for d in w.pop("_d").values()]
        domains.sort(key=lambda d: (-d["focused_s"], -d["count"], d["domain"]))
        w["domains"] = domains
        out.append(w)
    return out


def _evidence(env: _Env, day: str) -> list[dict]:
    ds, de = timeutil.day_bounds(day)
    out = []
    for r in env.conn.execute("SELECT ts,kind,label,repo,wp_hints FROM evidence WHERE ts >= ? AND ts < ?"
                              " ORDER BY ts, id LIMIT 1000", (ds, de)):
        try:
            hints = json.loads(r[4] or "[]")
        except ValueError:
            hints = []
        out.append({"ts": r[0], "kind": r[1], "label": r[2], "repo": r[3],
                    "wp_hints": hints if isinstance(hints, list) else []})
    return out


def build_day(conn: sqlite3.Connection, cfg: dict, day: str, *, enrich: Any = None) -> dict:
    """The ``GET /api/day`` document (SPEC §7.2)."""
    day = _day(day)
    env = _Env(conn, cfg)
    fin = _final(env, day)
    enr = _enrich(enrich)
    by_wp = [{"wp_id": wid, "label": w[0], "wp_key": w[1], "seconds": _sec(w[2]), "pushed_s": _sec(w[3])}
             for wid, w in sorted(fin.by_wp.items(), key=lambda kv: (-kv[1][2], kv[0]))]
    by_app = [{"app": app, "label": app_label(app), "seconds": _sec(ms)}
              for app, ms in sorted(fin.by_app.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {
        "date": day, "timezone": timeutil.local_tz_name(), "first_ts": fin.first, "last_ts": fin.last,
        "dismissed": is_day_dismissed(conn, day),
        "slices": _merge_slices(fin),
        "meetings": _meeting_rows(env, day, fin),
        # informative lane (SPEC 5.7): when Claude Code was working, read beside the timeline, never part of it or a total
        "agent_sessions": agent_sessions.day_rows(conn, day),
        "open_windows": _open_windows(env, day, enr),
        "open_tabs": _open_tabs(env, day),
        "evidence": _evidence(env, day),
        "quality": {"gaps": [dict(g) for g in fin.gaps], "chrome_without_site_s": _sec(fin.chrome)},
        "totals": _totals(fin), "by_wp": by_wp, "by_app": by_app,
    }


# --------------------------------------------------------------------------- days_summary


def days_summary(conn: sqlite3.Connection, cfg: dict, day_from: str, day_to: str) -> list[dict]:
    """One entry per day of the inclusive range (zero-filled), SPEC §7.3. Dismissed days have ``pushable_s`` 0."""
    env = _Env(conn, cfg)
    dismissed = _dismissed_days(conn)
    out = []
    for d in timeutil.iter_days(_day(day_from), _day(day_to)):
        fin = _final(env, d)
        t = _totals(fin)
        is_dismissed = d in dismissed
        out.append({"date": d, "tracked_s": t["tracked_s"], "assigned_s": t["assigned_s"],
                    "unassigned_s": t["unassigned_s"], "ignored_s": t["ignored_s"], "idle_s": t["idle_s"],
                    "meeting_s": t["meeting_s"], "pushed_s": t["pushed_s"],
                    "pushable_s": 0 if is_dismissed else t["pushable_s"],
                    "is_weekend": timeutil.is_weekend(d), "dismissed": is_dismissed})
    return out


# --------------------------------------------------------------------------- activities_tree


class _Acc:
    __slots__ = ("a", "u", "i", "p", "out")

    def __init__(self):
        self.a = self.u = self.i = self.p = 0
        self.out: dict[tuple, dict] = {}

    def add(self, outcome: tuple, ms: int, pushed: int) -> None:
        state = outcome[0]
        if state == "A":
            self.a += ms
        elif state == "U":
            self.u += ms
        else:
            self.i += ms
        self.p += pushed
        if state != "U":
            src = self.out.setdefault((state, outcome[1], outcome[2]), {})
            src[(outcome[3], outcome[4])] = src.get((outcome[3], outcome[4]), 0) + ms

    def merge(self, other: "_Acc") -> None:
        self.a += other.a
        self.u += other.u
        self.i += other.i
        self.p += other.p
        for k, srcs in other.out.items():
            mine = self.out.setdefault(k, {})
            for sk, v in srcs.items():
                mine[sk] = mine.get(sk, 0) + v

    @property
    def ms(self) -> int:
        return self.a + self.u + self.i

    def assignment(self) -> dict | None:
        if not self.out:
            return None
        ordered = sorted(self.out.items(), key=lambda kv: (-sum(kv[1].values()), kv[0][0], kv[0][1] or 0))
        (state, wp_id, wp_label), srcs = ordered[0]
        source, rule_id = max(sorted(srcs.items(), key=lambda kv: (str(kv[0][0]), kv[0][1] or 0)),
                              key=lambda kv: kv[1])[0]
        return {"source": source, "rule_id": rule_id, "action": "assign" if state == "A" else "ignore",
                "wp_id": wp_id, "wp_label": wp_label, "mixed": len(self.out) > 1}


def _outcomes(acc: _Acc) -> list[dict]:
    """Every assignment outcome of a node, not only the largest: ``[{state, wp_id, wp_label, seconds, via:{source: seconds}}]``."""
    out = []
    for (state, wp_id, wp_label), srcs in sorted(acc.out.items(), key=lambda kv: -sum(kv[1].values())):
        via: dict[str, float] = {}
        for (source, _rule_id), ms in srcs.items():
            via[str(source)] = via.get(str(source), 0) + _sec(ms)
        out.append({"state": "assigned" if state == "A" else "ignored", "wp_id": wp_id, "wp_label": wp_label,
                    "seconds": _sec(sum(srcs.values())), "via": via})
    return out


def _node(node_id, level, label, ctx_key, track, acc: _Acc, clause, children, with_outcomes: bool = False) -> dict:
    node = {"id": node_id, "level": level, "label": label, "ctx_key": ctx_key, "track": track,
            "seconds": _sec(acc.ms), "assigned_s": _sec(acc.a), "unassigned_s": _sec(acc.u),
            "ignored_s": _sec(acc.i), "pushed_s": _sec(acc.p), "clause": clause, "assignment": acc.assignment(),
            "children": children}
    if with_outcomes:
        node["outcomes"] = _outcomes(acc)
    return node


_TITLES_SHOWN = 3
_TITLES_KEPT = 40  # distinct titles remembered per node while adding up (a page that renames itself every second)


def _note_title(titles: dict, facets: dict, ms: float) -> None:
    """Add the time of a facets set to the page titles of a node: ``{title: ms}``. Information only, never part of a key."""
    title = facets.get("page_title")
    if not isinstance(title, str) or not title.strip():
        return
    title = " ".join(title.split())[:160]
    if title in titles or len(titles) < _TITLES_KEPT:
        titles[title] = titles.get(title, 0) + ms


def _top_titles(titles: dict, label: str) -> list[dict]:
    """The most used page titles of a node as ``[{"title", "seconds"}]``; a title the label already says is left out."""
    out = [{"title": t, "seconds": _sec(ms)} for t, ms in sorted(titles.items(), key=lambda kv: (-kv[1], kv[0]))
           if t not in label]
    return out[:_TITLES_SHOWN]


def _clause_subsumes_or_equal(general: dict, specific: dict) -> bool:
    return rules_mod.clause_subsumes(general, specific)


def _weak_meeting_ctx_keys(conn: sqlite3.Connection, day_from: str, day_to: str) -> set[str]:
    """ctx_keys of the meeting rows overlapping the range whose evidence has neither a title nor a manual origin (the same
    rule as ``weak`` in :func:`_meeting_rows`)."""
    lo, hi = timeutil.day_bounds(day_from)[0], timeutil.day_bounds(day_to)[1]
    out: set[str] = set()
    for ctx_key, app, raw in conn.execute("SELECT ctx_key, app, evidence FROM meetings WHERE start_ts < ? AND end_ts > ?", (hi, lo)):
        try:
            evidence = json.loads(raw or "[]")
        except ValueError:
            evidence = []
        if not isinstance(evidence, list):
            evidence = []
        if app != "manual" and not ({"title", "manual"} & set(evidence)):
            out.add(ctx_key)
    return out


def activities_tree(conn: sqlite3.Connection, cfg: dict, day_from: str, day_to: str, *, enrich: Any = None,
                    ts_from: float | None = None, ts_to: float | None = None, with_outcomes: bool = False) -> dict:
    """The Assign view hierarchy: app -> context node -> detail nodes (SPEC §7.4). A meeting that owns its time also lists
    what was in front meanwhile as ``nested`` children (``level`` "nested", no clause, ``assignable`` false: SPEC §5.4).

    ``ts_from``/``ts_to`` (epoch seconds, both or neither) cut it down to the time inside that window, e.g. the range
    selected on the day timeline: the nodes are the same, only their seconds are those of the window. ``with_outcomes``
    adds ``outcomes`` to every node: all the work packages (and how each was assigned) its time went to, not only the largest."""
    day_from, day_to = _day(day_from), _day(day_to)
    if (ts_from is None) != (ts_to is None):
        raise ValueError("ts_from and ts_to go together")
    if ts_from is not None and not ts_to > ts_from:
        raise ValueError("the window must end after it starts")
    enr = _enrich(enrich)
    env = _Env(conn, cfg)
    ctxs: dict[tuple, dict] = {}
    # keyed on the content of the facets, never on id(): the facets of a day that is not cached are freed once the next
    # day is read, and a later day's facets could reuse their id and inherit their detail nodes
    detail_memo: dict[tuple, list] = {}
    for d in timeutil.iter_days(day_from, day_to):
        fin = _final(env, d)
        day_groups = fin.groups if ts_from is None else _window_groups(fin, ts_from, ts_to)
        for (track, ctx_key, _fj), g in day_groups.items():
            ctx = ctxs.get((track, ctx_key))
            if ctx is None:
                ctx = ctxs[(track, ctx_key)] = {"app": g["app"], "label": g["label"], "facets": g["facets"],
                                                "acc": _Acc(), "details": {}, "rest": _Acc(), "nested": {}, "titles": {}}
            acc = _Acc()
            for outcome, (ms, pushed) in g["out"].items():
                acc.add(outcome, ms, pushed)
            ctx["acc"].merge(acc)
            _note_title(ctx["titles"], g["facets"], acc.ms)
            for nk, n in (g.get("nested") or {}).items():
                nn = ctx["nested"].get(nk)
                if nn is None:
                    nn = ctx["nested"][nk] = {"app": n["app"], "label": n["label"], "acc": _Acc()}
                for outcome, (ms, pushed) in n["out"].items():
                    nn["acc"].add(outcome, ms, pushed)
            fk = (ctx_key, json.dumps(g["facets"], sort_keys=True, default=str))
            nodes = detail_memo.get(fk)
            if nodes is None:
                nodes = detail_memo[fk] = _detail_chain(enr, g["facets"], ctx_key)
            if not nodes:
                ctx["rest"].merge(acc)  # time that no detail node names: listed as "Everything else" below
            for node_id, label, clause, parent_id, lone_ok in nodes:
                dn = ctx["details"].get(node_id)
                if dn is None:
                    dn = ctx["details"][node_id] = {"label": label, "clause": clause, "parent": parent_id,
                                                    "acc": _Acc(), "lone_ok": lone_ok, "titles": {}}
                dn["acc"].merge(acc)
                _note_title(dn["titles"], g["facets"], acc.ms)
                if "branch" in clause:
                    _note_branch(dn, g["facets"])
    groups: dict[str, dict] = {}
    weak_keys: set[str] | None = None
    for (track, ctx_key), ctx in ctxs.items():
        app = ctx["app"]
        grp = groups.get(app)
        if grp is None:
            grp = groups[app] = {"app": app, "label": app_label(app), "acc": _Acc(), "nodes": []}
        grp["acc"].merge(ctx["acc"])
        label = ctx["label"]
        head = label.split(" · ", 1)
        if len(head) == 2 and head[0].casefold() in (grp["label"].casefold(), app.casefold(),
                                                      grp["label"].casefold().rstrip("s")):
            label = head[1]
        details = ctx["details"]
        if details and all(dn["lone_ok"] for dn in details.values()):
            # only nodes that just repeat their context (a site's "/" page): the context row says it all
            details = {}
        kept = sorted(details.items(), key=lambda kv: (-kv[1]["acc"].ms, kv[0]))[:MAX_DETAIL_NODES]
        kept_ids = {k for k, _ in kept}
        truncated = len(details) - len(kept)
        children_of: dict[str | None, list] = {}
        for node_id, dn in kept:
            parent = dn["parent"]
            while parent is not None and parent not in kept_ids:
                parent = details[parent]["parent"]
            children_of.setdefault(parent, []).append(node_id)

        def build(parent_key):
            out = []
            for nid in children_of.get(parent_key, []):
                dn = details[nid]
                out.append(_node(nid, "detail", dn["label"], ctx_key, track, dn["acc"], dn["clause"], build(nid), with_outcomes))
                shown = _top_titles(dn["titles"], dn["label"])
                if shown:
                    out[-1]["titles"] = shown  # what the pages were called: the address alone often says nothing
                link = _branch_link(dn)
                if link is not None:
                    out[-1]["branch_link"] = link
            return out

        context_clause = _safe_context_clause(enr, ctx["facets"])
        children = build(None)
        if children and ctx["rest"].ms > 0:
            # The nodes above cover only the time they name. Without this one the context would show more time than its
            # children add up to, and ticking every child would not select what ticking the context selects. Its clause
            # is the context's: a rule on it only decides what no more specific rule decides.
            rest = _node(ctx_key + " > (everything else)", "detail", "Everything else", ctx_key, track, ctx["rest"],
                         context_clause, [], with_outcomes)
            rest["residual"] = True
            children.append(rest)
        for nk, nn in sorted(ctx["nested"].items(), key=lambda kv: (-kv[1]["acc"].ms, kv[0]))[:MAX_DETAIL_NODES]:
            # What was in front during the meeting: part of the meeting's time (its seconds are included in the meeting's, never
            # in its own app's), shown for the record. No clause: it is assigned with the meeting, never on its own.
            child = _node(ctx_key + " > " + nk, "nested", nn["label"], nk, "foreground", nn["acc"], None, [], with_outcomes)
            child.update({"app": nn["app"], "nested": True, "assignable": False})
            children.append(child)
        node = _node(ctx_key, "context", label, ctx_key, track, ctx["acc"], context_clause, children, with_outcomes)
        shown = _top_titles(ctx["titles"], label) if not children else []
        if shown:
            node["titles"] = shown  # a row without pages under it carries the titles itself
        if truncated > 0:
            node["details_truncated"] = truncated
        proposer = getattr(enr, "meeting_proposed_clause", None)
        if track == "meeting" and proposer is not None:
            # what the rule dialog should propose for a PERMANENT meeting rule (None for generic titles such as "Call")
            node["proposed_clause"] = proposer(dict(ctx["facets"]))
        if track == "meeting":
            if weak_keys is None:
                weak_keys = _weak_meeting_ctx_keys(conn, day_from, day_to)
            node["weak"] = ctx_key in weak_keys  # SPEC 5.2: the UI flags weak meetings as "check"
        grp["nodes"].append(node)
    out_groups = []
    for grp in groups.values():
        acc = grp.pop("acc")
        grp["nodes"].sort(key=lambda n: (-_tomillis(n["seconds"]), n["label"]))
        out_groups.append({"app": grp["app"], "label": grp["label"], "seconds": _sec(acc.ms),
                           "assigned_s": _sec(acc.a), "unassigned_s": _sec(acc.u), "ignored_s": _sec(acc.i),
                           "pushed_s": _sec(acc.p), "nodes": grp["nodes"]})
    out_groups.sort(key=lambda g: (-_tomillis(g["seconds"]), g["app"]))
    return {"from": day_from, "to": day_to, "groups": out_groups}


def assignment_history(conn: sqlite3.Connection, cfg: dict, day_from: str, day_to: str, *, min_seconds: float = 120,
                       exclude_apps: Iterable[str] = (), max_patterns: int = 150, enrich: Any = None) -> dict:
    """What earlier days say about which context belongs to which work package (SPEC §7.11), for a model that proposes
    assignments. One pattern per context or detail node (``clause`` is exactly the one the Assign view would use), over all the
    days of the range: its time, the days it appeared on, how much of it is still unassigned or ignored, and every work package
    it went to with the time, the days and how (``via``: rule / manual / push). Nodes under ``min_seconds`` and the
    "everything else" rows are left out; the largest ``max_patterns`` are kept."""
    skip = {str(a).lower() for a in exclude_apps}
    pats: dict[tuple, dict] = {}
    days_with_data = 0

    def visit(app: str, parent: str | None, node: dict, day: str) -> None:
        if node.get("residual") or node.get("nested") or node["seconds"] < min_seconds:
            return   # (a nested node is part of its meeting's time: never a pattern of its own)
        label = node["label"] if parent is None else f"{parent} \u203a {node['label']}"
        p = pats.get((app, node["id"]))
        if p is None:
            p = pats[(app, node["id"])] = {"app": app, "level": node["level"], "label": label, "clause": node["clause"],
                                           "days": set(), "seconds": 0.0, "unassigned_s": 0.0, "ignored_s": 0.0, "wps": {}}
        p["days"].add(day)
        p["seconds"] += node["seconds"]
        p["unassigned_s"] += node["unassigned_s"]
        p["ignored_s"] += node["ignored_s"]
        for o in node.get("outcomes", []):
            if o["state"] != "assigned" or o["wp_id"] is None:
                continue
            w = p["wps"].setdefault(o["wp_id"], {"wp_id": o["wp_id"], "label": o["wp_label"], "seconds": 0.0, "days": set(), "via": {}})
            w["seconds"] += o["seconds"]
            w["days"].add(day)
            for source, sec in o["via"].items():
                w["via"][source] = w["via"].get(source, 0.0) + sec
        for child in node.get("children", []):
            visit(app, node["label"] if parent is None else label, child, day)

    for d in timeutil.iter_days(_day(day_from), _day(day_to)):
        tree = activities_tree(conn, cfg, d, d, enrich=enrich, with_outcomes=True)
        if tree["groups"]:
            days_with_data += 1
        for g in tree["groups"]:
            if g["app"].lower() in skip:
                continue
            for node in g["nodes"]:
                visit(g["app"], None, node, d)
    ranked = sorted(pats.values(), key=lambda p: (-p["seconds"], p["label"]))[:max_patterns]
    out = []
    for p in ranked:
        wps = sorted(p["wps"].values(), key=lambda w: -w["seconds"])
        out.append({"app": p["app"], "level": p["level"], "label": p["label"], "clause": p["clause"],
                    "days": len(p["days"]), "seconds": round(p["seconds"], 1), "unassigned_s": round(p["unassigned_s"], 1),
                    "ignored_s": round(p["ignored_s"], 1),
                    "assigned": [{"wp_id": w["wp_id"], "label": w["label"], "seconds": round(w["seconds"], 1),
                                  "days": len(w["days"]), "via": {k: round(v, 1) for k, v in sorted(w["via"].items())}}
                                 for w in wps]})
    return {"from": _day(day_from), "to": _day(day_to), "days_with_data": days_with_data, "patterns": out}


def _tomillis(sec) -> int:
    return int(round(sec * 1000))


def _note_branch(dn: dict, facets: dict) -> None:
    """Remember the repository (and the work package the branch name hints at) behind a branch detail node, for "Link
    this branch": the node's clause names the context and the branch, not the repository."""
    repo, branch = facets.get("repo_path"), facets.get("branch")
    if not (isinstance(repo, str) and repo and isinstance(branch, str) and branch):
        dn["repos"] = None  # time without a repository under this node: no link offered
        return
    if dn.get("repos", ()) is None:
        return
    dn.setdefault("repos", set()).add((repo, branch))
    if "hint" not in dn:
        hint = next((h for h in facets.get("wp_hints") or [] if isinstance(h, dict) and h.get("source") == "branch"
                     and h.get("kind") in ("key", "id") and h.get("value")), None)
        dn["hint"] = {"kind": hint["kind"], "value": str(hint["value"])} if hint else None


def _branch_link(dn: dict) -> dict | None:
    """``{"repo_path", "branch", "wp_hint"}`` of a branch detail node whose time is all in ONE repository, else None (the
    same branch name in two checkouts is two branches)."""
    repos = dn.get("repos")
    if not repos or len(repos) != 1 or not rules_mod.branch_linkable(*next(iter(repos))):
        return None
    repo, branch = next(iter(repos))
    return {"repo_path": repo, "branch": branch, "wp_hint": dn.get("hint")}


def _safe_context_clause(enr, facets: dict) -> dict:
    return enr.context_clause(dict(facets))


def _detail_chain(enr, facets: dict, ctx_key: str) -> list[tuple]:
    """Detail nodes of one facets set as ``(id, label, clause, parent_id, only_with_siblings)``; a node is the child of the nearest earlier
    node (general -> specific order from ``enrich``) whose clause subsumes its own."""
    nodes = []
    seen: list[tuple] = []
    for dn in enr.detail_nodes(dict(facets)) or []:
        raw_id = str(dn.get("id"))
        node_id = raw_id if raw_id.startswith(ctx_key) else ctx_key + " > " + raw_id
        clause = dn.get("clause") or {}
        parent = None
        for pid, pclause in reversed(seen):
            if _clause_subsumes_or_equal(pclause, clause) and pid != node_id:
                parent = pid
                break
        seen.append((node_id, clause))
        nodes.append((node_id, dn.get("label") or raw_id, clause, parent, bool(dn.get("only_with_siblings"))))
    return nodes


# --------------------------------------------------------------------------- assigned_intervals


def assigned_intervals(conn: sqlite3.Connection, cfg: dict, day_from: str, day_to: str) -> list[AssignedInterval]:
    """Exclusive timeline time that resolves to a work package and is not pushed yet (dismissed days excluded)."""
    env = _Env(conn, cfg)
    dismissed = _dismissed_days(conn)
    out: list[AssignedInterval] = []
    for d in timeutil.iter_days(_day(day_from), _day(day_to)):
        if d in dismissed:
            continue
        last = None
        for s in _final(env, d).slices:
            a = s["assignment"]
            if (s["kind"] != "active" or a is None or a["action"] != "assign" or a["wp_id"] is None
                    or s["pushed"] or s["_sys"]):
                continue
            ident = (a["wp_id"], s["track"], s["ctx_key"], s["label"], a["source"], a["rule_id"], a["activity_id"],
                     a["comment"])
            if last is not None and last[0] == ident and abs(out[-1].end_ts - s["start"]) < 1e-6:
                out[-1].end_ts = s["end"]
                continue
            out.append(AssignedInterval(
                day=d, start_ts=s["start"], end_ts=s["end"], wp_id=a["wp_id"], track=s["track"], label=s["label"],
                ctx_key=s["ctx_key"], source=a["source"], rule_id=a["rule_id"], wp_key=a["wp_key"],
                wp_subject=a["wp_subject"], project_id=a["project_id"], project_name=a["project"],
                activity_id=a["activity_id"], comment=a["comment"], facets=dict(s["facets"])))
            last = (ident,)
    return out


# --------------------------------------------------------------------------- rules: stats, preview, matching ranges


def rule_stats(conn: sqlite3.Connection, cfg: dict, *, today: str | None = None) -> dict[int, dict]:
    """``{rule_id: {"seconds_30d", "last_matched_ts"}}`` from the cached per-day aggregates (30 days ending today).

    "Matched" means the rule won the rule resolution for the slice (even if a manual assignment or a push then
    took precedence). ``last_matched_ts`` is 0 when the rule matched nothing in the window."""
    env = _Env(conn, cfg)
    end = today or timeutil.today()
    totals: dict[int, list] = {}
    for d in timeutil.iter_days(timeutil.add_days(end, -29), end):
        for rid, (ms, last) in _final(env, d).by_rule.items():
            t = totals.setdefault(rid, [0, 0.0])
            t[0] += ms
            t[1] = max(t[1], last)
    return {rid: {"seconds_30d": _sec(t[0]), "last_matched_ts": t[1]} for rid, t in totals.items()}


def preview_rule_impact(conn: sqlite3.Connection, cfg: dict, candidate: dict, replace_id: int | None,
                        day_from: str, day_to: str) -> dict:
    """Time that WOULD resolve by ``candidate`` (a full rule dict) between two days, pushed time excluded.

    ``replace_id`` names an existing rule the candidate replaces (an edit preview): it keeps that rule's age. A new
    candidate (no ``created_at``) gets the newest age and the next id so it wins exact ties exactly as it would once
    saved."""
    env = _Env(conn, cfg)
    every = rules_mod.load_rules(conn)
    rules = [r for r in every if r["id"] != replace_id]
    cand = dict(candidate)
    if cand.get("created_at") is None:
        cand["created_at"] = max([r["created_at"] for r in every] + [0.0]) + 1.0
        cand["id"] = max([r["id"] for r in every] + [0]) + 1
    elif cand.get("id") is None:
        cand["id"] = max([r["id"] for r in every] + [0]) + 1
    ruleset = rules_mod.RuleSet(rules + [cand])
    cid = cand["id"]
    days: dict[str, Any] = {}
    total = 0
    for d in timeutil.iter_days(_day(day_from), _day(day_to)):
        k1 = _fp1(env, d)
        with _cache_lock:
            entry = _days.get((env.dbkey, d)) if env.dbkey else None
        base = entry["base"] if entry is not None and entry["k1"] == k1 else _build_base(env, d)
        memo: dict[int, Any] = {}
        ms_day = 0
        for bs in base:
            if bs.kind != "active" or bs.sys or bs.push is not None or bs.man is not None:
                continue
            fid = id(bs.facets)
            if fid not in memo:
                memo[fid] = ruleset.find(bs.facets, d)
            w = memo[fid]
            if w is not None and w["id"] == cid:
                ms_day += bs.ms
        if ms_day:
            days[d] = _sec(ms_day)
            total += ms_day
    return {"seconds": _sec(total), "days": days, "unpushed_days": len(days)}


def matching_ranges(conn: sqlite3.Connection, cfg: dict, clauses: list, day_from: str, day_to: str, *,
                    ts_from: float | None = None, ts_to: float | None = None) -> list[dict]:
    """``[{start, end, track}]`` of the unpushed active slices matched by any clause in the range (adjacent slices
    merged): the ranges for ``persist:false`` + ``clauses`` + ``scope`` manual assignments (SPEC §7.5).

    ``ts_from``/``ts_to`` cut the slices to a time window (the days must cover it): only the matching time INSIDE the
    window is returned, which is what ``window`` in POST /api/assign assigns."""
    rules_mod.validate_clauses(clauses, rules_mod.MAX_CLAUSES)
    compiled = [c for c in (rules_mod._compile_clause(cl) for cl in clauses) if c is not None]
    env = _Env(conn, cfg)
    out: list[dict] = []
    memo: dict[str, bool] = {}  # facets (JSON) -> matched, for the whole range
    for d in timeutil.iter_days(_day(day_from), _day(day_to)):
        # id(facets) -> matched, for this day only: its slices (and so their facets) stay alive while it is read, but
        # an earlier day that is not cached is freed and a later day's facets could reuse its ids
        day_memo: dict[int, bool] = {}
        for s in _final(env, d).slices:
            if s["kind"] != "active" or s["pushed"] or s["_sys"]:
                continue
            start = s["start"] if ts_from is None else max(s["start"], ts_from)
            end = s["end"] if ts_to is None else min(s["end"], ts_to)
            if end - start <= 1e-6:
                continue
            facets = s["facets"]
            ok = day_memo.get(id(facets))
            if ok is None:
                fk = json.dumps(facets, sort_keys=True, default=str)
                ok = memo.get(fk)
                if ok is None:
                    subj = rules_mod.subjects(facets)
                    ok = memo[fk] = any(rules_mod._clause_ok(c, subj) for c in compiled)
                day_memo[id(facets)] = ok
            if not ok:
                continue
            if out and out[-1]["track"] == s["track"] and abs(out[-1]["end"] - start) < 1e-6:
                out[-1]["end"] = end
            else:
                out.append({"start": start, "end": end, "track": s["track"]})
    return out


# --------------------------------------------------------------------------- open_snapshot


def open_snapshot(conn: sqlite3.Connection, cfg: dict, ts: float | None = None, *, enrich: Any = None) -> dict:
    """Open windows/tabs at ``ts`` (default now) grouped by app, each item with its clause (SPEC §7.10 ``/api/open``)."""
    import time as _time

    ts = float(ts) if ts is not None else _time.time()
    enr = _enrich(enrich)
    day = timeutil.local_day(ts)
    gap = float(config.get(cfg, "tracking.max_gap_s", 20))
    groups: dict[str, dict] = {}

    def group(app: str) -> dict:
        return groups.setdefault(app, {"app": app, "label": app_label(app), "items": []})

    win_rows = conn.execute(
        "SELECT window_id,app,label,ctx_key,facets,start_ts,end_ts,minimized FROM window_spans"
        " WHERE day = ? AND start_ts <= ? AND end_ts >= ? ORDER BY start_ts, id", (day, ts, ts - gap)).fetchall()
    seen_windows: dict[tuple, dict] = {}
    for r in win_rows:
        app, label, ctx_key, facets = r[1], r[2], r[3], r[4]
        if ctx_key == _OWN_UI:
            continue
        clause = _clause_of(enr, facets)
        seen_windows[(r[0],)] = {"kind": "window", "window_id": r[0], "label": label, "ctx_key": ctx_key,
                                 "clause": clause, "minimized": bool(r[7]), "since": r[5], "app": app}
    for item in seen_windows.values():
        app = item.pop("app")
        group(app)["items"].append(item)
    tab_rows = conn.execute(
        "SELECT instance,browser_window_id,tab_id,start_ts,end_ts,domain,title,window_type,active,window_focused,"
        "audible,label,ctx_key,facets FROM tab_spans WHERE day = ? AND start_ts <= ? AND end_ts >= ?"
        " ORDER BY start_ts, id", (day, ts, ts - 90.0)).fetchall()
    tabs: dict[tuple, dict] = {}
    for r in tab_rows:
        if not r[5]:
            continue
        key = (r[0], r[1], r[5])
        t = tabs.get(key)
        if t is None:
            app = "chrome"
            try:
                fj = json.loads(r[13] or "{}")
                app = fj.get("app") or app
            except ValueError:
                pass
            fallback = {"app": app, "domain": r[5]}
            clause = _clause_of(enr, r[13], fallback)
            t = tabs[key] = {"kind": "tab", "instance": r[0], "window_id": r[1], "domain": r[5],
                             "label": r[11] or ("Chrome · " + r[5]), "ctx_key": r[12], "clause": clause,
                             "count": 0, "audible": False, "focused": False, "_app": app, "_tabs": set()}
        t["_tabs"].add(r[2] if r[2] is not None else r[3])
        t["audible"] = t["audible"] or bool(r[10])
        t["focused"] = t["focused"] or bool(r[8] and r[9])
    for t in tabs.values():
        t["count"] = len(t.pop("_tabs"))
        group(t.pop("_app"))["items"].append(t)
    out = []
    for g in groups.values():
        g["items"].sort(key=lambda i: (i["kind"], i["label"] or "", str(i.get("window_id"))))
        out.append(g)
    out.sort(key=lambda g: g["label"])
    return {"ts": ts, "groups": out}
