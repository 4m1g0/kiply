"""Optional calendar feed (ICS): names meetings and suggests blocks over time the tracker could not see.

The feed is configured in ``meetings.calendar_ics`` as an https URL (an Outlook "publish calendar" link, which is
an unauthenticated *capability* URL, i.e. a secret) or a local ``.ics`` file under ``$HOME``. This module

* parses RFC 5545 ``VEVENT`` data (a subset),
* fetches it SAFELY (https only, no redirects, targets resolving to loopback / link-local / private / shared
  address space are refused, the validated address is pinned for the connection, 5 MiB and 15 s caps),
* stores only ``UID``, ``SUMMARY``, start/end and the online-meeting provider, expanded for a window around
  today; ``DESCRIPTION``, ``LOCATION``, attendees and the URL itself are never persisted or logged. A ``SUMMARY``
  matching ``tracking.redact_title_globs`` is stored as ``Private`` (the record carries a fingerprint of the glob list, so
  a change of the list is applied to the stored titles at the next refresh),
* answers :func:`calendar_events` from that store (no network on the request path) and
  :func:`calendar_block_suggestions` ("add as block?" for events that overlap idle / locked / no-data time).

:func:`refresh_calendars` is meant to run in a worker thread started by the server (it does network and parsing,
roughly 0.7 s per 1000 events), with a connection owned by that thread. Every pattern applied to feed text is linear
(``re`` keeps the GIL: a quadratic or exponential one would freeze the whole daemon) and parsing plus expansion share
one time budget (:data:`PARSE_BUDGET_S`): a feed that exceeds it keeps its previous events and reports ``too_slow``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import importlib
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import stat
import threading
import time
from fnmatch import fnmatchcase
from itertools import count
from typing import Callable, NamedTuple
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from . import config, timeutil

log = logging.getLogger("kiply.calendar")

# --------------------------------------------------------------------------- tunables

MAX_BYTES = 5 * 1024 * 1024        # response / file size cap
FETCH_TIMEOUT_S = 15.0             # total wall-clock budget of one download (not just per socket operation)
REFRESH_S = 3600.0                 # hourly
ERROR_RETRY_S = 600.0              # a failing feed is retried sooner than a healthy one, but not constantly
PAST_DAYS = 90                     # expansion window around "now" stored per feed
FUTURE_DAYS = 45
MAX_OCCURRENCES = 20000            # per feed; the ones nearest to now are kept
PARSE_BUDGET_S = 10.0              # CPU budget for parsing + expanding one feed (hostile RRULEs)
TITLE_MAX = 200
MIN_BLOCK_UNCOVERED_S = 300        # a block suggestion needs at least 5 minutes of unseen time
MIN_BLOCK_SHARE = 0.5              # ... and at least half of the event
MAX_EVENT_S = 12 * 3600
SCAN_CHARS = 64 * 1024             # per property: how much of a DESCRIPTION / LOCATION / URL is searched for a meeting link

UTC = dt.timezone.utc
DAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]

# Windows (Outlook / Exchange) time-zone names -> IANA. Subset of CLDR windowsZones "001" territory; extend as needed.
WINDOWS_TZ = {
    "UTC": "UTC", "GMT Standard Time": "Europe/London", "Greenwich Standard Time": "Atlantic/Reykjavik",
    "W. Europe Standard Time": "Europe/Berlin", "Romance Standard Time": "Europe/Paris",
    "Central Europe Standard Time": "Europe/Budapest", "Central European Standard Time": "Europe/Warsaw",
    "E. Europe Standard Time": "Europe/Chisinau", "FLE Standard Time": "Europe/Kiev",
    "GTB Standard Time": "Europe/Bucharest", "Russian Standard Time": "Europe/Moscow",
    "Turkey Standard Time": "Europe/Istanbul", "Israel Standard Time": "Asia/Jerusalem",
    "Eastern Standard Time": "America/New_York", "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver", "Pacific Standard Time": "America/Los_Angeles",
    "US Mountain Standard Time": "America/Phoenix", "Alaskan Standard Time": "America/Anchorage",
    "Atlantic Standard Time": "America/Halifax", "Canada Central Standard Time": "America/Regina",
    "Central Standard Time (Mexico)": "America/Mexico_City", "SA Pacific Standard Time": "America/Bogota",
    "E. South America Standard Time": "America/Sao_Paulo", "Argentina Standard Time": "America/Argentina/Buenos_Aires",
    "India Standard Time": "Asia/Kolkata", "China Standard Time": "Asia/Shanghai", "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul", "Singapore Standard Time": "Asia/Singapore", "Arabian Standard Time": "Asia/Dubai",
    "AUS Eastern Standard Time": "Australia/Sydney", "New Zealand Standard Time": "Pacific/Auckland",
    "South Africa Standard Time": "Africa/Johannesburg", "Egypt Standard Time": "Africa/Cairo",
}

# --------------------------------------------------------------------------- lexing
# A parameter value is a quoted string, or text that does not START with a quote: the two alternatives must be disjoint, or
# `;a="b"` repeated n times can be matched in 2^n ways and a single line of a hostile feed freezes the daemon (``re`` keeps
# the GIL). Same for the value of ``_PARAM``.
_VALUE = r'(?:"[^"]*"|[^;:"][^;:]*|)'
_PROP = re.compile(r'^([A-Za-z0-9-]+)((?:;[^:;=]+=' + _VALUE + r')*):(.*)$')
_PARAM = re.compile(r';([^:;=]+)=(' + _VALUE + r')')


def unfold(text: str) -> list[str]:
    parts: list[list[str]] = []          # one list of pieces per logical line, joined once (``+=`` on a str is quadratic)
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in (" ", "\t") and parts:
            parts[-1].append(line[1:])
        elif line:
            parts.append([line])
    return ["".join(piece) for piece in parts]


def unescape(v: str) -> str:
    return re.sub(r"\\([nN,;\\])", lambda m: "\n" if m[1] in "nN" else m[1], v)


def parse_line(line: str):
    m = _PROP.match(line)
    if not m:
        return None
    params = {k.upper(): v.strip('"') for k, v in _PARAM.findall(m[2])}
    return m[1].upper(), params, m[3]


# --------------------------------------------------------------------------- time zones and dates
def local_zone() -> dt.tzinfo:
    """The machine's zone as a real ``ZoneInfo`` when possible (a fixed offset would be wrong across DST changes)."""
    name = os.environ.get("TZ", "").lstrip(":")
    for cand in (name, timeutil.local_tz_name()):
        if cand and cand not in ("local",):
            try:
                return ZoneInfo(cand)
            except Exception:  # noqa: BLE001 - invalid / unknown zone name
                continue
    return dt.datetime.now().astimezone().tzinfo or UTC


def resolve_tz(tzid, default, vtz_offsets=None):
    if not tzid:
        return default
    tzid = tzid.strip().strip('"')
    if tzid.upper() in ("UTC", "GMT", "Z"):
        return UTC
    for cand in (tzid, "/".join(tzid.strip("/").split("/")[-2:]), tzid.strip("/").split("/")[-1]):
        try:
            return ZoneInfo(cand)              # IANA names (also '/mozilla.org/.../Europe/Madrid' style prefixes)
        except Exception:  # noqa: BLE001
            pass
    if tzid in WINDOWS_TZ:
        try:
            return ZoneInfo(WINDOWS_TZ[tzid])
        except Exception:  # noqa: BLE001
            return default
    if vtz_offsets and tzid in vtz_offsets:    # 'Customized Time Zone': the feed's own VTIMEZONE (see _vtimezone)
        tz = vtz_offsets[tzid]
        return tz if isinstance(tz, dt.tzinfo) else dt.timezone(dt.timedelta(seconds=tz))
    return default


def _offset(v: str) -> int | None:
    """``+0100`` / ``-0430`` / ``+013000`` -> seconds east of UTC."""
    m = re.fullmatch(r"([+-])(\d\d)(\d\d)(\d\d)?", (v or "").strip())
    if not m:
        return None
    secs = int(m[2]) * 3600 + int(m[3]) * 60 + int(m[4] or 0)
    return -secs if m[1] == "-" else secs


class _VTimezone(dt.tzinfo):
    """A zone the feed defines itself (a VTIMEZONE whose TZID is no IANA or Windows name, such as Outlook's "Customized Time
    Zone"): its STANDARD and DAYLIGHT blocks, so each date gets the offset in force on it. ``blocks`` are
    ``(onset, offset_to, offset_from, rrule or None, rdates, kind)`` with naive local onsets."""

    def __init__(self, name: str, blocks: list[tuple]):
        self._name = name[:64]
        self._blocks = blocks
        self._years: dict[int, list[tuple[dt.datetime, int]]] = {}
        std = [b for b in blocks if b[5] == "STANDARD"] or blocks
        self._fallback = min(std, key=lambda b: b[0])[1]     # before the first onset of all: standard time

    def _onsets(self, year: int) -> list[tuple[dt.datetime, int]]:
        hit = self._years.get(year)
        if hit is not None:
            return hit
        hit = []
        for s0, to, frm, rule, rdates, _kind in self._blocks:
            if rule and rule.get("FREQ") == "YEARLY":
                if year < s0.year:
                    continue
                until = rule.get("UNTIL")
                if isinstance(until, dt.datetime):
                    if until.tzinfo is not None:      # UNTIL is UTC: the onset is in the time it changes from
                        until = until.astimezone(dt.timezone(dt.timedelta(seconds=frm))).replace(tzinfo=None)
                elif isinstance(until, dt.date):
                    until = dt.datetime.combine(until, dt.time.max)
                for m in rule.get("BYMONTH") or [s0.month]:
                    for d in _month_days(year, m, rule, s0):
                        c = dt.datetime.combine(d, s0.time())
                        if c >= s0 and (until is None or c <= until):
                            hit.append((c, to))
            else:
                hit.extend((c, to) for c in (s0, *rdates) if c.year == year)
        hit.sort()
        if len(self._years) > 256:
            self._years.clear()
        self._years[year] = hit
        return hit

    def utcoffset(self, d):
        if d is None:
            return dt.timedelta(seconds=self._fallback)
        naive = d.replace(tzinfo=None)
        for year in range(naive.year, naive.year - 3, -1):     # the latest onset at or before the date
            before = [o for o in self._onsets(year) if o[0] <= naive]
            if before:
                return dt.timedelta(seconds=before[-1][1])
        return dt.timedelta(seconds=self._fallback)

    def dst(self, d):
        return dt.timedelta(0)

    def tzname(self, d):
        return self._name

    def fromutc(self, d):
        naive = d.replace(tzinfo=None)
        for secs in sorted({b[1] for b in self._blocks} | {self._fallback}):
            local = naive + dt.timedelta(seconds=secs)
            if self.utcoffset(local) == dt.timedelta(seconds=secs):
                return local.replace(tzinfo=self)
        return (naive + self.utcoffset(naive)).replace(tzinfo=self)

    def __repr__(self) -> str:  # pragma: no cover
        return f"_VTimezone({self._name!r})"


def _vtimezone(tzid: str, blocks: list[tuple[str, list]]) -> dt.tzinfo | None:
    """The tzinfo of one VTIMEZONE from its STANDARD / DAYLIGHT blocks (``(kind, props)``), or None when none is usable."""
    out = []
    for kind, props in blocks:
        def g(n, props=props):
            return next((v for nn, _, v in props if nn == n), None)
        to, frm, start = _offset(g("TZOFFSETTO") or ""), _offset(g("TZOFFSETFROM") or ""), g("DTSTART")
        if to is None:
            continue
        try:
            s0 = dt.datetime.strptime(start.strip()[:15], "%Y%m%dT%H%M%S") if start else dt.datetime(1601, 1, 1)
            rule = parse_rrule(g("RRULE"), UTC) if g("RRULE") else None
            rdates = [dt.datetime.strptime(x.strip()[:15], "%Y%m%dT%H%M%S")
                      for n, _, v in props if n == "RDATE" for x in v.split(",") if len(x.strip()) >= 15]
        except (ValueError, TypeError):
            continue
        out.append((s0, to, to if frm is None else frm, rule, rdates, kind))
    if not out:
        return None
    if len({b[1] for b in out}) == 1:
        return dt.timezone(dt.timedelta(seconds=out[0][1]))
    return _VTimezone(tzid, out)


def parse_dt(value: str, params: dict, default, vtz=None):
    """-> ``datetime.date`` (all-day) or an aware ``datetime``."""
    v = value.strip()
    if params.get("VALUE") == "DATE" or len(v) == 8:
        return dt.datetime.strptime(v[:8], "%Y%m%d").date()
    naive = dt.datetime.strptime(v.rstrip("Z"), "%Y%m%dT%H%M%S")
    tz = UTC if v.endswith("Z") else resolve_tz(params.get("TZID"), default, vtz)
    return naive.replace(tzinfo=tz)


def parse_duration(v: str) -> dt.timedelta:
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", v.strip())
    if not m:
        return dt.timedelta(0)
    w, d, h, mi, s = (int(x or 0) for x in m.groups()[1:])
    td = dt.timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)
    return -td if m[1] == "-" else td


def _key(x):
    """Identity of an instance for EXDATE / RECURRENCE-ID matching."""
    return x if type(x) is dt.date else int(x.astimezone(UTC).timestamp())


# --------------------------------------------------------------------------- RRULE
def parse_rrule(v: str, default, vtz=None) -> dict:
    r: dict = {"INTERVAL": 1}
    for part in v.split(";"):
        if "=" not in part:
            continue
        k, val = part.split("=", 1)
        k = k.upper()
        if k == "FREQ":
            r[k] = val.upper()
        elif k == "INTERVAL":
            r[k] = max(1, int(val))              # 0 / negative would never advance
        elif k == "COUNT":
            r[k] = int(val)
        elif k == "UNTIL":
            r[k] = parse_dt(val, {}, default, vtz)
        elif k == "BYDAY":
            r[k] = [(int(m[1] or 0), DAYS.index(m[2])) for m in re.finditer(r"([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)", val.upper())]
        elif k in ("BYMONTHDAY", "BYMONTH", "BYSETPOS"):
            r[k] = [int(x) for x in val.split(",")]
        elif k == "WKST":
            r[k] = DAYS.index(val.upper())
    return r


def _month_days(y, m, rule, s0):
    """Candidate dates of one month for MONTHLY/YEARLY rules (RFC 5545 BYDAY/BYMONTHDAY/BYSETPOS)."""
    last = (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)).day
    if rule.get("BYMONTHDAY"):
        days = sorted({d if d > 0 else last + 1 + d for d in rule["BYMONTHDAY"] if 0 < abs(d) <= last})
        cands = [dt.date(y, m, d) for d in days if 1 <= d <= last]
        if rule.get("BYDAY"):
            wds = {wd for _, wd in rule["BYDAY"]}
            cands = [c for c in cands if c.weekday() in wds]
    elif rule.get("BYDAY"):
        cands = set()
        for n, wd in rule["BYDAY"]:
            same = [dt.date(y, m, d) for d in range(1, last + 1) if dt.date(y, m, d).weekday() == wd]
            if n == 0:
                cands.update(same)
            elif 0 < n <= len(same):
                cands.add(same[n - 1])
            elif n < 0 and -n <= len(same):
                cands.add(same[n])
        cands = sorted(cands)
    else:
        cands = [dt.date(y, m, s0.day)] if s0.day <= last else []
    if rule.get("BYSETPOS"):
        cands = [cands[p - 1 if p > 0 else p] for p in rule["BYSETPOS"] if 0 < abs(p) <= len(cands)]
        cands.sort()
    return cands


_RULE_CHECK_EVERY = 32             # rule periods (weeks, months, years) between two looks at the clock


def gen_naive(rule: dict, s0: dt.datetime, stop: dt.datetime, tz=None, deadline: float | None = None):
    """Yield naive wall-clock datetimes of the recurrence set, ascending, starting with DTSTART itself. ``deadline``
    (``time.monotonic()``) is checked every few rule periods, whether they produced an occurrence or not: a hostile rule
    that matches almost nothing costs iterations, not occurrences."""
    freq, step, t = rule.get("FREQ"), rule["INTERVAL"], s0.time()
    wkst = rule.get("WKST", 0)
    yield s0
    seen, n = {s0}, 1
    limit = rule.get("COUNT")
    for k in count(0):
        if deadline is not None and k % _RULE_CHECK_EVERY == 0 and time.monotonic() > deadline:
            return
        if freq == "DAILY":
            days = [s0.date() + dt.timedelta(days=k * step)]
            if rule.get("BYDAY"):
                days = [d for d in days if d.weekday() in {wd for _, wd in rule["BYDAY"]}]
        elif freq == "WEEKLY":
            ws = s0.date() - dt.timedelta(days=(s0.weekday() - wkst) % 7) + dt.timedelta(weeks=k * step)
            wds = sorted({wd for _, wd in rule.get("BYDAY", [])} or {s0.weekday()}, key=lambda w: (w - wkst) % 7)
            days = [ws + dt.timedelta(days=(wd - wkst) % 7) for wd in wds]
        elif freq == "MONTHLY":
            mi = s0.year * 12 + s0.month - 1 + k * step
            days = _month_days(mi // 12, mi % 12 + 1, rule, s0)
        elif freq == "YEARLY":
            y = s0.year + k * step
            days = [d for m in rule.get("BYMONTH", [s0.month]) for d in _month_days(y, m, rule, s0)]
        else:
            return
        for d in days:
            c = dt.datetime.combine(d, t)
            if c < s0 or c in seen:
                continue
            if c > stop or (limit and n >= limit):
                return
            until = rule.get("UNTIL")
            if until is not None:
                if type(until) is dt.date:
                    u = dt.datetime.combine(until, dt.time.max)
                elif tz is None:                       # all-day event with a datetime UNTIL
                    u = dt.datetime.combine(until.date(), dt.time.max)
                else:
                    u = until.astimezone(tz).replace(tzinfo=None)
                if c > u:
                    return
            seen.add(c)
            n += 1
            yield c
        if k > 50000:                      # safety net for impossible rules (e.g. 31st of February)
            return
        if days and dt.datetime.combine(days[-1], t) > stop:
            return


# --------------------------------------------------------------------------- calendar
# `search`, so no pattern starts with a repeated character class: ``[\w.-]*zoom\.us`` costs O(n^2) on a long run of word
# characters (30 KB of "x" took seconds) and adds nothing to a search.
ONLINE = [("teams", re.compile(r"teams\.(?:microsoft|live)\.com/(?:l/meetup-join|meet)", re.I)),
          ("meet", re.compile(r"meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}", re.I)),
          ("zoom", re.compile(r"zoom\.us/j/", re.I)), ("webex", re.compile(r"\.webex\.com/", re.I))]
_BUDGET_CHECK_EVERY = 512          # lines / events between two looks at the clock


def parse_calendar(text: str, default_tz=None, deadline: float | None = None) -> list[dict]:
    """Raw event dicts (masters and RECURRENCE-ID overrides). DESCRIPTION / LOCATION / URL are scanned for a meeting
    link and dropped; attendees are never looked at. A malformed event is skipped instead of failing the feed.
    ``deadline`` (``time.monotonic()``) turns a feed that takes too long into ``FeedError("too_slow")``."""
    default_tz = default_tz or local_zone()
    vtz, cur, comp, cal_tz, events = {}, None, [], None, []
    for n, line in enumerate(unfold(text)):
        if deadline is not None and n % _BUDGET_CHECK_EVERY == 0 and time.monotonic() > deadline:
            raise FeedError("too_slow")
        p = parse_line(line)
        if not p:
            continue
        name, params, value = p
        if name == "BEGIN":
            comp.append(value.upper())
            if value.upper() in ("VEVENT", "VTIMEZONE"):
                cur = {"props": [], "blocks": []}
            elif value.upper() in ("STANDARD", "DAYLIGHT") and cur is not None and "VTIMEZONE" in comp:
                cur["blocks"].append((value.upper(), []))
            continue
        if name == "END":
            kind = comp.pop() if comp else None
            if kind == "VEVENT" and cur is not None:
                events.append(cur["props"])
                cur = None
            elif kind == "VTIMEZONE" and cur is not None:
                tzid = next((v for n, _, v in cur["props"] if n == "TZID"), None)
                tz = _vtimezone(tzid, cur["blocks"]) if tzid else None
                if tz is not None:
                    vtz[tzid] = tz
                cur = None
            continue
        if name == "X-WR-TIMEZONE":
            cal_tz = resolve_tz(value, None)
        if cur is not None and comp and comp[-1] in ("STANDARD", "DAYLIGHT") and cur["blocks"]:
            cur["blocks"][-1][1].append((name, params, value))
        elif cur is not None and comp and comp[-1] in ("VEVENT", "VTIMEZONE"):   # skips VALARM etc.
            cur["props"].append((name, params, value))
        if len(events) >= 50000:
            break
    base = cal_tz or default_tz
    out = []
    for n, props in enumerate(events):
        if deadline is not None and n % _BUDGET_CHECK_EVERY == 0 and time.monotonic() > deadline:
            raise FeedError("too_slow")
        try:
            ev = _build_event(props, base, vtz)
        except Exception:  # noqa: BLE001 - one broken VEVENT must not cost the whole calendar
            continue
        if ev is not None:
            out.append(ev)
    return out


def _build_event(props, base, vtz):
    def g(n):
        return next(((pa, v) for nn, pa, v in props if nn == n), None)
    ds = g("DTSTART")
    if not ds:
        return None
    start = parse_dt(ds[1], ds[0], base, vtz)
    de, du = g("DTEND"), g("DURATION")
    if de:
        end = parse_dt(de[1], de[0], base, vtz)
    elif du:
        end = start + parse_duration(du[1])
    else:
        end = start + (dt.timedelta(days=1) if type(start) is dt.date else dt.timedelta(0))
    if type(start) is not type(end) and type(start) is dt.date:
        end = start + dt.timedelta(days=1)
    text_blob = " ".join(unescape(v[:SCAN_CHARS]) for n, _, v in props
                         if n in ("LOCATION", "URL", "DESCRIPTION", "X-MICROSOFT-SKYPETEAMSMEETINGURL"))
    ev = {"uid": (g("UID") or ({}, ""))[1], "summary": unescape((g("SUMMARY") or ({}, ""))[1]),
          "start": start, "end": end, "all_day": type(start) is dt.date,
          "status": (g("STATUS") or ({}, ""))[1].upper(),
          "busy": (g("X-MICROSOFT-CDO-BUSYSTATUS") or ({}, "BUSY"))[1].upper(),
          "transparent": (g("TRANSP") or ({}, ""))[1].upper() == "TRANSPARENT",
          "online": next((k for k, rx in ONLINE if rx.search(text_blob)), None),
          "rrule": parse_rrule(g("RRULE")[1], base, vtz) if g("RRULE") else None,
          "exdates": {_key(parse_dt(x, pa, base, vtz)) for nn, pa, v in props if nn == "EXDATE" for x in v.split(",") if x},
          "rid": None}
    rid = g("RECURRENCE-ID")
    if rid:
        ev["rid"] = _key(parse_dt(rid[1], rid[0], base, vtz))
    return ev


def occurrences(events: list[dict], win_start: dt.datetime, win_end: dt.datetime, deadline: float | None = None) -> list[dict]:
    """Expand to concrete occurrences overlapping ``[win_start, win_end)`` (aware datetimes), sorted by start.
    ``deadline`` (``time.monotonic()``) stops the expansion of pathological rules. A RECURRENCE-ID override replaces the
    instance of its series; one whose series is not in the feed (Outlook publishes a moved instance of a series that
    started before the published range, an invitation to one instance) or whose instance the series no longer produces
    in the window (moved in from outside it) is an event of its own."""
    overrides = {(e["uid"], e["rid"]): e for e in events if e["rid"] is not None}
    masters: dict[str, dict] = {}
    for e in events:
        if e["rid"] is None:
            masters.setdefault(e["uid"], e)
    used: set = set()
    res: list[dict] = []

    def emit(e, s, en):
        if e["status"] == "CANCELLED":
            return
        if type(s) is dt.date:        # all-day: floating local midnight (naive -> system local zone, DST-correct)
            s, en = (dt.datetime.combine(x, dt.time.min).astimezone() for x in (s, en))
        if s < win_end and (en > win_start or s == en and s >= win_start):
            res.append({"uid": e["uid"], "summary": e["summary"], "start": s, "end": en, "all_day": e["all_day"],
                        "online": e["online"], "busy": e["busy"], "transparent": e["transparent"]})

    for e in events:
        if deadline is not None and time.monotonic() > deadline:
            break
        if e["rid"] is not None or e["status"] == "CANCELLED":
            continue
        try:
            _expand_one(e, overrides, win_end, emit, deadline, used)
        except Exception:  # noqa: BLE001 - e.g. a date beyond year 9999 in a hostile rule
            continue
    else:
        for key, ov in overrides.items():
            master = masters.get(key[0])
            if key in used or (master is not None and (key[1] in master["exdates"] or master["status"] == "CANCELLED")):
                continue
            try:
                emit({**ov, "online": ov["online"] or (master or {}).get("online")}, ov["start"], ov["end"])
            except Exception:  # noqa: BLE001 - one odd override must not cost the calendar
                continue
    res.sort(key=lambda o: o["start"])
    return res


def _expand_one(e, overrides, win_end, emit, deadline, used=None):
    used = set() if used is None else used
    s, en = e["start"], e["end"]
    if not e["rrule"]:
        ov = overrides.get((e["uid"], _key(s)))
        if ov is not None:            # a single event whose one instance was changed: the change wins
            used.add((e["uid"], _key(s)))
            emit({**ov, "online": ov["online"] or e["online"]}, ov["start"], ov["end"])
        else:
            emit(e, s, en)
        return
    dur = en - s
    aware = type(s) is not dt.date
    tz = s.tzinfo if aware else None
    s0 = s.replace(tzinfo=None) if aware else dt.datetime.combine(s, dt.time.min)
    stop = (win_end.astimezone(tz) if aware else win_end).replace(tzinfo=None)
    for c in gen_naive(e["rrule"], s0, stop, tz, deadline):
        cs = c.replace(tzinfo=tz) if aware else c.date()       # wall-clock arithmetic: DST-safe
        k = _key(cs)
        if k in e["exdates"]:
            continue
        ov = overrides.get((e["uid"], k))
        if ov is not None:
            used.add((e["uid"], k))
            emit({**ov, "online": ov["online"] or e["online"]}, ov["start"], ov["end"])   # override inherits the link
        else:
            emit(e, cs, cs + dur)


# --------------------------------------------------------------------------- sources and safe fetching


class FeedError(Exception):
    """A feed problem reduced to a short code (never a URL, host path or server text)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class FetchResult(NamedTuple):
    status: int                    # 200 or 304
    text: str | None
    validators: dict


def source_kind(source: str) -> str:
    return "file" if isinstance(source, str) and source.startswith(("/", "~")) else "https"


def source_label(source: str) -> str:
    """Safe-to-show description: host only for URLs (the path is the secret), 'local file' for paths."""
    if source_kind(source) == "file":
        return "local file"
    try:
        return (urlsplit(source).hostname or "?")
    except ValueError:
        return "?"


def _source_id(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8", "replace")).hexdigest()[:24]


def _cache_key(source: str) -> str:
    return f"ics:feed:{_source_id(source)}"


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_public(ip: ipaddress._BaseAddress) -> bool:
    """True only for globally routable unicast addresses. ``is_global`` already excludes loopback, link-local
    (169.254/16, fe80::/10), RFC 1918, shared address space 100.64/10, ULA fc00::/7 and reserved ranges; the
    embedded IPv4 of mapped / 6to4 / Teredo addresses is checked too."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public(ip.ipv4_mapped)
        if ip in _NAT64:  # 64:ff9b::/96 carries an IPv4 address that a NAT64 gateway would dial
            return _is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip.sixtofour is not None and not _is_public(ip.sixtofour):
            return False
        if ip.teredo is not None and not all(_is_public(a) for a in ip.teredo):
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_unspecified


def validate_url(url: str) -> tuple[str, int, str]:
    """(host, port, request target) of an acceptable feed URL; raises :class:`FeedError`."""
    if not isinstance(url, str) or not url or len(url) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise FeedError("bad_url")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise FeedError("bad_url") from None
    if parts.scheme.lower() != "https":
        raise FeedError("not_https")
    if "@" in parts.netloc or parts.username or parts.password:
        raise FeedError("credentials_in_url")
    host = (parts.hostname or "").lower()
    if not host or not host.isascii():
        raise FeedError("bad_host")
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return host, port or 443, target


def resolve_public(host: str, port: int, getaddrinfo: Callable | None = None) -> list[str]:
    """Addresses of ``host`` after checking that EVERY one is public (a name with one private record is an attack
    pattern, not a flaky host). The caller connects to one of these literals, so DNS cannot change between the check
    and the connection (rebinding)."""
    try:
        infos = (getaddrinfo or socket.getaddrinfo)(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise FeedError("dns") from None
    addrs: list[str] = []
    for info in infos:
        raw = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            raise FeedError("dns") from None
        if not _is_public(ip):
            raise FeedError("blocked_address")
        if raw not in addrs:
            addrs.append(raw)
    if not addrs:
        raise FeedError("dns")
    return addrs


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to an already validated IP literal while verifying the certificate (and sending SNI) for the host name.
    ``live`` is the socket in use (the TCP one during the handshake, then the TLS one): the response keeps reading from it
    after the connection object has handed it over, so it is what the deadline shuts down."""

    def __init__(self, host: str, port: int, ip: str, timeout: float, context: ssl.SSLContext):
        super().__init__(host, port, timeout=timeout, context=context)
        self._pinned_ip = ip
        self.live: socket.socket | None = None
        self.expired = False

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.live = sock
        try:
            if self.expired:
                raise socket.timeout("deadline")
            self.sock = self.live = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise

    def expire(self) -> None:
        """The overall deadline passed: wake up whatever read is blocked (a server that drips its answer one byte at a time
        never trips the timeout of a single socket operation)."""
        self.expired = True
        sock = self.live
        if sock is not None:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)   # the plain socket call: the TLS object stays for the reader
            except OSError:
                pass


def http_get(ip: str, host: str, port: int, target: str, headers: dict, *, timeout: float = FETCH_TIMEOUT_S,
             max_bytes: int = MAX_BYTES, context: ssl.SSLContext | None = None) -> tuple[int, dict, bytes]:
    """One GET, no redirects, no proxy, identity encoding. ``(status, lowercase headers, body)``; the whole exchange
    (connecting, the headers and the body, not only each socket operation) must finish within ``timeout``: a watchdog shuts
    the socket down at the deadline. The body must fit in ``max_bytes`` and arrive whole."""
    deadline = time.monotonic() + timeout
    conn = _PinnedHTTPSConnection(host, port, ip, timeout, context or ssl.create_default_context())
    watchdog = threading.Timer(timeout, conn.expire)
    watchdog.daemon = True
    watchdog.start()
    resp = None

    def late() -> bool:
        return conn.expired or time.monotonic() >= deadline

    try:
        try:
            conn.request("GET", target, headers={**headers, "Accept-Encoding": "identity", "Connection": "close"})
            resp = conn.getresponse()
        except (socket.timeout, TimeoutError):
            raise FeedError("timeout") from None
        except ssl.SSLError:
            raise FeedError("timeout" if late() else "tls") from None
        except (OSError, http.client.HTTPException):
            raise FeedError("timeout" if late() else "connect") from None
        status = resp.status
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        if status != 200:
            return status, hdrs, b""
        try:
            declared = int(hdrs.get("content-length", "0") or 0)
        except ValueError:
            declared = 0
        if declared > max_bytes:
            raise FeedError("too_large")
        chunks, size = [], 0
        try:
            while True:
                if late():
                    raise FeedError("timeout")
                chunk = resp.read1(65536)    # whatever has arrived: a slow body is checked against the deadline as it comes
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise FeedError("too_large")
                chunks.append(chunk)
        except (socket.timeout, TimeoutError):
            raise FeedError("timeout") from None
        except (OSError, http.client.HTTPException):
            raise FeedError("timeout" if late() else "connect") from None
        if late():
            raise FeedError("timeout")      # the watchdog cut the body short: never a truncated calendar
        if declared and size < declared:
            raise FeedError("connect")
        return status, hdrs, b"".join(chunks)
    finally:
        watchdog.cancel()
        # with "Connection: close" the connection object hands its socket to the response, so the response must be
        # closed explicitly on every path (including timeouts and oversized bodies) or the descriptor leaks
        if resp is not None:
            resp.close()
        conn.close()


def _decode(body: bytes) -> str:
    text = body.decode("utf-8-sig", errors="replace")
    if not text.lstrip()[:15].upper() == "BEGIN:VCALENDAR":
        raise FeedError("not_ics")
    return text


def fetch_https(url: str, validators: dict, *, getaddrinfo: Callable | None = None, get: Callable | None = None) -> FetchResult:
    # collaborators are looked up at call time so tests (and callers) can substitute them on the module
    getaddrinfo, get = getaddrinfo or socket.getaddrinfo, get or http_get
    host, port, target = validate_url(url)
    last: FeedError | None = None
    headers = {"User-Agent": "kiply-calendar/1", "Accept": "text/calendar, text/plain;q=0.5, */*;q=0.1"}
    if validators.get("etag"):
        headers["If-None-Match"] = validators["etag"]
    if validators.get("last_modified"):
        headers["If-Modified-Since"] = validators["last_modified"]
    for ip in resolve_public(host, port, getaddrinfo):
        try:
            status, hdrs, body = get(ip, host, port, target, headers)
        except FeedError as exc:
            last = exc
            if exc.code in ("tls", "too_large", "timeout"):
                raise
            continue
        if status == 304:
            return FetchResult(304, None, validators)
        if status == 200:
            return FetchResult(200, _decode(body), {"etag": hdrs.get("etag"), "last_modified": hdrs.get("last-modified")})
        if 300 <= status < 400:
            raise FeedError("redirect_refused")
        raise FeedError(f"http_{status}")
    raise last or FeedError("connect")


def fetch_file(path: str, validators: dict) -> FetchResult:
    """A local ``.ics`` strictly under ``$HOME`` (after symlink resolution), regular file, size-capped."""
    home = os.path.realpath(os.path.expanduser("~"))
    real = os.path.realpath(os.path.expanduser(path))
    if not (real.startswith(home.rstrip(os.sep) + os.sep) and real.lower().endswith(".ics")):
        raise FeedError("bad_path")
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        raise FeedError("unreadable") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FeedError("bad_path")
        if st.st_size > MAX_BYTES:
            raise FeedError("too_large")
        stamp = f"{st.st_mtime_ns}:{st.st_size}"
        if validators.get("local") == stamp:
            return FetchResult(304, None, validators)
        chunks, left = [], MAX_BYTES + 1
        while left > 0:
            chunk = os.read(fd, min(left, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        body = b"".join(chunks)
        if len(body) > MAX_BYTES:
            raise FeedError("too_large")
    except OSError:
        raise FeedError("unreadable") from None
    finally:
        os.close(fd)
    return FetchResult(200, _decode(body), {"local": stamp})


def fetch_source(source: str, validators: dict) -> FetchResult:
    return fetch_file(source, validators) if source_kind(source) == "file" else fetch_https(source, validators)


# --------------------------------------------------------------------------- refresh and store


def sources(cfg: dict) -> list[str]:
    return [s.strip() for s in (config.get(cfg, "meetings.calendar_ics", []) or []) if isinstance(s, str) and s.strip()]


def _clean_title(text: str) -> str:
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return re.sub(r"\s+", " ", text).strip()[:TITLE_MAX]


def _flatten(occ: list[dict], now: float, globs: list | None = None) -> list[list]:
    """The rows that are stored. A title matching ``tracking.redact_title_globs`` is stored as ``Private``: redaction
    happens before anything is written, not only when the rows are read."""
    rows = []
    for o in occ:
        try:
            rows.append([o["uid"][:200], _redacted(_clean_title(o["summary"]), globs or []), o["start"].timestamp(),
                         o["end"].timestamp(), bool(o["all_day"]), o["online"], o["busy"], bool(o["transparent"])])
        except (OverflowError, OSError, ValueError):
            continue
    if len(rows) > MAX_OCCURRENCES:
        rows.sort(key=lambda r: abs(r[2] - now))
        rows = rows[:MAX_OCCURRENCES]
    rows.sort(key=lambda r: r[2])
    return rows


def _load_record(conn, source: str) -> dict | None:
    row = conn.execute("SELECT value FROM cache WHERE key = ?", (_cache_key(source),)).fetchone()
    if row is None:
        return None
    try:
        rec = json.loads(row[0])
        return rec if isinstance(rec, dict) and rec.get("v") == 1 and isinstance(rec.get("occ"), list) else None
    except ValueError:
        return None


def _save_record(conn, source: str, rec: dict, now: float) -> None:
    conn.execute("INSERT OR REPLACE INTO cache(key, value, fetched_at) VALUES (?,?,?)",
                 (_cache_key(source), json.dumps(rec, separators=(",", ":")), now))


def refresh_calendars(cfg: dict, conn, *, now: float | None = None, force: bool = False,
                      fetch: Callable[[str, dict], FetchResult] | None = None) -> list[dict]:
    """Refresh every configured feed that is due (hourly; a failing feed every 10 minutes; ``force`` ignores both).
    Conditional GET (ETag / Last-Modified, or mtime for files); on any failure the previous events are kept.

    Returns one dict per feed for diagnostics: ``{"index", "kind", "host", "state", "events", "error"}`` with
    ``state`` in ``updated|not_modified|fresh|error``. The URL / path is never part of the result or of any log line.
    Safe to call from a worker thread with that thread's own connection. Never raises."""
    now = time.time() if now is None else now
    fetch = fetch or fetch_source
    globs = _glob_list(cfg)
    fingerprint = _glob_fingerprint(globs)
    results = []
    for index, source in enumerate(sources(cfg)):
        info = {"index": index, "kind": source_kind(source), "host": source_label(source), "state": "error",
                "events": 0, "error": None}
        results.append(info)
        try:
            rec = _load_record(conn, source)
            globs_changed = False
            if rec is not None and rec.get("globs") != fingerprint:
                # the redaction globs are not the ones the stored titles were written under. A title that matches a glob
                # is redacted in place NOW (whatever happens to the fetch); titles stored as ``Private`` under a glob that
                # is gone can only come back from the feed, so then the validators are dropped (a 304 would keep the
                # redacted copy) and the refresh is due immediately. A record from before the fingerprint existed was
                # never redacted, so it needs no refetch.
                globs_changed = rec.get("globs") is not None
                _redact_record(rec, globs)
                rec["globs"] = fingerprint
                if globs_changed:
                    rec["validators"] = {}
                _save_record(conn, source, rec, now)
            if rec is not None:
                info["events"] = len(rec["occ"])
                wait = ERROR_RETRY_S if rec.get("error") else REFRESH_S
                if rec.get("error") == "too_slow":
                    wait = REFRESH_S          # a feed that exhausted its budget will not do better ten minutes later
                if not force and not globs_changed and now - rec.get("checked", 0) < wait:
                    info["state"] = "fresh"
                    info["error"] = rec.get("error")
                    continue
            validators = dict(rec.get("validators") or {}) if rec else {}
            try:
                res = fetch(source, validators)
                if res.status == 304 and rec is not None:
                    rec.update(checked=now, error=None)
                    _save_record(conn, source, rec, now)
                    info.update(state="not_modified", error=None)
                    continue
                if res.text is None:
                    raise FeedError("empty")
                rec = _parse_to_record(res, now, globs)
                _save_record(conn, source, rec, now)
                info.update(state="updated", events=len(rec["occ"]), error=None)
            except FeedError as exc:
                _record_failure(conn, source, rec, now, exc.code)
                info["error"] = exc.code
            except Exception as exc:  # noqa: BLE001 - parser surprises must not escape; class name only, never text
                code = f"parse_{type(exc).__name__}"
                _record_failure(conn, source, rec, now, code)
                info["error"] = code
        except Exception as exc:  # noqa: BLE001 - e.g. the database is locked
            info["error"] = f"store_{type(exc).__name__}"
            log.warning("calendar refresh failed (feed %d): %s", index, info["error"])
    return results


def _parse_to_record(res: FetchResult, now: float, globs: list | None = None) -> dict:
    """The record to store for a fetched feed. One budget covers parsing AND expanding: a feed that exhausts it raises
    ``FeedError("too_slow")`` (the previous events stay, the error shows) instead of being stored as a successful refresh
    with whatever little was processed, which would replace the real events with an empty list."""
    zone = local_zone()
    win_start = dt.datetime.fromtimestamp(now - PAST_DAYS * 86400, tz=zone)
    win_end = dt.datetime.fromtimestamp(now + FUTURE_DAYS * 86400, tz=zone)
    deadline = time.monotonic() + PARSE_BUDGET_S
    events = parse_calendar(res.text or "", zone, deadline)
    occ = occurrences(events, win_start, win_end, deadline)
    if time.monotonic() > deadline:          # occurrences() stops quietly when the budget is gone
        raise FeedError("too_slow")
    return {"v": 1, "validators": res.validators, "checked": now, "fetched": now, "error": None,
            "globs": _glob_fingerprint(globs or []), "occ": _flatten(occ, now, globs)}


def _glob_list(cfg: dict) -> list[str]:
    raw = config.get(cfg, "tracking.redact_title_globs", []) or []
    return [g for g in raw if isinstance(g, str) and g]


def _glob_fingerprint(globs: list[str]) -> str:
    """Identity of the glob LIST (order and case do not matter) stored in the feed record, so a change is noticed."""
    text = "\n".join(sorted({g.lower() for g in globs}))
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _redact_record(rec: dict, globs: list[str]) -> None:
    """Replace, in place, every stored title that matches one of ``globs`` by ``Private``."""
    if not globs:
        return
    for row in rec["occ"]:
        if isinstance(row, list) and len(row) > 1 and isinstance(row[1], str):
            row[1] = _redacted(row[1], globs)


def _record_failure(conn, source: str, rec: dict | None, now: float, code: str) -> None:
    rec = dict(rec) if rec else {"v": 1, "validators": {}, "fetched": 0, "occ": []}
    rec.update(checked=now, error=code)
    _save_record(conn, source, rec, now)


# --------------------------------------------------------------------------- reading events


def _redacted(title: str, globs: list) -> str:
    low = title.lower()
    if any(isinstance(g, str) and g and fnmatchcase(low, g.lower()) for g in globs):
        return "Private"
    return title


def calendar_events(cfg: dict, day_from: str, day_to: str, conn, *, include_all_day: bool = False) -> list[dict]:
    """Events overlapping the local days ``[day_from, day_to]`` from the stored feeds, sorted by start:
    ``{"uid", "title", "start", "end", "seconds", "all_day", "online", "busy", "transparent", "source"}``
    (``source`` = index into ``meetings.calendar_ics``). Pure database read: no network, no parsing. Titles matching
    ``tracking.redact_title_globs`` read ``Private``. Empty on any problem."""
    try:
        lo, hi = timeutil.day_bounds(day_from)[0], timeutil.day_bounds(day_to)[1]
        globs = _glob_list(cfg)
        out: list[dict] = []
        seen: set[tuple] = set()
        for index, source in enumerate(sources(cfg)):
            rec = _load_record(conn, source)
            if rec is None:
                continue
            for uid, title, start, end, all_day, online, busy, transp in rec["occ"]:
                if not (start < hi and (end > lo or (start == end and start >= lo))):
                    continue
                if all_day and not include_all_day:
                    continue
                ident = (uid, start, end)
                if ident in seen:
                    continue
                seen.add(ident)
                out.append({"uid": uid, "title": _redacted(title, globs), "start": start, "end": end,
                            "seconds": max(0.0, end - start), "all_day": all_day, "online": online,
                            "busy": busy, "transparent": transp, "source": index})
        out.sort(key=lambda e: (e["start"], e["uid"]))
        return out
    except Exception as exc:  # noqa: BLE001 - never raise into the server
        log.warning("calendar read failed: %s", type(exc).__name__)
        return []


def calendar_status(cfg: dict, conn) -> list[dict]:
    """Per feed ``{"index", "kind", "host", "events", "checked", "error"}`` from the store (for the setup card)."""
    out = []
    for index, source in enumerate(sources(cfg)):
        try:
            rec = _load_record(conn, source)
        except Exception:  # noqa: BLE001
            rec = None
        out.append({"index": index, "kind": source_kind(source), "host": source_label(source),
                    "events": len(rec["occ"]) if rec else 0, "checked": rec.get("checked") if rec else None,
                    "error": rec.get("error") if rec else None})
    return out


# --------------------------------------------------------------------------- titles and block suggestions

_DATE_TOKEN = re.compile(r"\b\d{1,4}[-/.]\d{1,2}(?:[-/.]\d{1,4})?\b")


def title_signature(title: str | None) -> str:
    """Normalised meeting title for "same meeting as before": lower case, dates and digits dropped, spaces collapsed,
    so ``Weekly sync 2026-12-03`` and ``weekly sync (12)`` meet."""
    text = _DATE_TOKEN.sub(" ", (title or "").lower())
    text = re.sub(r"\d+", " ", text)
    text = re.sub(r"[^\w\s]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _merge(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[list[float]] = []
    for s, e in sorted(intervals):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(a, b) for a, b in merged]


def _uncovered(start: float, end: float, covered: list[tuple[float, float]]) -> list[tuple[float, float]]:
    gaps, cur = [], start
    for s, e in covered:
        if e <= cur:
            continue
        if s >= end:
            break
        if s > cur:
            gaps.append((cur, min(s, end)))
        cur = max(cur, e)
        if cur >= end:
            break
    if cur < end:
        gaps.append((cur, end))
    return gaps


def _default_timeline(conn, cfg, day_from, day_to):
    # looked up at call time: a missing resolver must only disable block suggestions (ImportError is contained by the caller)
    resolver = importlib.import_module(f"{__package__}.resolver")
    return resolver.timeline_slices_range(conn, cfg, day_from, day_to)


def _manual_block_intervals(conn, lo: float, hi: float) -> list[tuple[float, float]]:
    """Time ranges of the user's own blocks (``meetings`` rows with ``app='manual'`` or manual evidence, as the resolver
    reads them) overlapping ``[lo, hi)``. Whether such a block counts over locked time is the resolver's business; that
    it exists is enough to stop suggesting the same event again (and to stop a second, duplicate block)."""
    out: list[tuple[float, float]] = []
    try:
        rows = conn.execute("SELECT start_ts, end_ts, app, evidence FROM meetings WHERE start_ts < ? AND end_ts > ?",
                            (hi, lo)).fetchall()
    except Exception as exc:  # noqa: BLE001 - suggestions work without the table, they just cannot see the blocks
        log.warning("manual blocks lookup failed: %s", type(exc).__name__)
        return out
    for start, end, app, evidence in rows:
        try:
            manual = app == "manual" or "manual" in (json.loads(evidence or "[]") or [])
        except (ValueError, TypeError):
            manual = app == "manual"
        if manual and end > start:
            out.append((float(start), float(end)))
    return out


def calendar_block_suggestions(conn, cfg: dict, day_from: str, day_to: str, *, now: float | None = None,
                               timeline: Callable | None = None, candidates_for: Callable[[str], list] | None = None) -> list[dict]:
    """Calendar events that overlap time the tracker saw as idle, locked or not at all ("add as block?").

    An event qualifies when at least 5 minutes and half of its (past) length is NOT covered by an ``active`` slice of
    the resolved timeline or by one of the user's manual blocks; meetings already detected are active slices and blocks
    already added are covered by their own row, so neither comes back (a block over locked time is not an active slice:
    the resolver does not count it there, but the event must not be offered, or added again, for that reason).
    The proposed block spans the first to the last uncovered stretch. All-day, free/transparent, cancelled and
    absurdly long events are skipped, and so is the part of an event that has not happened yet.

    ``timeline(conn, cfg, day_from, day_to)`` defaults to ``resolver.timeline_slices_range``; without it nothing is
    suggested (covered time cannot be known). ``candidates_for(title)`` may add work-package candidates (previously
    assigned meetings with the same title). Never raises."""
    try:
        now = time.time() if now is None else now
        events = [e for e in calendar_events(cfg, day_from, day_to, conn)
                  if not e["transparent"] and e["busy"] != "FREE" and 0 < e["end"] - e["start"] <= MAX_EVENT_S and e["start"] < now]
        if not events:
            return []
        slices = (timeline or _default_timeline)(conn, cfg, day_from, day_to)
        lo, hi = timeutil.day_bounds(day_from)[0], timeutil.day_bounds(day_to)[1]
        covered = _merge([(float(s["start"]), float(s["end"])) for s in slices if s.get("kind") == "active"]
                         + _manual_block_intervals(conn, lo, hi))
        out: list[dict] = []
        for e in events:
            end = min(e["end"], now)
            length = end - e["start"]
            gaps = _uncovered(e["start"], end, covered)
            unseen = sum(b - a for a, b in gaps)
            if length <= 0 or unseen < MIN_BLOCK_UNCOVERED_S or unseen < MIN_BLOCK_SHARE * length:
                continue
            title = e["title"] or "Meeting"
            item = {"kind": "block", "ctx_key": f"calendar|{e['uid']}|{int(e['start'])}", "label": f"{title} (calendar)",
                    "clause": None, "seconds": unseen, "strong": False,
                    "start": gaps[0][0], "end": gaps[-1][1], "title": title, "online": e["online"], "candidates": []}
            if candidates_for is not None:
                try:
                    item["candidates"] = list(candidates_for(title))[:5]
                except Exception as exc:  # noqa: BLE001
                    log.warning("candidate lookup failed: %s", type(exc).__name__)
            out.append(item)
        return out
    except Exception as exc:  # noqa: BLE001 - never raise into the server
        log.warning("calendar block suggestions failed: %s", type(exc).__name__)
        return []
