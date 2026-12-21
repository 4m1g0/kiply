"""The tracking schedule (``tracking.schedule``, docs/SPEC.md section 5.1): the hours of the week in which samples are recorded.

Off by default. When it is on, a sample that arrives outside the schedule is treated exactly like one that arrives during a
pause: nothing is stored, the open rows end where they are, and ``/api/status`` (and every ingest answer) reports the pause
with ``paused_until`` = the moment recording starts again and ``pause_reason: "schedule"``. The sessionizer owns that gate
(``Sessionizer._is_paused``); this module is only the shape, the validation and the arithmetic.

Shape (``config.DEFAULTS``)::

    {"enabled": false, "days": ["mon", "tue", "wed", "thu", "fri"], "start": "08:00", "end": "19:00"}

* ``days`` are the days a period STARTS on (``mon`` .. ``sun``); at least one while ``enabled``.
* ``start`` / ``end`` are local wall-clock times ``HH:MM`` (24-hour clock). A period runs from ``start`` (inclusive) to ``end``
  (exclusive). When ``end`` is not after ``start`` the period crosses midnight and ends on the next day: ``22:00`` to
  ``06:00`` with ``days: ["mon"]`` is Monday 22:00 to Tuesday 06:00. ``start == end`` is a whole 24 hours (``00:00`` to
  ``00:00`` = the listed days, all day).
* DST: the schedule follows the wall clock. A start inside the hour the clock skips begins when the clock jumps past it (an
  ``02:30`` start begins at 03:00 that night); in the hour the clock repeats, a minute is inside or outside both times.
"""

from __future__ import annotations

import datetime as _dt
import math
import re
import time
from dataclasses import dataclass
from typing import Any

DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # index = datetime.weekday() = struct_time.tm_wday
DEFAULT: dict[str, Any] = {"enabled": False, "days": ["mon", "tue", "wed", "thu", "fri"], "start": "08:00", "end": "19:00"}
KEYS = frozenset(DEFAULT)
SCAN_DAYS = 8  # next_start looks this far ahead: one week plus the day a period crossing midnight started on

_HHMM = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


class ScheduleError(ValueError):
    """A schedule (or a time of day) that cannot be used; the message names the field, never more than that."""


@dataclass(frozen=True)
class Schedule:
    days: frozenset[int]  # 0 = Monday
    start: int            # minutes after local midnight
    end: int


def hhmm_minutes(value: Any, name: str = "time") -> int:
    """``"18:30"`` -> 1110. Raises :class:`ScheduleError` for anything but a 24-hour ``HH:MM``."""
    m = _HHMM.fullmatch(value) if isinstance(value, str) else None
    if m is None:
        raise ScheduleError(f'{name} must be a time like "08:00" (24-hour clock, HH:MM)')
    return int(m.group(1)) * 60 + int(m.group(2))


def check(value: Any, base: dict | None = None) -> dict:
    """The canonical form of a schedule (a new dict). ``value`` may leave fields out: they are taken from ``base`` (the current
    schedule; :data:`DEFAULT` when None). Raises :class:`ScheduleError`."""
    if not isinstance(value, dict):
        raise ScheduleError("must be an object with enabled, days, start and end")
    unknown = sorted(str(k) for k in value if k not in KEYS)
    if unknown:
        raise ScheduleError(f"unknown field {unknown[0][:40]!r} (allowed: enabled, days, start, end)")
    merged = {**(base if isinstance(base, dict) else DEFAULT), **value}
    enabled = merged.get("enabled")
    if not isinstance(enabled, bool):
        raise ScheduleError("enabled must be true or false")
    days = merged.get("days")
    if not isinstance(days, list) or len(days) > 7 or not all(isinstance(d, str) for d in days):
        raise ScheduleError("days must be a list of day names: " + ", ".join(DAY_NAMES))
    wanted = set()
    for d in days:
        if d not in DAY_NAMES:
            raise ScheduleError(f"days: {d[:20]!r} is not one of " + ", ".join(DAY_NAMES))
        wanted.add(d)
    if enabled and not wanted:
        raise ScheduleError("days: choose at least one day (a schedule without days would record nothing)")
    start = hhmm_minutes(merged.get("start"), "start")
    end = hhmm_minutes(merged.get("end"), "end")
    return {"enabled": enabled, "days": [d for d in DAY_NAMES if d in wanted],
            "start": f"{start // 60:02d}:{start % 60:02d}", "end": f"{end // 60:02d}:{end % 60:02d}"}


def from_value(value: Any) -> Schedule | None:
    """The schedule to apply, or None when it is off (or unusable: ``config.validate`` refuses such a file, so this is only
    a guard and never stops tracking)."""
    if not isinstance(value, dict) or value.get("enabled") is not True:
        return None
    try:
        canon = check(value, DEFAULT)
    except ScheduleError:
        return None
    return Schedule(frozenset(DAY_NAMES.index(d) for d in canon["days"]), hhmm_minutes(canon["start"]), hhmm_minutes(canon["end"]))


def inside(s: Schedule, ts: float) -> bool:
    """Whether the instant ``ts`` lies inside a period of the schedule (by the local wall clock at that instant)."""
    lt = time.localtime(ts)
    minute = lt.tm_hour * 60 + lt.tm_min
    wd = lt.tm_wday
    if s.start < s.end:
        return wd in s.days and s.start <= minute < s.end
    # crosses midnight (or start == end: 24 hours): the evening of a listed day, or the morning after one
    return (wd in s.days and minute >= s.start) or ((wd - 1) % 7 in s.days and minute < s.end)


def next_start(s: Schedule, ts: float) -> float | None:
    """The first instant at or after ``ts`` that is inside the schedule (``ts`` itself when it is inside), or None when there
    is none within :data:`SCAN_DAYS` (only an empty schedule, which ``check`` refuses).

    Walks the minute boundaries: every real time zone offset is a whole number of minutes, so the answer of :func:`inside` is
    the same for a whole epoch minute and can only change at one of them. That keeps this exact on DST days (it never has to
    turn a wall-clock time back into an instant) at the cost of at most ``SCAN_DAYS * 1440`` cheap calls; the sessionizer
    caches the answer until it is reached."""
    if inside(s, ts):
        return ts
    t = (math.floor(ts / 60) + 1) * 60
    for _ in range(SCAN_DAYS * 1440):
        if inside(s, t):
            return float(t)
        t += 60
    return None


def covers_day(s: Schedule, day: str) -> bool:
    """Whether a period of the schedule starts on the local day ``day`` (``YYYY-MM-DD``)."""
    return _dt.date.fromisoformat(day).weekday() in s.days
