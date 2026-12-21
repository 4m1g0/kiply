"""Shared fixtures of the push-plan test files (not a test module itself).

* ``Env`` wires a temp SQLite DB, the fake OpenProject (loopback; ``KIPLY_ALLOW_INSECURE_OP=1``), a real
  ``OpenProjectClient``, a private ``PlanStore`` and a ``FakeResolver``.  Nothing outside the temp dir is touched
  and the real OpenProject is never contacted.
* ``FakeResolver`` implements the resolver's ``assigned_intervals`` contract that pushplan relies on: intervals
  of the tracked timeline that resolve to a work package, MINUS the time consumed by pending/created/unknown pushes.
* The clock is fixed: "now" is Thursday 2026-12-03 15:00 local time, so Mon 11-30 .. Wed 12-02 are the past
  weekdays, Sat 11-28 / Sun 11-29 the weekend, Fri 12-04 the future.
"""

import copy
import datetime as dt
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_op_server import FakeOP, ROOTS  # noqa: E402
from kiply import config, db, pushplan  # noqa: E402
from kiply import openproject as opmod  # noqa: E402
from kiply.model import AssignedInterval  # noqa: E402

API_KEY = "fake-api-key-0123456789abcdef"
MON, TUE, WED, THU, FRI = "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"
SAT, SUN = "2026-11-28", "2026-11-29"
WP_A, WP_B, WP_DONE, WP_OTHER_SCOPE, WP_VIEW, WP_CS = 4217, 4218, 4219, 2001, 2002, 2003
ACT_ENG, ACT_MEET = 116, 117


def at(day: str, hour: int = 9, minute: int = 0, second: float = 0) -> float:
    """Local timestamp of ``day`` at hh:mm:ss."""
    d = dt.datetime.strptime(day, "%Y-%m-%d").replace(hour=hour, minute=minute)
    return d.timestamp() + second


class ManualClock:
    def __init__(self, t: float | None = None):
        self.t = at(THU, 15, 0) if t is None else t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeResolver:
    """``assigned_intervals(conn, cfg, day_from, day_to)``: the tracked intervals, minus pushed time."""

    def __init__(self):
        self.items: list[dict] = []
        self.calls = 0

    def add(self, day: str, start: float, seconds: float, wp_id: int, **kw) -> "FakeResolver":
        """``start`` is a timestamp, or ``(hour, minute)`` of ``day``."""
        if isinstance(start, tuple):
            start = at(day, *start)
        self.items.append(dict(day=day, start=start, end=start + seconds, wp_id=wp_id, kw=kw))
        return self

    def replace_wp(self, wp_id: int, new_wp: int) -> None:
        for it in self.items:
            if it["wp_id"] == wp_id:
                it["wp_id"] = new_wp

    def clear(self) -> None:
        self.items.clear()

    def __call__(self, conn, cfg, day_from, day_to):
        self.calls += 1
        pushed = sorted((r[0], r[1]) for r in conn.execute(
            "SELECT pi.start_ts, pi.end_ts FROM pushed_intervals pi JOIN pushes p ON p.id = pi.push_id "
            "WHERE p.status IN ('pending', 'created', 'unknown')"))
        out = []
        for it in sorted(self.items, key=lambda i: i["start"]):
            if not (day_from <= it["day"] <= day_to):
                continue
            pieces = [(it["start"], it["end"])]
            for ps, pe in pushed:
                nxt = []
                for s, e in pieces:
                    if pe <= s or ps >= e:
                        nxt.append((s, e))
                        continue
                    if ps > s:
                        nxt.append((s, ps))
                    if pe < e:
                        nxt.append((pe, e))
                pieces = nxt
            for s, e in pieces:
                if e - s < 0.0005:
                    continue
                kw = it["kw"]
                out.append(AssignedInterval(
                    day=it["day"], start_ts=s, end_ts=e, wp_id=it["wp_id"], track=kw.get("track", "foreground"),
                    label=kw.get("label", "VS Code · atlas"), ctx_key=kw.get("ctx_key", "ctx"),
                    source=kw.get("source", "manual"), rule_id=kw.get("rule_id"), wp_key=kw.get("wp_key"),
                    wp_subject=kw.get("wp_subject"), project_id=None, project_name=None,
                    activity_id=kw.get("activity_id"), comment=kw.get("comment"), facets=dict(kw.get("facets", {}))))
        return out


def no_summary(conn, cfg, day_from, day_to):
    return []


UNSET = object()


class Env(unittest.TestCase):
    """Base class: one DB, one fake OpenProject, one client, one plan store per test."""

    CFG_PUSH: dict = {}
    CFG_OP: dict = {}

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in ("KIPLY_ALLOW_INSECURE_OP",)}
        os.environ["KIPLY_ALLOW_INSECURE_OP"] = "1"
        self.addCleanup(self._restore_env)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)  # runs LAST: connections below are closed first
        self.clock = ManualClock()
        self.mono = ManualClock(1000.0)
        self.fake = FakeOP(API_KEY, clock=self.clock).start()
        self.addCleanup(self.fake.stop)
        self._conns = []
        self.db_path = str(Path(self.tmp.name) / "kiply.db")
        self.conn = self.new_conn()
        # one old entry of the user: the client seeds its activity catalogue from it instead of probing 1..200
        self._seed_entry = self.fake.add_time_entry("2026-10-20", 60, 1652, activity=ACT_ENG)
        self.op = self.make_client()
        self.store = pushplan.PlanStore(clock=self.mono)
        self.resolver = FakeResolver()
        push = {"round_minutes": 15, "min_entry_minutes": 15, "first_push_single_entry": False}
        push.update(self.CFG_PUSH)
        opc = {"base_url": self.fake.base_url, "default_activity_id": ACT_ENG, "allowed_project_ids": list(ROOTS)}
        opc.update(self.CFG_OP)
        self.cfg = config.deep_merge(copy.deepcopy(config.DEFAULTS), {"push": push, "openproject": opc})

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # ------------------------------------------------------------------ plumbing
    def new_conn(self):
        conn = db.connect(self.db_path)
        self._conns.append(conn)
        self.addCleanup(conn.close)
        return conn

    def make_client(self, **kw):
        kw.setdefault("timeout", 3)
        kw.setdefault("allowed_project_ids", ROOTS)
        kw.setdefault("retries", 0)
        kw.setdefault("sleep", lambda s: None)
        kw.setdefault("clock", self.mono)
        kw.setdefault("wall_clock", self.clock)
        return opmod.OpenProjectClient(kw.pop("base_url", self.fake.base_url), kw.pop("api_key", API_KEY), **kw)

    def preview(self, day_from=MON, day_to=WED, *, conn=None, op=None, store=None, **kw):
        kw.setdefault("clock", self.clock)
        kw.setdefault("assigned_intervals", self.resolver)
        kw.setdefault("days_summary", no_summary)
        return pushplan.build_plan(conn if conn is not None else self.conn, self.cfg, op or self.op, day_from, day_to,
                                   store=store if store is not None else self.store, **kw)

    def request(self, plan, **entry_edits):
        """The request a UI would send for the unedited plan.  ``entry_edits`` = {"e1": {...}} merged per entry;
        ``_top`` edits top-level keys."""
        top = entry_edits.pop("_top", {})
        entries = []
        for e in plan["entries"]:
            item = {"id": e["id"], "include": e["include"], "minutes": e["minutes"], "comment": e["comment"],
                    "activity_id": e["activity"]["id"] if e["activity"] else None, "overrides": [],
                    "ack_language": False}
            item.update(entry_edits.get(e["id"], {}))
            entries.append(item)
        body = {"plan_id": plan["plan_id"], "confirm": True, "entries": entries, "confirm_days": []}
        body.update(top)
        return body

    def execute(self, plan, *, conn=None, op=None, store=None, request=UNSET, **kw):
        kw.setdefault("clock", self.clock)
        kw.setdefault("assigned_intervals", self.resolver)
        return pushplan.execute_plan(conn if conn is not None else self.conn, self.cfg, op or self.op,
                                     plan["plan_id"], self.request(plan) if request is UNSET else request,
                                     store=store if store is not None else self.store, **kw)

    def go(self, day_from=MON, day_to=WED, **edits):
        """Preview + execute the unedited plan; returns (plan, results)."""
        plan = self.preview(day_from, day_to)
        return plan, self.execute(plan, request=self.request(plan, **edits))

    def ledger(self, where="1=1", args=()):
        return [dict(r) for r in self.conn.execute(f"SELECT * FROM pushes WHERE {where} ORDER BY id", args)]

    def consumed_seconds(self, push_id=None):
        q = "SELECT total(end_ts - start_ts) FROM pushed_intervals"
        if push_id is not None:
            return self.conn.execute(q + " WHERE push_id = ?", (push_id,)).fetchone()[0]
        return self.conn.execute(q).fetchone()[0]

    def entry(self, plan, date=None, wp=None, eid=None):
        for e in plan["entries"]:
            if (eid and e["id"] == eid) or (not eid and (date is None or e["date"] == date)
                                            and (wp is None or e["wp"]["id"] == wp)):
                return e
        self.fail("no such entry in the plan")

    def work(self, day, wp_id, minutes, start=(9, 0), **kw):
        """Add ``minutes`` of tracked, assigned time to the fake resolver."""
        self.resolver.add(day, start, minutes * 60, wp_id, **kw)

    def threaded(self, fn):
        """Wrap ``fn(conn)`` for a worker thread: SQLite connections belong to the thread that opened them."""
        def run():
            conn = db.connect(self.db_path)
            try:
                return fn(conn)
            finally:
                conn.close()
        return run

    def reset_world(self):
        """Back to an empty ledger, an empty timeline and no OpenProject entries (loops of subtests)."""
        self.fake.clear_injections()
        for eid in [e for e in self.fake.entries if e != self._seed_entry]:
            self.fake.delete_time_entry(eid)
        with self.fake.lock:
            self.fake.requests.clear()
            self.fake.posts.clear()
        self.conn.execute("DELETE FROM pushed_intervals")
        self.conn.execute("DELETE FROM pushes")
        if self._has_audit():
            self.conn.execute("DELETE FROM kiply_push_audit")
        self.resolver.clear()

    def _has_audit(self):
        return self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'kiply_push_audit'").fetchone() is not None

    def get_requests(self):
        return [r for r in self.fake.requests if r["method"] != "GET"]


def run_threads(targets, *, timeout=20):
    """Start all callables at once (barrier) and join; returns their results/exceptions in order."""
    barrier = threading.Barrier(len(targets))
    results = [None] * len(targets)

    def wrap(i, fn):
        def run():
            barrier.wait(timeout=10)
            try:
                results[i] = ("ok", fn())
            except BaseException as exc:  # noqa: BLE001 - the tests inspect every kind
                results[i] = ("err", exc)
        return run

    threads = [threading.Thread(target=wrap(i, fn), daemon=True) for i, fn in enumerate(targets)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout)
        assert not t.is_alive(), "worker thread did not finish"
    return results
