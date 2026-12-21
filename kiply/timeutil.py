"""Time helpers shared by every module.

All timestamps in the database are Unix seconds (float, UTC epoch). "Days" are local calendar
dates formatted ``YYYY-MM-DD`` using the machine's local timezone (DST aware). Tests can change the
timezone with ``os.environ["TZ"] = ...; time.tzset()``.
"""

from __future__ import annotations

import datetime as _dt
import time as _time
from typing import Iterator


def q(ts: float) -> float:
    """Quantise a timestamp to 1 ms (every stored timestamp goes through this)."""
    return round(ts, 3)


def local_day(ts: float) -> str:
    """Local calendar date (YYYY-MM-DD) of a Unix timestamp."""
    return _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def local_iso(ts: float) -> str:
    """Local time of a Unix timestamp with its UTC offset, to the second (``2026-10-25T02:30:00+01:00``): the hour
    that a DST fall-back repeats is told apart by the offset."""
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_day(day: str) -> _dt.date:
    return _dt.datetime.strptime(day, "%Y-%m-%d").date()


def day_bounds(day: str) -> tuple[float, float]:
    """(start_ts, end_ts) of a local day: ``[start, end)``. Handles 23h/25h DST days."""
    d = parse_day(day)
    start = _dt.datetime.combine(d, _dt.time.min).timestamp()
    end = _dt.datetime.combine(d + _dt.timedelta(days=1), _dt.time.min).timestamp()
    return start, end


def next_midnight(ts: float) -> float:
    """First local midnight strictly after ``ts``."""
    return day_bounds(local_day(ts))[1]


def iter_days(day_from: str, day_to: str) -> Iterator[str]:
    """Inclusive range of local days."""
    d = parse_day(day_from)
    end = parse_day(day_to)
    while d <= end:
        yield d.strftime("%Y-%m-%d")
        d += _dt.timedelta(days=1)


def is_weekend(day: str) -> bool:
    return parse_day(day).weekday() >= 5


def today() -> str:
    return local_day(_time.time())


def add_days(day: str, n: int) -> str:
    return (parse_day(day) + _dt.timedelta(days=n)).strftime("%Y-%m-%d")


def local_tz_name() -> str:
    """Best-effort IANA-ish timezone name for display."""
    try:
        name = _dt.datetime.now().astimezone().tzname()
        link = "/etc/localtime"
        import os

        if os.path.islink(link):
            target = os.path.realpath(link)
            marker = "/zoneinfo/"
            if marker in target:
                return target.split(marker, 1)[1]
        return name or "local"
    except Exception:  # pragma: no cover - display only
        return "local"
