"""Shared helpers of the enrich package: text hygiene, size caps, bounded caches, clocks.

Everything that reaches a facet, a ctx_key or a label goes through :func:`clean` first, so the rest of
the package can assume NUL-free, control-free, bidi-free, surrogate-free text of bounded length. The
caps exist because rules validate clause values (<= 200 chars) and because a hostile window title
(1 MB, RTL overrides, NULs) must never reach a regex, SQLite or the UI unbounded.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from typing import Any, Callable

MAX_RAW = 4096  # hard cap applied before any regex touches foreign text
MAX_TITLE = 512  # CONTRACT: the daemon truncates titles to 512 characters
MAX_VALUE = 200  # facet values that can end up in a clause (rules validate <= 200)
MAX_URL = 400
MAX_IDENT = 100  # wm_class / app_id

# Whitespace-like controls become a space; the remaining controls, surrogates (lone ones break SQLite
# and utf-8 encoding), bidi overrides/isolates and zero-width characters are dropped outright (they
# can be used to make a stored label read differently from what it is).
_TO_SPACE = re.compile("[\t\n\r\x0b\x0c\x85  ]")
_DROP = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff­؜᠎​-‏‪-‮⁠-⁯﻿]")

# --------------------------------------------------------------------------- clocks (patchable in tests)

_wall: Callable[[], float] = time.time
_mono: Callable[[], float] = time.monotonic


def wall() -> float:
    return _wall()


def mono() -> float:
    return _mono()


def set_clocks(wall_fn: Callable[[], float] | None = None, mono_fn: Callable[[], float] | None = None) -> None:
    """Replace the clocks (tests only). ``None`` restores the real one."""
    global _wall, _mono
    _wall = wall_fn or time.time
    _mono = mono_fn or time.monotonic


# --------------------------------------------------------------------------- text hygiene


def clean(value: Any, limit: int = MAX_VALUE) -> str:
    """Return ``value`` as safe single-line text of at most ``limit`` characters ("" for non-str)."""
    if not isinstance(value, str):
        return ""
    if len(value) > MAX_RAW:
        value = value[:MAX_RAW]
    value = _TO_SPACE.sub(" ", value)
    value = _DROP.sub("", value)
    value = " ".join(value.split())
    if len(value) > limit:
        value = value[:limit].rstrip()
    return value


_CTRL = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff\u2028\u2029]")


def safe_text(value: Any, limit: int = MAX_RAW) -> str | None:
    """The text itself (no whitespace collapsing) or None when it is not a str, too long or holds control
    characters. Used where the exact characters matter (filesystem paths)."""
    if not isinstance(value, str) or len(value) > limit or _CTRL.search(value):
        return None
    return value


def safe_path(value: Any) -> str | None:
    """An absolute path without control characters, or None."""
    text = safe_text(value, 4096)
    return text if text and text.startswith("/") else None


def cap(value: str, limit: int = MAX_VALUE) -> str:
    return value if len(value) <= limit else value[:limit].rstrip()


def clean_list(value: Any, limit: int = 500, item_limit: int = 2048) -> list[str]:
    """Defensive read of a config list of strings (anything else is ignored)."""
    out: list[str] = []
    if isinstance(value, (list, tuple)):
        for item in value[:limit]:
            if isinstance(item, str):
                item = item.strip()
                if item:
                    out.append(item[:item_limit])
    return out


def ascii_fold(text: str) -> str:
    """Lower-case and strip the common Latin accents (Incógnito -> incognito)."""
    import unicodedata

    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


# --------------------------------------------------------------------------- title_key (SPEC 5.1)

_SPINNERS = "⠀-⣿✳✶✻✽●○"  # braille, then the SPEC symbols
_SPINNER_RE = re.compile(f"[{_SPINNERS}]")
_LEAD_COUNT_RE = re.compile(r"^\(\d+\+?\)\s*")
_TRAIL_CLOCK_RE = re.compile(r"\s+\d{1,2}:\d{2}(?::\d{2})?$")
_EDGE_NOISE_LEAD_RE = re.compile(f"^[\\s{_SPINNERS}]+")
_EDGE_NOISE_TRAIL_RE = re.compile(f"[\\s{_SPINNERS}]+$")


def title_key(title: Any) -> str:
    """Row-identity normalisation of a window title (SPEC 5.1): spinner glyphs, a leading ``(n)``
    unread counter and trailing clock tokens must not make two samples of the same screen look
    different. Idempotent; never raises."""
    if not isinstance(title, str):
        return ""
    t = _SPINNER_RE.sub(" ", clean(title, MAX_TITLE))
    t = " ".join(t.split()).lower()
    previous = None
    while t != previous:
        previous = t
        t = _LEAD_COUNT_RE.sub("", t, count=1).strip()
        t = _TRAIL_CLOCK_RE.sub("", t, count=1).strip()
    return t


def stable_fragment(title: Any, limit: int = MAX_VALUE) -> str:
    """The title with volatile ends trimmed (spinner glyphs, leading counter, trailing clock), as a
    true substring of the cleaned title so that a ``contains`` clause built from it matches the
    title it came from."""
    t = clean(title, MAX_TITLE)
    previous = None
    while t != previous:
        previous = t
        t = _EDGE_NOISE_LEAD_RE.sub("", t)
        t = _EDGE_NOISE_TRAIL_RE.sub("", t)
        t = _LEAD_COUNT_RE.sub("", t, count=1)
        t = _TRAIL_CLOCK_RE.sub("", t, count=1)
    return cap(t, limit)


# --------------------------------------------------------------------------- bounded TTL cache


class TTLCache:
    """Small thread-safe LRU + TTL cache. ``ttl`` in (monotonic) seconds; ``None`` values are cacheable
    (a negative lookup is information too), so ``get`` takes a sentinel default."""

    _MISSING = object()

    def __init__(self, ttl: float, maxsize: int) -> None:
        self.ttl = ttl
        self.maxsize = maxsize
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Any, default: Any = None) -> Any:
        with self._lock:
            item = self._data.get(key, self._MISSING)
            if item is self._MISSING:
                return default
            stamp, value = item  # type: ignore[misc]
            if mono() - stamp > self.ttl:
                del self._data[key]
                return default
            self._data.move_to_end(key)
            return value

    def has(self, key: Any) -> bool:
        return self.get(key, self._MISSING) is not self._MISSING

    def set(self, key: Any, value: Any) -> None:
        with self._lock:
            self._data[key] = (mono(), value)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


MISSING = TTLCache._MISSING

_realpath_cache = TTLCache(ttl=60.0, maxsize=512)


def realpath(path: str) -> str:
    """``os.path.realpath`` behind a short TTL cache (a home such as /home/rlee@corp.example can be a symlink to
    /home/rlee, so every stored path must be resolved, and syscalls are not free on a hot path)."""
    import os

    hit = _realpath_cache.get(path, MISSING)
    if hit is not MISSING:
        return hit
    try:
        resolved = os.path.realpath(path)
    except (OSError, ValueError):
        resolved = path
    _realpath_cache.set(path, resolved)
    return resolved


def reset_caches() -> None:
    _realpath_cache.clear()
