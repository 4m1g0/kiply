"""Mock Kiply daemon for developing and testing the web UI without the real daemon.

It serves ``kiply/web/`` with the security headers of SPEC section 6 (so a CSP violation shows up while
developing) and answers EVERY endpoint of SPEC section 7 with realistic data in the documented shapes,
including error cases. State is in memory: rules, manual assignments, pushes and settings really change, so
the UI can be driven end to end (assign, undo, push, release...). Nothing here touches the real config dir,
database, OpenProject or network.

Run:    python3 tests/web_mock_server.py [--port 0] [--scenario normal]
Pair:   open the printed URL (its #nonce=... fragment is accepted once).
Switch scenarios at runtime (no auth, not part of the API):
        GET /__mock/scenario?name=normal|fresh|op_down|plan_expired|expired_session|errors|push_problems|first_push
        GET /__mock/delay?path=/api/day&ms=1500        (slow endpoint; ms=0 clears)
        GET /__mock/setup?window_source=ok&openproject=ok  (flip rows of status.setup)
        GET /__mock/reset
        GET /__mock/stale                              (the next push execute answers 409 plan_stale once)
        GET /__mock/ledger?case=in_flight|lookalike|mismatch|old   (recovery states of the push ledger, see Mock.ledger_case)
        GET /__mock/claude                             (Claude access on, with proposals waiting: see Mock.seed_proposals)
Scenarios: ``normal`` (a working week, one amber unassigned context now), ``fresh`` (new install, setup todo, no
data), ``op_down`` (OpenProject unreachable), ``plan_expired`` (first execute answers 409 plan_expired),
``expired_session`` (every API call answers 401), ``errors`` (every API call answers 500), ``push_problems``
(execute: one entry fails, one outcome unknown), ``first_push`` (nothing was ever pushed: the plan carries the
first-push notice and execute refuses more than one entry), ``claude`` (Claude access is on and Claude left assignment
proposals and a push proposal that wait for the user).
"""

from __future__ import annotations

import copy
import hashlib
import json
import mimetypes
import os
import random
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
OP_BASE = "https://openproject.acme.example"  # the only host the real daemon ever talks to; the mock never connects to it
OP_USER_ID = 7  # "me" in the fake OpenProject: the owner a manually confirmed entry must have
VERIFY_MAX_RANGE_DAYS = 400  # pushplan.VERIFY_MAX_RANGE_DAYS: how far back "Verify with OpenProject" may look
CHROME_DIR = "/home/me/kiply/chrome-extension"  # fixed so fixtures and screenshots never depend on the checkout path
sys.path.insert(0, str(ROOT))

from kiply import config, timeutil  # noqa: E402

WEB_DIR = ROOT / "kiply" / "web"
UI_TOKEN = "mock-ui-token-" + "0" * 50
INGEST_TOKEN = hashlib.sha256(b"mock-ingest").hexdigest()
NONCE = "mock-nonce-0123456789"
SCENARIOS = ("normal", "fresh", "op_down", "plan_expired", "expired_session", "errors", "push_problems", "first_push", "claude")

CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'none'; object-src 'none'")
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}

FACET_RANK = {"app": 0, "track": 0, "project": 1, "domain": 1, "chat": 1, "channel": 1, "cwd": 1, "wm_class": 1, "pwa": 1,
              "section": 1, "meeting_app": 1, "branch": 2, "team": 2, "repo_path": 2, "host": 2, "browser_label": 2,
              "url": 3, "file": 3, "page_title": 3, "title": 3, "meeting": 3, "command": 3}
OP_WEIGHT = {"equals": 3, "prefix": 2, "contains": 1, "glob": 1}

# --------------------------------------------------------------------------- fixtures

WORK_PACKAGES = {
    1234: dict(id=1234, key="APEX-17", subject="Add CSV export to reports", status="In progress", status_closed=False, type="Task",
               project=dict(id=320, name="Apex Platform", identifier="APEX"), assignee="You", due_date=None, can_log_time=True, in_scope=True),
    1301: dict(id=1301, key="APEX-18", subject="Add retry backoff to the importer", status="In progress", status_closed=False, type="Task",
               project=dict(id=320, name="Apex Platform", identifier="APEX"), assignee="You", due_date="2026-12-18", can_log_time=True, in_scope=True),
    1410: dict(id=1410, key="ACME-5", subject="Weekly team meeting", status="In progress", status_closed=False, type="Task",
               project=dict(id=400, name="Acme Internal", identifier="ACME"), assignee="You", due_date=None, can_log_time=True, in_scope=True),
    1522: dict(id=1522, key="HB-9", subject="Harbor sync manager refactor", status="New", status_closed=False, type="Feature",
               project=dict(id=330, name="Harbor", identifier="HB"), assignee="Ana Ruiz", due_date=None, can_log_time=True, in_scope=True),
    1603: dict(id=1603, key="APEX-3", subject="Retire the old login page", status="Closed", status_closed=True, type="Task",
               project=dict(id=320, name="Apex Platform", identifier="APEX"), assignee="You", due_date=None, can_log_time=True, in_scope=True),
    5001: dict(id=5001, key="CUST-1", subject="Unrelated customer task", status="In progress", status_closed=False, type="Task",
               project=dict(id=999, name="Customer X", identifier="CUST"), assignee="You", due_date=None, can_log_time=True, in_scope=False),
}
ACTIVITIES = [dict(id=1, name="Development", is_default=False), dict(id=2, name="Management", is_default=False),
              dict(id=3, name="Meeting", is_default=False), dict(id=4, name="Testing", is_default=False)]

FG = {
    "vscode_atlas": dict(app="vscode", label="VS Code · atlas", ctx_key="vscode|project=atlas", title="main.c - atlas - Visual Studio Code",
                         facets={"project": "atlas", "branch": "task/apex-17-add-csv-export-to-reports", "file": "main.c"}),
    "vscode_atlas18": dict(app="vscode", label="VS Code · atlas", ctx_key="vscode|project=atlas", title="importer.c - atlas - Visual Studio Code",
                           facets={"project": "atlas", "branch": "task/apex-18-importer-retry-backoff", "file": "importer.c"}),
    "vscode_harbor": dict(app="vscode", label="VS Code · harbor", ctx_key="vscode|project=harbor", title="sync.cpp - harbor - Visual Studio Code",
                        facets={"project": "harbor", "branch": "main", "file": "sync.cpp"}),
    "chrome_github": dict(app="chrome", label="Chrome · github.com", ctx_key="chrome|domain=github.com", title="Add CSV export to reports by x · Pull Request #482",
                          facets={"domain": "github.com", "host": "github.com", "url": "github.com/AcmeLabs/atlas/pull/482", "page_title": "Add CSV export to reports by x · Pull Request #482"}),
    "chrome_op": dict(app="chrome", label="Chrome · openproject.acme.example", ctx_key="chrome|domain=openproject.acme.example", title="APEX-17 Add CSV export to reports",
                      facets={"domain": "openproject.acme.example", "host": "openproject.acme.example", "url": "openproject.acme.example/work_packages/1234"}),
    "teams_chat": dict(app="teams", label="Teams · Ana Ruiz", ctx_key="teams|chat=Ana Ruiz", title=None, facets={"section": "chat", "chat": "Ana Ruiz"}),
    "outlook": dict(app="outlook", label="Outlook", ctx_key="outlook|section=mail", title=None, facets={"section": "mail"}),
    "terminal": dict(app="terminal", label="Terminal · ~/projects/atlas", ctx_key="terminal|cwd=/home/me/projects/atlas", title="make test",
                     facets={"cwd": "/home/me/projects/atlas", "repo_path": "/home/me/projects/atlas", "branch": "task/apex-17-add-csv-export-to-reports", "command": "make"}),
}
# (start, end, key) in local clock; idle/locked/meeting are handled separately
TEMPLATE_FG = [("08:55", "10:20", "vscode_atlas"), ("10:20", "10:35", "chrome_github"), ("10:35", "10:50", "teams_chat"),
               ("10:50", "11:55", "vscode_atlas18"), ("11:55", "12:30", "terminal"), ("13:30", "15:00", "vscode_harbor"),
               ("15:00", "15:45", "chrome_op"), ("15:45", "16:10", "outlook"), ("16:10", "17:30", "vscode_atlas")]
TEMPLATE_IDLE = [("12:30", "13:30", "idle")]
TEMPLATE_LOCKED = [("17:30", "17:50", "locked")]
TEMPLATE_MEETING = [("11:00", "11:30", "Weekly sync")]

SEED_RULES = [
    dict(id=3, name="Atlas backend", enabled=True, action="assign", wp=1234,
         clauses=[{"app": "vscode", "project": "atlas"}, {"app": "chrome", "domain": "github.com"}, {"app": "terminal", "cwd": {"op": "prefix", "value": "/home/me/projects/atlas"}}],
         priority=0, activity_id=None, comment=None, applies_from=None, applies_until=None, origin="manual"),
    dict(id=4, name="Importer backoff branch", enabled=True, action="assign", wp=1301, clauses=[{"app": "vscode", "project": "atlas", "branch": {"op": "contains", "value": "apex-18"}}],
         priority=0, activity_id=None, comment=None, applies_from=None, applies_until=None, origin="suggestion"),
    dict(id=5, name="Weekly sync", enabled=True, action="assign", wp=1410, clauses=[{"app": "meeting", "meeting": {"op": "contains", "value": "Weekly sync"}}],
         priority=0, activity_id=3, comment="Weekly team meeting", applies_from=None, applies_until=None, origin="manual"),
    dict(id=6, name="Outlook is not work time", enabled=True, action="ignore", wp=None, clauses=[{"app": "outlook"}],
         priority=0, activity_id=None, comment=None, applies_from=None, applies_until=None, origin="manual"),
    dict(id=8, name="Harbor sync refactor", enabled=True, action="assign", wp=1522, clauses=[{"app": "vscode", "project": "harbor"}],
         priority=0, activity_id=None, comment=None, applies_from=None, applies_until=None, origin="suggestion"),
    dict(id=7, name="Generic calls", enabled=False, action="assign", wp=1410, clauses=[{"app": "meeting", "meeting": "Call"}],
         priority=0, activity_id=None, comment=None, applies_from=None, applies_until=None, origin="manual",
         warnings=["matches generic 'Call' meetings"]),
]


def hm_to_s(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 3600 + int(m) * 60


def clause_matches(clause: dict, facets: dict) -> bool:
    import fnmatch

    for name, matcher in clause.items():
        have = str(facets.get(name, "")).lower()
        if not have:
            return False
        op, want = ("equals", matcher) if isinstance(matcher, str) else (matcher.get("op"), matcher.get("value", ""))
        want = str(want).lower()
        if op == "equals":
            ok = have == want or (name == "url" and have.startswith(want + "/"))
        elif op == "prefix":
            ok = have.startswith(want)
        elif op == "contains":
            ok = want in have
        elif op == "glob":
            ok = fnmatch.fnmatchcase(have, want)
        else:
            ok = False
        if not ok:
            return False
    return True


def rule_sort_key(rule: dict, clause: dict):
    rank = max((FACET_RANK.get(k, 0) for k in clause), default=0)
    weight = sum(OP_WEIGHT.get(("equals" if isinstance(m, str) else m.get("op")), 0) for m in clause.values())
    return (rule.get("priority", 0), rank, len(clause), weight, rule.get("updated_at", 0), rule["id"])


class Mock:
    """All mutable state of one mock daemon."""

    def __init__(self, scenario: str = "normal"):
        self.lock = threading.RLock()
        self.started = time.time()
        self._today_cut: tuple[str, float] | None = None  # (day, instant) today's data is clipped at, fixed on first use
        self.reset(scenario)

    # ---- state
    def reset(self, scenario: str | None = None) -> None:
        with self.lock:
            self.scenario = scenario or getattr(self, "scenario", "normal")
            self.delays: dict[str, float] = {}
            self.rules = copy.deepcopy(SEED_RULES)
            for i, r in enumerate(self.rules):
                r["created_at"] = r["updated_at"] = 1_700_000_000 + i
            self.next_rule_id = 100
            self.manual: list[dict] = []
            self.next_manual_id = 1
            self.blocks: list[dict] = []
            self.next_meeting_id = 500
            self.blocks: list[dict] = []
            self.dismissed: set[str] = set()
            self.paused_until: float | None = None
            self.settings = self._default_settings()
            self.api_key_set = self.scenario != "fresh"
            self.plans: dict[str, dict] = {}
            self.executed: dict[str, dict] = {}
            self.expired_once = False
            self.stale_next = False
            self.pushes = [] if self.scenario in ("fresh", "first_push") else self._seed_pushes()
            self.next_push_id = 100
            self.missing_ids = {2}
            self.op_entries: list[dict] = []  # time entries the fake OpenProject holds beyond the ledger (see ledger_case)
            self._seed_out_of_scope()
            self.setup_override: dict[str, str] = {}
            self.proposals: list[dict] = []
            self.next_proposal_id = 1
            if self.scenario == "claude":
                self.settings["mcp"]["enabled"] = True
                self.seed_proposals()
            self.purged_before: str | None = None
            self.vscode_done = False
            self.log: list[tuple[str, str, int]] = []

    def seed_proposals(self) -> None:
        """What Claude would have left (SPEC 7.11): the contexts the rules do not cover, with a scope each, and a push proposal."""
        self.settings["mcp"]["enabled"] = True
        day = self.long_day()
        other = next(d for d in (timeutil.add_days(day, -k) for k in range(1, 8)) if self.has_data(d) and not timeutil.is_weekend(d))
        teams = FG["teams_chat"]["facets"]
        op = {"app": "chrome", "domain": "openproject.acme.example"}
        chat = next((x for x in self.resolved(day) if x["kind"] == "active" and clause_matches({"app": "teams", **teams}, x["facets"])), None)
        first = chat["start"] if chat else timeutil.day_bounds(day)[0] + 10 * 3600
        window = {"start": first, "end": first + 600}  # the first ten minutes of the chat
        proposals = [
            dict(kind="assign", day=day, scope="rule", action="assign", clause=op, label="Chrome · openproject.acme.example", wp_id=1234, confidence=0.91,
                 rationale="OpenProject pages were open while you worked on APEX-17 on 5 of the last 8 days.", applies_from=None, activity_id=None, comment=None, window=None),
            dict(kind="assign", day=day, scope="day", action="assign", clause={"app": "teams", **teams}, label="Teams · Ana Ruiz", wp_id=1301, confidence=0.62,
                 rationale="Chats with Ana went to APEX-18 on 3 of the last 4 days she appeared.", applies_from=None, activity_id=None, comment=None, window=None),
            dict(kind="assign", day=day, scope="window", action="assign", clause={"app": "teams", **teams}, label="Teams · Ana Ruiz (first 10 minutes)", wp_id=1522, confidence=0.35,
                 rationale="Only this stretch matches the Harbor sync refactor: Ana asked about it.", applies_from=None, activity_id=None, comment=None, window=window),
            dict(kind="assign", day=other, scope="day", action="assign", clause=op, label="Chrome · openproject.acme.example", wp_id=1234, confidence=0.84,
                 rationale="Same pattern as the other days.", applies_from=None, activity_id=None, comment=None, window=None),
            dict(kind="push", day=other, **{"from": other, "to": day}, note="Both days are fully assigned; the Teams chat is the only open question.",
                 summary=dict(entries=6, minutes=690, blocking_errors=[], unassigned_s=1500)),
        ]
        for p in proposals:
            p.update(id=self.next_proposal_id, status="pending", created_at=self.now(), decided_at=None, result=None)
            if p["kind"] == "assign":
                p["wp"] = rule_wp(p["wp_id"])
                p["warnings"] = []
                p["seconds"] = self.measure(p)
            self.next_proposal_id += 1
            self.proposals.append(p)

    def measure(self, p: dict) -> float:
        total = 0.0
        for s in self.resolved(p["day"]):
            if s["kind"] != "active" or not clause_matches(p["clause"], s["facets"]):
                continue
            lo, hi = (max(s["start"], p["window"]["start"]), min(s["end"], p["window"]["end"])) if p.get("window") else (s["start"], s["end"])
            total += max(0.0, hi - lo)
        return round(total, 1)

    def _default_settings(self) -> dict:
        s = copy.deepcopy(config.DEFAULTS)
        s["integrations"]["chrome_extension_dir"] = CHROME_DIR
        s["openproject"]["base_url"] = OP_BASE
        return s

    def _seed_out_of_scope(self) -> None:
        """Day -3 (a workday with data) has its OpenProject browsing assigned to an out-of-scope work package."""
        today = timeutil.today()
        found = [d for d in (timeutil.add_days(today, -k) for k in range(1, 13)) if self.has_data(d) and not timeutil.is_weekend(d)]
        if len(found) < 3:
            return
        fg, _, _, _ = self.day_raw(found[2])
        for a, b, key in fg:
            if key == "chrome_op":
                self.manual.append(dict(id=self.next_manual_id, start=a, end=b, track="foreground", action="assign", wp=5001, created_at=1_700_000_100, name=None))
                self.next_manual_id += 1

    def _seed_pushes(self) -> list[dict]:
        today = timeutil.today()
        base = time.time() - 14 * 86400
        rows = [
            (1, 20, 1234, 6.0, "created", 9001, "VS Code, Chrome"),
            (2, 19, 1301, 2.25, "created", 9002, "VS Code"),
            (3, 18, 1410, 0.5, "created", 9003, "Meeting (Teams)"),
            (4, 17, 1234, 3.0, "unknown", None, "VS Code"),
            (5, 16, 1522, 1.0, "released", None, "VS Code"),
            (6, 15, 1234, 1.25, "failed", None, "VS Code"),
        ]
        out = []
        for pid, days_ago, wp, hours, status, op_id, comment in rows:
            w = WORK_PACKAGES[wp]
            out.append(dict(id=pid, batch_id="b-seed", created_at=base + pid * 3600, spent_on=timeutil.add_days(today, -days_ago), wp_id=wp, wp_key=w["key"],
                            wp_subject=w["subject"], project_id=w["project"]["id"], hours=hours, seconds=hours * 3600, comment=comment,
                            activity_id=1, activity_name="Development", op_time_entry_id=op_id, status=status,
                            error="Validation failed: Work package is invalid." if status == "failed" else None,
                            released_at=base + 7200 if status == "released" else None))
        return out

    # ---- ledger recovery (G5): what the fake OpenProject holds decides entry_may_exist, entry_mismatch and recheck
    def look_alikes(self, p: dict) -> list[dict]:
        """Entries that could be the one a pending/unknown row created: same day, work package and minutes, not linked to another row."""
        claimed = {x["op_time_entry_id"] for x in self.pushes if x["op_time_entry_id"] and x["id"] != p["id"]}
        minutes = int(float(p["hours"]) * 60 + 0.5)
        return sorted((e for e in self.op_entries if e["id"] not in claimed and e["spent_on"] == p["spent_on"] and e["wp_id"] == p["wp_id"] and e["minutes"] == minutes),
                      key=lambda e: e["id"])

    def ledger_case(self, name: str, q: dict) -> dict:
        """Put the ledger into a recovery state (all on the seeded 'unknown' row, 3 h on APEX-17), for the UI and its tests.

        ``in_flight``: that row is being sent right now (resolve answers 409 push_in_flight, recheck 409 push_in_progress).
        ``lookalike&n=1``: OpenProject holds n entries (#9876, #9877, ...) that look like it (release answers 409 entry_may_exist,
        recheck finds them). ``mismatch&fields=day,minutes``: OpenProject holds entry #7777 that differs in those fields
        (day, work package, minutes, owner) (confirm answers 409 entry_mismatch). ``old&days=45&missing=1``: one more created push
        spent that many days ago, flagged missing in OpenProject when ``missing=1`` (History verify over a ledger older than 31 days).
        Without any case the fake OpenProject holds nothing and cannot be asked: a typed entry id is accepted, as the daemon does
        when OpenProject is unreachable."""
        row = next((p for p in self.pushes if p["status"] == "unknown"), None)
        today = timeutil.today()
        if name == "old":
            w = WORK_PACKAGES[1234]
            days = int((q.get("days") or ["45"])[0])
            pid = max([p["id"] for p in self.pushes] + [self.next_push_id]) + 1
            self.pushes.append(dict(id=pid, batch_id="b-old", created_at=time.time() - 14 * 86400 - pid, spent_on=timeutil.add_days(today, -days), wp_id=1234, wp_key=w["key"],
                                    wp_subject=w["subject"], project_id=w["project"]["id"], hours=1.0, seconds=3600, comment="VS Code", activity_id=1, activity_name="Development",
                                    op_time_entry_id=9500 + pid, status="created", error=None, released_at=None))
            if (q.get("missing") or ["0"])[0] == "1":
                self.missing_ids.add(pid)
            return {"case": name, "push_id": pid}
        if row is None:
            raise ApiErr(409, "no_unknown_row", "the ledger has no unknown row in this scenario")
        minutes = int(float(row["hours"]) * 60 + 0.5)
        if name == "in_flight":
            row["in_flight"] = True
        elif name == "lookalike":
            for i in range(max(1, min(5, int((q.get("n") or ["1"])[0])))):
                self.op_entries.append(dict(id=9876 + i, spent_on=row["spent_on"], wp_id=row["wp_id"], minutes=minutes, user_id=OP_USER_ID))
        elif name == "mismatch":
            fields = {f for f in (q.get("fields") or ["day,minutes"])[0].split(",") if f}
            self.op_entries.append(dict(id=7777, spent_on=timeutil.add_days(row["spent_on"], 1) if "day" in fields else row["spent_on"],
                                        wp_id=1301 if "work package" in fields else row["wp_id"], minutes=minutes + 15 if "minutes" in fields else minutes,
                                        user_id=OP_USER_ID + 1 if "owner" in fields else OP_USER_ID))
        else:
            raise ApiErr(400, "bad_case", "cases: in_flight, lookalike, mismatch, old")
        return {"case": name, "push_id": row["id"]}

    # ---- timeline
    def now(self) -> float:
        return time.time()

    def has_data(self, day: str) -> bool:
        if self.scenario == "fresh":
            return False
        today = timeutil.parse_day(timeutil.today())
        age = (today - timeutil.parse_day(day)).days
        if age < 0 or age > 12:
            return False
        if timeutil.is_weekend(day):
            # only the most recent Saturday before today has a short stretch of work, to exercise weekend handling in
            # Push; today always has some, so that the views have something to show on every day of the week
            return day in (self.last_saturday(), timeutil.today())
        return True

    def last_saturday(self) -> str:
        """The latest Saturday strictly before today (on a Saturday: a week ago), always inside a 9 day push range."""
        today = timeutil.parse_day(timeutil.today())
        return timeutil.add_days(timeutil.today(), -(((today.weekday() - 5) % 7) or 7))

    def long_day(self) -> str:
        """The latest weekday strictly before today: a long day that puts it over the daily cap in Push."""
        return next(d for d in (timeutil.add_days(timeutil.today(), -k) for k in range(1, 8)) if not timeutil.is_weekend(d))

    def day_raw(self, day: str):
        """(foreground segments, meetings, idle, locked) as absolute timestamps, clipped at now."""
        start, end = timeutil.day_bounds(day)
        blocks = [(b["start"], min(b["end"], end), b["title"]) for b in self.blocks if start <= b["start"] < end]
        if not self.has_data(day):
            return [], blocks, [], []
        rnd = random.Random(day)
        shift = (rnd.randint(-3, 3)) * 300
        weekend = timeutil.is_weekend(day)
        now = self.now()
        if day == timeutil.today():
            # Before 12:30 local time pretend the morning's data exists up to then: a mock that is empty at 08:00 (or
            # on a Sunday) would make every view test depend on the hour it runs at
            now = max(now, start + hm_to_s("12:30"))
            # Today's data is cut at ONE instant for the whole life of the mock. A cut that follows the clock makes the
            # segment that is running right now grow by milliseconds between a preview and the assign that follows it,
            # and a test that compares the two seconds fails for an hour or so every day.
            if self._today_cut is None or self._today_cut[0] != day:
                self._today_cut = (day, now)
            now = self._today_cut[1]
        fg, meet, idle, locked = [], [], [], []
        if weekend:
            fg.append((start + hm_to_s("10:10"), start + hm_to_s("10:50"), "vscode_harbor"))
            fg.append((start + hm_to_s("10:50"), start + hm_to_s("11:10"), "teams_chat"))  # something left to assign
        else:
            for a, b, key in TEMPLATE_FG:
                fg.append((start + hm_to_s(a) + shift, start + hm_to_s(b) + shift, key))
            for a, b, name in TEMPLATE_MEETING:
                meet.append((start + hm_to_s(a) + shift, start + hm_to_s(b) + shift, name))
            for a, b, _ in TEMPLATE_IDLE:
                idle.append((start + hm_to_s(a) + shift, start + hm_to_s(b) + shift))
            for a, b, _ in TEMPLATE_LOCKED:
                locked.append((start + hm_to_s(a) + shift, start + hm_to_s(b) + shift))
            if day == self.long_day():  # a long day: exercises the daily cap in Push
                fg.append((start + hm_to_s("18:00"), start + hm_to_s("20:00"), "vscode_atlas"))
        clip = lambda a, b: (a, min(b, now)) if a < now else None  # noqa: E731
        fg = [(c[0], c[1], k) for (a, b, k) in fg if (c := clip(a, b))]
        meet = [(c[0], c[1], n) for (a, b, n) in meet if (c := clip(a, b))] + blocks
        idle = [c for (a, b) in idle if (c := clip(a, b))]
        locked = [c for (a, b) in locked if (c := clip(a, b))]
        return fg, meet, idle, locked

    def raw_slices(self, day: str) -> list[dict]:
        fg, meet, idle, locked = self.day_raw(day)
        points = sorted({p for seg in fg for p in seg[:2]} | {p for seg in meet for p in seg[:2]} | {p for seg in idle for p in seg} | {p for seg in locked for p in seg})
        slices: list[dict] = []
        for a, b in zip(points, points[1:]):
            mid = (a + b) / 2
            m = next((x for x in meet if x[0] <= mid < x[1]), None)
            f = next((x for x in fg if x[0] <= mid < x[1]), None)
            i = next((x for x in idle if x[0] <= mid < x[1]), None)
            lk = next((x for x in locked if x[0] <= mid < x[1]), None)
            if lk:
                spec = dict(track="foreground", kind="locked", app="locked", label="Locked", ctx_key="locked", title=None, facets={"app": "locked", "track": "foreground"})
            elif m:
                spec = dict(track="meeting", kind="active", app="meeting", label=f"Meeting · {m[2]}", ctx_key=f"meeting|teams|{m[2]}", title=None,
                            facets={"app": "meeting", "track": "meeting", "meeting_app": "teams", "meeting": m[2]})
            elif i:
                spec = dict(track="foreground", kind="idle", app="idle", label="Idle", ctx_key="idle", title=None, facets={"app": "idle", "track": "foreground"})
            elif f:
                t = FG[f[2]]
                spec = dict(track="foreground", kind="active", app=t["app"], label=t["label"], ctx_key=t["ctx_key"], title=t["title"],
                            facets={"app": t["app"], "track": "foreground", **t["facets"]})
            else:
                continue
            spec.update(start=a, end=b, seconds=round(b - a, 3))
            slices.append(spec)
        return slices

    def winner(self, facets: dict, day: str):
        best = None
        for r in self.rules:
            if not r["enabled"]:
                continue
            if r.get("applies_from") and day < r["applies_from"]:
                continue
            if r.get("applies_until") and day > r["applies_until"]:
                continue
            for c in r["clauses"]:
                if clause_matches(c, facets):
                    k = rule_sort_key(r, c)
                    if best is None or k > best[0]:
                        best = (k, r)
        return best[1] if best else None

    def assignment_of(self, s: dict, day: str):
        if s["kind"] != "active" or s["app"] == "private":
            return None
        for m in sorted(self.manual, key=lambda x: -x["created_at"]):
            if m["start"] <= s["start"] and s["end"] <= m["end"] and m["track"] in ("any", s["track"]):
                return self._assignment("manual", m, None, m["id"])
        r = self.winner(s["facets"], day)
        # a suggest-only rule that wins leaves its time unassigned (it is offered as a suggestion instead)
        return self._assignment("rule", r, r["id"], None) if r and r["action"] != "suggest" else None

    def _assignment(self, source: str, obj: dict, rule_id, manual_id):
        action = obj["action"]
        wp = WORK_PACKAGES.get(obj.get("wp")) if obj.get("wp") else None
        return dict(source=source, rule_id=rule_id, rule_name=obj.get("name") if source == "rule" else None, manual_id=manual_id, push_id=None, action=action,
                    wp_id=wp["id"] if wp else None, wp_key=wp["key"] if wp else None, wp_label=f"#{wp['id']} {wp['subject']}" if wp else None,
                    project=wp["project"]["name"] if wp else None)

    def resolved(self, day: str) -> list[dict]:
        out = []
        for s in self.raw_slices(day):
            a = self.assignment_of(s, day)
            s = dict(s, assignment=a, pushed=False)
            s["billable"] = s["kind"] == "active" and not (a and a["action"] == "ignore")
            out.append(s)
        merged: list[dict] = []
        for s in out:
            p = merged[-1] if merged else None
            sig = lambda x: (x["ctx_key"], x["track"], x["kind"], json.dumps(x["assignment"], sort_keys=True), x["title"])  # noqa: E731
            if p and abs(p["end"] - s["start"]) < 0.001 and sig(p) == sig(s):
                p["end"] = s["end"]
                p["seconds"] = round(p["end"] - p["start"], 3)
            else:
                merged.append(s)
        return merged

    @staticmethod
    def totals(slices: list[dict]) -> dict:
        t = dict(tracked_s=0, active_s=0, billable_s=0, assigned_s=0, unassigned_s=0, ignored_s=0, idle_s=0, locked_s=0, meeting_s=0, pushed_s=0, pushable_s=0)
        for s in slices:
            sec = s["seconds"]
            t["tracked_s"] += sec
            if s["kind"] == "idle":
                t["idle_s"] += sec
            elif s["kind"] == "locked":
                t["locked_s"] += sec
            else:
                t["active_s"] += sec
                if s["track"] == "meeting":
                    t["meeting_s"] += sec
                a = s["assignment"]
                if a and a["action"] == "ignore":
                    t["ignored_s"] += sec
                else:
                    t["billable_s"] += sec
                    if a:
                        t["assigned_s"] += sec
                    else:
                        t["unassigned_s"] += sec
        t["pushable_s"] = t["assigned_s"] - t["pushed_s"]
        return {k: round(v, 3) for k, v in t.items()}


# --------------------------------------------------------------------------- API helpers

class ApiErr(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details or {}


APP_LABEL = {"vscode": "VS Code", "chrome": "Chrome", "teams": "Teams", "outlook": "Outlook", "terminal": "Terminal", "meeting": "Meeting", "other": "Other"}
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def need_day(value, name="date") -> str:
    if not isinstance(value, str) or not DAY_RE.match(value):
        raise ApiErr(400, "bad_range", f"{name} must be YYYY-MM-DD")
    try:
        timeutil.parse_day(value)
    except ValueError:
        raise ApiErr(400, "bad_range", f"{name} is not a valid date") from None
    return value


def need_range(q: dict, max_days=400) -> tuple[str, str]:
    a, b = need_day(q.get("from"), "from"), need_day(q.get("to"), "to")
    if a > b or len(list(timeutil.iter_days(a, b))) > max_days:
        raise ApiErr(400, "bad_range", f"range must be ordered and at most {max_days} days")
    return a, b


def hours_label(s: float) -> str:
    return f"{int(s // 3600)}h{int(s % 3600 // 60):02d}"


def context_clause(f: dict) -> dict:
    app = f.get("app")
    if app == "vscode":
        return {"app": "vscode", "project": f["project"]}
    if app == "chrome":
        return {"app": "chrome", "domain": f["domain"]}
    if app == "teams":
        return {"app": "teams", "chat": f["chat"]}
    if app == "outlook":
        return {"app": "outlook", "section": f["section"]}
    if app == "terminal":
        return {"app": "terminal", "cwd": f["cwd"]}
    if app == "meeting":
        return {"app": "meeting", "meeting_app": f["meeting_app"], "meeting": f["meeting"]}
    return {"app": app}


def wp_json(w: dict) -> dict:
    return copy.deepcopy(w)


def rule_wp(w_id):
    w = WORK_PACKAGES.get(w_id)
    return None if not w else dict(id=w["id"], key=w["key"], subject=w["subject"], project_id=w["project"]["id"], project_name=w["project"]["name"])


def validate_clauses(clauses) -> None:
    if not isinstance(clauses, list) or not clauses or len(clauses) > 20:
        raise ApiErr(400, "bad_rule", "clauses must be a list of 1 to 20 clauses")
    for c in clauses:
        if not isinstance(c, dict) or not c or len(c) > 8:
            raise ApiErr(400, "bad_rule", "each clause needs 1 to 8 conditions")
        for k, v in c.items():
            if k not in FACET_RANK:
                raise ApiErr(400, "bad_rule", f"unknown facet {k!r}")
            op, val = ("equals", v) if isinstance(v, str) else (v.get("op"), v.get("value"))
            if op not in OP_WEIGHT or not isinstance(val, str) or not val.strip() or len(val) > 200:
                raise ApiErr(400, "bad_rule", f"bad matcher for {k!r}")
            if op in ("contains", "glob") and len(val.strip()) < 2:
                raise ApiErr(400, "bad_rule", "contains/glob values need at least 2 characters")


def validate_rule_fields(b: dict) -> None:
    """The scalar checks of rules.normalize_rule: the real daemon refuses these instead of coercing them."""
    if b.get("name") is not None and not isinstance(b["name"], str):
        raise ApiErr(400, "bad_rule", "name must be text")
    if not isinstance(b.get("enabled", True), bool):
        raise ApiErr(400, "bad_rule", "enabled must be true or false")
    pr = b.get("priority", 0)
    if isinstance(pr, bool) or not isinstance(pr, int) or not -1000 <= pr <= 1000:
        raise ApiErr(400, "bad_rule", "priority must be an integer in [-1000, 1000]")


def body_get(body: dict, key: str, kind, default=None):
    v = body.get(key, default)
    if v is not None and not isinstance(v, kind):
        raise ApiErr(400, "bad_request", f"{key} has the wrong type")
    return v


# --------------------------------------------------------------------------- handlers: status, day, days, activities

def h_status(m: Mock, r):
    now = m.now()
    fresh = m.scenario == "fresh"
    t = FG["teams_chat"]
    facets = {"app": "teams", "track": "foreground", **t["facets"]}
    rule = m.winner(facets, timeutil.today())
    assignment = m._assignment("rule", rule, rule["id"], None) if rule else None
    paused = m.paused_until if m.paused_until and m.paused_until > now else None
    setup = [
        dict(id="daemon", state="ok", detail="", action=None),
        dict(id="window_source", state="todo" if fresh else "ok", detail="GNOME extension not connected" if fresh else "Connected",
             action="Log out and back in once, then check this card" if fresh else None),
        dict(id="browser_source", state="optional" if fresh else "ok", detail="Chrome extension not connected" if fresh else "1 browser profile",
             action=f"chrome://extensions → Developer mode → Load unpacked → {CHROME_DIR}" if fresh else None),
        dict(id="openproject", state="ok" if m.api_key_set else "todo", detail="" if m.api_key_set else "API key missing", action=None if m.api_key_set else "Settings → OpenProject"),
        dict(id="git_roots", state="ok", detail="12 repos"),
        dict(id="calendar", state="optional", detail=""),
        # last, like the daemon (G2): ok once window.title is set, otherwise the opt-in is offered
        dict(id="vscode", state="ok" if m.vscode_done else "optional",
             detail="window.title is set" if m.vscode_done else "window.title is not set: VS Code projects are harder to recognise",
             action=None if m.vscode_done else "Settings → Integrations → Set up VS Code"),
    ]
    for row in setup:
        if row["id"] in m.setup_override:
            row["state"] = m.setup_override[row["id"]]
            if row["state"] == "ok":
                row["detail"], row["action"] = "Connected", None
    ws_ok = next(x for x in setup if x["id"] == "window_source")["state"] == "ok"
    return 200, {
        "version": "0.1.0-mock", "now": now, "uptime_s": int(now - m.started), "paused_until": paused,
        "tracker": {
            "window_source": {"connected": ws_ok, "last_sample_age_s": 2.4 if ws_ok else None},
            "browser_source": {"connected": not fresh, "last_sample_age_s": None if fresh else 12.0,
                               "instances": [] if fresh else [{"instance": "7f6c1d0e-0000-4000-8000-000000000001", "label": "Work", "age_s": 12}]},
            "mic": {"active": False, "apps": []}, "camera": {"active": False, "apps": []}, "idle": False, "locked": False,
            "current": {"label": t["label"], "app": t["app"], "ctx_key": t["ctx_key"], "clause": context_clause(facets), "since": now - 420, "assignment": assignment} if ws_ok else None,
            "meeting": None,
        },
        "openproject": {"configured": m.api_key_set, "base_url": m.settings["openproject"]["base_url"], "api_key_source": "secrets" if m.api_key_set else None,
                        "user": {"id": 7, "name": "Robin Lee"} if m.api_key_set else None},
        "setup": setup,
        "paths": {"config_dir": "/home/me/.config/kiply", "data_dir": "/home/me/.local/share/kiply", "db": "/home/me/.local/share/kiply/kiply.db"},
        "warnings": ["repaired permissions of config.json"] if fresh else [],
        "claude": {"enabled": m.settings["mcp"]["enabled"], "pending_proposals": sum(1 for x in m.proposals if x["status"] == "pending"),
                   "pending_assign": sum(1 for x in m.proposals if x["status"] == "pending" and x["kind"] == "assign"),
                   "pending_push": sum(1 for x in m.proposals if x["status"] == "pending" and x["kind"] == "push")},
    }


def meetings_of(m: Mock, day: str) -> list[dict]:
    _, meet, _, _ = m.day_raw(day)
    out = []
    for a, b, name in meet:
        manual = any(blk["title"] == name and blk["start"] == a for blk in m.blocks)
        facets = {"app": "meeting", "track": "meeting", "meeting_app": "manual" if manual else "teams", "meeting": name}
        rule = m.winner(facets, day)
        mid = next((blk["id"] for blk in m.blocks if blk["title"] == name and blk["start"] == a), 9)
        out.append(dict(id=mid, start=a, end=b, seconds=round(b - a, 3), title=name, app="manual" if manual else "teams", evidence=["manual"] if manual else ["title", "mic"],
                        weak=False, assignment=m._assignment("rule", rule, rule["id"], None) if rule else None, pushed_s=0))
    return out


def h_day(m: Mock, r):
    day = need_day(r.query.get("date"))
    slices = m.resolved(day)
    totals = m.totals(slices)
    by_wp: dict[int, dict] = {}
    by_app: dict[str, float] = {}
    for s in slices:
        if s["kind"] != "active":
            continue
        by_app[s["app"]] = by_app.get(s["app"], 0) + s["seconds"]
        a = s["assignment"]
        if a and a["action"] == "assign":
            row = by_wp.setdefault(a["wp_id"], dict(wp_id=a["wp_id"], label=a["wp_label"], seconds=0, pushed_s=0))
            row["seconds"] += s["seconds"]
    gaps = []
    for p, n in zip(slices, slices[1:]):
        if n["start"] - p["end"] >= 60:
            gaps.append(dict(start=p["end"], end=n["start"], reason="no_data"))
    start, _ = timeutil.day_bounds(day)
    rnd = random.Random(day)
    has = bool(slices)
    return 200, {
        "date": day, "timezone": timeutil.local_tz_name(), "first_ts": slices[0]["start"] if has else None, "last_ts": slices[-1]["end"] if has else None,
        "dismissed": day in m.dismissed, "slices": slices, "meetings": meetings_of(m, day),
        "agent_sessions": [dict(id=1, agent="claude-code", label="Claude Code", session="3f9a1c2e", start=start + hm_to_s("10:05"),
                                end=start + hm_to_s("10:41"), seconds=2160, cwd="/home/me/projects/atlas",
                                repo_path="/home/me/projects/atlas", project="atlas", branch="task/apex-17-export", live=False)] if has else [],
        "open_windows": [dict(window_id="101", app="teams", label="Teams · chat: Ana Ruiz", start=slices[0]["start"], end=slices[-1]["end"]),
                         dict(window_id="102", app="vscode", label="VS Code · atlas", start=slices[0]["start"], end=slices[-1]["end"])] if has else [],
        "open_tabs": [dict(instance="7f6c1d0e-0000-4000-8000-000000000001", window_id=12, type="normal", domains=[
            dict(domain="github.com", count=6, audible=False, focused_s=1200, titles=["Add CSV export to reports by x · Pull Request #482"]),
            dict(domain="openproject.acme.example", count=3, audible=False, focused_s=2700, titles=["APEX-17 Add CSV export to reports"])])] if has else [],
        "evidence": [dict(ts=start + hm_to_s("11:42"), kind="commit", label="a1b2c3 [APEX-17] Add CSV export to reports", repo="atlas",
                          wp_hints=[dict(kind="key", value="APEX-17", source="commit")])] if has else [],
        "quality": {"gaps": gaps, "chrome_without_site_s": 480 if has and rnd.random() < 0.34 else 0},
        "totals": totals,
        "by_wp": sorted(by_wp.values(), key=lambda x: -x["seconds"]),
        "by_app": [dict(app=a, label=APP_LABEL.get(a, a), seconds=round(sec, 3)) for a, sec in sorted(by_app.items(), key=lambda kv: -kv[1])],
    }


def h_days(m: Mock, r):
    a, b = need_range(r.query)
    days = []
    for d in timeutil.iter_days(a, b):
        t = m.totals(m.resolved(d))
        days.append(dict(date=d, tracked_s=t["tracked_s"], assigned_s=t["assigned_s"], unassigned_s=t["unassigned_s"], ignored_s=t["ignored_s"], idle_s=t["idle_s"],
                         meeting_s=t["meeting_s"], pushed_s=t["pushed_s"], pushable_s=0 if d in m.dismissed else t["pushable_s"], is_weekend=timeutil.is_weekend(d), dismissed=d in m.dismissed))
    return 200, {"days": days}


def h_dismiss(m: Mock, r):
    day = need_day(r.params[0])
    if body_get(r.body, "dismissed", bool) is True:
        m.dismissed.add(day)
    else:
        m.dismissed.discard(day)
    return 200, {"date": day, "dismissed": day in m.dismissed}


def agg(slices: list[dict]) -> dict:
    sec = sum(s["seconds"] for s in slices)
    ignored = sum(s["seconds"] for s in slices if s["assignment"] and s["assignment"]["action"] == "ignore")
    assigned = sum(s["seconds"] for s in slices if s["assignment"] and s["assignment"]["action"] == "assign")
    kinds = {(s["assignment"]["action"], s["assignment"]["wp_id"]) if s["assignment"] else None for s in slices}
    if kinds == {None}:
        a = None
    elif len(kinds) > 1:
        a = {"mixed": True}
    else:
        first = next(s["assignment"] for s in slices if s["assignment"])
        a = {"source": first["source"], "rule_id": first["rule_id"], "action": first["action"], "wp_id": first["wp_id"], "wp_label": first["wp_label"], "mixed": False}
    return dict(seconds=round(sec, 3), assigned_s=round(assigned, 3), unassigned_s=round(sec - assigned - ignored, 3), ignored_s=round(ignored, 3), pushed_s=0, assignment=a)


def h_activities(m: Mock, r):
    a, b = need_range(r.query)
    slices = []
    for d in timeutil.iter_days(a, b):
        slices += [s for s in m.resolved(d) if s["kind"] == "active"]
    if "start" in r.query or "end" in r.query:  # a window of time: the slices clipped to it, as the daemon does
        try:
            lo, hi = float(r.query["start"]), float(r.query["end"])
        except (KeyError, ValueError):
            raise ApiErr(400, "bad_request", "start and end must be given together, as numbers (epoch seconds)") from None
        if not hi > lo:
            raise ApiErr(400, "bad_request", "end must be after start")
        slices = [dict(s, start=max(s["start"], lo), end=min(s["end"], hi), seconds=min(s["end"], hi) - max(s["start"], lo))
                  for s in slices if s["end"] > lo and s["start"] < hi]
    groups = []
    for app in sorted({s["app"] for s in slices}, key=lambda x: -sum(s["seconds"] for s in slices if s["app"] == x)):
        in_app = [s for s in slices if s["app"] == app]
        nodes = []
        for ck in sorted({s["ctx_key"] for s in in_app}, key=lambda x: -sum(s["seconds"] for s in in_app if s["ctx_key"] == x)):
            sl = [s for s in in_app if s["ctx_key"] == ck]
            clause = context_clause(sl[0]["facets"])
            children = []
            if app == "vscode" and len({s["facets"].get("branch") for s in sl}) > 1:
                for br in sorted({s["facets"]["branch"] for s in sl}):
                    cs = [s for s in sl if s["facets"]["branch"] == br]
                    children.append(dict(id=f"{ck}#branch={br}", level="detail", label=f"branch {br}", clause={**clause, "branch": br}, children=[], **agg(cs)))
            if app == "chrome":
                for u in sorted({s["facets"].get("url") for s in sl if s["facets"].get("url")}):
                    cs = [s for s in sl if s["facets"].get("url") == u]
                    children.append(dict(id=f"{ck}#url={u}", level="detail", label=cs[0]["facets"].get("page_title") or u, clause={**clause, "url": {"op": "prefix", "value": u}}, children=[], **agg(cs)))
            nodes.append(dict(id=ck, level="context", label=sl[0]["label"].split("·", 1)[-1].strip() if app not in ("meeting", "outlook") else sl[0]["label"], ctx_key=ck,
                              track=sl[0]["track"], clause=clause, children=children, **agg(sl)))
        groups.append(dict(app=app, label=APP_LABEL.get(app, app), nodes=nodes, **{k: v for k, v in agg(in_app).items() if k != "assignment"}))
    return 200, {"from": a, "to": b, "groups": groups}


def h_open(m: Mock, r):
    day = timeutil.today()
    if m.scenario == "fresh" or not m.resolved(day) and not m.has_data(day):
        return 200, {"ts": m.now(), "groups": []}
    items = lambda *rows: [dict(id=str(i), kind=k, label=lbl, sub=sub, clause=cl, count=cnt, audible=False, focused=foc) for i, (k, lbl, sub, cl, cnt, foc) in enumerate(rows, 1)]  # noqa: E731
    return 200, {"ts": m.now(), "groups": [
        dict(app="vscode", label="VS Code", items=items(("window", "atlas", "branch task/apex-17-add-csv-export-to-reports", {"app": "vscode", "project": "atlas"}, None, False))),
        dict(app="chrome", label="Chrome", items=items(("domain", "github.com", "6 tabs", {"app": "chrome", "domain": "github.com"}, 6, True),
                                                       ("domain", "openproject.acme.example", "3 tabs", {"app": "chrome", "domain": "openproject.acme.example"}, 3, False))),
        dict(app="teams", label="Teams", items=items(("window", "Ana Ruiz", "chat", {"app": "teams", "chat": "Ana Ruiz"}, None, False))),
        dict(app="terminal", label="Terminal", items=items(("window", "~/projects/atlas", "make test", {"app": "terminal", "cwd": "/home/me/projects/atlas"}, None, False))),
    ]}


# --------------------------------------------------------------------------- handlers: rules, assign, suggestions

def rule_json(m: Mock, rule: dict) -> dict:
    secs, last = 0.0, 0.0
    today = timeutil.today()
    for d in timeutil.iter_days(timeutil.add_days(today, -29), today):
        for s in m.resolved(d):
            if s["kind"] == "active" and s["assignment"] and s["assignment"]["rule_id"] == rule["id"]:
                secs += s["seconds"]
                last = max(last, s["end"])
    warnings = list(rule.get("warnings", []))
    for c in rule["clauses"]:
        mt = c.get("meeting")
        v = mt if isinstance(mt, str) else (mt or {}).get("value", "")
        if v.strip().lower() == "call" and "matches generic 'Call' meetings" not in warnings:
            warnings.append("matches generic 'Call' meetings")
    return dict(id=rule["id"], name=rule["name"], enabled=rule["enabled"], action=rule["action"], wp=rule_wp(rule.get("wp")), clauses=rule["clauses"], priority=rule["priority"],
                activity_id=rule.get("activity_id"), comment=rule.get("comment"), applies_from=rule.get("applies_from"), applies_until=rule.get("applies_until"),
                origin=rule.get("origin", "manual"), created_at=rule["created_at"], updated_at=rule["updated_at"], until_branch=rule.get("until_branch"),
                stats=dict(seconds_30d=round(secs, 3), last_matched_ts=last or None), warnings=warnings)


def need_wp(body: dict) -> dict | None:
    if body.get("action") == "ignore":
        return None
    wp = body.get("wp")
    if not isinstance(wp, dict) or not isinstance(wp.get("id"), int) or isinstance(wp.get("id"), bool):
        raise ApiErr(400, "bad_request", "wp.id is required to assign")
    w = WORK_PACKAGES.get(wp["id"])
    if w is None:
        raise ApiErr(404, "wp_not_found", "That work package does not exist or is not visible to you")
    return w


def preview_fields(m: Mock, clauses: list, frm: str, to: str, applies_from: str | None = None) -> dict:
    days: dict[str, float] = {}
    for d in timeutil.iter_days(frm, to):
        if applies_from and d < applies_from:
            continue
        sec = sum(s["seconds"] for s in m.resolved(d) if s["kind"] == "active" and any(clause_matches(c, s["facets"]) for c in clauses))
        if sec:
            days[d] = round(sec, 3)
    return {"seconds": round(sum(days.values()), 3), "days": days, "unpushed_days": len(days)}


def h_rules_list(m: Mock, r):
    return 200, {"rules": [rule_json(m, x) for x in m.rules]}


def h_rule_create(m: Mock, r):
    b = r.body
    action = b.get("action")
    if action not in ("assign", "ignore", "suggest"):
        raise ApiErr(400, "bad_rule", "action must be assign, ignore or suggest")
    w = need_wp(b)
    ub = b.get("until_branch")
    if ub is not None:
        # "Link this branch": the real daemon also refuses default branches and records where the branch stands
        if (not isinstance(ub, dict) or not isinstance(ub.get("repo_path"), str) or not ub["repo_path"].startswith("/")
                or not isinstance(ub.get("branch"), str) or not ub["branch"] or ub["branch"].lower() in ("main", "master", "dev", "develop")):
            raise ApiErr(400, "bad_rule", "until_branch needs {repo_path, branch} of a work branch")
        ub = {"repo_path": ub["repo_path"], "branch": ub["branch"], "base_tip": None, "base_merged": None, "ended_at": None, "end_reason": None}
        b = {"clauses": [{"repo_path": ub["repo_path"], "branch": ub["branch"]}], "origin": "branch", **b}
    validate_clauses(b.get("clauses"))
    validate_rule_fields(b)
    now = m.now()
    rule = dict(id=m.next_rule_id, name=str(b.get("name") or ""), enabled=b.get("enabled", True) is True, action=action, wp=w["id"] if w else None, clauses=b["clauses"],
                priority=int(b.get("priority") or 0), activity_id=b.get("activity_id"), comment=b.get("comment"), applies_from=b.get("applies_from"),
                applies_until=b.get("applies_until"), origin=b.get("origin") or "manual", until_branch=ub, created_at=now, updated_at=now)
    m.next_rule_id += 1
    m.rules.append(rule)
    return 201, {"rule": rule_json(m, rule)}


def h_rules_health(m: Mock, r):
    """A small stand-in for rule health (SPEC 7.6): matched time over 30 days, the last day, never matched / no match."""
    if r.query.get("refresh", "0") not in ("0", "1"):
        raise ApiErr(400, "bad_request", "refresh must be 0 or 1")
    today = timeutil.today()
    day_from = timeutil.add_days(today, -29)
    out, attention = [], 0
    for rule in m.rules:
        secs, last = 0.0, None
        for d in timeutil.iter_days(day_from, today):
            sec = sum(s["seconds"] for s in m.resolved(d) if s["kind"] == "active" and any(clause_matches(c, s["facets"]) for c in rule["clauses"]))
            if sec:
                secs, last = secs + sec, d
        problems = []
        if rule["enabled"] and not secs:
            problems.append({"code": "never_matched", "severity": "warn", "text": "never matched any recorded time"})
        warn = any(p["severity"] == "warn" for p in problems)
        attention += warn
        out.append({"id": rule["id"], "status": "off" if not rule["enabled"] else "attention" if warn else "ok", "problems": problems,
                    "matched_s": round(secs, 3), "won_s": round(secs, 3), "decided_s": round(secs, 3), "taken_s": 0, "pushed_s": 0,
                    "last_matched_day": last, "taken_by": [], "overlaps": []})
    counts: dict = {}
    for h in out:
        for p in h["problems"]:
            counts[p["code"]] = counts.get(p["code"], 0) + 1
    return 200, {"from": day_from, "to": today, "days": 30, "summary": {"rules": len(out), "attention": attention, "problems": counts}, "rules": out}


def find_rule(m: Mock, rid) -> dict:
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        raise ApiErr(404, "not_found", "no such rule") from None
    for x in m.rules:
        if x["id"] == rid:
            return x
    raise ApiErr(404, "not_found", "no such rule")


def h_rule_update(m: Mock, r):
    rule = find_rule(m, r.params[0])
    b = r.body
    semantic = any(k in b for k in ("action", "wp", "clauses"))
    if "clauses" in b:
        validate_clauses(b["clauses"])
    validate_rule_fields({k: v for k, v in b.items() if k in ("name", "enabled", "priority")})
    w = need_wp({**b, "action": b.get("action", rule["action"]), "wp": b.get("wp", {"id": rule["wp"]} if rule["wp"] else None)}) if semantic else None
    now = m.now()
    if semantic and b.get("from_day", timeutil.today()) is not None:
        from_day = need_day(b.get("from_day", timeutil.today()), "from_day")
        new = dict(rule, id=m.next_rule_id, created_at=now, updated_at=now, applies_from=from_day, applies_until=rule.get("applies_until"))
        m.next_rule_id += 1
        rule["applies_until"] = timeutil.add_days(from_day, -1)
        rule["updated_at"] = now
        target = new
        m.rules.append(new)
    else:
        target = rule
    for k in ("name", "enabled", "priority", "activity_id", "comment"):
        if k in b:
            target[k] = b[k]
    if semantic:
        target["action"] = b.get("action", target["action"])
        target["wp"] = w["id"] if w else None
        target["clauses"] = b.get("clauses", target["clauses"])
    target["updated_at"] = now
    return 200, {"rule": rule_json(m, target)}


def h_rule_delete(m: Mock, r):
    rule = find_rule(m, r.params[0])
    m.rules.remove(rule)
    return 200, {"deleted": rule["id"]}


def h_rule_preview_get(m: Mock, r):
    rule = find_rule(m, r.params[0])
    a, b = need_range(r.query)
    return 200, preview_fields(m, rule["clauses"], a, b, rule.get("applies_from"))


def h_rule_preview_post(m: Mock, r):
    validate_clauses(r.body.get("clauses"))
    a, b = need_day(r.body.get("from"), "from"), need_day(r.body.get("to"), "to")
    return 200, preview_fields(m, r.body["clauses"], a, b, r.body.get("applies_from"))


def h_assign(m: Mock, r):
    b = r.body
    action = b.get("action")
    if action not in ("assign", "ignore"):
        raise ApiErr(400, "bad_request", "action must be assign or ignore")
    w = need_wp(b)
    clauses = b.get("clauses") or []
    ranges = b.get("ranges") or []
    if not clauses and not ranges:
        raise ApiErr(400, "bad_request", "clauses or ranges are required")
    if clauses:
        validate_clauses(clauses)
    if len(ranges) > 1000:
        raise ApiErr(400, "bad_request", "too many ranges")
    window = b.get("window")
    if window is not None:
        ok = isinstance(window, dict) and all(isinstance(window.get(k), (int, float)) and not isinstance(window.get(k), bool) for k in ("start", "end"))
        if not ok or not window["start"] < window["end"]:
            raise ApiErr(400, "bad_range", "window needs finite numbers with start before end")
        if ranges or not clauses:
            raise ApiErr(400, "bad_request", "window cuts the time of clauses: send clauses, and no ranges")
    now = m.now()
    created_rules, created_manual, replaced = [], [], []
    rule_obj = None
    warnings = ["out_of_scope"] if w and not w["in_scope"] else []
    persist = b.get("persist") is True
    applies_from = b.get("applies_from")
    if persist and clauses:
        for clause in clauses:
            dup = next((x for x in m.rules if x["enabled"] and x["action"] == action and x.get("wp") == (w["id"] if w else None) and clause in x["clauses"]), None)
            if dup:
                continue
            for x in m.rules:
                if x["enabled"] and clause in x["clauses"]:
                    replaced.append({"rule_id": x["id"], "clause": clause, "was_enabled": True})
                    x["clauses"] = [c for c in x["clauses"] if c != clause]
                    if not x["clauses"]:
                        x["enabled"] = False
        fresh = [c for c in clauses if not any(x["enabled"] and x["action"] == action and x.get("wp") == (w["id"] if w else None) and c in x["clauses"] for x in m.rules)]
        if fresh:
            rule_obj = dict(id=m.next_rule_id, name=str(b.get("name") or ""), enabled=True, action=action, wp=w["id"] if w else None, clauses=fresh, priority=0,
                            activity_id=b.get("activity_id"), comment=b.get("comment"), applies_from=applies_from, applies_until=None, origin="manual", created_at=now, updated_at=now)
            m.next_rule_id += 1
            m.rules.append(rule_obj)
            created_rules.append(rule_obj["id"])
    spans = []
    if ranges:
        for rg in ranges:
            if not (isinstance(rg.get("start"), (int, float)) and isinstance(rg.get("end"), (int, float)) and rg["start"] < rg["end"]):
                raise ApiErr(400, "bad_request", "each range needs start < end")
            spans.append((rg["start"], rg["end"], rg.get("track", "any")))
    elif window is not None:
        for d in timeutil.iter_days(timeutil.local_day(window["start"]), timeutil.local_day(window["end"] - 1e-3)):
            for s in m.resolved(d):
                start, end = max(s["start"], window["start"]), min(s["end"], window["end"])
                if s["kind"] == "active" and end - start > 1e-6 and any(clause_matches(c, s["facets"]) for c in clauses):
                    spans.append((start, end, s["track"]))
    elif not persist:
        scope = b.get("scope") or {}
        a, bb = need_day(scope.get("from"), "scope.from"), need_day(scope.get("to"), "scope.to")
        for d in timeutil.iter_days(a, bb):
            for s in m.resolved(d):
                if s["kind"] == "active" and any(clause_matches(c, s["facets"]) for c in clauses):
                    spans.append((s["start"], s["end"], s["track"]))
    for start, end, track in spans:
        mid = dict(id=m.next_manual_id, start=start, end=end, track=track, action=action, wp=w["id"] if w else None, created_at=now, name=None)
        m.next_manual_id += 1
        m.manual.append(mid)
        created_manual.append(mid["id"])
    affected = sum(e - s for s, e, _ in spans)
    impact = {"days": {}, "unpushed_days": 0}
    if persist and clauses:
        start_day = applies_from or timeutil.add_days(timeutil.today(), -12)
        impact = preview_fields(m, clauses, start_day, timeutil.today())
        affected = max(affected, impact["seconds"])
        impact = {"days": impact["days"], "unpushed_days": impact["unpushed_days"]}
    return 200, {"rule": rule_json(m, rule_obj) if rule_obj else None, "created_rule_ids": created_rules, "created_manual_ids": created_manual,
                 "replaced_rule_ids": sorted({x["rule_id"] for x in replaced}), "replaced": replaced, "manual_count": len(created_manual),
                 "affected_s": round(affected, 3), "impact": impact, "warnings": warnings}


def h_assign_undo(m: Mock, r):
    b = r.body
    rules = body_get(b, "created_rule_ids", list, [])
    manual = body_get(b, "created_manual_ids", list, [])
    replaced = body_get(b, "replaced", list, [])
    m.rules = [x for x in m.rules if x["id"] not in rules]
    m.manual = [x for x in m.manual if x["id"] not in manual]
    for item in replaced:
        if isinstance(item, dict):
            x = next((q for q in m.rules if q["id"] == item.get("rule_id")), None)
            if x:
                x["clauses"].append(item["clause"])
                x["enabled"] = True
    return 200, {"ok": True}


def h_unassign(m: Mock, r):
    ranges = body_get(r.body, "ranges", list, [])
    removed = 0
    for rg in ranges:
        keep = []
        for x in m.manual:
            if x["end"] <= rg["start"] or x["start"] >= rg["end"]:
                keep.append(x)
                continue
            removed += 1
            if x["start"] < rg["start"]:
                keep.append(dict(x, id=m.next_manual_id, end=rg["start"]))
                m.next_manual_id += 1
            if x["end"] > rg["end"]:
                keep.append(dict(x, id=m.next_manual_id, start=rg["end"]))
                m.next_manual_id += 1
        m.manual = keep
    return 200, {"removed": removed}


def h_block_create(m: Mock, r):
    b = r.body
    if not (isinstance(b.get("start"), (int, float)) and isinstance(b.get("end"), (int, float)) and b["start"] < b["end"]):
        raise ApiErr(400, "bad_request", "start must be before end")
    title = str(b.get("title") or "").strip()
    if not title:
        raise ApiErr(400, "bad_request", "title is required")
    blk = dict(id=m.next_meeting_id, start=b["start"], end=b["end"], title=title)
    m.next_meeting_id += 1
    m.blocks.append(blk)
    if isinstance(b.get("wp"), dict):
        w = need_wp({"action": "assign", "wp": b["wp"]})
        m.manual.append(dict(id=m.next_manual_id, start=b["start"], end=b["end"], track="meeting", action="assign", wp=w["id"], created_at=m.now(), name=None))
        m.next_manual_id += 1
    # like api.h_block_create: locked time wins over a block (SPEC 5.4a), so the response says how much of it never counts
    locked_s, day = 0.0, timeutil.local_day(b["start"])
    while day <= timeutil.local_day(b["end"] - 0.001):
        locked_s += sum(max(0.0, min(b["end"], hi) - max(b["start"], lo)) for lo, hi in m.day_raw(day)[3])
        day = timeutil.add_days(day, 1)
    locked_s = round(locked_s, 3)
    meeting = dict(id=blk["id"], start=blk["start"], end=blk["end"], title=title, app="manual", seconds=round(blk["end"] - blk["start"], 3))
    return 201, {"meeting": meeting, "meetings": [meeting], "warnings": ["block_overlaps_locked"] if locked_s > 0 else [], "locked_s": locked_s}


def h_meeting_patch(m: Mock, r):
    blk = next((x for x in m.blocks if str(x["id"]) == r.params[0]), None)
    if not blk:
        raise ApiErr(404, "not_found", "only closed manual blocks can be edited in the mock")
    for k in ("start", "end", "title"):
        if k in r.body:
            blk[k] = r.body[k]
    return 200, {"meeting": blk}


def h_meeting_delete(m: Mock, r):
    blk = next((x for x in m.blocks if str(x["id"]) == r.params[0]), None)
    if not blk:
        raise ApiErr(404, "not_found", "no such closed meeting")
    m.blocks.remove(blk)
    return 200, {"deleted": blk["id"]}


def h_pause(m: Mock, r):
    b = r.body
    now = m.now()
    if b.get("resume") is True:
        m.paused_until = None
    elif isinstance(b.get("minutes"), int) and not isinstance(b["minutes"], bool) and 1 <= b["minutes"] <= 1440:
        m.paused_until = now + b["minutes"] * 60
    elif b.get("until") == "tomorrow":
        m.paused_until = timeutil.day_bounds(timeutil.add_days(timeutil.today(), 1))[0] + 8 * 3600
    else:
        raise ApiErr(400, "bad_request", "send minutes, until=tomorrow or resume=true")
    return 200, {"paused_until": m.paused_until}


def h_suggestions(m: Mock, r):
    a, b = need_range(r.query)
    seconds: dict[str, tuple[dict, float]] = {}
    for d in timeutil.iter_days(a, b):
        for s in m.resolved(d):
            if s["kind"] == "active" and not s["assignment"] and s["app"] != "private":
                cur = seconds.get(s["ctx_key"], (s, 0.0))
                seconds[s["ctx_key"]] = (cur[0], cur[1] + s["seconds"])
    cands = {
        "vscode": [(1234, 0.9, ["branch task/apex-17-add-csv-export-to-reports matches APEX-17", "commit a1b2c3 at 11:42", "assigned to me · In progress"])],
        # the daemon never suggests a work package on "assigned to me" alone (G8): only a page that names one is a candidate
        "chrome": [(1234, 0.7, ["page title mentions APEX-17", "assigned to me · In progress"])],
        "terminal": [(1234, 0.5, ["working directory is the repository of APEX-17"])],
        # no "teams" entry: nothing in the mock's history assigned that chat, so (like the daemon) it has no candidate; this is the
        # context whose empty candidate list the UI has to cope with
    }
    out = []
    for ck, (s, sec) in seconds.items():
        if sec < 300:
            continue
        cl = cands.get(s["app"], [])
        out.append(dict(ctx_key=ck, label=s["label"], clause=context_clause(s["facets"]), seconds=round(sec, 3), strong=bool(cl and cl[0][1] >= 0.8),
                        candidates=[dict(wp_id=w, wp_key=WORK_PACKAGES[w]["key"], subject=WORK_PACKAGES[w]["subject"], score=sc, reasons=rs) for w, sc, rs in cl]))
    out.sort(key=lambda x: -x["seconds"])
    start, _ = timeutil.day_bounds(b)
    if m.has_data(b):
        out.append(dict(kind="block", label="Design review (calendar)", ctx_key="calendar|design-review", clause={}, seconds=3600, strong=False, start=start + hm_to_s("12:30"), end=start + hm_to_s("13:30"), candidates=[]))
    return 200, {"suggestions": out}


# --------------------------------------------------------------------------- handlers: OpenProject helpers

def need_op(m: Mock):
    if m.scenario == "op_down":
        raise ApiErr(502, "op_unreachable", "OpenProject did not answer within 20 s")
    if not m.api_key_set:
        raise ApiErr(400, "op_not_configured", "OpenProject is not configured: add the URL and an API key in Settings")


def h_wp_list(m: Mock, r):
    need_op(m)
    q = (r.query.get("q") or "").lower().strip()
    scope = r.query.get("scope", "mine")
    try:
        limit = max(1, min(100, int(r.query.get("limit", "25"))))
    except ValueError:
        raise ApiErr(400, "bad_request", "limit must be a number") from None
    pool = list(WORK_PACKAGES.values())
    if scope == "mine":
        pool = [w for w in pool if w["assignee"] == "You" and not w["status_closed"] and w["in_scope"]]
    elif scope == "recent":
        pool = [w for w in pool if w["id"] in (1234, 1301, 1410, 1522)]
    if q:
        pool = [w for w in pool if q in w["subject"].lower() or q in w["key"].lower() or q == str(w["id"])]
    return 200, {"work_packages": [wp_json(w) for w in pool[:limit]]}


def h_wp_get(m: Mock, r):
    need_op(m)
    ident = unquote(r.params[0])
    w = next((x for x in WORK_PACKAGES.values() if str(x["id"]) == ident or x["key"] == ident), None)
    if not w:
        raise ApiErr(404, "wp_not_found", "That work package does not exist or is not visible to you")
    return 200, {"work_package": wp_json(w)}


def h_op_activities(m: Mock, r):
    need_op(m)
    if "wp_id" not in r.query:
        return 200, {"activities": [{"id": a["id"], "name": a["name"]} for a in copy.deepcopy(ACTIVITIES)]}
    try:
        wid = int(r.query.get("wp_id", ""))
    except ValueError:
        raise ApiErr(400, "bad_request", "wp_id must be a number") from None
    if wid not in WORK_PACKAGES:
        raise ApiErr(404, "wp_not_found", "That work package does not exist or is not visible to you")
    return 200, {"activities": copy.deepcopy(ACTIVITIES)}


def h_op_test(m: Mock, r):
    b = r.body
    if "base_url" in b and not b.get("api_key"):
        raise ApiErr(400, "bad_request", "a base_url needs an api_key")
    if "base_url" in b:
        try:
            config.validate_base_url(b["base_url"])
        except config.ConfigError as exc:
            return 200, {"ok": False, "code": "untrusted_host", "message": str(exc)}
    if m.scenario == "op_down":
        return 200, {"ok": False, "code": "network", "message": "OpenProject did not answer within 20 s"}
    key = b.get("api_key") if "api_key" in b else ("saved" if m.api_key_set else None)
    if not key:
        return 200, {"ok": False, "code": "auth", "message": "No API key is configured"}
    if key == "bad":
        return 200, {"ok": False, "code": "auth", "message": "The API key was rejected (HTTP 401)"}
    return 200, {"ok": True, "user": {"id": 7, "name": "Robin Lee", "login": "rlee"}}


# --------------------------------------------------------------------------- handlers: push

def round_quanta(items: list[tuple[str, float]], quantum=15) -> dict[str, int]:
    total = sum(s for _, s in items) / 60
    target = int(total / quantum + 0.5) * quantum
    parts = []
    for k, s in items:
        raw = s / 60
        base = int(raw // quantum) * quantum
        parts.append([k, base, raw - base])
    left = (target - sum(p[1] for p in parts)) // quantum
    for p in sorted(parts, key=lambda x: -x[2]):
        if left <= 0:
            break
        p[1] += quantum
        left -= 1
    return {k: v for k, v, _ in parts}


def comment_for(detail: str, ctxs: list[dict]) -> str:
    if detail == "none":
        return ""
    names, ctx_parts = [], []
    for s in ctxs:
        if s["track"] == "meeting":
            txt = "Meeting (Teams)"
            if txt not in names:
                names.append(txt)
                ctx_parts.append(txt)
            continue
        label = APP_LABEL.get(s["app"], s["app"])
        if label not in names:
            names.append(label)
            f = s["facets"]
            ctx_parts.append(f"{label}: {f.get('project') or f.get('domain') or f.get('cwd', '').rsplit('/', 1)[-1]}" if label != "Outlook" else label)
    return ", ".join(names) if detail == "apps" else "; ".join(ctx_parts)


def h_push_preview(m: Mock, r):
    b = r.body
    need_op(m)
    frm, to = need_day(b.get("from"), "from"), need_day(b.get("to"), "to")
    days_list = list(timeutil.iter_days(frm, to))
    if frm > to or len(days_list) > 31:
        raise ApiErr(400, "bad_range", "a push preview covers at most 31 days")
    today = timeutil.today()
    include_today = b.get("include_today") is True
    if include_today and today not in days_list and today > to:
        days_list.append(today)
    detail = b.get("comment_detail") or m.settings["push"]["comment_detail"]
    if detail not in ("none", "apps", "contexts"):
        raise ApiErr(400, "bad_request", "comment_detail must be none, apps or contexts")
    cfg = m.settings["push"]
    cap = int(float(cfg["max_hours_per_day"]) * 60)
    entries, days, unassigned_by_day, matrix_rows = [], [], {}, {}
    unplanned = dict(small_s=0, weekend_s=0, blocked_s=0, excluded_s=0, dismissed_s=0, today_s=0, small_items=[])
    flagged_day = None
    workdays = [d for d in days_list if not timeutil.is_weekend(d) and d != today and m.has_data(d)]
    if len(workdays) >= 3:
        flagged_day = workdays[len(workdays) // 2]
    for d in days_list:
        slices = [s for s in m.resolved(d) if s["kind"] == "active" and s["billable"]]
        un = sum(s["seconds"] for s in slices if not s["assignment"])
        if un:
            unassigned_by_day[d] = round(un, 3)
        assigned = [s for s in slices if s["assignment"] and s["assignment"]["action"] == "assign"]
        is_today = d == today
        weekend = timeutil.is_weekend(d)
        if d in m.dismissed:
            unplanned["dismissed_s"] += sum(s["seconds"] for s in assigned)
            assigned = []
        if is_today and not include_today:
            unplanned["today_s"] += sum(s["seconds"] for s in assigned)
            assigned = []
        by_wp: dict[int, list[dict]] = {}
        for s in assigned:
            by_wp.setdefault(s["assignment"]["wp_id"], []).append(s)
        sec = {str(k): sum(x["seconds"] for x in v) for k, v in by_wp.items()}
        quanta = round_quanta(list(sec.items()), int(cfg["round_minutes"])) if sec else {}
        logged = 60 if d == m.long_day() or int(hashlib.md5(d.encode()).hexdigest(), 16) % 4 == 0 else 0
        planned_total = 0
        for wp_id, sl in sorted(by_wp.items()):
            minutes = quanta.get(str(wp_id), 0)
            if minutes < int(cfg["min_entry_minutes"]):
                unplanned["small_s"] += sum(x["seconds"] for x in sl)
                unplanned["small_items"].append(dict(date=d, wp_id=wp_id, seconds=round(sum(x["seconds"] for x in sl))))
                continue
            w = WORK_PACKAGES[wp_id]
            planned_total += minutes
            act = None if wp_id == 1522 else dict(id=3 if wp_id == 1410 else 1, name="Meeting" if wp_id == 1410 else "Development")
            rule_comment = next((x["assignment"] for x in sl if x["assignment"]["source"] == "rule"), None)
            warnings, errors, codes, allowed = [], [], [], []  # errors and codes are parallel lists, as in pushplan.py
            if w["status_closed"]:
                warnings.append(f"{w['key']} is closed in OpenProject")
            if not w["in_scope"]:
                errors.append("Work package is outside the allowed project scope")
                codes.append("out_of_scope")
                allowed.append("scope")
            if act is None:
                errors.append("An activity is required")
                codes.append("activity_required")
            if weekend and not cfg["allow_weekends"]:
                errors.append("Weekend day: logging time on weekends is blocked")
                codes.append("weekend")
                allowed.append("weekend")
            ctxs = [{"track": x["track"], "app": x["app"], "facets": x["facets"]} for x in sl]
            comment = comment_for(detail, ctxs)
            if rule_comment and rule_comment.get("rule_id") == 5 and detail != "none":
                comment = "Weekly team meeting"
            entries.append(dict(
                id=f"e{len(entries) + 1}", date=d, include=not (weekend and not cfg["allow_weekends"]), wp=dict(id=w["id"], key=w["key"], subject=w["subject"], project=dict(id=w["project"]["id"], name=w["project"]["name"]),
                                                                                                           status=w["status"], status_closed=w["status_closed"], in_scope=w["in_scope"], can_log_time=w["can_log_time"]),
                seconds=round(sum(x["seconds"] for x in sl), 3), minutes=minutes, hours=minutes / 60, comment=comment, comment_origin="rule" if (rule_comment and rule_comment.get("rule_id") == 5 and detail != "none") else "generated", activity=act, activity_required=act is None, activity_options=[dict(id=a["id"], name=a["name"]) for a in ACTIVITIES],
                sources=[dict(label=lbl, track=tr, seconds=round(sum(x["seconds"] for x in sl if x["label"] == lbl), 3)) for lbl, tr in sorted({(x["label"], x["track"]) for x in sl})],
                already_on_wp_hours=0.5 if (wp_id == 1234 and logged) else 0, warnings=warnings, errors=errors, error_codes=codes, allowed_overrides=allowed))
            matrix_rows.setdefault(wp_id, dict(wp_id=wp_id, label=f"#{wp_id} {w['subject']}", minutes={}))["minutes"][d] = minutes
        over = max(0, planned_total - (cap - logged))
        if over:
            for e in entries:
                if e["date"] == d:
                    e["errors"].append(f"Over the daily cap of {cap // 60}h{cap % 60:02d} by {over // 60}h{over % 60:02d}")
                    e["error_codes"].append("over_cap")
                    e["allowed_overrides"].append("cap")
        flagged = d == flagged_day
        days.append(dict(date=d, tracked_minutes=round(sum(x["seconds"] for x in slices if x["assignment"]) / 60), planned_minutes=planned_total, already_logged_minutes=logged,
                         pending_ledger_minutes=0, carry_credit_minutes=0, cap_minutes=cap, remaining_minutes=max(0, cap - logged - planned_total), over_cap_by_minutes=over, is_weekend=weekend,
                         is_today=is_today, flagged=flagged, flag_reason="Company closure: summer vacation" if flagged else None, dismissed=d in m.dismissed,
                         ledger_fetch_failed=False, warnings=[]))
    plan_id = "p_" + hashlib.sha256(f"{time.time()}{len(m.plans)}".encode()).hexdigest()[:32]
    plan = dict(plan_id=plan_id, created=m.now(), **{"from": frm, "to": to}, entries=entries, days=days,
                unassigned=dict(seconds=round(sum(unassigned_by_day.values()), 3), by_day=unassigned_by_day), unplanned=unplanned,
                matrix=dict(days=sorted({e["date"] for e in entries}), rows=list(matrix_rows.values())),
                totals=dict(entries=sum(1 for e in entries if e["include"]), minutes=sum(e["minutes"] for e in entries if e["include"])),
                blocking_errors=[f"{x['date']} is over the daily cap by {x['over_cap_by_minutes']} min" for x in days if x["over_cap_by_minutes"]],
                blocking_error_codes=["over_cap" for x in days if x["over_cap_by_minutes"]], first_push=not m.pushes, notices=(["Nothing has been pushed to OpenProject by Kiply yet: the first push is limited to a single entry. Send one small entry, inspect it in OpenProject, then push the rest."] if not m.pushes else []),
                settings=dict(round_minutes=cfg["round_minutes"], round_mode=cfg["round_mode"], cap_hours=cfg["max_hours_per_day"], allow_weekends=cfg["allow_weekends"], comment_detail=detail))
    m.plans[plan_id] = plan
    while len(m.plans) > 10:
        m.plans.pop(next(iter(m.plans)))
    return 200, plan


def h_push_execute(m: Mock, r):
    b = r.body
    if b.get("confirm") is not True:
        raise ApiErr(400, "confirm_required", "confirm must be exactly true")
    pid = b.get("plan_id")
    if pid in m.executed:
        return 200, m.executed[pid]
    if m.scenario == "plan_expired" and not m.expired_once:
        m.expired_once = True
        m.plans.pop(pid, None)
        raise ApiErr(409, "plan_expired", "This plan expired or is unknown. Preview again.")
    plan = m.plans.get(pid)
    if not plan:
        raise ApiErr(409, "plan_expired", "This plan expired or is unknown. Preview again.")
    if m.stale_next:
        m.stale_next = False
        raise ApiErr(409, "plan_stale", "the plan is out of date: preview again", {"stale_reasons": [{"code": "wp_changed", "message": "A work package changed in OpenProject since the preview"}]})
    known = {e["id"]: e for e in plan["entries"]}
    req = {}
    for n, item in enumerate(body_get(b, "entries", list, [])):
        if not isinstance(item, dict) or item.get("id") not in known:
            raise ApiErr(400, "bad_request", f"entries[{n}].id: unknown entry id")
        if item["id"] in req:
            raise ApiErr(400, "bad_request", f"entries[{n}].id: duplicate entry id")
        req[item["id"]] = item
    missing = [eid for eid in known if eid not in req]
    if missing:
        raise ApiErr(400, "bad_request", f"entries: missing entry {missing[0]} (list every entry; use include:false to skip one)")
    confirm_days = set(body_get(b, "confirm_days", list, []))
    if not confirm_days <= {d["date"] for d in plan["days"]}:
        raise ApiErr(400, "bad_request", "confirm_days: every item must be a date of the plan")
    per_day: dict[str, int] = {}
    errors: list[dict] = []
    for eid, it in req.items():
        e = known[eid]
        if not it.get("include"):
            continue
        mins = it.get("minutes")
        if not isinstance(mins, int) or isinstance(mins, bool) or not 1 <= mins <= 1440:
            raise ApiErr(400, "bad_request", f"entries.{eid}.minutes: must be an integer between 1 and 1440")
        ov = set(it.get("overrides") or [])
        for o in ov:
            if o not in e["allowed_overrides"]:
                raise ApiErr(400, "override_not_allowed", f"the override '{o}' is not allowed for entry {eid}", {"entry_id": eid, "override": o})
        if it.get("activity_id") not in {a["id"] for a in ACTIVITIES}:
            errors.append(dict(code="activity_required", message="An activity is required", entry_id=eid))
        for err, code in zip(e["errors"], e["error_codes"]):
            kind = {"weekend": "weekend", "out_of_scope": "scope"}.get(code)
            if code in ("activity_required", "over_cap"):
                continue  # the activity is checked above, the cap per day below
            if kind not in ov:
                errors.append(dict(code=code, message=err, entry_id=eid))
        per_day[e["date"]] = per_day.get(e["date"], 0) + mins
    for d in plan["days"]:
        if d["date"] not in per_day:
            continue
        if d["flagged"] and d["date"] not in confirm_days:
            errors.append(dict(code="day_unconfirmed", message="This day looks like a holiday, leave or a very short day: confirm that it is a normal working day", date=d["date"]))
        if per_day[d["date"]] > d["cap_minutes"] - d["already_logged_minutes"]:
            for e in plan["entries"]:
                it = req[e["id"]]
                if e["date"] == d["date"] and it.get("include") and "cap" not in (it.get("overrides") or []):
                    errors.append(dict(code="over_cap", message="Over the daily cap", entry_id=e["id"]))
    if errors:
        raise ApiErr(400, "validation_failed", f"{len(errors)} problem(s) must be fixed before sending", {"errors": errors})
    if plan.get("first_push") and sum(1 for it in req.values() if it.get("include")) > 1:
        raise ApiErr(400, "first_push_single_entry", "the first entry ever pushed must be sent alone: push one entry, inspect it in OpenProject, then push the rest",
                     {"errors": [{"code": "first_push_single_entry", "message": "send one entry first"}]})
    results, created, failed, unknown = [], 0, 0, 0
    batch = "b-" + hashlib.sha1(pid.encode()).hexdigest()[:8]
    for n, (eid, it) in enumerate(req.items()):
        if not it.get("include"):
            results.append(dict(id=eid, status="skipped", op_time_entry_id=None, minutes=it.get("minutes"), error=None))
            continue
        e = known[eid]
        status, op_id, err = "created", 9100 + m.next_push_id, None
        if m.scenario == "push_problems":
            if n == 0:
                status, op_id, err = "failed", None, "Validation failed: Work package is invalid."
            elif n == 1:
                status, op_id, err = "unknown", None, "No answer from OpenProject after sending"
        created += status == "created"
        failed += status == "failed"
        unknown += status == "unknown"
        act = next((a for a in ACTIVITIES if a["id"] == it["activity_id"]), None)
        m.pushes.insert(0, dict(id=m.next_push_id, batch_id=batch, created_at=m.now(), spent_on=e["date"], wp_id=e["wp"]["id"], wp_key=e["wp"]["key"], wp_subject=e["wp"]["subject"],
                                project_id=e["wp"]["project"]["id"], hours=it["minutes"] / 60, seconds=it["minutes"] * 60, comment=it.get("comment"), activity_id=it["activity_id"],
                                activity_name=act["name"] if act else None, op_time_entry_id=op_id, status=status, error=err, released_at=None))
        m.next_push_id += 1
        results.append(dict(id=eid, status=status, op_time_entry_id=op_id, minutes=it["minutes"], error=err))
    out = dict(batch_id=batch, results=results, created=created, failed=failed, unknown=unknown)
    m.executed[pid] = out
    return 200, out


def h_pushes(m: Mock, r):
    try:
        limit = max(1, min(500, int(r.query.get("limit", "100"))))
    except ValueError:
        raise ApiErr(400, "bad_request", "limit must be a number") from None
    return 200, {"pushes": [push_json(p) for p in sorted(m.pushes, key=lambda p: -p["created_at"])[:limit]]}


def push_json(p: dict) -> dict:
    """A ledger row as pushplan._push_json serves it: the stored columns plus in_flight, minutes and links."""
    out = copy.deepcopy(p)
    out["in_flight"] = p.get("in_flight") is True and p["status"] in ("pending", "unknown")  # only a row being sent can be in flight
    out["minutes"] = int(float(p["hours"]) * 60 + 0.5)
    out["wp_link"] = f"{OP_BASE}/work_packages/{p['wp_id']}"
    out["entry_link"] = f"{OP_BASE}/time_entries/{p['op_time_entry_id']}" if p.get("op_time_entry_id") else None
    return out


def h_verify(m: Mock, r):
    need_op(m)
    frm, to = need_day(r.body.get("from"), "from"), need_day(r.body.get("to"), "to")
    # like the daemon (G3): the History view audits from its oldest created push, so up to 400 days, not the preview's 31
    if frm > to:
        raise ApiErr(400, "bad_range", "from must not be after to")
    if len(list(timeutil.iter_days(frm, to))) > VERIFY_MAX_RANGE_DAYS:
        raise ApiErr(400, "bad_range", f"the range may cover at most {VERIFY_MAX_RANGE_DAYS} days")
    created = [p for p in m.pushes if p["status"] == "created"]
    missing = [p["id"] for p in created if p["id"] in m.missing_ids]
    return 200, {"from": r.body["from"], "to": r.body["to"], "checked": len(created), "pushes": [dict(push_json(p), missing_in_op=p["id"] in missing, verified=p["id"] not in missing) for p in created],
                 "missing_in_op": missing, "unverified": [], "needs_resolution": [p["id"] for p in m.pushes if p["status"] in ("pending", "unknown")]}


def h_resolve(m: Mock, r):
    p = next((x for x in m.pushes if str(x["id"]) == r.params[0]), None)
    if not p:
        raise ApiErr(404, "not_found", "no such push")
    b = r.body
    action = b.get("action")
    if action not in ("confirm", "release"):
        raise ApiErr(400, "bad_request", "action must be confirm or release")
    if push_json(p)["in_flight"]:  # G5: the outcome of this very send is about to be recorded; not overruleable
        raise ApiErr(409, "push_in_flight", "this entry is being sent to OpenProject right now: wait for the result before marking it")
    if action == "confirm":
        if b.get("confirm") is not True:
            raise ApiErr(400, "confirm_required", "confirm must be exactly true")
        if p["status"] not in ("unknown", "pending"):
            raise ApiErr(409, "invalid_state", f"a {p['status']} push cannot be marked as created")
        eid = b.get("op_time_entry_id")
        if isinstance(eid, bool) or not isinstance(eid, int) or eid <= 0:
            raise ApiErr(400, "bad_request", "op_time_entry_id must be a positive integer")
        if any(x["op_time_entry_id"] == eid and x["id"] != p["id"] for x in m.pushes):
            raise ApiErr(409, "entry_already_linked", "that OpenProject entry belongs to another push")
        note = None
        if m.op_entries:  # OpenProject can be asked: the entry must exist and look like this push (day, work package, minutes, owner)
            entry = next((e for e in m.op_entries if e["id"] == eid), None)
            if entry is None:
                raise ApiErr(409, "entry_not_found", "OpenProject has no time entry with that id")
            wrong = [name for name, bad in (("day", entry["spent_on"] != p["spent_on"]), ("work package", entry["wp_id"] != p["wp_id"]),
                                            ("minutes", entry["minutes"] != int(float(p["hours"]) * 60 + 0.5)), ("owner", entry["user_id"] != OP_USER_ID)) if bad]
            if wrong and b.get("acknowledge_mismatch") is not True:  # exactly true, like confirm
                raise ApiErr(409, "entry_mismatch", "that OpenProject entry does not look like this push (" + ", ".join(wrong) + " differ): check the entry id, or confirm anyway if you are sure",
                             {"mismatch": wrong})
            if wrong:
                note = "marked as created although the OpenProject entry differs (" + ", ".join(wrong) + ")"
        p["status"] = "created"
        p["op_time_entry_id"] = eid
        p["error"] = note
    else:
        if p["status"] in ("unknown", "pending"):
            if b.get("confirm") is not True:
                raise ApiErr(400, "confirm_required", "releasing an unresolved push needs confirm: true")
            ids = [e["id"] for e in m.look_alikes(p)]
            if ids and b.get("acknowledge_duplicate_risk") is not True:  # exactly true, like confirm
                shown = ", ".join(f"#{i}" for i in ids[:5])
                raise ApiErr(409, "entry_may_exist", f"OpenProject already has {'an entry' if len(ids) == 1 else 'entries'} that look{'s' if len(ids) == 1 else ''} like this one ({shown}): "
                             "if one of them is it, mark this push as created with that id; releasing the time would offer it, and push it, a second time", {"candidate_ids": ids})
            if ids:
                p["error"] = "released although OpenProject holds look-alike entries (" + ", ".join(f"#{i}" for i in ids[:5]) + ")"
        elif p["status"] == "created":
            if p["id"] not in m.missing_ids:
                raise ApiErr(409, "entry_still_exists", f"the entry still exists in OpenProject: delete it there first, then release")
        else:
            raise ApiErr(409, "invalid_state", f"a {p['status']} push cannot be released")
        p["status"] = "released"
        p["released_at"] = m.now()
        m.missing_ids.discard(p["id"])
    return 200, push_json(p)


RECONCILE_GRACE_S = 120  # app.RECONCILE_GRACE_S: a row younger than this may belong to a push that is being sent right now


def h_recheck(m: Mock, r):
    """POST /api/pushes/<id>/recheck: one read-only lookup; exactly one look-alike settles the row as created, none or several change nothing."""
    p = next((x for x in m.pushes if str(x["id"]) == r.params[0]), None)
    if not p:
        raise ApiErr(404, "not_found", "no such push")
    if p["status"] not in ("pending", "unknown"):
        raise ApiErr(409, "invalid_state", f"a {p['status']} push has nothing to recheck")
    if push_json(p)["in_flight"] or p["created_at"] > m.now() - RECONCILE_GRACE_S:
        raise ApiErr(409, "push_in_progress", "this entry may be being sent right now: try again in a few minutes")
    need_op(m)
    found = m.look_alikes(p)
    if len(found) == 1:
        p["status"], p["op_time_entry_id"], p["error"] = "created", found[0]["id"], None
        outcome = "created"
    else:
        outcome = "ambiguous" if len(found) > 1 else "not_found"
    return 200, {"outcome": outcome, "candidates": len(found), "push": push_json(p)}


# --------------------------------------------------------------------------- handlers: settings, maintenance, integrations

# --------------------------------------------------------------------------- Claude's proposals (SPEC 7.11)


def proposal_json(p: dict) -> dict:
    return copy.deepcopy(p)


def h_proposals_list(m: Mock, r):
    status = r.query.get("status", "pending")
    if status not in ("pending", "accepted", "rejected", "withdrawn", "all"):
        raise ApiErr(400, "bad_request", "status must be pending, accepted, rejected, withdrawn or all")
    items = [proposal_json(p) for p in m.proposals if status in ("all", p["status"])]
    items.sort(key=lambda p: (p["day"], -p["id"]), reverse=True)
    return 200, {"proposals": items, "pending": sum(1 for p in m.proposals if p["status"] == "pending")}


def pending_proposal(m: Mock, r, kind: str | None = None) -> dict:
    p = next((x for x in m.proposals if x["id"] == int(r.params[0])), None)
    if p is None:
        raise ApiErr(404, "not_found", "no such proposal")
    if p["status"] != "pending":
        raise ApiErr(409, "not_pending", "that proposal was already decided")
    if kind and p["kind"] != kind:
        raise ApiErr(400, "bad_request", f"that is not a {kind} proposal")
    return p


def h_proposal_accept(m: Mock, r):
    p = pending_proposal(m, r, "assign")
    body = {"action": p["action"], "clauses": [p["clause"]], "name": p["label"], "activity_id": p.get("activity_id"), "comment": p.get("comment")}
    if p["action"] == "assign":
        body["wp"] = {"id": p["wp_id"]}
    if p["scope"] == "rule":
        monday = timeutil.parse_day(p["day"])
        body.update(persist=True, applies_from=(monday - __import__("datetime").timedelta(days=monday.weekday())).isoformat())
    elif p["scope"] == "day":
        body.update(persist=False, scope={"from": p["day"], "to": p["day"]})
    else:
        body.update(persist=False, window=dict(p["window"]))
    status, applied = h_assign(m, Req({}, body, ()))
    p.update(status="accepted", decided_at=m.now(), result={"created_rule_ids": applied["created_rule_ids"], "created_manual_ids": applied["created_manual_ids"], "affected_s": applied["affected_s"]})
    return status, {"proposal": proposal_json(p), "assign": applied}


def h_proposal_reject(m: Mock, r):
    p = pending_proposal(m, r)
    p.update(status="rejected", decided_at=m.now())
    return 200, {"proposal": proposal_json(p)}


def h_proposal_resolve(m: Mock, r):
    p = pending_proposal(m, r)
    if r.body.get("status") not in ("accepted", "rejected"):
        raise ApiErr(400, "bad_request", "status must be accepted or rejected")
    p.update(status=r.body["status"], decided_at=m.now(), result={"by": "user"})
    return 200, {"proposal": proposal_json(p)}


def settings_view(m: Mock) -> dict:
    s = copy.deepcopy(m.settings)
    s["openproject"].pop("api_key", None)
    s["openproject"]["api_key_set"] = m.api_key_set
    s["openproject"]["api_key_source"] = "secrets" if m.api_key_set else None
    ics = s["meetings"].get("calendar_ics", [])
    s["meetings"]["calendar_ics_display"] = [(urlsplit(u).hostname or "local file") + ("/…" if u.startswith("http") else "") if not u.startswith(("/", "~")) else "local file" for u in ics]
    s["meetings"]["calendar_ics"] = [None] * len(ics)
    for key in ("teams_title_patterns", "outlook_title_patterns"):  # G6: always the three string keys per entry, like the daemon
        s["meetings"][key] = config._public_title_patterns(s["meetings"].get(key))
    return s


def h_settings_get(m: Mock, r):
    return 200, settings_view(m)


def h_settings_put(m: Mock, r):
    patch = copy.deepcopy(r.body)
    confirm = patch.pop("confirm_safety_change", False) is True
    op = patch.get("openproject")
    new_key = None
    if isinstance(op, dict):
        op.pop("api_key_set", None)
        op.pop("api_key_source", None)
        if "api_key" in op:
            new_key = op.pop("api_key")
            if not isinstance(new_key, str):
                raise ApiErr(400, "bad_settings", "openproject.api_key must be a string")
        if not op:
            patch.pop("openproject")
    try:
        for path, value in config._flatten(patch):
            spec = config._SCHEMA.get(path)
            if spec is None:
                raise config.ConfigError(f"setting {path!r} is unknown or cannot be changed through the API")
            if path == "openproject.base_url":
                config.validate_base_url(value, m.settings["openproject"]["trusted_hosts"])
            elif spec == "titlepatterns":
                # the daemon's own grammar and entry checks (everything but the timing probe), stored in canonical form
                canonical = config.check_title_patterns(path, value)
                if path in patch:
                    raise config.ConfigError(f"{path}: send settings inside nested objects, like {{\"meetings\": {{...}}}}")
                config._set_path(patch, path, canonical)
            else:
                config._check_type(path, value, spec)
        cur = m.settings
        if not confirm:
            if config._pget(patch, "push.allow_weekends") is True and not cur["push"]["allow_weekends"]:
                raise config.ConfigError("enabling weekend logging needs confirm_safety_change")
            cap = config._pget(patch, "push.max_hours_per_day")
            if cap is not None and cap > config.SAFE_MAX_HOURS and cap > cur["push"]["max_hours_per_day"]:
                raise config.ConfigError(f"raising the daily cap above {config.SAFE_MAX_HOURS} h needs confirm_safety_change")
            scope = config._pget(patch, "openproject.allowed_project_ids")
            if scope is not None and sorted(scope) != sorted(cur["openproject"]["allowed_project_ids"]):
                raise config.ConfigError("changing the allowed project scope needs confirm_safety_change")
            if config._pget(patch, "mcp.enabled") is True and not cur["mcp"]["enabled"]:
                raise config.ConfigError("letting Claude read your activity needs confirm_safety_change")
    except config.ConfigError as exc:
        raise ApiErr(400, "bad_settings", str(exc)) from None
    origin = lambda u: urlsplit(u).netloc.lower()  # noqa: E731
    old_url = m.settings["openproject"]["base_url"]
    m.settings = config.deep_merge(m.settings, patch)
    if new_key is not None:
        m.api_key_set = bool(new_key.strip())
    elif origin(m.settings["openproject"]["base_url"]) != origin(old_url):
        m.api_key_set = False
    return 200, dict(settings_view(m), restart_required=False)


def h_conn_info(m: Mock, r):
    return 200, {"url": "http://127.0.0.1:8731", "token": INGEST_TOKEN}


def h_purge(m: Mock, r):
    before = need_day(r.body.get("before"), "before")
    if before > timeutil.add_days(timeutil.today(), -1):
        raise ApiErr(400, "bad_range", "before must be yesterday or earlier")
    age = (timeutil.parse_day(timeutil.today()) - timeutil.parse_day(before)).days
    counts = dict(segments=age * 140, window_spans=age * 520, tab_spans=age * 900, meetings=age * 3, evidence=age, cache=7, wp_cache=3, pushed_intervals=0)
    confirm = r.body.get("confirm") is True
    if confirm:
        m.purged_before = before
    return 200, dict(dry_run=not confirm, before=before, counts=counts, unpushed_assigned_s=5400 if age < 14 else 0)


def h_scrub(m: Mock, r):
    match = r.body.get("match")
    if not isinstance(match, str) or len(match.strip()) < 3:
        raise ApiErr(400, "bad_request", "match must be at least 3 characters")
    mode = r.body.get("mode", "text")
    if mode not in ("text", "titles"):
        raise ApiErr(400, "bad_request", "mode must be one of text, titles")
    dry = r.body.get("dry_run") is True  # a dry run changes nothing and needs no confirm (api.h_scrub)
    if not dry and r.body.get("confirm") is not True:
        raise ApiErr(400, "confirm_required", "confirm must be true")
    counts = dict(segments=3, window_spans=5, tab_spans=2, meetings=0)
    return 200, dict(dry_run=dry, mode=mode, counts=counts, deleted=counts["window_spans"] + counts["tab_spans"], neutralised=counts["segments"] + counts["meetings"],
                     neutralised_s=540.0, wal_truncated=None if dry else True, matched_not_removed=dict(rules=[], manual_assignments=0, pushes=0))


def h_vscode_get(m: Mock, r):
    path = "~/.config/Code/User/settings.json"
    diff = '--- settings.json\n+++ settings.json (proposed)\n@@ -3,3 +3,4 @@\n   "editor.fontSize": 14,\n+  "window.title": "${dirty}${activeEditorShort}${separator}${folderName}${separator}${appName}",\n   "files.autoSave": "afterDelay"\n'
    return 200, dict(configured=m.vscode_done, settings_path=path, has_window_title=m.vscode_done,
                     proposed={"window.title": "${dirty}${activeEditorShort}${separator}${folderName}${separator}${appName}"}, diff_preview="" if m.vscode_done else diff)


def h_claude_code_get(m: Mock, r):
    """Read only, like the daemon: the write is ``kiply hook install`` in a terminal (its sandbox cannot write ~/.claude)."""
    diff = ('--- settings.json\n+++ settings.json (proposed)\n@@ -1,0 +2,9 @@\n+    "SessionStart": [\n+      {\n+        "hooks": [\n'
            '+          {\n+            "type": "command",\n+            "command": "/home/me/.local/bin/kiply hook",\n'
            '+            "timeout": 5\n+          }\n+        ]')
    events = dict.fromkeys(("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd"), "missing")
    return 200, dict(action="install", settings_path="~/.claude/settings.json", command="/home/me/.local/bin/kiply hook",
                     readable=True, installed=False, partial=False, events=events, can_apply=True, changes=True, reason=None,
                     diff_preview=diff, reformats=False, install_command="/home/me/.local/bin/kiply hook install",
                     uninstall_command="/home/me/.local/bin/kiply hook uninstall", can_uninstall=False, last_event_age_s=None,
                     ignored=False)


def h_vscode_apply(m: Mock, r):
    if r.body.get("confirm") is not True:
        raise ApiErr(400, "confirm_required", "confirm must be true")
    m.vscode_done = True
    return 200, dict(applied=True, backup="/home/me/.config/Code/User/settings.json.kiply-20261203-101500.bak")


def h_titles(m: Mock, r):
    from kiply.enrich.browser import strip_browser_suffix  # the daemon's own function: match_text is what patterns see
    now = m.now()
    rows = [
        dict(app="teams", title="Weekly sync (Design) | Microsoft Teams", count=14, last_ts=now - 600, classified_as="other"),
        dict(app="teams", title="Reunión de equipo | Microsoft Teams", count=3, last_ts=now - 7200, classified_as="other"),
        dict(app="teams", title="Conversación con Ana Torres | Microsoft Teams - Google Chrome", count=9, last_ts=now - 300, classified_as="other"),
        dict(app="outlook", title="Calendar - Robin Lee - Outlook", count=22, last_ts=now - 90, classified_as="outlook"),
        dict(app="zoom", title="Zoom Workplace", count=2, last_ts=now - 86400, classified_as="other"),
    ]
    for row in rows:
        row["match_text"] = strip_browser_suffix(row["title"]).strip()
    return 200, {"titles": rows}


def h_export(m: Mock, r):
    a, b = need_range(r.query)
    fmt = r.query.get("format", "csv")
    if fmt not in ("csv", "json"):
        raise ApiErr(400, "bad_request", "format must be json or csv")
    rows = [(d, s["start"], s["end"], s["label"], (s["assignment"] or {}).get("wp_key") or "") for d in timeutil.iter_days(a, b) for s in m.resolved(d) if s["kind"] == "active"]
    if fmt == "json":
        return 200, ("application/json", json.dumps({"rows": rows}).encode(), f"kiply-{a}_{b}.json")
    text = "day,start,end,context,work_package\n" + "".join(f"{d},{st},{en},{'=' if False else ''}{lb.replace(',', ' ')},{k}\n" for d, st, en, lb, k in rows)
    return 200, ("text/csv; charset=utf-8", text.encode(), f"kiply-{a}_{b}.csv")


def h_session(m: Mock, r):
    nonce = r.body.get("nonce")
    if not isinstance(nonce, str) or nonce != m.current_nonce or m.nonce_used:
        raise ApiErr(401, "bad_nonce", "That pairing link was already used or has expired")
    m.nonce_used = True
    return 200, {"token": UI_TOKEN}


def h_health(m: Mock, r):
    return 200, {"ok": True, "version": "0.1.0-mock"}


Mock.current_nonce = NONCE
Mock.nonce_used = False

NOAUTH = {("POST", "/api/session"), ("GET", "/api/health")}
ROUTES: list[tuple[str, re.Pattern, object]] = []


def route(method: str, pattern: str, fn) -> None:
    ROUTES.append((method, re.compile(f"^{pattern}$"), fn))


for _m, _p, _f in [
    ("GET", "/api/health", h_health), ("POST", "/api/session", h_session), ("GET", "/api/status", h_status), ("GET", "/api/day", h_day), ("GET", "/api/days", h_days),
    ("POST", r"/api/days/(\d{4}-\d{2}-\d{2})/dismiss", h_dismiss), ("GET", "/api/activities", h_activities), ("GET", "/api/open", h_open),
    ("POST", "/api/assign", h_assign), ("POST", "/api/assign/undo", h_assign_undo), ("POST", "/api/unassign", h_unassign), ("POST", "/api/blocks", h_block_create),
    ("PATCH", r"/api/meetings/([\w-]+)", h_meeting_patch), ("DELETE", r"/api/meetings/([\w-]+)", h_meeting_delete), ("POST", "/api/pause", h_pause),
    ("GET", "/api/rules", h_rules_list), ("GET", "/api/rules/health", h_rules_health), ("POST", "/api/rules", h_rule_create), ("POST", "/api/rules/preview", h_rule_preview_post),
    ("PUT", r"/api/rules/(\d+)", h_rule_update), ("DELETE", r"/api/rules/(\d+)", h_rule_delete), ("GET", r"/api/rules/(\d+)/preview", h_rule_preview_get),
    ("GET", "/api/suggestions", h_suggestions), ("GET", "/api/op/work-packages", h_wp_list), ("GET", r"/api/op/work-packages/([^/]+)", h_wp_get),
    ("GET", "/api/op/activities", h_op_activities), ("POST", "/api/op/test", h_op_test),
    ("POST", "/api/push/preview", h_push_preview), ("POST", "/api/push/execute", h_push_execute), ("GET", "/api/pushes", h_pushes),
    ("POST", "/api/pushes/verify", h_verify), ("POST", r"/api/pushes/(\d+)/resolve", h_resolve), ("POST", r"/api/pushes/(\d+)/recheck", h_recheck),
    ("GET", "/api/settings", h_settings_get), ("PUT", "/api/settings", h_settings_put), ("GET", "/api/settings/connection-info", h_conn_info),
    ("POST", "/api/maintenance/purge", h_purge), ("POST", "/api/maintenance/scrub", h_scrub),
    ("GET", "/api/integrations/vscode", h_vscode_get), ("POST", "/api/integrations/vscode/apply", h_vscode_apply),
    ("GET", "/api/integrations/claude-code", h_claude_code_get),
    ("GET", "/api/diagnostics/titles", h_titles), ("GET", "/api/export", h_export),
    ("GET", "/api/proposals", h_proposals_list), ("POST", r"/api/proposals/(\d+)/accept", h_proposal_accept),
    ("POST", r"/api/proposals/(\d+)/reject", h_proposal_reject), ("POST", r"/api/proposals/(\d+)/resolve", h_proposal_resolve),
]:
    route(_m, _p, _f)


class Req:
    def __init__(self, query: dict, body: dict, params: tuple):
        self.query, self.body, self.params = query, body, params


# --------------------------------------------------------------------------- HTTP layer

MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "KiplyMock"
    mock: Mock

    def log_message(self, fmt, *args):  # quiet: no titles or tokens in logs
        return

    # ---- plumbing
    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in {**SECURITY_HEADERS, **(extra or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj):
        self._send(status, json.dumps(obj).encode(), "application/json; charset=utf-8")

    def _error(self, status: int, code: str, message: str, details: dict | None = None):
        self._json(status, {"error": {"code": code, "message": message, "details": details or {}}})

    def _host_ok(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        port = self.server.server_address[1]
        return len(hosts) == 1 and hosts[0].lower() in (f"127.0.0.1:{port}", f"localhost:{port}")

    # ---- dispatch
    def do_GET(self):
        self._dispatch()

    do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

    def do_OPTIONS(self):
        self._error(405, "method_not_allowed", "OPTIONS is not supported (no CORS)")

    def _dispatch(self):
        m = self.mock
        parts = urlsplit(self.path)
        path = parts.path
        if not self._host_ok():
            return self._error(400, "bad_host", "unexpected Host header")
        if path.startswith("/__mock/"):
            return self._control(path, parse_qs(parts.query))
        if path.startswith("/api/"):
            return self._api(path, parts.query)
        if self.command not in ("GET", "HEAD"):
            return self._error(405, "method_not_allowed", "static files are GET only")
        self._static(path)

    def _static(self, path: str):
        rel = "index.html" if path in ("", "/") else unquote(path).lstrip("/")
        if any(bad in rel for bad in ("..", "\\", "\0")):
            return self._error(404, "not_found", "not found")
        f = (WEB_DIR / rel).resolve()
        try:
            f.relative_to(WEB_DIR.resolve())
        except ValueError:
            return self._error(404, "not_found", "not found")
        if not f.is_file():
            return self._error(404, "not_found", "not found")
        self._send(200, f.read_bytes(), MIME.get(f.suffix, mimetypes.guess_type(str(f))[0] or "application/octet-stream"))

    def _control(self, path: str, q: dict):
        m = self.mock
        with m.lock:
            if path == "/__mock/scenario":
                name = (q.get("name") or ["normal"])[0]
                if name not in SCENARIOS:
                    return self._error(400, "bad_scenario", f"scenarios: {', '.join(SCENARIOS)}")
                m.reset(name)
                return self._json(200, {"scenario": name})
            if path == "/__mock/delay":
                p = (q.get("path") or [""])[0]
                ms = float((q.get("ms") or ["0"])[0])
                if ms > 0:
                    m.delays[p] = ms / 1000
                else:
                    m.delays.pop(p, None)
                return self._json(200, {"delays": m.delays})
            if path == "/__mock/setup":
                for k, v in q.items():
                    m.setup_override[k] = v[0]
                return self._json(200, {"setup": m.setup_override})
            if path == "/__mock/reset":
                m.reset()
                return self._json(200, {"scenario": m.scenario})
            if path == "/__mock/nonce":
                m.current_nonce = "mock-nonce-" + hashlib.sha1(str(time.time()).encode()).hexdigest()[:16]
                m.nonce_used = False
                return self._json(200, {"nonce": m.current_nonce})
            if path == "/__mock/stale":
                m.stale_next = True  # the next push execute answers 409 plan_stale once
                return self._json(200, {"stale_next": True})
            if path == "/__mock/ledger":
                try:
                    return self._json(200, m.ledger_case((q.get("case") or [""])[0], q))
                except ApiErr as exc:
                    return self._error(exc.status, exc.code, exc.message)
            if path == "/__mock/claude":
                m.seed_proposals()
                return self._json(200, {"pending": sum(1 for x in m.proposals if x["status"] == "pending")})
            if path == "/__mock/log":
                return self._json(200, {"requests": m.log[-200:]})
        return self._error(404, "not_found", "unknown control path")

    def _body(self) -> dict:
        if self.command in ("GET", "HEAD", "DELETE") and not self.headers.get("Content-Length"):
            return {}
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ApiErr(411, "length_required", "Content-Length is required") from None
        if length > 256 * 1024:
            raise ApiErr(413, "too_large", "body too large")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiErr(415, "unsupported_media_type", "Content-Type must be application/json")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}", parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        except ValueError:
            raise ApiErr(400, "bad_json", "the body is not valid JSON") from None
        if not isinstance(data, dict):
            raise ApiErr(400, "bad_json", "the body must be a JSON object")
        return data

    def _api(self, path: str, query_string: str):
        m = self.mock
        key = (self.command, path)
        try:
            if self.headers.get("Origin") and self.headers["Origin"] not in (f"http://127.0.0.1:{self.server.server_address[1]}", f"http://localhost:{self.server.server_address[1]}"):
                raise ApiErr(403, "bad_origin", "cross-origin requests are not allowed")
            matched = None
            allowed_methods = set()
            for method, rx, fn in ROUTES:
                mt = rx.match(path)
                if mt:
                    allowed_methods.add(method)
                    if method == self.command:
                        matched = (fn, mt.groups())
            if not matched:
                if allowed_methods:
                    raise ApiErr(405, "method_not_allowed", "method not allowed for this route")
                raise ApiErr(404, "not_found", "unknown API route")
            if key not in NOAUTH:
                if m.scenario == "expired_session":
                    raise ApiErr(401, "unauthorized", "Your session ended")
                if self.headers.get("Authorization") != f"Bearer {UI_TOKEN}":
                    raise ApiErr(401, "unauthorized", "Missing or wrong UI token")
                if m.scenario == "errors":
                    raise ApiErr(500, "internal_error", "Mock internal error (scenario 'errors')")
            delay = m.delays.get(path, 0)
            if delay:
                time.sleep(delay)
            body = self._body() if self.command not in ("GET", "HEAD") else {}
            q = {k: v[-1] for k, v in parse_qs(query_string).items()}
            with m.lock:
                m.log.append((self.command, path, 0))
                status, payload = matched[0](m, Req(q, body, matched[1]))
            if isinstance(payload, tuple):
                ctype, data, filename = payload
                return self._send(status, data, ctype, {"Content-Disposition": f'attachment; filename="{filename}"'})
            return self._json(status, payload)
        except ApiErr as exc:
            return self._error(exc.status, exc.code, exc.message, exc.details)


class MockServer:
    """In-process mock daemon: ``with MockServer() as ms: ms.url``."""

    def __init__(self, scenario: str = "normal", port: int = 0):
        self.mock = Mock(scenario)
        handler = type("BoundHandler", (Handler,), {"mock": self.mock})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
        self.httpd.daemon_threads = True
        self.thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def pair_url(self) -> str:
        return f"{self.url}/#nonce={self.mock.current_nonce}"

    def start(self) -> "MockServer":
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self.thread:
            self.thread.join(timeout=5)

    def __enter__(self) -> "MockServer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=0, help="0 = ephemeral")
    ap.add_argument("--scenario", choices=SCENARIOS, default="normal")
    args = ap.parse_args(argv)
    ms = MockServer(args.scenario, args.port).start()
    print(f"Mock Kiply daemon ({args.scenario}) on {ms.url}", flush=True)
    print(f"Open once: {ms.pair_url}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        ms.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
