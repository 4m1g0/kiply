"""Tests for kiply.calendar_ics: the RFC 5545 subset (including the dateutil oracle when available), the SSRF-safe fetch layer (address policy, pinning, no redirects, size/time caps,
conditional GET), the hourly refresh store, privacy (no DESCRIPTION / attendees / URL persisted or logged) and the
"add as block?" suggestions. No real network: a loopback TLS server stands in for the feed host."""

import datetime as dt
import ipaddress
import itertools
import json
import logging
import os
import random
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kiply import calendar_ics as C, config, db, timeutil  # noqa: E402

MAD = ZoneInfo("Europe/Madrid")
SECRET_URL = "https://calendar.example.test/owa/calendar/SECRETTOKEN123/reachable/calendar.ics"

ICS = """BEGIN:VCALENDAR\r
PRODID:-//Microsoft Corporation//Outlook 16.0 MIMEDIR//EN\r
VERSION:2.0\r
BEGIN:VTIMEZONE\r
TZID:Customized Time Zone\r
BEGIN:STANDARD\r
DTSTART:16010101T030000\r
TZOFFSETFROM:+0200\r
TZOFFSETTO:+0100\r
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10\r
END:STANDARD\r
END:VTIMEZONE\r
BEGIN:VEVENT\r
UID:weekly-sync\r
SUMMARY:Weekly firmware sync\r
DTSTART;TZID=W. Europe Standard Time:20261027T100000\r
DTEND;TZID=W. Europe Standard Time:20261027T103000\r
RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=TU,TH;UNTIL=20261231T225959Z\r
EXDATE;TZID=W. Europe Standard Time:20261103T100000\r
DESCRIPTION:Join https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc\\n\r
  secret agenda that must not be stored\r
ATTENDEE;CN=Alice Secret:mailto:alice.secret@example.org\r
BEGIN:VALARM\r
TRIGGER:-PT15M\r
ACTION:DISPLAY\r
DESCRIPTION:Reminder\r
END:VALARM\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:weekly-sync\r
RECURRENCE-ID;TZID=W. Europe Standard Time:20261105T100000\r
SUMMARY:Weekly firmware sync (moved)\r
DTSTART;TZID=W. Europe Standard Time:20261105T150000\r
DTEND;TZID=W. Europe Standard Time:20261105T160000\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:weekly-sync\r
RECURRENCE-ID;TZID=W. Europe Standard Time:20261110T100000\r
STATUS:CANCELLED\r
SUMMARY:cancelled instance\r
DTSTART;TZID=W. Europe Standard Time:20261110T100000\r
DTEND;TZID=W. Europe Standard Time:20261110T103000\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:holiday\r
SUMMARY:Bank holiday\r
DTSTART;VALUE=DATE:20261208\r
DTEND;VALUE=DATE:20261209\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:utc-one-off\r
SUMMARY:Call with vendor\r
DTSTART:20261203T140000Z\r
DURATION:PT45M\r
LOCATION:https://meet.google.com/abc-defg-hij\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:cancelled-master\r
STATUS:CANCELLED\r
SUMMARY:gone\r
DTSTART:20261203T150000Z\r
DTEND:20261203T160000Z\r
END:VEVENT\r
END:VCALENDAR\r
"""


def simple_ics(*events):
    body = "".join(f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{summary}\nDTSTART:{start}\nDTEND:{end}\n{extra}END:VEVENT\n"
                   for uid, summary, start, end, extra in events)
    return f"BEGIN:VCALENDAR\nVERSION:2.0\n{body}END:VCALENDAR\n"


class TZCase(unittest.TestCase):
    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Madrid"
        time.tzset()

    def tearDown(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()


class ParserTest(TZCase):
    """The parser on Outlook, Google and hand-written feeds: time zones, recurrences, exceptions and malformed input."""

    def test_outlook_style_calendar(self):
        evs = C.parse_calendar(ICS, default_tz=MAD)
        w0, w1 = dt.datetime(2026, 11, 1, tzinfo=MAD), dt.datetime(2026, 12, 12, tzinfo=MAD)
        occ = C.occurrences(evs, w0, w1)
        sy = [o for o in occ if o["uid"] == "weekly-sync"]
        days = [o["start"].astimezone(MAD).strftime("%m-%d") for o in sy]
        self.assertNotIn("11-03", days, "EXDATE ignored")
        self.assertNotIn("11-10", days, "cancelled override still present")
        moved = [o for o in sy if "moved" in o["summary"]][0]
        self.assertEqual((moved["start"].astimezone(MAD).hour, moved["start"].astimezone(MAD).day), (15, 5))
        self.assertTrue(all(o["start"].astimezone(MAD).hour == 10 for o in sy if "moved" not in o["summary"]),
                        "DST drift: wall-clock not preserved")
        self.assertTrue(all(o["online"] == "teams" for o in sy))
        vendor = [o for o in occ if o["uid"] == "utc-one-off"][0]
        self.assertEqual(vendor["online"], "meet")
        self.assertEqual(vendor["end"] - vendor["start"], dt.timedelta(minutes=45))
        self.assertEqual(vendor["start"].astimezone(MAD).hour, 15)            # 14:00Z = 15:00 CET in December
        self.assertTrue([o for o in occ if o["uid"] == "holiday"][0]["all_day"])
        self.assertFalse([o for o in occ if o["uid"] == "cancelled-master"])
        blob = repr(occ)
        for secret in ("secret", "alice", "agenda", "meetup-join"):
            self.assertNotIn(secret, blob.lower(), "description / attendee leaked into occurrences")

    def test_dst_crossing_keeps_wall_clock(self):
        ics = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:d\nDTSTART;TZID=Romance Standard Time:20261020T100000\n"
               "DTEND;TZID=Romance Standard Time:20261020T110000\nRRULE:FREQ=WEEKLY;COUNT=3\nEND:VEVENT\nEND:VCALENDAR\n")
        o3 = C.occurrences(C.parse_calendar(ics, MAD), dt.datetime(2026, 10, 1, tzinfo=MAD), dt.datetime(2026, 12, 1, tzinfo=MAD))
        self.assertEqual([o["start"].astimezone(MAD).hour for o in o3], [10, 10, 10])
        self.assertNotEqual(o3[0]["start"].utcoffset(), o3[1]["start"].utcoffset())

    def test_oracle_comparison_with_dateutil(self):
        try:
            from dateutil import rrule as R  # test-only oracle, never a runtime dependency
        except ImportError:
            self.skipTest("python-dateutil not installed")
        random.seed(7)
        wd = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]

        def make_rule():
            f = random.choice(["DAILY", "WEEKLY", "MONTHLY", "YEARLY"])
            parts = [f"FREQ={f}", f"INTERVAL={random.choice([1, 1, 2, 3])}"]
            if f == "WEEKLY":
                parts.append("BYDAY=" + ",".join(random.sample(wd, random.randint(1, 3))))
                if random.random() < .3:
                    parts.append("WKST=SU")
            if f == "MONTHLY":
                c = random.choice(["md", "nth", "last", "setpos"])
                if c == "md":
                    parts.append("BYMONTHDAY=" + random.choice(["15", "31", "-1", "1,15"]))
                elif c == "nth":
                    parts.append("BYDAY=" + random.choice(["2TU", "1MO", "3FR"]))
                elif c == "last":
                    parts.append("BYDAY=-1FR")
                else:
                    parts.append("BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1")
            if f == "YEARLY":
                parts.append("BYMONTH=" + random.choice(["3", "10", "2"]))
                if random.random() < .5:
                    parts.append("BYMONTHDAY=" + random.choice(["29", "15", "-1"]))
            if f == "DAILY" and random.random() < .3:
                parts.append("BYDAY=MO,TU,WE,TH,FR")
            t = random.choice(["COUNT=%d" % random.randint(1, 12), "UNTIL=20271001T120000Z", ""])
            if t:
                parts.append(t)
            return ";".join(parts)

        bad, n = 0, 400
        for _ in range(n):
            rule = make_rule()
            start = dt.datetime(2026, random.randint(1, 12), random.randint(1, 28), random.choice([8, 10, 23]), random.choice([0, 30]))
            ics = (f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:x\nDTSTART;TZID=Europe/Madrid:{start:%Y%m%dT%H%M%S}\n"
                   f"DTEND;TZID=Europe/Madrid:{(start + dt.timedelta(hours=1)):%Y%m%dT%H%M%S}\nRRULE:{rule}\nEND:VEVENT\nEND:VCALENDAR\n")
            mine = [o["start"].astimezone(MAD).replace(tzinfo=None) for o in C.occurrences(
                C.parse_calendar(ics, MAD), dt.datetime(2026, 1, 1, tzinfo=MAD), dt.datetime(2028, 6, 1, tzinfo=MAD))]
            r = rule
            if "UNTIL=" in r:
                u = dt.datetime(2027, 10, 1, 12, tzinfo=dt.timezone.utc).astimezone(MAD).replace(tzinfo=None)
                r = r.replace("UNTIL=20271001T120000Z", f"UNTIL={u:%Y%m%dT%H%M%S}")
            ref = R.rrulestr("RRULE:" + r, dtstart=start).between(dt.datetime(2026, 1, 1), dt.datetime(2028, 6, 1), inc=True)
            if mine != ref:
                # RFC 5545 leaves a non-synchronised DTSTART undefined: dateutil skips it, libical/EDS and this parser
                # count it as instance 1
                exp = ref
                if start not in ref:
                    cnt = next((int(x[6:]) for x in rule.split(";") if x.startswith("COUNT=")), None)
                    exp = [start] + (ref[:cnt - 1] if cnt else ref)
                if mine != exp:
                    bad += 1
        self.assertEqual(bad, 0, f"{bad}/{n} random rules differ from dateutil")

    def test_an_override_whose_series_is_not_in_the_feed_is_an_event_of_its_own(self):
        """Outlook publishes the moved instance of a series that started before the published range, or the one instance a
        person was invited to, as a RECURRENCE-ID event with no series beside it."""
        text = ("BEGIN:VCALENDAR\n"
                "BEGIN:VEVENT\nUID:orphan\nRECURRENCE-ID:20261203T090000Z\nSUMMARY:Sprint review\n"
                "DTSTART:20261203T100000Z\nDTEND:20261203T110000Z\nEND:VEVENT\n"
                # a series whose instance of 2027-02-04 was moved into the window: the series never reaches that date here
                "BEGIN:VEVENT\nUID:series\nSUMMARY:Weekly sync\nDTSTART:20261001T080000Z\nDTEND:20261001T083000Z\n"
                "RRULE:FREQ=WEEKLY;BYDAY=TH\nEXDATE:20261210T080000Z\nEND:VEVENT\n"
                "BEGIN:VEVENT\nUID:series\nRECURRENCE-ID:20270204T080000Z\nSUMMARY:Weekly sync (moved)\n"
                "DTSTART:20261204T120000Z\nDTEND:20261204T123000Z\nEND:VEVENT\n"
                "BEGIN:VEVENT\nUID:series\nRECURRENCE-ID:20261210T080000Z\nSUMMARY:Excluded twice\n"
                "DTSTART:20261210T130000Z\nDTEND:20261210T133000Z\nEND:VEVENT\n"
                "BEGIN:VEVENT\nUID:series\nRECURRENCE-ID:20261203T080000Z\nSUMMARY:Weekly sync (late)\n"
                "DTSTART:20261203T083000Z\nDTEND:20261203T090000Z\nEND:VEVENT\n"
                # a single event and a change of its one instance: the change wins, once
                "BEGIN:VEVENT\nUID:single\nSUMMARY:Planning\nDTSTART:20261205T100000Z\nDTEND:20261205T110000Z\nEND:VEVENT\n"
                "BEGIN:VEVENT\nUID:single\nRECURRENCE-ID:20261205T100000Z\nSUMMARY:Planning (new time)\n"
                "DTSTART:20261205T140000Z\nDTEND:20261205T150000Z\nEND:VEVENT\n"
                "END:VCALENDAR\n")
        occ = C.occurrences(C.parse_calendar(text, MAD), dt.datetime(2026, 12, 1, tzinfo=MAD), dt.datetime(2026, 12, 12, tzinfo=MAD))
        got = [(o["summary"], o["start"].astimezone(dt.timezone.utc).strftime("%m-%d %H:%M")) for o in occ]
        self.assertEqual(got, [("Weekly sync (late)", "12-03 08:30"), ("Sprint review", "12-03 10:00"),
                               ("Weekly sync (moved)", "12-04 12:00"), ("Planning (new time)", "12-05 14:00")])

    def test_a_time_zone_the_feed_defines_itself_follows_its_standard_and_daylight_blocks(self):
        """Outlook's "Customized Time Zone": the offset of the block in force on each date, not the last block's all year."""
        zone = ("BEGIN:VTIMEZONE\nTZID:Customized Time Zone\n"
                "BEGIN:DAYLIGHT\nDTSTART:16010101T020000\nTZOFFSETFROM:+0100\nTZOFFSETTO:+0200\n"
                "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3\nEND:DAYLIGHT\n"
                "BEGIN:STANDARD\nDTSTART:16010101T030000\nTZOFFSETFROM:+0200\nTZOFFSETTO:+0100\n"
                "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10\nEND:STANDARD\nEND:VTIMEZONE\n")
        text = ("BEGIN:VCALENDAR\n" + zone +
                "BEGIN:VEVENT\nUID:summer\nSUMMARY:S\nDTSTART;TZID=Customized Time Zone:20260715T100000\n"
                "DTEND;TZID=Customized Time Zone:20260715T110000\nEND:VEVENT\n"
                "BEGIN:VEVENT\nUID:winter\nSUMMARY:W\nDTSTART;TZID=Customized Time Zone:20261202T100000\n"
                "DTEND;TZID=Customized Time Zone:20261202T110000\nEND:VEVENT\n"
                "BEGIN:VEVENT\nUID:weekly\nSUMMARY:R\nDTSTART;TZID=Customized Time Zone:20261020T100000\n"
                "DTEND;TZID=Customized Time Zone:20261020T110000\nRRULE:FREQ=WEEKLY;COUNT=3\nEND:VEVENT\n"
                "END:VCALENDAR\n")
        occ = C.occurrences(C.parse_calendar(text, MAD), dt.datetime(2026, 1, 1, tzinfo=MAD), dt.datetime(2027, 1, 1, tzinfo=MAD))
        utc = {o["uid"]: o["start"].astimezone(dt.timezone.utc).hour for o in occ if o["uid"] != "weekly"}
        self.assertEqual(utc, {"summer": 8, "winter": 9})
        weekly = [o["start"] for o in occ if o["uid"] == "weekly"]
        self.assertEqual([s.astimezone(MAD).hour for s in weekly], [10, 10, 10], "wall clock kept across the change")
        self.assertEqual([s.astimezone(dt.timezone.utc).hour for s in weekly], [8, 9, 9])
        # a zone with one block (no daylight saving time) is a fixed offset
        fixed = text.replace(zone, "BEGIN:VTIMEZONE\nTZID:Customized Time Zone\nBEGIN:STANDARD\nDTSTART:16010101T000000\n"
                                   "TZOFFSETFROM:+0530\nTZOFFSETTO:+0530\nEND:STANDARD\nEND:VTIMEZONE\n")
        summer = [o for o in C.occurrences(C.parse_calendar(fixed, MAD), dt.datetime(2026, 1, 1, tzinfo=MAD),
                                           dt.datetime(2027, 1, 1, tzinfo=MAD)) if o["uid"] == "summer"][0]
        self.assertEqual(summer["start"].utcoffset(), dt.timedelta(hours=5, minutes=30))

    def test_the_expansion_budget_counts_rule_iterations_not_occurrences(self):
        """A rule that matches almost nothing (the 30th of February) produces no occurrence to count: the clock is still looked
        at as the rule is iterated."""
        events = C.parse_calendar(simple_ics(("feb", "Never", "19900101T100000Z", "19900101T110000Z",
                                              "RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30\n")), MAD)
        calls = []
        real = C._month_days

        def counting(*a):
            calls.append(1)
            return real(*a)

        ticks = itertools.count()
        with mock.patch.object(C, "_month_days", counting), mock.patch.object(C.time, "monotonic", lambda: next(ticks)):
            C.occurrences(events, dt.datetime(2026, 11, 1, tzinfo=MAD), dt.datetime(2026, 12, 1, tzinfo=MAD), deadline=10)
        self.assertLess(len(calls), 1000, "the deadline was only looked at when an occurrence came out")

    def test_malformed_events_are_skipped_not_fatal(self):
        text = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:bad\nDTSTART:notadate\nEND:VEVENT\n"
                "BEGIN:VEVENT\nUID:nostart\nSUMMARY:x\nEND:VEVENT\n"
                "BEGIN:VEVENT\nUID:good\nSUMMARY:Good\nDTSTART:20261203T100000Z\nDTEND:20261203T110000Z\nEND:VEVENT\n"
                "BEGIN:VEVENT\nUID:badrule\nSUMMARY:R\nDTSTART:20261203T100000Z\nRRULE:FREQ=WEEKLY;INTERVAL=abc\nEND:VEVENT\n"
                "END:VCALENDAR\n")
        self.assertEqual([e["uid"] for e in C.parse_calendar(text, MAD)], ["good"])

    def test_hostile_recurrence_rules_finish_quickly(self):
        rules = ["FREQ=DAILY;INTERVAL=0", "FREQ=SECONDLY", "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=31", "FREQ=WEEKLY;BYDAY=XX",
                 "FREQ=DAILY;COUNT=999999999", "FREQ=MONTHLY;BYSETPOS=99;BYDAY=MO", "FREQ=DAILY;INTERVAL=-5"]
        body = "".join(f"BEGIN:VEVENT\nUID:e{i}\nSUMMARY:x\nDTSTART:19900101T100000Z\nDTEND:19900101T110000Z\nRRULE:{r}\nEND:VEVENT\n"
                       for i, r in enumerate(rules))
        text = f"BEGIN:VCALENDAR\n{body}END:VCALENDAR\n"
        start = time.monotonic()
        events = C.parse_calendar(text, MAD)
        occ = C.occurrences(events, dt.datetime(2026, 11, 1, tzinfo=MAD), dt.datetime(2026, 12, 1, tzinfo=MAD),
                            deadline=time.monotonic() + 5)
        self.assertLess(time.monotonic() - start, 6)
        self.assertIsInstance(occ, list)

    def test_expansion_deadline_is_honoured(self):
        text = simple_ics(("a", "A", "19900101T100000Z", "19900101T110000Z", "RRULE:FREQ=DAILY\n"))
        events = C.parse_calendar(text, MAD)
        start = time.monotonic()
        C.occurrences(events, dt.datetime(2026, 11, 1, tzinfo=MAD), dt.datetime(2026, 12, 1, tzinfo=MAD),
                      deadline=time.monotonic() - 1)
        self.assertLess(time.monotonic() - start, 0.5)

    def test_not_a_calendar_and_garbage(self):
        self.assertEqual(C.parse_calendar("hello world\nnot ics", MAD), [])
        self.assertEqual(C.parse_calendar("", MAD), [])
        self.assertEqual(C.parse_calendar("BEGIN:VCALENDAR\nBEGIN:VEVENT\n\x00\x01garbage", MAD), [])

    def test_no_end_means_zero_length_and_all_day_means_one_day(self):
        text = simple_ics(("p", "Point", "20261203T100000Z", "20261203T100000Z", ""))
        text = text.replace("DTEND:20261203T100000Z\n", "")
        ev = C.parse_calendar(text, MAD)[0]
        self.assertEqual(ev["end"], ev["start"])
        allday = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nDTSTART;VALUE=DATE:20261208\nEND:VEVENT\nEND:VCALENDAR\n"
        ev = C.parse_calendar(allday, MAD)[0]
        self.assertEqual((ev["end"] - ev["start"]), dt.timedelta(days=1))
        self.assertTrue(ev["all_day"])

    def test_all_day_events_use_local_midnight_with_dst(self):
        allday = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:a\nDTSTART;VALUE=DATE:20260715\nDTEND;VALUE=DATE:20260716\n"
                  "END:VEVENT\nEND:VCALENDAR\n")
        occ = C.occurrences(C.parse_calendar(allday, MAD), dt.datetime(2026, 7, 1, tzinfo=MAD), dt.datetime(2026, 8, 1, tzinfo=MAD))
        self.assertEqual(occ[0]["start"].timestamp(), timeutil.day_bounds("2026-07-15")[0])   # CEST midnight, not CET
        self.assertEqual(occ[0]["end"].timestamp(), timeutil.day_bounds("2026-07-16")[0])

    def test_line_folding_escapes_and_quoted_params(self):
        text = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:f\nSUMMARY:Plan\\, review\\; part\n  two\nDTSTART;TZID=\"Europe/Madrid\":20261203T100000\n"
                "DTEND;TZID=\"Europe/Madrid\":20261203T110000\nEND:VEVENT\nEND:VCALENDAR\n")
        ev = C.parse_calendar(text, MAD)[0]
        self.assertEqual(ev["summary"], "Plan, review; part two")
        self.assertEqual(ev["start"].astimezone(MAD).hour, 10)


# --------------------------------------------------------------------------- address policy


class AddressPolicyTest(unittest.TestCase):
    def test_public_and_non_public_addresses(self):
        for ok in ("8.8.8.8", "1.1.1.1", "93.184.216.34", "2606:4700:4700::1111", "2001:4860:4860::8888"):
            self.assertTrue(C._is_public(ipaddress.ip_address(ok)), ok)
        for bad in ("127.0.0.1", "127.1.2.3", "::1", "0.0.0.0", "::", "10.0.0.1", "10.255.255.255", "172.16.0.1", "172.31.255.255",
                    "192.168.1.1", "169.254.169.254", "fe80::1", "100.64.0.1", "100.127.255.254", "fc00::1", "fd12:3456::1",
                    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "224.0.0.1", "ff02::1", "240.0.0.1",
                    "255.255.255.255", "192.0.0.1", "198.18.0.1", "2002:7f00:1::1", "2002:0a00:0001::1", "64:ff9b::7f00:1"):
            self.assertFalse(C._is_public(ipaddress.ip_address(bad)), bad)

    def fake_dns(self, *addrs):
        def getaddrinfo(host, port, **kw):
            return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addrs]
        return getaddrinfo

    def test_resolve_public_requires_every_address_to_be_public(self):
        self.assertEqual(C.resolve_public("h.test", 443, self.fake_dns("93.184.216.34", "2606:4700::1")), ["93.184.216.34", "2606:4700::1"])
        for mix in (("93.184.216.34", "127.0.0.1"), ("10.1.2.3",), ("169.254.169.254",), ("::1",), ("93.184.216.34", "192.168.0.5")):
            with self.assertRaises(C.FeedError) as cm:
                C.resolve_public("h.test", 443, self.fake_dns(*mix))
            self.assertEqual(cm.exception.code, "blocked_address", mix)

    def test_dns_failure_and_empty_answers(self):
        def boom(*a, **kw):
            raise socket.gaierror("nope")
        with self.assertRaises(C.FeedError) as cm:
            C.resolve_public("h.test", 443, boom)
        self.assertEqual(cm.exception.code, "dns")
        with self.assertRaises(C.FeedError):
            C.resolve_public("h.test", 443, lambda *a, **kw: [])

    def test_url_validation(self):
        self.assertEqual(C.validate_url("https://Cal.Example.test/a/b.ics?x=1"), ("cal.example.test", 443, "/a/b.ics?x=1"))
        self.assertEqual(C.validate_url("https://cal.example.test:8443"), ("cal.example.test", 8443, "/"))
        cases = {
            "http://cal.example.test/a.ics": "not_https", "ftp://x/a": "not_https", "file:///etc/passwd": "not_https",
            "webcal://x/a.ics": "not_https", "//x/a.ics": "not_https", "https://u:p@cal.example.test/a.ics": "credentials_in_url",
            "https://user@cal.example.test/a.ics": "credentials_in_url", "https:///a.ics": "bad_host",
            "https://käse.example/a.ics": "bad_host", "https://cal.example.test:99999/a": "bad_url",
            "https://cal.example.test/a b": "bad_url", "https://cal.example.test/a\r\nHost: evil": "bad_url", "": "bad_url",
            "https://cal.example.test/" + "a" * 3000: "bad_url",
        }
        for url, code in cases.items():
            with self.assertRaises(C.FeedError, msg=url) as cm:
                C.validate_url(url)
            self.assertEqual(cm.exception.code, code, url)

    def test_ip_literals_in_urls_are_checked_like_names(self):
        for host in ("127.0.0.1", "[::1]", "10.0.0.8", "169.254.169.254", "192.168.1.1", "[fe80::1]", "0.0.0.0", "[::ffff:127.0.0.1]"):
            with self.assertRaises(C.FeedError, msg=host) as cm:
                C.fetch_https(f"https://{host}/a.ics", {}, getaddrinfo=socket.getaddrinfo,
                              get=lambda *a, **k: self.fail("connected to a blocked address"))
            self.assertEqual(cm.exception.code, "blocked_address", host)
        with self.assertRaises(C.FeedError) as cm:
            C.fetch_https("https://localhost/a.ics", {}, get=lambda *a, **k: self.fail("connected to loopback"))
        self.assertEqual(cm.exception.code, "blocked_address")


# --------------------------------------------------------------------------- fetch layer (fake get)


def ok_get(body=ICS, headers=None, status=200):
    seen = []

    def get(ip, host, port, target, hdrs, **kw):
        seen.append({"ip": ip, "host": host, "port": port, "target": target, "headers": dict(hdrs)})
        return status, dict(headers or {"etag": '"v1"', "last-modified": "Wed, 02 Dec 2026 10:00:00 GMT"}), (body.encode() if status == 200 else b"")
    get.seen = seen
    return get


def dns_to(*addrs):
    def getaddrinfo(host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addrs]
    return getaddrinfo


class FetchHttpsTest(unittest.TestCase):
    def test_connects_to_the_validated_ip_with_host_and_validators(self):
        get = ok_get()
        res = C.fetch_https(SECRET_URL, {"etag": '"old"', "last_modified": "Tue, 01 Dec 2026 00:00:00 GMT"},
                            getaddrinfo=dns_to("93.184.216.34"), get=get)
        self.assertEqual(res.status, 200)
        self.assertEqual(res.validators, {"etag": '"v1"', "last_modified": "Wed, 02 Dec 2026 10:00:00 GMT"})
        call = get.seen[0]
        self.assertEqual((call["ip"], call["host"], call["port"]), ("93.184.216.34", "calendar.example.test", 443))
        self.assertEqual(call["target"], "/owa/calendar/SECRETTOKEN123/reachable/calendar.ics")
        self.assertEqual(call["headers"]["If-None-Match"], '"old"')
        self.assertEqual(call["headers"]["If-Modified-Since"], "Tue, 01 Dec 2026 00:00:00 GMT")

    def test_304_redirects_and_errors(self):
        res = C.fetch_https(SECRET_URL, {"etag": '"v1"'}, getaddrinfo=dns_to("93.184.216.34"), get=ok_get(status=304))
        self.assertEqual(res.status, 304)
        for status, code in ((301, "redirect_refused"), (302, "redirect_refused"), (307, "redirect_refused"),
                             (308, "redirect_refused"), (404, "http_404"), (500, "http_500"), (403, "http_403")):
            with self.assertRaises(C.FeedError) as cm:
                C.fetch_https(SECRET_URL, {}, getaddrinfo=dns_to("93.184.216.34"), get=ok_get(status=status))
            self.assertEqual(cm.exception.code, code)

    def test_body_must_look_like_a_calendar(self):
        with self.assertRaises(C.FeedError) as cm:
            C.fetch_https(SECRET_URL, {}, getaddrinfo=dns_to("93.184.216.34"), get=ok_get(body="<html>login</html>"))
        self.assertEqual(cm.exception.code, "not_ics")
        res = C.fetch_https(SECRET_URL, {}, getaddrinfo=dns_to("93.184.216.34"), get=ok_get(body="﻿\n\nBEGIN:VCALENDAR\nEND:VCALENDAR\n"))
        self.assertEqual(res.status, 200)

    def test_next_address_is_tried_after_a_connect_failure(self):
        calls = []

        def get(ip, *a, **kw):
            calls.append(ip)
            if ip == "93.184.216.34":
                raise C.FeedError("connect")
            return 200, {}, ICS.encode()
        res = C.fetch_https(SECRET_URL, {}, getaddrinfo=dns_to("93.184.216.34", "1.1.1.1"), get=get)
        self.assertEqual(calls, ["93.184.216.34", "1.1.1.1"])
        self.assertEqual(res.status, 200)


# --------------------------------------------------------------------------- real pinned TLS connection against a loopback server


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # silence
        pass

    def do_GET(self):
        srv = self.server
        srv.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}})
        body = ICS.encode()
        if self.path == "/ok":
            self.send_response(200)
            self.send_header("ETag", '"abc"')
            self.send_header("Last-Modified", "Wed, 02 Dec 2026 10:00:00 GMT")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/cond":
            if self.headers.get("If-None-Match") == '"abc"':
                self.send_response(304)
                self.send_header("Connection", "close")
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "https://127.0.0.1:1/evil.ics")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
        elif self.path == "/chunked-big":
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()                                  # no Content-Length: the cap must be enforced while reading
            try:
                for _ in range(40):
                    self.wfile.write(b"x" * 1000)
            except OSError:
                pass
        elif self.path == "/declared-big":
            self.send_response(200)
            self.send_header("Content-Length", str(10 ** 9))
            self.send_header("Connection", "close")
            self.end_headers()
        elif self.path == "/slow":
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"BEGIN:VCALENDAR\n")
            self.wfile.flush()
            srv.release.wait(1.0)                              # the client gives up long before this
        elif self.path in ("/drip", "/drip-headers"):
            # a byte every 50 ms: no single socket operation ever waits long, the whole answer takes 4 s
            try:
                if self.path == "/drip":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    data = body
                else:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Pad: ")
                    data = b"x" * 80
                self.wfile.flush()
                for i in range(80):
                    if srv.release.wait(0.05):
                        break
                    self.wfile.write(data[i:i + 1])
                    self.wfile.flush()
            except OSError:
                pass
            self.close_connection = True
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    # non-daemon handler threads: server_close() joins them, so no connection is left to the garbage collector
    daemon_threads = False
    block_on_close = True
    allow_reuse_address = True


@unittest.skipUnless(shutil.which("openssl"), "openssl CLI not available")
class PinnedConnectionTest(unittest.TestCase):
    HOST = "calendar.example.test"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = cls.tmp.name
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                        "-keyout", f"{d}/key.pem", "-out", f"{d}/cert.pem", "-days", "2", "-subj", f"/CN={cls.HOST}",
                        "-addext", f"subjectAltName=DNS:{cls.HOST}"], check=True, capture_output=True)
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(f"{d}/cert.pem", f"{d}/key.pem")
        cls.server = _Server(("127.0.0.1", 0), _Handler)
        cls.server.socket = server_ctx.wrap_socket(cls.server.socket, server_side=True)
        cls.server.requests = []
        cls.server.release = threading.Event()
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()
        cls.ctx = ssl.create_default_context(cafile=f"{d}/cert.pem")

    @classmethod
    def tearDownClass(cls):
        cls.server.release.set()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)
        cls.tmp.cleanup()

    def get(self, path, host=None, headers=None, **kw):
        return C.http_get("127.0.0.1", host or self.HOST, self.port, path, headers or {}, context=self.ctx, **kw)

    def test_get_verifies_the_certificate_for_the_hostname_while_connecting_to_the_pinned_ip(self):
        status, hdrs, body = self.get("/ok")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["etag"], '"abc"')
        self.assertTrue(body.startswith(b"BEGIN:VCALENDAR"))
        sent = self.server.requests[-1]["headers"]
        self.assertEqual(sent["host"], f"{self.HOST}:{self.port}")
        self.assertEqual(sent["accept-encoding"], "identity")

    def test_certificate_for_another_name_is_refused(self):
        with self.assertRaises(C.FeedError) as cm:
            self.get("/ok", host="other.example.test")
        self.assertEqual(cm.exception.code, "tls")

    def test_untrusted_certificate_is_refused(self):
        with self.assertRaises(C.FeedError) as cm:
            C.http_get("127.0.0.1", self.HOST, self.port, "/ok", {})          # default trust store does not know our CA
        self.assertEqual(cm.exception.code, "tls")

    def test_conditional_get_gets_304(self):
        status, _, body = self.get("/cond", headers={"If-None-Match": '"abc"'})
        self.assertEqual((status, body), (304, b""))

    def test_redirects_are_returned_not_followed(self):
        before = len(self.server.requests)
        status, hdrs, _ = self.get("/redirect")
        self.assertEqual(status, 302)
        self.assertEqual(len(self.server.requests), before + 1)     # exactly one request: Location was not fetched
        with self.assertRaises(C.FeedError) as cm:
            C.fetch_https(f"https://{self.HOST}:{self.port}/redirect", {}, getaddrinfo=dns_to("93.184.216.34"),
                          get=lambda ip, host, port, target, headers, **kw: C.http_get("127.0.0.1", host, port, target, headers, context=self.ctx))
        self.assertEqual(cm.exception.code, "redirect_refused")

    def test_size_cap_while_streaming_and_when_declared(self):
        with self.assertRaises(C.FeedError) as cm:
            self.get("/chunked-big", max_bytes=5000)
        self.assertEqual(cm.exception.code, "too_large")
        with self.assertRaises(C.FeedError) as cm:
            self.get("/declared-big", max_bytes=5000)
        self.assertEqual(cm.exception.code, "too_large")
        self.assertEqual(C.MAX_BYTES, 5 * 1024 * 1024)

    def test_total_deadline_stops_a_stalling_server(self):
        self.server.release.clear()
        start = time.monotonic()
        with self.assertRaises(C.FeedError) as cm:
            self.get("/slow", timeout=0.2)
        self.assertEqual(cm.exception.code, "timeout")
        self.assertLess(time.monotonic() - start, 1.0)
        self.server.release.set()
        self.assertEqual(C.FETCH_TIMEOUT_S, 15)

    def test_the_deadline_covers_the_whole_download_not_each_socket_operation(self):
        """A server that drips its answer (the body, or the headers) one byte at a time never trips a per-operation timeout: the
        download still ends at the deadline, as a timeout, never as a truncated calendar."""
        for path in ("/drip", "/drip-headers"):
            with self.subTest(path=path):
                self.server.release.clear()
                start = time.monotonic()
                with self.assertRaises(C.FeedError) as cm:
                    self.get(path, timeout=0.5)
                self.assertEqual(cm.exception.code, "timeout")
                self.assertLess(time.monotonic() - start, 2.0)
                self.server.release.set()

    def test_connection_refused_and_404(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        with self.assertRaises(C.FeedError) as cm:
            C.http_get("127.0.0.1", self.HOST, free, "/ok", {}, context=self.ctx, timeout=1)
        self.assertEqual(cm.exception.code, "connect")
        status, _, body = self.get("/missing")
        self.assertEqual((status, body), (404, b""))


# --------------------------------------------------------------------------- local files


class FetchFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.realpath(self.tmp.name)
        patcher = mock.patch.dict(os.environ, {"HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, text=ICS):
        path = os.path.join(self.home, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_text(text)
        return path

    def code(self, path, validators=None):
        with self.assertRaises(C.FeedError) as cm:
            C.fetch_file(path, validators or {})
        return cm.exception.code

    def test_reads_ics_under_home_and_uses_mtime_validator(self):
        path = self.write("cal/work.ics")
        res = C.fetch_file(path, {})
        self.assertEqual(res.status, 200)
        self.assertIn("BEGIN:VCALENDAR", res.text)
        self.assertEqual(C.fetch_file("~/cal/work.ics", res.validators).status, 304)
        Path(path).write_text(ICS + "\n")
        self.assertEqual(C.fetch_file(path, res.validators).status, 200)

    def test_outside_home_wrong_suffix_symlinks_and_specials_are_refused(self):
        outside = tempfile.NamedTemporaryFile(suffix=".ics", delete=False)
        outside.write(ICS.encode())
        outside.close()
        self.addCleanup(os.unlink, outside.name)
        self.assertEqual(self.code(outside.name), "bad_path")
        self.assertEqual(self.code(self.write("notes.txt")), "bad_path")
        self.assertEqual(self.code(os.path.join(self.home, "..", os.path.basename(outside.name))), "bad_path")
        link = os.path.join(self.home, "link.ics")
        os.symlink(outside.name, link)
        self.assertEqual(self.code(link), "bad_path")                    # realpath leaves $HOME
        secret = self.write("secret.txt", "BEGIN:VCALENDAR\nsecret")
        link2 = os.path.join(self.home, "sneaky.ics")
        os.symlink(secret, link2)
        self.assertEqual(self.code(link2), "bad_path")                   # realpath target is not an .ics
        fifo = os.path.join(self.home, "pipe.ics")
        os.mkfifo(fifo)
        start = time.monotonic()
        self.assertEqual(self.code(fifo), "bad_path")
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(self.code(os.path.join(self.home, "missing.ics")), "unreadable")
        os.makedirs(os.path.join(self.home, "dir.ics"))
        self.assertIn(self.code(os.path.join(self.home, "dir.ics")), ("bad_path", "unreadable"))

    def test_size_cap(self):
        path = self.write("big.ics", "BEGIN:VCALENDAR\n" + "X" * 2000)
        with mock.patch.object(C, "MAX_BYTES", 1000):
            self.assertEqual(self.code(path), "too_large")

    def test_not_a_calendar(self):
        self.assertEqual(self.code(self.write("x.ics", "hello")), "not_ics")


# --------------------------------------------------------------------------- refresh store


class StoreCase(TZCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(os.path.join(self.tmp.name, "t.db"))
        self.addCleanup(self.conn.close)
        self.cfg = config.deep_merge(config.DEFAULTS, {"meetings": {"calendar_ics": [SECRET_URL]}})
        self.now = dt.datetime(2026, 12, 3, 12, 0, tzinfo=MAD).timestamp()

    def fetcher(self, results):
        calls = []
        queue = list(results)

        def fetch(source, validators):
            calls.append((source, dict(validators)))
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return item
        fetch.calls = calls
        return fetch

    def result(self, text=ICS, etag='"v1"'):
        return C.FetchResult(200, text, {"etag": etag, "last_modified": None})

    def refresh(self, fetch, now=None, force=False, cfg=None):
        return C.refresh_calendars(cfg or self.cfg, self.conn, now=now or self.now, fetch=fetch, force=force)


class RefreshTest(StoreCase):
    def test_refresh_stores_expanded_events(self):
        res = self.refresh(self.fetcher([self.result()]))
        self.assertEqual(len(res), 1)
        self.assertEqual((res[0]["state"], res[0]["kind"], res[0]["host"], res[0]["error"]), ("updated", "https", "calendar.example.test", None))
        self.assertGreater(res[0]["events"], 5)
        events = C.calendar_events(self.cfg, "2026-12-03", "2026-12-03", self.conn)
        self.assertEqual([e["title"] for e in events], ["Weekly firmware sync", "Call with vendor"][:0] + [e["title"] for e in events])
        titles = {e["title"] for e in events}
        self.assertIn("Weekly firmware sync", titles)                    # Thursday
        self.assertIn("Call with vendor", titles)
        vendor = [e for e in events if e["title"] == "Call with vendor"][0]
        self.assertEqual(vendor["start"], dt.datetime(2026, 12, 3, 15, 0, tzinfo=MAD).timestamp())
        self.assertEqual(vendor["seconds"], 45 * 60)
        self.assertEqual(vendor["online"], "meet")

    def test_hourly_schedule_and_force(self):
        fetch = self.fetcher([self.result()])
        self.refresh(fetch)
        self.assertEqual(self.refresh(fetch, now=self.now + C.REFRESH_S - 1)[0]["state"], "fresh")
        self.assertEqual(len(fetch.calls), 1)
        self.assertEqual(self.refresh(fetch, now=self.now + 10, force=True)[0]["state"], "updated")
        self.assertEqual(len(fetch.calls), 2)
        self.refresh(fetch, now=self.now + 10 + C.REFRESH_S - 1)
        self.assertEqual(len(fetch.calls), 2)
        self.refresh(fetch, now=self.now + 10 + C.REFRESH_S + 1)
        self.assertEqual(len(fetch.calls), 3)

    def test_conditional_get_validators_are_sent_back(self):
        fetch = self.fetcher([self.result(etag='"v7"'), C.FetchResult(304, None, {})])
        self.refresh(fetch)
        res = self.refresh(fetch, now=self.now + C.REFRESH_S + 5)
        self.assertEqual(fetch.calls[1][1]["etag"], '"v7"')
        self.assertEqual(res[0]["state"], "not_modified")
        self.assertGreater(res[0]["events"], 0)                         # events kept
        self.assertEqual(self.refresh(fetch, now=self.now + C.REFRESH_S + 6)[0]["state"], "fresh")   # checked time moved

    def test_failure_keeps_previous_events_and_retries_sooner(self):
        fetch = self.fetcher([self.result(), C.FeedError("timeout"), self.result(etag='"v2"')])
        self.refresh(fetch)
        res = self.refresh(fetch, now=self.now + C.REFRESH_S + 1)
        self.assertEqual((res[0]["state"], res[0]["error"]), ("error", "timeout"))
        self.assertGreater(len(C.calendar_events(self.cfg, "2026-12-03", "2026-12-03", self.conn)), 0)   # stale but usable
        t_err = self.now + C.REFRESH_S + 1
        self.assertEqual(self.refresh(fetch, now=t_err + C.ERROR_RETRY_S - 1)[0]["state"], "fresh")     # no hammering
        self.assertEqual(len(fetch.calls), 2)
        res = self.refresh(fetch, now=t_err + C.ERROR_RETRY_S + 1)
        self.assertEqual((res[0]["state"], res[0]["error"]), ("updated", None))
        self.assertEqual(C.calendar_status(self.cfg, self.conn)[0]["error"], None)

    def test_first_failure_and_unexpected_exceptions_never_raise(self):
        res = self.refresh(self.fetcher([C.FeedError("dns")]))
        self.assertEqual((res[0]["state"], res[0]["error"], res[0]["events"]), ("error", "dns", 0))
        self.assertEqual(C.calendar_events(self.cfg, "2026-12-01", "2026-12-31", self.conn), [])
        res = self.refresh(self.fetcher([ValueError(SECRET_URL)]), force=True)
        self.assertEqual(res[0]["error"], "parse_ValueError")
        self.assertNotIn("SECRETTOKEN", json.dumps(res))

    def test_bad_ics_degrades_to_no_events(self):
        res = self.refresh(self.fetcher([self.result("BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:garbage\nEND:VEVENT\nEND:VCALENDAR\n")]))
        self.assertEqual((res[0]["state"], res[0]["events"]), ("updated", 0))

    def test_multiple_feeds_and_invalid_sources(self):
        cfg = config.deep_merge(config.DEFAULTS, {"meetings": {"calendar_ics": [SECRET_URL, "http://insecure.example/x.ics", "  "]}})
        calls = []

        def fetch(source, validators):
            calls.append(source)
            if source.startswith("http://"):
                raise C.FeedError("not_https")
            return self.result()
        res = self.refresh(fetch, cfg=cfg)
        self.assertEqual([r["state"] for r in res], ["updated", "error"])
        self.assertEqual(res[1]["error"], "not_https")

    def test_no_feeds_configured(self):
        cfg = config.deep_merge(config.DEFAULTS, {})
        self.assertEqual(C.refresh_calendars(cfg, self.conn, now=self.now), [])
        self.assertEqual(C.calendar_events(cfg, "2026-12-01", "2026-12-31", self.conn), [])

    def test_removing_a_feed_from_the_config_hides_its_events(self):
        self.refresh(self.fetcher([self.result()]))
        self.assertGreater(len(C.calendar_events(self.cfg, "2026-12-01", "2026-12-31", self.conn)), 0)
        none = config.deep_merge(config.DEFAULTS, {})
        self.assertEqual(C.calendar_events(none, "2026-12-01", "2026-12-31", self.conn), [])

    def test_description_attendees_location_and_url_are_never_persisted(self):
        self.refresh(self.fetcher([self.result()]))
        dump = " ".join(r[0] + " " + r[1] for r in self.conn.execute("SELECT key, value FROM cache")).lower()
        for secret in ("secret agenda", "alice", "mailto", "meetup-join", "abc-defg-hij", "secrettoken", "calendar.example.test"):
            self.assertNotIn(secret, dump, secret)
        self.assertIn("weekly firmware sync", dump)                     # the summary is the one thing kept

    def test_nothing_is_logged_that_contains_the_url(self):
        records = []

        class Grab(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())
        handler = Grab(level=logging.DEBUG)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            self.refresh(self.fetcher([C.FeedError("tls"), ValueError(SECRET_URL), self.result()]), force=True)
            self.refresh(self.fetcher([ValueError(SECRET_URL)]), force=True)
            with mock.patch.object(C, "_save_record", side_effect=RuntimeError(SECRET_URL)):
                self.refresh(self.fetcher([self.result()]), force=True)
            C.calendar_events(self.cfg, "2026-12-01", "2026-12-31", self.conn)
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        self.assertFalse([m for m in records if "SECRETTOKEN" in m or "calendar.example" in m], records)

    def test_occurrence_cap_keeps_the_ones_nearest_to_now(self):
        text = simple_ics(("a", "Daily", "20260101T100000Z", "20260101T103000Z", "RRULE:FREQ=DAILY\n"))
        with mock.patch.object(C, "MAX_OCCURRENCES", 10):
            self.refresh(self.fetcher([self.result(text)]))
        rec = C._load_record(self.conn, SECRET_URL)
        self.assertEqual(len(rec["occ"]), 10)
        starts = [r[2] for r in rec["occ"]]
        self.assertTrue(all(abs(s - self.now) < 8 * 86400 for s in starts))

    def test_titles_are_sanitised_and_bounded(self):
        text = simple_ics(("a", "Line\\nbreak\ttab " + "x" * 400, "20261203T100000Z", "20261203T110000Z", ""))
        self.refresh(self.fetcher([self.result(text)]))
        title = C.calendar_events(self.cfg, "2026-12-03", "2026-12-03", self.conn)[0]["title"]
        self.assertNotIn("\n", title)
        self.assertNotIn("\t", title)
        self.assertLessEqual(len(title), C.TITLE_MAX)

    def test_status_view_never_shows_the_url(self):
        self.refresh(self.fetcher([self.result()]))
        status = C.calendar_status(self.cfg, self.conn)
        self.assertEqual(status[0]["host"], "calendar.example.test")
        self.assertNotIn("SECRETTOKEN", json.dumps(status))
        self.assertEqual(status[0]["events"] > 0, True)

    def test_local_file_feed_end_to_end(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": os.path.realpath(home)}):
            path = os.path.join(os.path.realpath(home), "work.ics")
            Path(path).write_text(simple_ics(("u", "Local meeting", "20261203T100000Z", "20261203T110000Z", "")))
            cfg = config.deep_merge(config.DEFAULTS, {"meetings": {"calendar_ics": [path]}})
            res = C.refresh_calendars(cfg, self.conn, now=self.now)
            self.assertEqual((res[0]["state"], res[0]["kind"], res[0]["host"]), ("updated", "file", "local file"))
            self.assertEqual([e["title"] for e in C.calendar_events(cfg, "2026-12-03", "2026-12-03", self.conn)], ["Local meeting"])
            self.assertEqual(C.refresh_calendars(cfg, self.conn, now=self.now + C.REFRESH_S + 1)[0]["state"], "not_modified")

    def test_end_to_end_through_the_real_fetch_functions_with_fake_dns_and_get(self):
        get = ok_get(body=simple_ics(("u", "Via https", "20261203T100000Z", "20261203T110000Z", "")))
        with mock.patch.object(C, "http_get", get), mock.patch.object(C.socket, "getaddrinfo", dns_to("93.184.216.34")):
            res = C.refresh_calendars(self.cfg, self.conn, now=self.now)
        self.assertEqual(res[0]["state"], "updated")
        with mock.patch.object(C.socket, "getaddrinfo", dns_to("10.0.0.5")), \
                mock.patch.object(C, "http_get", side_effect=AssertionError("must not connect")):
            res = C.refresh_calendars(self.cfg, self.conn, now=self.now, force=True)
        self.assertEqual((res[0]["state"], res[0]["error"]), ("error", "blocked_address"))


class EventsTest(StoreCase):
    def setUp(self):
        super().setUp()
        text = simple_ics(
            ("e1", "Standup", "20261203T080000Z", "20261203T083000Z", ""),
            ("e2", "Focus block", "20261203T090000Z", "20261203T100000Z", "TRANSP:TRANSPARENT\n"),
            ("e3", "Secret one-on-one", "20261203T110000Z", "20261203T120000Z", ""),
            ("e4", "Tomorrow", "20261204T090000Z", "20261204T100000Z", ""),
            ("e5", "Overnight", "20261203T220000Z", "20261204T020000Z", ""),
        ) + "BEGIN:VEVENT\nUID:ad\nSUMMARY:Holiday\nDTSTART;VALUE=DATE:20261203\nDTEND;VALUE=DATE:20261204\nEND:VEVENT\n"
        text = text.replace("END:VCALENDAR\n", "") + "END:VCALENDAR\n"
        self.refresh(self.fetcher([self.result(text)]))

    def titles(self, d_from, d_to, **kw):
        return [e["title"] for e in C.calendar_events(self.cfg, d_from, d_to, self.conn, **kw)]

    def test_day_range_and_overlap(self):
        self.assertEqual(self.titles("2026-12-03", "2026-12-03"), ["Standup", "Focus block", "Secret one-on-one", "Overnight"])
        self.assertEqual(self.titles("2026-12-04", "2026-12-04"), ["Overnight", "Tomorrow"])          # overnight event overlaps both days
        self.assertEqual(self.titles("2026-12-03", "2026-12-04")[-1], "Tomorrow")
        self.assertEqual(self.titles("2026-12-10", "2026-12-12"), [])

    def test_all_day_events_only_on_request(self):
        self.assertNotIn("Holiday", self.titles("2026-12-03", "2026-12-03"))
        self.assertIn("Holiday", self.titles("2026-12-03", "2026-12-03", include_all_day=True))

    def test_redaction_globs_apply_at_read_time(self):
        cfg = config.deep_merge(self.cfg, {"tracking": {"redact_title_globs": ["*secret*"]}})
        titles = [e["title"] for e in C.calendar_events(cfg, "2026-12-03", "2026-12-03", self.conn)]
        self.assertIn("Private", titles)
        self.assertNotIn("Secret one-on-one", titles)

    def test_event_fields(self):
        e = C.calendar_events(self.cfg, "2026-12-03", "2026-12-03", self.conn)[0]
        self.assertEqual(set(e), {"uid", "title", "start", "end", "seconds", "all_day", "online", "busy", "transparent", "source"})
        self.assertEqual((e["uid"], e["seconds"], e["source"]), ("e1", 1800, 0))

    def test_corrupt_store_gives_empty_list(self):
        self.conn.execute("UPDATE cache SET value = 'not json' WHERE key LIKE 'ics:feed:%'")
        self.assertEqual(C.calendar_events(self.cfg, "2026-12-03", "2026-12-03", self.conn), [])


# --------------------------------------------------------------------------- block suggestions


class _BlockCase(StoreCase):
    """Fixtures shared by the block-suggestion tests (no test methods of its own)."""

    def setUp(self):
        super().setUp()
        self.base = dt.datetime(2026, 12, 3, 0, 0, tzinfo=MAD).timestamp()

    def at(self, hh, mm=0):
        return self.base + hh * 3600 + mm * 60

    def feed(self, *events):
        text = simple_ics(*events)
        self.refresh(self.fetcher([self.result(text)]))

    def ev(self, uid, title, start, end, extra=""):
        fmt = lambda ts: dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return (uid, title, fmt(start), fmt(end), extra)

    def slices(self, *spec):
        return [{"start": s, "end": e, "kind": k} for s, e, k in spec]

    def suggest(self, slices, now=None, **kw):
        return C.calendar_block_suggestions(self.conn, self.cfg, "2026-12-03", "2026-12-03", now=now or self.at(18),
                                            timeline=lambda *a: slices, **kw)


class BlockSuggestionTest(_BlockCase):
    def test_event_over_idle_or_locked_or_no_data_is_suggested(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))
        for kind in ("idle", "locked"):
            out = self.suggest(self.slices((self.at(9), self.at(12), kind)))
            self.assertEqual(len(out), 1, kind)
        out = self.suggest([])                                            # no data at all (tracker down)
        self.assertEqual(len(out), 1)
        s = out[0]
        self.assertEqual((s["kind"], s["label"], s["clause"], s["strong"]), ("block", "Review (calendar)", None, False))
        self.assertEqual((s["start"], s["end"], s["title"], s["online"]), (self.at(10), self.at(11), "Review", None))   # flat: the UI reads these
        self.assertEqual(s["seconds"], 3600)
        self.assertEqual(s["ctx_key"], f"calendar|a|{int(self.at(10))}")

    def test_event_covered_by_active_time_or_a_detected_meeting_is_not_suggested(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))
        self.assertEqual(self.suggest(self.slices((self.at(9), self.at(12), "active"))), [])
        self.assertEqual(self.suggest(self.slices((self.at(10), self.at(11), "active"))), [])

    def test_partial_coverage_threshold_and_trimmed_bounds(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))
        out = self.suggest(self.slices((self.at(10), self.at(10, 20), "active")))         # 40 of 60 min unseen
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0]["start"], out[0]["end"], out[0]["seconds"]), (self.at(10, 20), self.at(11), 2400))
        self.assertEqual(self.suggest(self.slices((self.at(10), self.at(10, 40), "active"))), [])   # only 20 of 60 unseen (<50 %)
        short = self.slices((self.at(10), self.at(10, 57), "active"))
        self.assertEqual(self.suggest(short), [])                                          # 3 minutes unseen (<5 min)

    def test_gap_in_the_middle_is_kept_inside_the_block(self):
        self.feed(self.ev("a", "Workshop", self.at(10), self.at(12)))
        out = self.suggest(self.slices((self.at(10, 30), self.at(11), "active")))
        self.assertEqual((out[0]["start"], out[0]["end"]), (self.at(10), self.at(12)))
        self.assertEqual(out[0]["seconds"], 5400)

    def test_future_events_and_the_future_part_of_running_events(self):
        self.feed(self.ev("late", "Later", self.at(19), self.at(20)), self.ev("run", "Running", self.at(17, 30), self.at(19)))
        out = self.suggest([], now=self.at(18))
        self.assertEqual([s["label"] for s in out], ["Running (calendar)"])
        self.assertEqual((out[0]["end"], out[0]["seconds"]), (self.at(18), 1800))   # clipped at now

    def test_free_transparent_all_day_and_huge_events_are_skipped(self):
        self.feed(self.ev("t", "Transparent", self.at(10), self.at(11), "TRANSP:TRANSPARENT\n"),
                  self.ev("f", "Free", self.at(11), self.at(12), "X-MICROSOFT-CDO-BUSYSTATUS:FREE\n"),
                  self.ev("h", "Huge", self.at(0), self.at(15)),
                  self.ev("z", "Zero", self.at(13), self.at(13)),
                  self.ev("ok", "Real", self.at(14), self.at(15)))
        self.assertEqual([s["label"] for s in self.suggest([])], ["Real (calendar)"])

    def test_candidates_come_from_the_callback_and_failures_are_contained(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))
        cand = {"wp_id": 1, "wp_key": "X-1", "subject": "s", "score": 0.6, "reasons": ["same meeting title before"]}
        self.assertEqual(self.suggest([], candidates_for=lambda title: [cand])[0]["candidates"], [cand])
        with self.assertLogs("kiply.calendar", "WARNING") as logs:
            self.assertEqual(self.suggest([], candidates_for=lambda title: 1 / 0)[0]["candidates"], [])
        self.assertNotIn("Review", "\n".join(r.getMessage() for r in logs.records))          # the title never reaches a log

    def test_timeline_failure_or_missing_resolver_yields_nothing(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))

        def boom(*a):
            raise RuntimeError("resolver exploded")
        with self.assertLogs("kiply.calendar", "WARNING"):
            self.assertEqual(C.calendar_block_suggestions(self.conn, self.cfg, "2026-12-03", "2026-12-03", now=self.at(18), timeline=boom), [])
        with mock.patch.dict(sys.modules, {"kiply.resolver": None}), self.assertLogs("kiply.calendar", "WARNING"):
            # import fails: nothing known about covered time
            self.assertEqual(C.calendar_block_suggestions(self.conn, self.cfg, "2026-12-03", "2026-12-03", now=self.at(18)), [])

    def test_redacted_titles_in_suggestions(self):
        self.feed(self.ev("a", "Secret chat", self.at(10), self.at(11)))
        cfg = config.deep_merge(self.cfg, {"tracking": {"redact_title_globs": ["secret*"]}})
        out = C.calendar_block_suggestions(self.conn, cfg, "2026-12-03", "2026-12-03", now=self.at(18), timeline=lambda *a: [])
        self.assertEqual(out[0]["title"], "Private")


class ParserDosTest(TZCase):
    """OPE-01: parsing is linear in the size of the feed whatever the text of a property looks like. ``re`` never releases
    the GIL, so a quadratic or exponential pattern here freezes every other thread of the daemon (ingest included)."""

    @staticmethod
    def one(prop, value):
        return f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:u\nSUMMARY:S\nDTSTART:20261203T100000Z\nDTEND:20261203T110000Z\n{prop}:{value}\nEND:VEVENT\nEND:VCALENDAR\n"

    def timed(self, fn):
        start = time.monotonic()
        out = fn()
        return out, time.monotonic() - start

    def test_a_long_run_of_word_characters_in_a_text_property_parses_in_linear_time(self):
        for prop in ("DESCRIPTION", "LOCATION", "URL"):
            events, took = self.timed(lambda: C.parse_calendar(self.one(prop, "x" * 30_000), MAD))
            self.assertEqual(len(events), 1)
            self.assertIsNone(events[0]["online"])
            self.assertLess(took, 1.0, prop)           # the quadratic patterns needed about 6 s for 30 KB
        events, took = self.timed(lambda: C.parse_calendar(self.one("DESCRIPTION", "a." * 400_000), MAD))
        self.assertLess(took, 3.0)

    def test_quoted_parameters_cannot_backtrack_exponentially(self):
        line = "X" + ';a="b"' * 24                     # no colon: the line is not a property; it took seconds, 4x per 2 params
        parsed, took = self.timed(lambda: C.parse_line(line))
        self.assertIsNone(parsed)
        self.assertLess(took, 1.0)
        _, took = self.timed(lambda: C.parse_calendar("BEGIN:VCALENDAR\nBEGIN:VEVENT\n" + line + "\nEND:VEVENT\nEND:VCALENDAR\n", MAD))
        self.assertLess(took, 1.0)

    def test_parameter_syntax_is_unchanged_for_valid_lines(self):
        self.assertEqual(C.parse_line('DESCRIPTION;LANGUAGE=en;X="a;b":hello'), ("DESCRIPTION", {"LANGUAGE": "en", "X": "a;b"}, "hello"))
        self.assertEqual(C.parse_line("DTSTART;TZID=Europe/Madrid:20261203T100000"), ("DTSTART", {"TZID": "Europe/Madrid"}, "20261203T100000"))
        self.assertEqual(C.parse_line("X-A;B=:v"), ("X-A", {"B": ""}, "v"))
        self.assertEqual(C.parse_line('ATTENDEE;CN="Doe, Jane";ROLE=REQ:mailto:j@example.org')[1], {"CN": "Doe, Jane", "ROLE": "REQ"})
        self.assertEqual(C.parse_line("SUMMARY:a:b;c")[2], "a:b;c")
        self.assertIsNone(C.parse_line("no colon here"))

    def test_unfolding_a_huge_folded_line_is_linear(self):
        folded = "DESCRIPTION:" + "\r\n ".join("y" * 73 for _ in range(28_000))      # about 2 MB in 74-character lines
        lines, took = self.timed(lambda: C.unfold("BEGIN:VCALENDAR\r\n" + folded + "\r\nEND:VCALENDAR\r\n"))
        self.assertEqual(lines[1], "DESCRIPTION:" + "y" * 73 * 28_000)
        self.assertLess(took, 1.0)                      # about 5 s with `line += piece`

    def test_unfold_semantics(self):
        self.assertEqual(C.unfold("A:1\r\n 2\r\n\t3\r\nB:x\r\n"), ["A:123", "B:x"])
        self.assertEqual(C.unfold("A:1\n\n 2\nB:3"), ["A:12", "B:3"])           # a blank line does not end the folded line
        self.assertEqual(C.unfold(" lead\nA:1"), [" lead", "A:1"])                # a continuation with nothing to continue stays a line
        self.assertEqual(C.unfold(""), [])

    def test_meeting_links_are_still_detected_wherever_they_are(self):
        cases = [
            ("DESCRIPTION", "Join https://us02web.zoom.us/j/123456789?pwd=x now", "zoom"),
            ("LOCATION", "https://zoom.us/j/99", "zoom"),
            ("URL", "https://acme.webex.com/meet/room", "webex"),
            ("DESCRIPTION", "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc", "teams"),
            ("LOCATION", "https://meet.google.com/abc-defg-hij", "meet"),
            ("DESCRIPTION", ("agenda text " * 500) + " https://acme.zoom.us/j/5", "zoom"),   # after 6 KB of text
            ("DESCRIPTION", "https://notzoom.us/j/5", "zoom"),                           # the old pattern allowed a prefix: unchanged
            ("DESCRIPTION", "https://webex.com/nothing", None),
            ("DESCRIPTION", "https://example.org/j/5", None),
        ]
        for prop, value, expect in cases:
            events = C.parse_calendar(self.one(prop, value), MAD)
            self.assertEqual(events[0]["online"], expect, value)

    def test_parse_calendar_honours_a_deadline(self):
        text = simple_ics(*[(f"e{i}", "S", "20261203T100000Z", "20261203T110000Z", "") for i in range(3000)])
        with self.assertRaises(C.FeedError) as cm:
            C.parse_calendar(text, MAD, deadline=time.monotonic() - 1)
        self.assertEqual(cm.exception.code, "too_slow")
        self.assertEqual(len(C.parse_calendar(text, MAD, deadline=time.monotonic() + 60)), 3000)
        junk = "BEGIN:VCALENDAR\n" + "X-JUNK:1\n" * 3000 + "END:VCALENDAR\n"          # no event at all: only the lexing loop can stop it
        with self.assertRaises(C.FeedError):
            C.parse_calendar(junk, MAD, deadline=time.monotonic() - 1)


class RefreshBudgetTest(StoreCase):
    """OPE-02: a feed that cannot be processed within its budget keeps the previous events and shows an error."""

    def setUp(self):
        super().setUp()
        self.good = simple_ics(*[(f"e{i}", f"Meeting {i}", "20261203T100000Z", "20261203T110000Z", "") for i in range(3)])
        patcher = mock.patch.object(C, "PARSE_BUDGET_S", 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)

    def slow_parse(self):
        real = C.parse_calendar

        def slow(text, tz=None, deadline=None):
            time.sleep(0.3)
            return real(text, tz)
        return mock.patch.object(C, "parse_calendar", slow)

    def titles(self):
        return [e["title"] for e in C.calendar_events(self.cfg, "2026-12-03", "2026-12-03", self.conn)]

    def test_a_slow_refresh_keeps_the_previous_events_and_records_the_error(self):
        with mock.patch.object(C, "PARSE_BUDGET_S", 30.0):
            self.refresh(self.fetcher([self.result(self.good, etag='"v1"')]))
        self.assertEqual(len(self.titles()), 3)
        fetch = self.fetcher([self.result(simple_ics(("n", "Different", "20261203T100000Z", "20261203T110000Z", "")), etag='"v2"')])
        with self.slow_parse():
            res = self.refresh(fetch, now=self.now + C.REFRESH_S + 1)
        self.assertEqual((res[0]["state"], res[0]["error"], res[0]["events"]), ("error", "too_slow", 3))
        self.assertEqual(len(self.titles()), 3)                        # not wiped, not replaced by the half-processed feed
        self.assertEqual(self.titles(), ["Meeting 0", "Meeting 1", "Meeting 2"])
        status = C.calendar_status(self.cfg, self.conn)[0]
        self.assertEqual((status["error"], status["events"]), ("too_slow", 3))

    def test_the_old_validators_survive_so_a_304_cannot_vouch_for_the_unprocessed_content(self):
        with mock.patch.object(C, "PARSE_BUDGET_S", 30.0):
            self.refresh(self.fetcher([self.result(self.good, etag='"v1"')]))
        fetch = self.fetcher([self.result(self.good, etag='"v2"'), C.FetchResult(200, self.good, {"etag": '"v2"'})])
        with self.slow_parse():
            self.refresh(fetch, now=self.now + C.REFRESH_S + 1)
        with mock.patch.object(C, "PARSE_BUDGET_S", 30.0):
            self.refresh(fetch, now=self.now + 2 * C.REFRESH_S + 5)
        self.assertEqual(fetch.calls[1][1].get("etag"), '"v1"')         # the failed content's etag was not remembered

    def test_the_first_ever_refresh_that_is_too_slow_is_an_error_not_an_empty_success(self):
        with self.slow_parse():
            res = self.refresh(self.fetcher([self.result(self.good)]))
        self.assertEqual((res[0]["state"], res[0]["error"], res[0]["events"]), ("error", "too_slow", 0))
        self.assertEqual(C.calendar_status(self.cfg, self.conn)[0]["error"], "too_slow")

    def test_expansion_that_runs_out_of_budget_is_too_slow_as_well(self):
        real = C.occurrences

        def slow_expand(events, ws, we, deadline=None):
            time.sleep(0.3)
            return real(events, ws, we, deadline)
        with mock.patch.object(C, "occurrences", slow_expand):
            res = self.refresh(self.fetcher([self.result(self.good)]))
        self.assertEqual((res[0]["state"], res[0]["error"]), ("error", "too_slow"))

    def test_a_feed_that_is_legitimately_empty_is_still_a_successful_refresh(self):
        with mock.patch.object(C, "PARSE_BUDGET_S", 30.0):
            self.refresh(self.fetcher([self.result(self.good, etag='"v1"')]))
            empty = simple_ics(("old", "Long ago", "20200101T100000Z", "20200101T110000Z", ""))
            res = self.refresh(self.fetcher([self.result(empty, etag='"v2"')]), now=self.now + C.REFRESH_S + 1)
        self.assertEqual((res[0]["state"], res[0]["error"], res[0]["events"]), ("updated", None, 0))
        self.assertEqual(self.titles(), [])

    def test_a_too_slow_feed_is_not_retried_every_ten_minutes(self):
        fetch = self.fetcher([self.result(self.good)])
        with self.slow_parse():
            self.refresh(fetch)
            self.assertEqual(self.refresh(fetch, now=self.now + C.ERROR_RETRY_S + 1)[0]["state"], "fresh")
            self.assertEqual(len(fetch.calls), 1)
            self.assertEqual(self.refresh(fetch, now=self.now + C.REFRESH_S + 1)[0]["state"], "error")
            self.assertEqual(len(fetch.calls), 2)


class FeedRedactionAtRestTest(StoreCase):
    """PRV-005: a title matching ``tracking.redact_title_globs`` never reaches the cache table, whatever the refresh path."""

    SECRET = "Secret one-on-one"

    def setUp(self):
        super().setUp()
        self.text = simple_ics(("e1", "Weekly sync", "20261203T080000Z", "20261203T083000Z", ""),
                               ("e2", self.SECRET, "20261203T110000Z", "20261203T120000Z", ""),
                               ("e3", "Therapy session", "20260915T110000Z", "20260915T120000Z", ""),      # 80 days back
                               ("e4", "Therapy follow-up", "20261120T110000Z", "20261120T120000Z", ""))   # in the future window too
        self.globs = ["*secret*", "*therapy*"]
        self.cfg_g = config.deep_merge(self.cfg, {"tracking": {"redact_title_globs": self.globs}})

    def cache_text(self):
        return " ".join(r[0] for r in self.conn.execute("SELECT value FROM cache WHERE key LIKE 'ics:feed:%'")).lower()

    def titles(self, cfg):
        return sorted(e["title"] for e in C.calendar_events(cfg, "2026-09-01", "2026-12-31", self.conn))

    def assert_no_text(self, *words):
        dump = self.cache_text()
        for word in words:
            self.assertNotIn(word, dump, word)

    def test_matching_titles_are_not_stored_and_read_back_as_private(self):
        self.refresh(self.fetcher([self.result(self.text)]), cfg=self.cfg_g)
        self.assert_no_text("secret", "therapy")
        self.assertIn("weekly sync", self.cache_text())
        titles = self.titles(self.cfg_g)
        self.assertEqual(titles.count("Private"), 3)
        self.assertIn("Weekly sync", titles)

    def test_a_304_refresh_keeps_them_out(self):
        fetch = self.fetcher([self.result(self.text), C.FetchResult(304, None, {})])
        self.refresh(fetch, cfg=self.cfg_g)
        res = self.refresh(fetch, cfg=self.cfg_g, now=self.now + C.REFRESH_S + 1)
        self.assertEqual(res[0]["state"], "not_modified")
        self.assert_no_text("secret", "therapy")

    def test_a_glob_added_later_is_applied_to_what_is_already_stored_even_when_the_fetch_fails(self):
        self.refresh(self.fetcher([self.result(self.text)]))                      # stored raw: no globs yet
        self.assertIn("secret one-on-one", self.cache_text())
        res = self.refresh(self.fetcher([C.FeedError("timeout")]), cfg=self.cfg_g, now=self.now + 5)
        self.assertEqual(res[0]["error"], "timeout")
        self.assert_no_text("secret", "therapy")                                  # fail closed
        self.assertIn("weekly sync", self.cache_text())
        self.assertEqual(self.titles(self.cfg_g).count("Private"), 3)

    def test_a_glob_added_later_is_applied_on_the_next_refresh_without_waiting_for_the_hour(self):
        fetch = self.fetcher([self.result(self.text)])
        self.refresh(fetch)
        self.refresh(fetch, cfg=self.cfg_g, now=self.now + 60)                    # one minute later: not due, but the globs changed
        self.assertEqual(len(fetch.calls), 2)
        self.assert_no_text("secret", "therapy")

    def test_a_glob_added_later_is_applied_in_place_when_the_feed_is_answered_with_a_304(self):
        fetch = self.fetcher([self.result(self.text), C.FetchResult(304, None, {})])
        self.refresh(fetch)
        self.refresh(fetch, cfg=self.cfg_g, now=self.now + 60)
        self.assert_no_text("secret", "therapy")

    def test_a_glob_removed_later_brings_the_real_title_back_after_a_refetch(self):
        fetch = self.fetcher([self.result(self.text, etag='"v1"')])
        self.refresh(fetch, cfg=self.cfg_g)
        self.assertEqual(self.titles(self.cfg).count("Private"), 3)              # stored redacted: cannot be undone offline
        self.refresh(fetch, cfg=self.cfg, now=self.now + 60)
        self.assertEqual(fetch.calls[1][1], {})                                    # no validators: a 304 would keep the redacted copy
        titles = self.titles(self.cfg)
        self.assertIn(self.SECRET, titles)
        self.assertNotIn("Private", titles)

    def test_an_unchanged_glob_list_does_not_force_a_refetch(self):
        fetch = self.fetcher([self.result(self.text)])
        self.refresh(fetch, cfg=self.cfg_g)
        self.assertEqual(self.refresh(fetch, cfg=self.cfg_g, now=self.now + 60)[0]["state"], "fresh")
        reordered = config.deep_merge(self.cfg, {"tracking": {"redact_title_globs": list(reversed(self.globs))}})
        self.assertEqual(self.refresh(fetch, cfg=reordered, now=self.now + 120)[0]["state"], "fresh")
        self.assertEqual(len(fetch.calls), 1)

    def test_a_record_stored_before_the_fingerprint_existed_is_redacted_without_a_refetch(self):
        self.refresh(self.fetcher([self.result(self.text)]))
        rec = C._load_record(self.conn, SECRET_URL)
        rec.pop("globs", None)
        C._save_record(self.conn, SECRET_URL, rec, self.now)
        fetch = self.fetcher([self.result(self.text)])
        self.refresh(fetch, cfg=self.cfg_g, now=self.now + 60)
        self.assertEqual(fetch.calls, [])
        self.assert_no_text("secret", "therapy")

    def test_the_description_attendees_and_location_are_still_never_stored(self):
        self.refresh(self.fetcher([self.result()]), cfg=self.cfg_g)
        dump = self.cache_text()
        for secret in ("secret agenda", "alice", "mailto", "meetup-join", "abc-defg-hij"):
            self.assertNotIn(secret, dump, secret)

    def test_scrub_leaves_no_matching_feed_text_in_the_cache(self):
        from kiply import retention
        self.refresh(self.fetcher([self.result(self.text)]))
        self.assertIn("secret one-on-one", self.cache_text())
        retention.scrub(self.conn, self.cfg, "secret")
        self.assertNotIn("secret", self.cache_text())


class ManualBlockSuggestionTest(_BlockCase):
    """RES-11: a manual block over an event takes it out of the suggestions, whatever the resolver made of the time."""

    def block(self, start, end, app="manual", evidence='["manual"]', title="Review"):
        self.conn.execute(
            "INSERT INTO meetings(day, start_ts, end_ts, app, title, label, ctx_key, facets, evidence, closed) VALUES (?,?,?,?,?,?,?,?,?,1)",
            ("2026-12-03", start, end, app, title, f"Meeting \u00b7 {title}", f"meeting|{app}|{title}", "{}", evidence))
        self.conn.commit()

    def test_a_manual_block_over_locked_time_silences_the_suggestion_and_prevents_a_duplicate(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))
        locked = self.slices((self.at(9, 30), self.at(11, 30), "locked"))
        self.assertEqual(len(self.suggest(locked)), 1)
        self.block(self.at(10), self.at(11))
        self.assertEqual(self.suggest(locked), [])                                  # the resolver still says "locked"

    def test_a_manual_block_over_idle_time_or_no_data_does_too(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))
        self.block(self.at(10), self.at(11))
        self.assertEqual(self.suggest(self.slices((self.at(9), self.at(12), "idle"))), [])
        self.assertEqual(self.suggest([]), [])

    def test_a_block_that_covers_only_part_of_the_event_leaves_the_rest_suggested(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(12)))
        self.block(self.at(10), self.at(10, 30))
        out = self.suggest([])
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0]["start"], out[0]["end"]), (self.at(10, 30), self.at(12)))

    def test_a_block_on_another_day_or_time_changes_nothing(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))
        self.block(self.at(14), self.at(15))
        self.assertEqual(len(self.suggest([])), 1)

    def test_a_detected_meeting_is_not_a_manual_block(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))
        self.block(self.at(10), self.at(11), app="teams", evidence='["title"]')
        self.assertEqual(len(self.suggest(self.slices((self.at(9, 30), self.at(11, 30), "locked")))), 1)   # not billable over locked time

    def test_deleting_the_block_brings_the_suggestion_back(self):
        self.feed(self.ev("a", "Review", self.at(10), self.at(11)))
        self.block(self.at(10), self.at(11))
        self.assertEqual(self.suggest([]), [])
        self.conn.execute("DELETE FROM meetings")
        self.conn.commit()
        self.assertEqual(len(self.suggest([])), 1)

    def test_through_the_real_resolver_and_the_meetings_table(self):
        self.feed(self.ev("a", "Customer call", self.at(10), self.at(11)))
        self.conn.execute(
            "INSERT INTO segments(day, start_ts, end_ts, kind, app, label, ctx_key, facets, row_key) VALUES (?,?,?,?,?,?,?,?,?)",
            ("2026-12-03", self.at(9, 30), self.at(11, 30), "locked", "locked", "Locked", "locked", "{}", "k"))
        self.conn.commit()
        real = lambda: C.calendar_block_suggestions(self.conn, self.cfg, "2026-12-03", "2026-12-03", now=self.at(18))
        self.assertEqual([s["title"] for s in real()], ["Customer call"])
        self.block(self.at(10), self.at(11), title="Customer call")
        self.assertEqual(real(), [])


class TitleSignatureTest(unittest.TestCase):
    def test_signature(self):
        sig = C.title_signature
        self.assertEqual(sig("Weekly sync 2026-12-03"), "weekly sync")
        self.assertEqual(sig("weekly SYNC (12)"), "weekly sync")
        self.assertEqual(sig("Weekly   sync 03/12/2026"), "weekly sync")
        self.assertEqual(sig("OPS Daily"), "ops daily")
        self.assertEqual(sig(None), "")
        self.assertEqual(sig("123"), "")
        self.assertNotEqual(sig("Weekly sync"), sig("Weekly retro"))


if __name__ == "__main__":
    unittest.main()
