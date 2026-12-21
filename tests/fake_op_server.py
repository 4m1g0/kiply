"""A fake OpenProject (API v3 subset) for tests: stdlib ``http.server`` in a thread on an ephemeral loopback
port.  Use it with ``KIPLY_ALLOW_INSECURE_OP=1`` (see ``FakeOP.base_url``).

It emulates only the behaviour of a real instance that the client relies on:

* ``/users/me``, ``/users/<id>``, ``/users/<id>/non_working_times``, ``/users/<id>/working_hours``
* ``/work_packages`` (explicit filters ``id`` / ``project`` / ``status`` / ``assignee`` / ``typeahead``; no filters =
  open only; unknown id in the ``id`` filter = HTTP 400; ``select``; 1-based page-number pagination, ``offset=0`` and
  ``pageSize=-1`` = HTTP 500) and ``/work_packages/<id|KEY>`` (keys are case-sensitive)
* ``/projects`` with the ``ancestor`` filter, ``/statuses``
* ``/time_entries`` GET (``user_id`` filter, ``<>d`` operator, ``>=d`` = 400, pagination, ISO durations, an entry with
  startTime/endTime, an ongoing one) and POST (payload shape validated, entries recorded, NOT idempotent),
  ``/time_entries/available_projects``, ``/time_entries/<id>`` (404 after deletion), ``/time_entries/activities/<id>``
* ``/days``, ``/days/non_working``

Failure injection (``inject``): status codes with a body, dropped connections, timeouts / slow responses, redirects
(also to another host), malformed JSON, oversized bodies, gzip (valid and broken), truncated bodies, and the
"crash after POST accepted" mode (``phase="after"``: the POST is recorded, then the fault is injected instead of the
answer).  ``requests`` records every request (method, path, query, the Authorization header received).
"""

from __future__ import annotations

import gzip
import json
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

API = "/api/v3"
ERR = "urn:openproject-org:api:v3:errors:"
ROOTS = (100, 200, 300)


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ts * 1000) % 1000:03d}Z"


def fmt_hours(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return "PT" + (f"{h}H" if h else "") + (f"{m}M" if m or not h else "")


class _Reply(Exception):
    """Internal: abort handling with an HTTP error answer."""

    def __init__(self, status: int, ident: str, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.ident, self.message, self.extra = status, ident, message, extra


class FakeOP:
    def __init__(self, api_key: str = "fake-api-key-0123456789abcdef", *, clock: Callable[[], float] = time.time):
        self.api_key = api_key
        self.clock = clock
        self.me_id = 42
        self.lock = threading.RLock()
        self.users = {42: {"name": "Jane Doe", "login": "jane.doe@example.com", "status": "active"},
                      90: {"name": "Alex Example", "login": "alex@example.com", "status": "active"}}
        self.projects: dict[int, dict] = {}
        self.loggable: set[int] = set()
        self.statuses = {1: ("To do", False), 7: ("In progress", False), 12: ("Done", True)}
        self.work_packages: dict[int, dict] = {}
        self.activities: dict[int, dict] = {}
        self.entries: dict[int, dict] = {}
        self.next_entry_id = 3000
        self.holidays: dict[str, str] = {}
        self.leave: list[tuple[str, str, str]] = []
        self.working_hours = [{"validFrom": "2026-10-20", "mon": 8.5, "tue": 8.5, "wed": 8.5, "thu": 8.5, "fri": 6.0,
                               "sat": 0, "sun": 0}]
        self.requests: list[dict] = []
        self.posts: list[dict] = []
        self.in_flight = 0  # requests being handled right now ...
        self.max_in_flight = 0  # ... and the most there ever were at once (tests of client concurrency limits)
        self.rules: list[dict] = []
        self.user_status = "active"
        self.seed_default()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # ------------------------------------------------------------------ dataset
    def seed_default(self) -> None:
        projects = {
            100: ("PD", "Product Development", None), 200: ("OPX", "Operations", None),
            300: ("CUX", "Customer Projects", None),
            110: ("MOB", "Mobile App", 100), 120: ("DP", "Data Platform", 100),
            210: ("TOL", "Internal Tooling", 200), 220: ("ARC", "Architecture", 200),
            310: ("SU", "Support", 300), 320: ("APEX", "Apex Platform", 300),
            330: ("HB", "Harbor", 300),
            700: ("OTH", "Other department", None), 701: ("VIEW", "Viewer only project", None),
        }
        for pid, (ident, name, parent) in projects.items():
            self.projects[pid] = {"identifier": ident, "name": name, "parent": parent, "active": True}
        self.loggable = {110, 120, 210, 220, 310, 320, 330, 700}  # roots and 701 are not loggable
        wps = [
            (4217, "APEX-17", "Add CSV export to reports", 320, 7, 42),
            (4218, "APEX-18", "Fix reconnect handling", 320, 1, 42),
            (4219, "APEX-19", "Finished task", 320, 12, 90),
            (1652, "DP-2", "System design", 120, 7, 90),
            (1900, "MOB-3", "Mobile app setup", 110, 7, None),
            (2001, "OTH-1", "Out of scope task", 700, 7, 42),
            (2002, "VIEW-1", "Viewer only task", 701, 7, 90),
            (2003, "SU-5", "Customer ticket", 310, 7, 42),
        ]
        for n, (wid, key, subject, pid, status, assignee) in enumerate(wps):
            self.work_packages[wid] = {"displayId": key, "subject": subject, "project": pid, "status": status,
                                       "type": (1, "Task"), "assignee": assignee, "dueDate": None,
                                       "updatedAt": 1_780_000_000 + n}
        names = {116: ("Engineering", 2), 117: ("Meeting", 3), 118: ("Management", 4), 119: ("Testing", 5),
                 120: ("Quality", 6), 121: ("Documentation", 7), 122: ("Software Development", 8),
                 123: ("Customer Support", 9), 124: ("Procurement", 10), 125: ("Operations", 11)}
        enabled = {pid for pid in self.projects if pid not in ROOTS and pid != 701}
        for aid, (name, pos) in names.items():
            self.activities[aid] = {"name": name, "position": pos, "projects": set(enabled)}
        self.activities[24] = {"name": "Holiday", "position": 1, "projects": set()}

    def add_work_package(self, wid: int, key: str, subject: str, project: int, *, status: int = 7,
                         assignee: int | None = None) -> None:
        self.work_packages[wid] = {"displayId": key, "subject": subject, "project": project, "status": status,
                                   "type": (1, "Task"), "assignee": assignee, "dueDate": None,
                                   "updatedAt": 1_780_000_100 + wid}

    def add_time_entry(self, spent_on: str, minutes: int | None, wp_id: int, *, user: int | None = None,
                       activity: int | None = None, comment: str = "", start: float | None = None,
                       end: float | None = None, ongoing: bool = False, hours: str | None = None,
                       created_at: float | None = None, null_hours: bool = False) -> int:
        """``hours`` is the ISO duration to send (default: derived from ``minutes``); ``null_hours=True`` sends
        ``"hours": null`` instead (the API allows it for a running timer)."""
        with self.lock:
            eid = self.next_entry_id
            self.next_entry_id += 1
            wp = self.work_packages[wp_id]
            self.entries[eid] = {
                "id": eid, "spentOn": spent_on,
                "hours": None if null_hours else (hours if hours is not None else fmt_hours(minutes or 0)),
                "user": user if user is not None else self.me_id, "wp": wp_id, "project": wp["project"],
                "activity": activity, "comment": comment, "start": start, "end": end, "ongoing": ongoing,
                "created": created_at if created_at is not None else self.clock(),
            }
            return eid

    def delete_time_entry(self, eid: int) -> None:
        with self.lock:
            self.entries.pop(eid, None)

    # ------------------------------------------------------------------ failure injection
    def inject(self, action: str, *, method: str | None = None, path: str | None = None, times: int | None = 1,
               phase: str = "before", **params: Any) -> None:
        """Add a fault.  ``path`` is a regex searched in the request path (without the query).  ``phase="after"``
        applies to POSTs only: the request is processed (entry recorded) and THEN the fault replaces the answer."""
        with self.lock:
            self.rules.append({"action": action, "method": method, "path": re.compile(path) if path else None,
                               "times": times, "phase": phase, "params": params})

    def clear_injections(self) -> None:
        with self.lock:
            self.rules.clear()

    def _take_rule(self, method: str, path: str, phase: str) -> dict | None:
        with self.lock:
            for rule in self.rules:
                if rule["phase"] != phase:
                    continue
                if rule["method"] and rule["method"] != method:
                    continue
                if rule["path"] and not rule["path"].search(path):
                    continue
                if rule["times"] is not None:
                    if rule["times"] <= 0:
                        continue
                    rule["times"] -= 1
                return rule
        return None

    def requests_to(self, method: str, path_re: str) -> list[dict]:
        rx = re.compile(path_re)
        with self.lock:
            return [r for r in self.requests if r["method"] == method and rx.search(r["path"])]

    # ------------------------------------------------------------------ lifecycle
    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "FakeOP":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "FakeOP"

            def log_message(self, *args: Any) -> None:  # silence
                pass

            def do_GET(self) -> None:
                fake._handle(self, "GET")

            def do_POST(self) -> None:
                fake._handle(self, "POST")

            def do_PUT(self) -> None:
                fake._handle(self, "PUT")

            def do_PATCH(self) -> None:
                fake._handle(self, "PATCH")

            def do_DELETE(self) -> None:
                fake._handle(self, "DELETE")

            def do_HEAD(self) -> None:
                fake._handle(self, "HEAD")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02},
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(5)
            self._thread = None

    def __enter__(self) -> "FakeOP":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # ------------------------------------------------------------------ request handling
    def _handle(self, h: BaseHTTPRequestHandler, method: str) -> None:
        parts = urlsplit(h.path)
        path = parts.path
        query = {k: v[-1] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""
        rec = {"method": method, "path": path, "query": query, "auth": h.headers.get("Authorization"),
               "content_type": h.headers.get("Content-Type"), "accept_encoding": h.headers.get("Accept-Encoding"),
               "body": body, "status": None}
        with self.lock:
            self.requests.append(rec)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            self._dispatch(h, method, path, query, body, rec)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with self.lock:
                self.in_flight -= 1

    def _dispatch(self, h: BaseHTTPRequestHandler, method: str, path: str, query: dict, body: bytes, rec: dict) -> None:
        rule = self._take_rule(method, path, "before")
        if rule is not None and self._fault(h, rule, rec, None):
            return
        try:
            if method not in ("GET", "POST"):
                raise _Reply(405, ERR + "MethodNotAllowed", "Method not allowed")
            self._check_auth(h)
            if method == "GET":
                status, payload = self._get(path, query)
            else:
                status, payload = self._post(h, path, body)
        except _Reply as r:
            status = r.status
            payload = {"_type": "Error", "errorIdentifier": r.ident, "message": r.message, **r.extra}
        rec["status"] = status
        after = self._take_rule(method, path, "after") if method == "POST" else None
        if after is not None and self._fault(h, after, rec, (status, payload)):
            return
        if rule is not None and rule["action"] == "sleep":
            pass  # sleep already done in _fault; fall through to the normal answer
        self._send_json(h, status, payload, gzip_it=bool(rule and rule["action"] == "gzip"))

    def _fault(self, h: BaseHTTPRequestHandler, rule: dict, rec: dict, real: tuple[int, Any] | None) -> bool:
        """Apply an injected fault.  Returns True when the fault produced the answer (the caller must not send)."""
        action, p = rule["action"], rule["params"]
        if action == "status":
            rec["status"] = p["code"]
            body = p.get("body", {"_type": "Error", "errorIdentifier": ERR + "InternalServerError",
                                  "message": "injected"})
            self._send_raw(h, p["code"], body if isinstance(body, bytes) else json.dumps(body).encode(),
                           headers=p.get("headers"))
            return True
        if action == "drop":
            rec["status"] = "dropped"
            h.close_connection = True
            try:
                h.connection.shutdown(2)
            except OSError:
                pass
            return True
        if action == "sleep":
            time.sleep(p.get("seconds", 1.0))
            if real is not None:
                rec["status"] = "timeout"
                h.close_connection = True
                return True  # the answer is withheld: the client times out
            return False
        if action == "redirect":
            rec["status"] = p.get("code", 302)
            self._send_raw(h, p.get("code", 302), b"", headers={"Location": p["location"]})
            return True
        if action == "malformed":
            self._send_raw(h, p.get("code", 200), b'{"total": 1, "_embedded": {"elements": [', headers=None)
            return True
        if action == "oversize":  # Content-Length announces more than the client may read
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(p.get("size", 6 * 1024 * 1024)))
            h.end_headers()
            h.wfile.flush()
            h.close_connection = True
            return True
        if action == "oversize_stream":  # no Content-Length: stream until the client gives up
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.end_headers()
            chunk = b" " * 65536
            try:
                for _ in range(p.get("chunks", 200)):
                    h.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            h.close_connection = True
            return True
        if action == "slow":  # headers, then one byte every `interval` seconds
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", "100000")
            h.end_headers()
            try:
                for _ in range(p.get("count", 50)):
                    h.wfile.write(b" ")
                    h.wfile.flush()
                    time.sleep(p.get("interval", 0.1))
            except (BrokenPipeError, ConnectionResetError):
                pass
            h.close_connection = True
            return True
        if action == "truncate":
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", "1000")
            h.end_headers()
            h.wfile.write(b'{"total":')
            h.wfile.flush()
            h.close_connection = True
            return True
        if action == "badgzip":
            self._send_raw(h, 200, b"this is not gzip data", headers={"Content-Encoding": "gzip"})
            return True
        if action == "gzipbomb":
            blob = gzip.compress(b" " * (8 * 1024 * 1024))
            self._send_raw(h, 200, blob, headers={"Content-Encoding": "gzip"})
            return True
        if action == "gzip":
            return False
        if action == "created_without_id" and real is not None:
            self._send_raw(h, 201, json.dumps({"_type": "TimeEntry"}).encode())
            return True
        if action == "empty201" and real is not None:
            self._send_raw(h, 201, b"")
            return True
        raise AssertionError(f"unknown fault action {action}")

    def _send_json(self, h: BaseHTTPRequestHandler, status: int, payload: Any, *, gzip_it: bool = False) -> None:
        data = json.dumps(payload).encode()
        headers = {"Content-Type": "application/hal+json; charset=utf-8"}
        if gzip_it or (h.headers.get("Accept-Encoding", "").find("gzip") >= 0 and len(data) > 4000):
            data = gzip.compress(data)
            headers["Content-Encoding"] = "gzip"
        self._send_raw(h, status, data, headers=headers)

    @staticmethod
    def _send_raw(h: BaseHTTPRequestHandler, status: int, data: bytes, headers: dict | None = None) -> None:
        h.send_response(status)
        headers = dict(headers or {})
        headers.setdefault("Content-Type", "application/json")
        headers["Content-Length"] = str(len(data))
        headers["Connection"] = "close"
        for k, v in headers.items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(data)
        h.wfile.flush()
        h.close_connection = True

    def _check_auth(self, h: BaseHTTPRequestHandler) -> None:
        import base64
        header = h.headers.get("Authorization") or ""
        expected = "Basic " + base64.b64encode(f"apikey:{self.api_key}".encode()).decode()
        if header != expected:
            raise _Reply(401, ERR + "Unauthenticated", "You did not provide the correct credentials.")

    # ------------------------------------------------------------------ GET routing
    def _get(self, path: str, q: dict) -> tuple[int, Any]:
        if not path.startswith(API + "/"):
            raise _Reply(404, ERR + "NotFound", "The requested resource could not be found.")
        rest = path[len(API):].rstrip("/")
        if rest == "/users/me":
            return 200, self._user(self.me_id)
        m = re.fullmatch(r"/users/(\d+)", rest)
        if m:
            return 200, self._user(int(m.group(1)))
        m = re.fullmatch(r"/users/(\d+)/non_working_times", rest)
        if m:
            self._need_user(int(m.group(1)))
            items = [{"_type": "NonWorkingTime", "id": 900 + i, "startDate": a, "endDate": b,
                      **({"name": n} if n else {})} for i, (a, b, n) in enumerate(self.leave)]
            return 200, self._collection(items, q)
        m = re.fullmatch(r"/users/(\d+)/working_hours", rest)
        if m:
            self._need_user(int(m.group(1)))
            items = [{"_type": "UserWorkingHours", "validFrom": r["validFrom"], "mondayHours": r["mon"],
                      "tuesdayHours": r["tue"], "wednesdayHours": r["wed"], "thursdayHours": r["thu"],
                      "fridayHours": r["fri"], "saturdayHours": r["sat"], "sundayHours": r["sun"],
                      "availabilityFactor": 1.0} for r in self.working_hours]
            return 200, self._collection(items, q)
        if rest == "/work_packages":
            return 200, self._work_packages(q)
        m = re.fullmatch(r"/work_packages/([^/]+)", rest)
        if m:
            wp = self._find_wp(unquote(m.group(1)))
            return 200, self._wp_json(wp[0], wp[1], full=True)
        if rest == "/projects":
            return 200, self._projects(q)
        m = re.fullmatch(r"/projects/(\d+)", rest)
        if m:
            pid = int(m.group(1))
            if pid not in self.projects:
                raise _Reply(404, ERR + "NotFound", "The requested resource could not be found.")
            return 200, self._project_json(pid)
        if rest == "/statuses":
            items = [{"_type": "Status", "id": i, "name": n, "isClosed": c} for i, (n, c) in self.statuses.items()]
            return 200, self._collection(items, q)
        if rest == "/time_entries":
            return 200, self._time_entries(q)
        if rest == "/time_entries/available_projects":
            items = [self._project_json(p) for p in sorted(self.loggable)]
            return 200, self._collection(items, q)
        m = re.fullmatch(r"/time_entries/activities/(\d+)", rest)
        if m:
            aid = int(m.group(1))
            if aid not in self.activities:
                raise _Reply(404, ERR + "NotFound", "The requested resource could not be found.")
            return 200, self._activity_json(aid)
        m = re.fullmatch(r"/time_entries/(\d+)", rest)
        if m:
            e = self.entries.get(int(m.group(1)))
            if e is None:
                raise _Reply(404, ERR + "NotFound", "The requested resource could not be found.")
            return 200, self._entry_json(e)
        if rest == "/days":
            return 200, self._days(q, non_working_only=False)
        if rest == "/days/non_working":
            return 200, self._days(q, non_working_only=True)
        raise _Reply(404, ERR + "NotFound", "The requested resource could not be found.")

    def _need_user(self, uid: int) -> None:
        if uid not in self.users:
            raise _Reply(404, ERR + "NotFound", "The requested resource could not be found.")

    # ------------------------------------------------------------------ JSON builders
    def _user(self, uid: int) -> dict:
        self._need_user(uid)
        u = self.users[uid]
        status = self.user_status if uid == self.me_id else u["status"]
        return {"_type": "User", "id": uid, "name": u["name"], "login": u["login"], "status": status,
                "_links": {"self": {"href": f"{API}/users/{uid}"}}}

    def _project_json(self, pid: int) -> dict:
        p = self.projects[pid]
        return {"_type": "Project", "id": pid, "identifier": p["identifier"], "name": p["name"],
                "active": p["active"],
                "_links": {"self": {"href": f"{API}/projects/{pid}"},
                           "parent": {"href": f"{API}/projects/{p['parent']}" if p["parent"] else None}}}

    def _activity_json(self, aid: int) -> dict:
        a = self.activities[aid]
        return {"_type": "TimeEntriesActivity", "id": aid, "name": a["name"], "position": a["position"],
                "default": False,
                # like the real instance: the links name the projects by identifier ("/projects/APEX"), only the
                # embedded project objects carry the numeric ids
                "_embedded": {"projects": [self._project_json(p) for p in sorted(a["projects"])]},
                "_links": {"self": {"href": f"{API}/time_entries/activities/{aid}", "title": a["name"]},
                           "projects": [{"href": f"{API}/projects/{self.projects[p]['identifier']}",
                                         "title": self.projects[p]["name"]}
                                        for p in sorted(a["projects"])]}}

    def _find_wp(self, ref: str) -> tuple[int, dict]:
        if ref.isdigit() and int(ref) in self.work_packages:
            return int(ref), self.work_packages[int(ref)]
        for wid, wp in self.work_packages.items():
            if wp["displayId"] == ref:  # case-sensitive, like the real instance
                return wid, wp
        raise _Reply(404, ERR + "NotFound",
                     "The work package you are looking for cannot be found or has been deleted.")

    def _wp_json(self, wid: int, wp: dict, *, full: bool, select: set[str] | None = None) -> dict:
        status_name = self.statuses[wp["status"]][0]
        links = {
            "self": {"href": f"{API}/work_packages/{wid}"},
            "project": {"href": f"{API}/projects/{wp['project']}", "title": self.projects[wp["project"]]["name"]},
            "status": {"href": f"{API}/statuses/{wp['status']}", "title": status_name},
            "type": {"href": f"{API}/types/{wp['type'][0]}", "title": wp["type"][1]},
            "assignee": ({"href": f"{API}/users/{wp['assignee']}", "title": self.users[wp["assignee"]]["name"]}
                         if wp["assignee"] else {"href": None}),
        }
        if wp["project"] in self.loggable:
            links["logTime"] = {"href": f"{API}/time_entries", "title": "Log time on work package"}
        out = {"_type": "WorkPackage", "id": wid, "displayId": wp["displayId"], "lockVersion": 1,
               "subject": wp["subject"], "dueDate": wp["dueDate"], "updatedAt": iso(wp["updatedAt"]),
               "_links": links}
        if select is None:
            return out
        picked = {k: v for k, v in out.items() if k in select and k != "_links"}
        picked["_links"] = {k: v for k, v in links.items() if k in select and k != "logTime"}
        return picked

    def _entry_json(self, e: dict) -> dict:
        wp = self.work_packages[e["wp"]]
        links = {
            "self": {"href": f"{API}/time_entries/{e['id']}"},
            "project": {"href": f"{API}/projects/{e['project']}", "title": self.projects[e["project"]]["name"]},
            "entity": {"href": f"{API}/work_packages/{e['wp']}", "title": wp["subject"], "displayId": wp["displayId"]},
            "workPackage": {"href": f"{API}/work_packages/{e['wp']}", "title": wp["subject"]},
            "user": {"href": f"{API}/users/{e['user']}", "title": self.users[e["user"]]["name"]},
            "activity": ({"href": f"{API}/time_entries/activities/{e['activity']}",
                          "title": self.activities[e["activity"]]["name"]} if e["activity"] else {"href": None}),
        }
        return {"_type": "TimeEntry", "id": e["id"], "ongoing": e["ongoing"],
                "comment": {"format": "plain", "raw": e["comment"], "html": f"<p>{e['comment']}</p>"},
                "spentOn": e["spentOn"], "hours": e["hours"], "createdAt": iso(e["created"]),
                "updatedAt": iso(e["created"]),
                "startTime": iso(e["start"]) if e["start"] else None,
                "endTime": iso(e["end"]) if e["end"] else None, "_links": links}

    # ------------------------------------------------------------------ collections and filters
    def _collection(self, items: list, q: dict) -> dict:
        try:
            size = int(q.get("pageSize", 20))
            page = int(q.get("offset", 1))
        except ValueError:
            raise _Reply(400, ERR + "InvalidQuery", "Invalid pagination parameters.")
        if size < 0 or page < 1:  # verified behaviour of the real instance
            raise _Reply(500, ERR + "InternalServerError", "An internal error has occurred.")
        size = min(size, 1000)
        chunk = items[(page - 1) * size: page * size] if size else []
        return {"_type": "Collection", "total": len(items), "count": len(chunk), "pageSize": size, "offset": page,
                "_embedded": {"elements": chunk}}

    def _filters(self, q: dict, allowed: set[str], aliases: dict[str, str] | None = None) -> list[tuple[str, str, list]]:
        raw = q.get("filters")
        if raw is None:
            return []
        try:
            data = json.loads(raw)
        except ValueError:
            raise _Reply(400, ERR + "InvalidQuery", "Filters is invalid JSON.")
        out = []
        if not isinstance(data, list):
            raise _Reply(400, ERR + "InvalidQuery", "Filters must be a list.")
        for item in data:
            if not isinstance(item, dict) or len(item) != 1:
                raise _Reply(400, ERR + "InvalidQuery", "Malformed filter.")
            name, spec = next(iter(item.items()))
            name = (aliases or {}).get(name, name)
            if name not in allowed:
                raise _Reply(400, ERR + "InvalidQuery", f"Filters {name} filter does not exist.")
            if not isinstance(spec, dict) or not isinstance(spec.get("values"), list):
                raise _Reply(400, ERR + "InvalidQuery", "Malformed filter values.")
            out.append((name, spec.get("operator"), [str(v) for v in spec["values"]]))
        return out

    def _work_packages(self, q: dict) -> dict:
        flts = self._filters(q, {"id", "project", "status", "assignee", "typeahead", "updatedAt"})
        items = list(self.work_packages.items())
        has_status = any(n == "status" for n, _, _ in flts)
        if not has_status:  # verified: no filters means open only
            items = [(i, w) for i, w in items if not self.statuses[w["status"]][1]]
        for name, op, values in flts:
            if name == "id":
                for v in values:
                    try:
                        self._find_wp(v)
                    except _Reply:
                        raise _Reply(400, ERR + "InvalidQuery", "Id filter has invalid values.")
                wanted = {self._find_wp(v)[0] for v in values}
                items = [(i, w) for i, w in items if i in wanted]
            elif name == "project":
                ids = {int(v) for v in values if v.isdigit()}
                allp = set(ids)
                for pid in self.projects:
                    if self._is_descendant(pid, ids):
                        allp.add(pid)
                items = [(i, w) for i, w in items if w["project"] in allp]
            elif name == "status":
                if op == "o":
                    items = [(i, w) for i, w in items if not self.statuses[w["status"]][1]]
                elif op == "c":
                    items = [(i, w) for i, w in items if self.statuses[w["status"]][1]]
                elif op == "*":
                    pass
                elif op == "=":
                    items = [(i, w) for i, w in items if str(w["status"]) in values]
                else:
                    raise _Reply(400, ERR + "InvalidQuery", "Unsupported status operator.")
            elif name == "assignee":
                wanted_user = {self.me_id if v == "me" else int(v) for v in values}
                items = [(i, w) for i, w in items if w["assignee"] in wanted_user]
            elif name == "typeahead":
                text = " ".join(values).strip()
                if not text:
                    raise _Reply(400, ERR + "InvalidQuery", "Autocomplete can't be blank.")
                words = text.lower().split()
                items = [(i, w) for i, w in items
                         if all(x in (w["subject"] + " " + w["displayId"]).lower() for x in words)]
        sort = q.get("sortBy")
        if sort:
            try:
                (col, direction), = json.loads(sort)
            except (ValueError, TypeError):
                raise _Reply(400, ERR + "InvalidQuery", "Invalid sort.")
            if col not in ("updatedAt", "id"):
                raise _Reply(400, ERR + "InvalidQuery", f"Can't sort by column: {col}")
            items.sort(key=lambda iw: (iw[1]["updatedAt"] if col == "updatedAt" else iw[0]),
                       reverse=direction == "desc")
        select = None
        if q.get("select"):
            supported = {"self", "project", "status", "type", "author", "assignee", "responsible", "_type", "id",
                         "displayId", "subject", "startDate", "dueDate", "date", "*"}
            select = set()
            for part in q["select"].split(","):
                if part.startswith("elements/"):
                    name = part[len("elements/"):]
                    if name not in supported:
                        raise _Reply(400, ERR + "InvalidSignal", f"Unsupported select {name}")
                    select.add(name)
        elements = [self._wp_json(i, w, full=select is None, select=select) for i, w in items]
        return self._collection(elements, q)

    def _is_descendant(self, pid: int, ancestors: set[int]) -> bool:
        cur = self.projects[pid]["parent"]
        while cur is not None:
            if cur in ancestors:
                return True
            cur = self.projects[cur]["parent"]
        return False

    def _projects(self, q: dict) -> dict:
        flts = self._filters(q, {"ancestor"})
        ids = sorted(self.projects)
        for _, _, values in flts:
            roots = {int(v) for v in values}
            for r in roots:
                if r not in self.projects:
                    raise _Reply(400, ERR + "InvalidQuery", "Ancestor filter has invalid values.")
            ids = [p for p in ids if self._is_descendant(p, roots)]
        elements = [self._project_json(p) for p in ids]
        if q.get("select"):
            fields = {p[len("elements/"):] for p in q["select"].split(",") if p.startswith("elements/")}
            elements = [{k: v for k, v in e.items() if k in fields} for e in elements]
        return self._collection(elements, q)

    def _time_entries(self, q: dict) -> dict:
        flts = self._filters(q, {"user_id", "spent_on", "project_id", "entity_type", "entity_id", "activity_id", "ongoing"},
                             aliases={"user": "user_id", "spentOn": "spent_on"})
        items = list(self.entries.values())
        for name, op, values in flts:
            if name == "user_id":
                wanted = {self.me_id if v == "me" else int(v) for v in values}
                items = [e for e in items if e["user"] in wanted]
            elif name == "spent_on":
                if op == "<>d":
                    a, b = values
                    items = [e for e in items if a <= e["spentOn"] <= b]
                elif op == "=d":
                    items = [e for e in items if e["spentOn"] == values[0]]
                elif op == ">d":  # verified: on-or-after
                    items = [e for e in items if e["spentOn"] >= values[0]]
                elif op == "<d":  # verified: on-or-before
                    items = [e for e in items if e["spentOn"] <= values[0]]
                else:
                    raise _Reply(400, ERR + "InvalidQuery", "Filters Date is not set to one of the allowed values.")
            elif name == "project_id":  # exact project only: NO descendants (verified)
                items = [e for e in items if str(e["project"]) in values]
            elif name == "entity_type":
                items = [e for e in items if "WorkPackage" in values]
            elif name == "entity_id":
                if not all(v.isdigit() for v in values):
                    raise _Reply(400, ERR + "InvalidQuery", "Logged for is not an integer.")
                items = [e for e in items if str(e["wp"]) in values]
            elif name == "activity_id":
                items = [e for e in items if str(e["activity"]) in values]
            elif name == "ongoing":
                items = [e for e in items if e["ongoing"] == ("t" in values)]
        sort = q.get("sortBy")
        if sort:
            try:
                (col, direction), = json.loads(sort)
            except (ValueError, TypeError):
                raise _Reply(400, ERR + "InvalidQuery", "Invalid sort.")
            keys = {"id": lambda e: e["id"], "spent_on": lambda e: (e["spentOn"], e["id"]),
                    "created_at": lambda e: (e["created"], e["id"]), "updated_at": lambda e: (e["created"], e["id"]),
                    "hours": lambda e: (e["hours"] or "", e["id"])}
            if col not in keys:
                raise _Reply(400, ERR + "InvalidQuery", f"Can't sort by column: {col}")
            items.sort(key=keys[col], reverse=direction == "desc")
        else:  # the documented default is not what the server does: newest first
            items.sort(key=lambda e: (e["spentOn"], e["id"]), reverse=True)
        return self._collection([self._entry_json(e) for e in items], q)

    def _days(self, q: dict, *, non_working_only: bool) -> dict:
        flts = self._filters(q, {"date"})
        if not flts or flts[0][1] != "<>d":
            raise _Reply(400, ERR + "InvalidQuery", "A date range filter is required.")
        a, b = flts[0][2]
        d, end = date.fromisoformat(a), date.fromisoformat(b)
        items = []
        n = 0
        while d <= end:
            iso_d = d.isoformat()
            holiday = self.holidays.get(iso_d)
            working = d.weekday() < 5 and holiday is None
            if non_working_only:
                if holiday is not None:
                    n += 1
                    items.append({"_type": "NonWorkingDay", "id": 500 + n, "name": holiday, "date": iso_d})
            else:
                items.append({"_type": "Day", "date": iso_d, "name": d.strftime("%A"), "working": working})
            d += timedelta(days=1)
        return self._collection(items, q)

    # ------------------------------------------------------------------ POST /time_entries
    def _post(self, h: BaseHTTPRequestHandler, path: str, body: bytes) -> tuple[int, Any]:
        if path.rstrip("/") != API + "/time_entries":
            raise _Reply(404, ERR + "NotFound", "The requested resource could not be found.")
        ctype = h.headers.get("Content-Type")
        if ctype is None:
            raise _Reply(406, ERR + "NotAcceptable", "Missing content type.")
        if not ctype.startswith("application/json"):
            raise _Reply(415, ERR + "TypeNotSupported", "Unsupported content type.")
        try:
            payload = json.loads(body.decode())
        except ValueError:
            raise _Reply(400, ERR + "InvalidRequestBody", "The request body is not valid JSON.")
        if not isinstance(payload, dict):
            raise _Reply(400, ERR + "InvalidRequestBody", "The request body must be a JSON object.")

        def bad(attr: str, message: str, ident: str = "PropertyConstraintViolation") -> _Reply:
            return _Reply(422, ERR + ident, message, _embedded={"details": {"attribute": attr}})

        unknown = set(payload) - {"spentOn", "hours", "comment", "_links"}
        if unknown:
            raise bad(sorted(unknown)[0], "This property must not be sent.", "PropertyIsReadOnly")
        spent = payload.get("spentOn")
        try:
            date.fromisoformat(spent) if isinstance(spent, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", spent) else 1 / 0
        except (ValueError, ZeroDivisionError):
            raise bad("spentOn", "Spent on is not a valid date.", "PropertyFormatError")
        hours = payload.get("hours")
        m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?", hours) if isinstance(hours, str) else None
        if not m or not (m.group(1) or m.group(2)) or int(m.group(1) or 0) * 60 + int(m.group(2) or 0) < 1:
            raise bad("hours", "Hours is not a valid whole-minute duration.", "PropertyFormatError")
        minutes = int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
        comment = payload.get("comment")
        if not (isinstance(comment, dict) and comment.get("format") == "plain" and isinstance(comment.get("raw"), str)
                and set(comment) <= {"format", "raw"}):
            raise bad("comment", "Comment is invalid.", "PropertyFormatError")
        if len(comment["raw"]) > 255:
            raise bad("comment", "Comment is too long (maximum is 255 characters).")
        links = payload.get("_links")
        if not isinstance(links, dict):
            raise bad("_links", "Links are required.", "PropertyMissingError")
        extra = set(links) - {"entity", "project", "user", "activity"}
        if extra:
            raise bad(sorted(extra)[0], "This link is not writable.", "PropertyIsReadOnly")

        def link_id(name: str, pattern: str) -> int | None:
            link = links.get(name)
            if link is None:
                return None
            href = link.get("href") if isinstance(link, dict) else None
            mm = re.fullmatch(pattern, href) if isinstance(href, str) else None
            if not mm:
                raise bad(name, f"{name} is invalid.", "ResourceTypeMismatch")
            return int(mm.group(1))

        wp_id = link_id("entity", API + r"/work_packages/(\d+)")
        if wp_id is None or wp_id not in self.work_packages:
            raise bad("entity", "Work package is invalid.")
        wp = self.work_packages[wp_id]
        if wp["project"] not in self.loggable:
            raise _Reply(403, ERR + "MissingPermission", "You are not authorized to access this resource.")
        project = link_id("project", API + r"/projects/(\d+)")
        if project is None:
            raise bad("project", "Project can't be blank.", "PropertyMissingError")
        if project != wp["project"]:
            raise bad("project", "Project does not match the work package.")
        user = link_id("user", API + r"/users/(\d+)")
        if user is None:
            raise bad("user", "User can't be blank.", "PropertyMissingError")
        if user != self.me_id:
            raise bad("user", "Time cannot be logged for another user.")
        activity = link_id("activity", API + r"/time_entries/activities/(\d+)")
        if activity is not None and (activity not in self.activities
                                     or wp["project"] not in self.activities[activity]["projects"]):
            raise bad("activity", "Activity is not enabled for this project.", "PropertyValueNotAvailableAnymore")
        with self.lock:
            self.posts.append(payload)
            eid = self.add_time_entry(spent, minutes, wp_id, user=user, activity=activity, comment=comment["raw"])
            entry = self.entries[eid]
        return 201, self._entry_json(entry)
