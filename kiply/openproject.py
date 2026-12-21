"""OpenProject REST API v3 client (standard library only).

This module is the ONLY code in Kiply that talks to OpenProject, and it is the only one that holds
the API key.  Design rules (docs/SPEC.md section 8.13):

* Everything is GET except exactly one POST (``create_time_entry``).  A single ``_request`` method gates
  every call: GET on ``/api/v3/...`` paths, POST only on exactly ``/api/v3/time_entries``.
* ``create_time_entry`` cannot be called without a :class:`PushApproval`, a single-use token that only
  ``pushplan.execute_plan`` mints after every safety check.  Nothing else in the code base can write.
* Transport is hardened: no redirects (urllib would re-send the Authorization header), no proxies, the
  system CA store with hostname verification, the base URL validated through ``config.validate_base_url``
  (trusted host, https; plain http only for loopback with ``KIPLY_ALLOW_INSECURE_OP=1``), a response
  size cap, per-operation and total time budgets.  The key goes only to the saved base URL.
* Failure is loud and typed.  Anything that cannot be verified raises (cap, scope, pagination); callers
  turn that into blocked entries.  A POST whose outcome cannot be proven (timeout, dropped connection,
  5xx, unparsable body) raises :class:`OPAmbiguousError`, never a plain network error, so nobody retries it.
* The API key never appears in an exception message, ``repr`` or log line.  Messages carry only the
  HTTP status and OpenProject's own message (control characters stripped, truncated to 300 characters),
  and the key and its base64 form are scrubbed from that text in case a server echoes them.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from math import ceil
from typing import Any, Callable, Iterable

from . import __version__, config

log = logging.getLogger("kiply.openproject")

API_PREFIX = "/api/v3"
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_TIMEOUT_S = 30.0
MAX_MESSAGE_CHARS = 300
TIME_ENTRIES_PATH = API_PREFIX + "/time_entries"
SCOPE_TTL_S = 600.0  # SPEC 4.4: scope cached 10 minutes
SHORT_TTL_S = 600.0
DAY_TTL_S = 24 * 3600.0
KEY_HIT_TTL_S = 24 * 3600.0  # SPEC 12.1: key resolution hits 24 h, misses 1 h
KEY_MISS_TTL_S = 3600.0
_TOTAL_BUDGET_FACTOR = 3.0  # a response may take at most this many per-operation timeouts overall
_RETRY_STATUSES = (429, 502, 503, 504)
_DEFINITIVE_POST_STATUSES = (400, 401, 403, 404, 409, 422)  # SPEC 8.9: everything else is "unknown"
PAGE_SIZE_ENTRIES = 500
PAGE_SIZE_MAX = 1000

# What the picker needs from a work package collection; logTime is not selectable.
_WP_SELECT = ("total,count,pageSize,offset,elements/id,elements/displayId,elements/subject,elements/dueDate,"
              "elements/status,elements/type,elements/project,elements/assignee")

# All patterns are used with fullmatch (``$`` would accept a trailing newline) and ASCII digits only.
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]{0,9}-[0-9]{1,9}")
_API_KEY_RE = re.compile(r"[\x21-\x7e]{1,256}")
_PATH_RE = re.compile(r"/api/v3/[A-Za-z0-9._~!$&'()*+,;=:@%/\-]*(\?[A-Za-z0-9._~!$&'()*+,;=:@%/?\-]*)?")
_DURATION_RE = re.compile(
    r"P(?:([0-9]+)D)?(?:T(?:([0-9]+(?:\.[0-9]+)?)H)?(?:([0-9]+(?:\.[0-9]+)?)M)?(?:([0-9]+(?:\.[0-9]+)?)S)?)?")
_DATETIME_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?(Z|[+-][0-9]{2}:?[0-9]{2})?")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")
_ID_TAIL_RE = re.compile(r"/([0-9]+)\Z")
_DIGITS_RE = re.compile(r"[0-9]+")

# Activity names never offered as a push target (time off, not work).
_NEVER_OFFER_ACTIVITY_NAMES = frozenset({"holiday"})
# Name based activity preference when nothing else tells, most preferred first.
_DEFAULT_ACTIVITY_NAME_HINTS = ("engineering", "software development")
# Activities have no list endpoint, so they are discovered by probing ``/time_entries/activities/<id>`` (OPE-09):
# the ids between the activities seen in my own entries (consecutive seeds closer than the gap form one cluster),
# then outwards from both ends until a whole window of ids holds no activity; with no seed at all a wide range once.
_ACTIVITY_CLUSTER_GAP = 12
_ACTIVITY_PROBE_WINDOW = 4
_ACTIVITY_EXPAND_MAX = 40  # ids probed beyond one end of a cluster, at most
_ACTIVITY_PROBE_FALLBACK = 200  # one-off, cached 24 h (negatives too)
_PROBE_CONCURRENCY = 4  # bulk jobs run at most 4 requests at once ...
_PROBE_SPACING_S = 0.03  # ... starting at least 30 ms apart


# --------------------------------------------------------------------------- errors


class OPError(Exception):
    """Base class.  ``status`` is the HTTP status (or None), ``code`` the OpenProject errorIdentifier suffix."""

    def __init__(self, message: str = "", *, status: int | None = None, code: str | None = None,
                 details: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details if details is not None else {}

    @property
    def message(self) -> str:
        return str(self)


class OPAuthError(OPError):
    """401: missing, revoked or malformed key (OpenProject does not distinguish them)."""


class OPPermissionError(OPError):
    """403."""


class OPNotFound(OPError):
    """404 (unknown or invisible resource, indistinguishable)."""


class OPQueryError(OPError):
    """400: a bad request.  On a GET this is a client bug; on the POST it is a definitive refusal."""


class OPConflictError(OPError):
    """409."""


class OPValidationError(OPError):
    """422; ``details`` is a list of ``{"attribute", "code", "message"}``."""


class OPNetworkError(OPError):
    """Transport problem or unusable answer to a GET: the outcome of a read is simply unknown."""


class OPAmbiguousError(OPError):
    """A POST whose outcome cannot be proven: the entry may or may not exist.  NEVER retry blindly."""


class OPApprovalError(OPError):
    """create_time_entry called without (or with a mismatching / spent) PushApproval.  Nothing was sent."""


class OPRequestRefused(OPError):
    """The request gate refused a method/path combination.  Nothing was sent."""


# Errors that prove the server did not create the entry.
DEFINITIVE_POST_FAILURES = (OPQueryError, OPAuthError, OPPermissionError, OPNotFound, OPConflictError,
                            OPValidationError, OPApprovalError, OPRequestRefused)


# --------------------------------------------------------------------------- small pure helpers


def parse_iso_duration_seconds(text: str) -> Fraction:
    """ISO-8601 duration -> exact seconds.  Accepts ``P[nD]T[nH][nM][nS]`` with decimals (work package
    aggregates use ``D`` = 24 h).  Anything else raises ``ValueError`` (never treated as zero)."""
    if not isinstance(text, str):
        raise ValueError("duration must be a string")
    m = _DURATION_RE.fullmatch(text)
    if not m or not any(g is not None for g in m.groups()):
        raise ValueError("unparsable duration")
    days, hours, minutes, seconds = (Fraction(g) if g is not None else Fraction(0) for g in m.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def format_iso_duration(minutes: int) -> str:
    """Whole-minute ISO duration for the POST body: ``PT1H15M``, ``PT45M``, ``PT2H``."""
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not (1 <= minutes <= 1440):
        raise ValueError("minutes must be an integer in 1..1440")
    h, m = divmod(minutes, 60)
    if h and m:
        return f"PT{h}H{m}M"
    return f"PT{h}H" if h else f"PT{m}M"


def parse_iso_datetime(text: Any) -> float | None:
    """ISO-8601 date-time (as OpenProject emits it, usually UTC ``...Z``) -> epoch seconds; None if unusable."""
    if not isinstance(text, str):
        return None
    m = _DATETIME_RE.fullmatch(text.strip())
    if not m:
        return None
    y, mo, d, hh, mi, ss = (int(m.group(i)) for i in range(1, 7))
    frac = float("0." + m.group(7)) if m.group(7) else 0.0
    tz = m.group(8)
    try:
        if tz in (None, "Z"):
            offset = timedelta(0)
        else:
            sign = 1 if tz[0] == "+" else -1
            digits = tz[1:].replace(":", "")
            offset = sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
        moment = datetime(y, mo, d, hh, mi, ss, tzinfo=timezone.utc) - offset
    except ValueError:
        return None
    return moment.timestamp() + frac


def _check_day(day: Any) -> str:
    if not isinstance(day, str) or not _DAY_RE.fullmatch(day):
        raise ValueError("day must be YYYY-MM-DD")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("day must be a real calendar date") from exc
    return day


def _check_range(day_from: Any, day_to: Any) -> tuple[str, str]:
    a, b = _check_day(day_from), _check_day(day_to)
    if a > b:
        raise ValueError("day_from must not be after day_to")
    if (date.fromisoformat(b) - date.fromisoformat(a)).days > 400:
        raise ValueError("range too long")
    return a, b


def _json_param(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"))


def _clean_text(text: Any, limit: int = MAX_MESSAGE_CHARS) -> str:
    out = _CTRL_RE.sub(" ", str(text if text is not None else ""))
    out = re.sub(r"\s+", " ", out).strip()
    return out[:limit]


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _path_template(path: str) -> str:
    """Log-safe form of a request path: no query, numeric ids and work package keys replaced by placeholders
    (never log URLs, filters or identifiers of what the user is working on)."""
    parts = []
    for seg in path.split("?", 1)[0].split("/"):
        if _DIGITS_RE.fullmatch(seg):
            seg = "#"
        elif _KEY_RE.fullmatch(seg):
            seg = "KEY"
        parts.append(seg)
    return "/".join(parts)


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"invalid JSON constant {name}")


# --------------------------------------------------------------------------- push approval


class PushApproval:
    """Single-use capability required by ``create_time_entry``.

    Minted ONLY by ``pushplan.execute_plan`` (through ``mint_approval``) after the plan was validated, the
    ledger row was committed and the cap re-checked.  It records exactly what was approved; a call with
    different values, a second call, or a call after the TTL raises, so even a buggy caller cannot send
    something that was not approved or send the same approval twice."""

    __slots__ = ("plan_id", "entry_id", "push_id", "wp_id", "project_id", "user_id", "spent_on", "minutes",
                 "activity_id", "_expires", "_used", "_lock")
    TTL_S = 300.0

    def __init__(self, *, _mint: object, plan_id: str, entry_id: str, push_id: int, wp_id: int, project_id: int,
                 user_id: int, spent_on: str, minutes: int, activity_id: int | None):
        if _mint is not _MINT:
            raise OPApprovalError("a PushApproval can only be created by pushplan.execute_plan")
        self.plan_id = plan_id
        self.entry_id = entry_id
        self.push_id = push_id
        self.wp_id = wp_id
        self.project_id = project_id
        self.user_id = user_id
        self.spent_on = spent_on
        self.minutes = minutes
        self.activity_id = activity_id
        self._expires = time.monotonic() + self.TTL_S
        self._used = False
        self._lock = threading.Lock()

    def _consume(self, wp_id: Any, spent_on: Any, minutes: Any, activity_id: Any) -> None:
        with self._lock:
            if self._used:
                raise OPApprovalError("this approval was already used")
            if time.monotonic() > self._expires:
                raise OPApprovalError("this approval expired")
            if (wp_id, spent_on, minutes, activity_id) != (self.wp_id, self.spent_on, self.minutes, self.activity_id) \
                    or isinstance(wp_id, bool) or isinstance(minutes, bool):
                raise OPApprovalError("the request does not match what was approved")
            self._used = True

    def __repr__(self) -> str:
        return f"<PushApproval plan={self.plan_id[:6]}.. entry={self.entry_id} wp={self.wp_id}>"


_MINT = object()


def mint_approval(**kwargs: Any) -> PushApproval:
    """Used by ``pushplan.execute_plan`` only (kept as a function so tests can see the single entry point)."""
    return PushApproval(_mint=_MINT, **kwargs)


# --------------------------------------------------------------------------- transport


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """urllib re-sends the Authorization header to the redirect target: refuse every redirect instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - urllib hook
        try:
            fp.close()
        except Exception:  # pragma: no cover - best effort
            pass
        raise OPNetworkError("unexpected redirect", status=code)


def build_opener() -> urllib.request.OpenerDirector:
    """The only opener the client uses: no redirects, no proxies (environment included), verified TLS."""
    return urllib.request.build_opener(
        NoRedirectHandler,
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        urllib.request.ProxyHandler({}),
    )


class _Pacer:
    """Spaces the START of bulk requests ``spacing_s`` apart (the pool that calls it caps how many run at once)."""

    def __init__(self, spacing_s: float, clock: Callable[[], float], sleep: Callable[[float], None]):
        self._spacing = spacing_s
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            start = max(now, self._next)
            self._next = start + self._spacing
        if start > now:
            self._sleep(start - now)


class OpenProjectClient:
    """Read-only access to OpenProject plus the one guarded write.  Thread-safe (caches are locked)."""

    def __init__(self, base_url: str, api_key: str, timeout: float = 20, allowed_project_ids: Iterable[int] = (),
                 *, trusted_hosts: list[str] | None = None, retries: int = 2,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time):
        self._base = config.validate_base_url(base_url, trusted_hosts)  # raises ConfigError (untrusted host...)
        parts = urllib.parse.urlsplit(self._base)
        self._scheme, self._netloc, self._base_path = parts.scheme, parts.netloc.lower(), parts.path.rstrip("/")
        if not isinstance(api_key, str):
            raise OPAuthError("API key missing")
        key = api_key.strip()
        if not key:
            raise OPAuthError("API key missing")
        if not _API_KEY_RE.fullmatch(key):
            raise OPAuthError("API key has an invalid format")
        token = base64.b64encode(("apikey:" + key).encode("ascii")).decode("ascii")
        self.__auth = "Basic " + token
        self.__secrets = tuple({key, token, urllib.parse.quote(key, safe=""), urllib.parse.quote(token, safe="")})
        try:
            t = float(timeout)
        except (TypeError, ValueError):
            t = 20.0
        if t != t or t <= 0:
            t = 20.0
        self._timeout = min(t, MAX_TIMEOUT_S)
        roots: list[int] = []
        for pid in allowed_project_ids:
            if isinstance(pid, bool) or not isinstance(pid, int):
                raise ValueError("allowed_project_ids must be integers")
            roots.append(pid)
        self._roots = tuple(roots)
        self._retries = max(0, min(int(retries), 3))
        self._sleep = sleep
        self._clock = clock  # monotonic: cache expiry
        self._wall = wall_clock
        self._mono = time.monotonic
        self._opener = build_opener()
        self._lock = threading.RLock()
        self._catalogue_lock = threading.Lock()  # one activity discovery at a time: the others reuse its cache
        self._pacer = _Pacer(_PROBE_SPACING_S, self._mono, sleep)
        self._cache: dict[Any, tuple[float, Any]] = {}
        self._me: dict | None = None
        self._headers_base = {
            "Accept": "application/hal+json",
            "Accept-Encoding": "gzip",
            "User-Agent": f"kiply/{__version__}",
        }

    # ------------------------------------------------------------------ safe-by-construction object
    def __repr__(self) -> str:
        host = self._netloc.rsplit("@", 1)[-1]
        return f"<OpenProjectClient host={host}>"

    def __reduce__(self):
        raise TypeError("OpenProjectClient holds a secret and cannot be copied or pickled")

    @property
    def base_url(self) -> str:
        return self._base

    @property
    def timeout(self) -> float:
        return self._timeout

    # ------------------------------------------------------------------ cache helpers
    def _cache_get(self, key: Any) -> Any:
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and hit[0] > self._clock():
                return hit[1]
            if hit is not None:
                del self._cache[key]
        return None

    def _cache_put(self, key: Any, value: Any, ttl: float) -> None:
        with self._lock:
            self._cache[key] = (self._clock() + ttl, value)

    def clear_caches(self) -> None:
        with self._lock:
            self._cache.clear()
            self._me = None

    # ------------------------------------------------------------------ request gate and transport
    def _scrub(self, text: str) -> str:
        for secret in self.__secrets:
            if secret and secret in text:
                text = text.replace(secret, "***")
        return text

    def _clean_message(self, text: Any) -> str:
        return self._scrub(_clean_text(text, MAX_MESSAGE_CHARS * 2))[:MAX_MESSAGE_CHARS]

    def _check_request(self, method: str, path: str) -> None:
        """THE gate: GET on any /api/v3 path, POST only on exactly /api/v3/time_entries, nothing else."""
        if not isinstance(path, str) or not _PATH_RE.fullmatch(path):
            raise OPRequestRefused("request path refused")
        raw_path = path.split("?", 1)[0]
        if any(seg in (".", "..") for seg in urllib.parse.unquote(raw_path).split("/")):
            raise OPRequestRefused("request path refused")
        if method == "GET":
            return
        if method == "POST" and path == TIME_ENTRIES_PATH:
            return
        raise OPRequestRefused("request method refused")

    def _href_path(self, href: Any) -> str | None:
        """Path (``/api/v3/...``) of a ``_links`` href, or None when the href is not ours.  An absolute href is
        accepted only when scheme and host equal the base URL's; the host part is then dropped (we never follow
        a URL, we always rebuild ``base_url + path``)."""
        if not isinstance(href, str) or not href:
            return None
        try:
            parts = urllib.parse.urlsplit(href)
        except ValueError:
            return None
        if parts.scheme or parts.netloc:
            if parts.scheme != self._scheme or parts.netloc.lower() != self._netloc:
                return None
        path = parts.path
        if self._base_path and path.startswith(self._base_path + "/"):
            path = path[len(self._base_path):]
        if not path.startswith(API_PREFIX + "/"):
            return None
        return path

    def _href_id(self, link: Any) -> int | None:
        """Trailing integer id of a ``{"href": ...}`` link (None for null/foreign/non-numeric hrefs)."""
        if not isinstance(link, dict):
            return None
        path = self._href_path(link.get("href"))
        if path is None:
            return None
        m = _ID_TAIL_RE.search(path)
        return int(m.group(1)) if m else None

    def _roundtrip(self, req: urllib.request.Request) -> tuple[int, Any, bytes]:
        """One HTTP exchange.  Returns (status, headers, body) for ANY HTTP status; transport trouble raises
        OPNetworkError (with no URL or exception text, only a short reason)."""
        deadline = self._mono() + self._timeout * _TOTAL_BUDGET_FACTOR
        try:
            try:
                with self._opener.open(req, timeout=self._timeout) as resp:
                    return resp.status, resp.headers, self._read_body(resp, deadline)
            except urllib.error.HTTPError as exc:
                try:
                    return exc.code, exc.headers, self._read_body(exc, deadline)
                finally:
                    exc.close()
        except OPError:
            raise
        except (TimeoutError, ssl.SSLError, ConnectionError, http.client.HTTPException, urllib.error.URLError,
                OSError, zlib.error, UnicodeError, ValueError) as exc:
            raise OPNetworkError(self._network_reason(exc)) from None

    @staticmethod
    def _network_reason(exc: BaseException) -> str:
        inner = exc.reason if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException) else exc
        if isinstance(inner, TimeoutError):
            return "request timed out"
        if isinstance(inner, ssl.SSLCertVerificationError):
            return "TLS certificate verification failed"
        if isinstance(inner, ssl.SSLError):
            return "TLS error"
        if isinstance(inner, ConnectionRefusedError):
            return "connection refused"
        if isinstance(inner, ConnectionError):
            return "connection lost"
        if isinstance(inner, http.client.HTTPException):
            return "malformed or truncated HTTP response"
        if isinstance(inner, OSError) and getattr(inner, "errno", None) is not None:
            return "network error"
        return "network error"

    def _read_body(self, resp: Any, deadline: float) -> bytes:
        length = resp.headers.get("Content-Length")
        if length and length.strip().isdigit() and int(length) > MAX_RESPONSE_BYTES:
            raise OPNetworkError("response too large")
        buf = bytearray()
        while True:
            if self._mono() > deadline:
                raise OPNetworkError("response too slow")
            # read1 returns as soon as ANY data arrived, so the total-time check runs between slow chunks
            chunk = (resp.read1 if hasattr(resp, "read1") else resp.read)(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_RESPONSE_BYTES:
                raise OPNetworkError("response too large")
        data = bytes(buf)
        encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
        if encoding == "gzip":
            inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
            out = inflater.decompress(data, MAX_RESPONSE_BYTES + 1)
            if len(out) > MAX_RESPONSE_BYTES or inflater.unconsumed_tail:
                raise OPNetworkError("response too large")
            return out
        if encoding not in ("", "identity"):
            raise OPNetworkError("unsupported content encoding")
        return data

    def _error_for_status(self, status: int, raw: bytes, method: str) -> OPError:
        code = None
        message = ""
        details: Any = {}
        try:
            data = json.loads(raw.decode("utf-8", "replace"), parse_constant=_reject_json_constant) if raw else None
        except ValueError:
            data = None
        if isinstance(data, dict):
            ident = data.get("errorIdentifier")
            if isinstance(ident, str):
                code = self._clean_message(ident.rsplit(":", 1)[-1])[:80]
            if isinstance(data.get("message"), str):
                message = self._clean_message(data["message"])
            if status == 422:
                details = self._validation_details(data)
        text = f"OpenProject HTTP {status}" + (f": {message}" if message else "")
        if status == 400:
            return OPQueryError(text, status=status, code=code)
        if status == 401:
            return OPAuthError(text, status=status, code=code)
        if status == 403:
            return OPPermissionError(text, status=status, code=code)
        if status == 404:
            return OPNotFound(text, status=status, code=code)
        if status == 409:
            return OPConflictError(text, status=status, code=code)
        if status == 422:
            return OPValidationError(text, status=status, code=code, details=details)
        if method == "POST":
            return OPAmbiguousError(text, status=status, code=code)
        if 500 <= status < 600 or status == 429:
            return OPNetworkError(text, status=status, code=code)
        return OPError(text, status=status, code=code)

    def _validation_details(self, data: dict) -> list[dict]:
        out: list[dict] = []
        embedded = data.get("_embedded") if isinstance(data.get("_embedded"), dict) else {}
        items = embedded.get("errors") if isinstance(embedded.get("errors"), list) else [data]
        for item in items[:20]:
            if not isinstance(item, dict):
                continue
            inner = item.get("_embedded") if isinstance(item.get("_embedded"), dict) else {}
            attr = (inner.get("details") or {}).get("attribute") if isinstance(inner.get("details"), dict) else None
            ident = item.get("errorIdentifier")
            out.append({
                "attribute": self._clean_message(attr)[:80] if isinstance(attr, str) else None,
                "code": self._clean_message(ident.rsplit(":", 1)[-1])[:80] if isinstance(ident, str) else None,
                "message": self._clean_message(item.get("message")),
            })
        return out

    def _request(self, method: str, path: str, *, body: dict | None = None) -> Any:
        """Single HTTP exchange through the gate.  Returns the parsed JSON object of a 2xx answer.

        GET errors raise the typed errors above (OPNetworkError for transport trouble, 5xx, redirects and
        unparsable bodies).  For the POST every outcome that does not PROVE a definitive refusal (status in
        400/401/403/404/409/422) raises OPAmbiguousError, because the entry may exist."""
        method = method.upper()
        self._check_request(method, path)
        headers = dict(self._headers_base)
        headers["Authorization"] = self.__auth
        data = None
        if method == "POST":
            data = json.dumps(body, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self._base + path, data=data, headers=headers, method=method)
        started = self._mono()
        try:
            status, resp_headers, raw = self._roundtrip(req)
        except OPError as exc:
            log.debug("%s %s failed after %dms: %s", method, _path_template(path), (self._mono() - started) * 1000,
                      type(exc).__name__)
            if method == "POST":
                raise OPAmbiguousError(str(exc), status=exc.status, code=exc.code) from None
            raise
        log.debug("%s %s %d %dms", method, _path_template(path), status, (self._mono() - started) * 1000)
        if 200 <= status < 300:
            try:
                parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
            except (ValueError, UnicodeDecodeError):
                if method == "POST":
                    raise OPAmbiguousError("OpenProject answered with an unparsable body", status=status) from None
                raise OPNetworkError("OpenProject answered with an unparsable body", status=status) from None
            if not isinstance(parsed, dict):
                if method == "POST":
                    raise OPAmbiguousError("OpenProject answered with an unexpected body", status=status)
                raise OPNetworkError("OpenProject answered with an unexpected body", status=status)
            return parsed
        if 300 <= status < 400:
            if method == "POST":
                raise OPAmbiguousError("unexpected redirect", status=status)
            raise OPNetworkError("unexpected redirect", status=status)
        error = self._error_for_status(status, raw, method)
        if method == "POST" and status not in _DEFINITIVE_POST_STATUSES and not isinstance(error, OPAmbiguousError):
            error = OPAmbiguousError(str(error), status=status, code=error.code)
        if method == "GET" and status in _RETRY_STATUSES:
            error.retry_after = self._retry_after(resp_headers)  # type: ignore[attr-defined]
        raise error

    @staticmethod
    def _retry_after(headers: Any) -> float | None:
        value = headers.get("Retry-After") if headers is not None else None
        try:
            return max(0.0, min(5.0, float(value)))
        except (TypeError, ValueError):
            return None

    def _get(self, path: str, params: dict | None = None) -> dict:
        """GET with bounded retries for transient trouble (connection errors, 429/502/503/504; never timeouts,
        never anything but GET)."""
        if params:
            path = path + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        delay = 1.0
        for attempt in range(self._retries + 1):
            try:
                return self._request("GET", path)
            except OPNetworkError as exc:
                transient = exc.status in _RETRY_STATUSES or str(exc) in ("connection lost", "connection refused")
                if not transient or attempt >= self._retries:
                    raise
                wait = getattr(exc, "retry_after", None)
                self._sleep(wait if wait is not None else delay)
                delay *= 2
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _elements(data: dict) -> list:
        embedded = data.get("_embedded")
        if isinstance(embedded, dict) and "elements" in embedded:
            elements = embedded["elements"]
            if not isinstance(elements, list):
                _bad("elements is not a list")
            return elements
        if data.get("total") == 0:
            return []
        return _bad("missing elements")

    def _paged(self, path: str, params: dict, *, page_size: int, max_pages: int = 200) -> list[dict]:
        """All elements of a collection.  OpenProject's ``offset`` is a 1-based PAGE number.  Raises when the
        pages do not add up to ``total`` (fail closed: an incomplete list could understate hours already logged)."""
        if not (1 <= page_size <= PAGE_SIZE_MAX):
            raise ValueError("page_size out of range")
        for _ in range(3):  # the collection may change between pages: restart a bounded number of times
            items: list[dict] = []
            total: int | None = None
            page = 1
            changed = False
            while True:
                data = self._get(path, {**params, "pageSize": page_size, "offset": page})
                page_total = data.get("total")
                if not isinstance(page_total, int) or isinstance(page_total, bool) or page_total < 0:
                    _bad("missing total")
                if total is None:
                    total = page_total
                elif page_total != total:
                    changed = True
                    break
                elements = self._elements(data)
                items.extend(e for e in elements if isinstance(e, dict))
                if len(items) >= total:
                    break
                if not elements:
                    _bad("collection ended before total")
                page += 1
                if page > max_pages:
                    _bad("too many pages")
            if changed:
                continue
            ids = [e.get("id") for e in items if "id" in e]
            if len(items) != total or len(set(map(repr, ids))) != len(ids):
                continue
            return items
        raise OPNetworkError("collection kept changing while it was being read")

    # ------------------------------------------------------------------ identity
    def me(self, *, refresh: bool = False) -> dict:
        """The key owner: ``{"id", "name", "login"}``.  200 + ``_type == User`` + ``status == active`` means the
        key works; anything else raises (auth) or leaves the outcome unknown (network)."""
        with self._lock:
            if self._me is not None and not refresh:
                return dict(self._me)
        data = self._get(API_PREFIX + "/users/me")
        uid = _int_or_none(data.get("id"))
        if data.get("_type") != "User" or uid is None:
            raise OPNetworkError("unexpected answer to /users/me")
        if data.get("status") != "active":
            raise OPAuthError("the API key owner is not an active user")
        me = {"id": uid, "name": _clean_text(data.get("name"), 200),
              "login": _clean_text(data.get("login"), 200)}
        with self._lock:
            self._me = me
        return dict(me)

    def test_connection(self) -> dict:
        """Result for ``POST /api/op/test``: never echoes the URL or the key."""
        try:
            me = self.me(refresh=True)
        except OPAuthError:
            return {"ok": False, "code": "auth", "message": "OpenProject rejected the API key"}
        except OPError:
            return {"ok": False, "code": "network", "message": "OpenProject is unreachable"}
        return {"ok": True, "user": {"id": me["id"], "name": me["name"], "login": me["login"]}}

    # ------------------------------------------------------------------ projects: scope and permissions
    def scope_project_ids(self, *, refresh: bool = False) -> set[int]:
        """Allowed roots plus every descendant (``ancestor`` filter, paged), cached 10 minutes.  ANY error raises,
        so callers treat everything as out of scope (fail closed)."""
        if not refresh:
            cached = self._cache_get("scope")
            if cached is not None:
                return set(cached)
        ids: set[int] = set(self._roots)
        for root in self._roots:
            flt = [{"ancestor": {"operator": "=", "values": [str(root)]}}]
            for item in self._paged(API_PREFIX + "/projects", {"filters": _json_param(flt)}, page_size=100):
                pid = _int_or_none(item.get("id"))
                if pid is None:
                    _bad("project without a numeric id")
                ids.add(pid)
        self._cache_put("scope", frozenset(ids), SCOPE_TTL_S)
        return set(ids)

    def available_project_ids(self, *, refresh: bool = False) -> set[int]:
        """Projects where the key owner may log time (one call = the complete permission map)."""
        if not refresh:
            cached = self._cache_get("available")
            if cached is not None:
                return set(cached)
        ids: set[int] = set()
        for item in self._paged(API_PREFIX + "/time_entries/available_projects", {}, page_size=PAGE_SIZE_MAX):
            pid = _int_or_none(item.get("id"))
            if pid is None:
                _bad("project without a numeric id")
            ids.add(pid)
        self._cache_put("available", frozenset(ids), SHORT_TTL_S)
        return set(ids)

    def project_identifiers(self) -> set[str]:
        """Upper-case project identifiers (``APEX``) used to filter key candidates before resolving them."""
        cached = self._cache_get("identifiers")
        if cached is not None:
            return set(cached)
        items = self._paged(API_PREFIX + "/projects", {"select": "total,elements/id,elements/identifier"},
                            page_size=PAGE_SIZE_MAX)
        out = {str(i["identifier"]).upper() for i in items if isinstance(i.get("identifier"), str)}
        self._cache_put("identifiers", frozenset(out), 3600.0)
        return out

    def _statuses(self) -> dict[int, bool]:
        cached = self._cache_get("statuses")
        if cached is not None:
            return dict(cached)
        out: dict[int, bool] = {}
        try:
            for item in self._paged(API_PREFIX + "/statuses", {}, page_size=PAGE_SIZE_MAX):
                sid = _int_or_none(item.get("id"))
                if sid is not None:
                    out[sid] = item.get("isClosed") is True
        except OPError:
            return {}  # closed status is only a warning: unknown means "not closed", never an error
        self._cache_put("statuses", dict(out), DAY_TTL_S)
        return out

    # ------------------------------------------------------------------ work packages
    def _wp_context(self, *, need_loggable: bool, refresh_scope: bool = False) -> tuple[set | None, set | None, dict]:
        scope: set | None
        try:
            scope = self.scope_project_ids(refresh=refresh_scope)
        except OPError:
            scope = None  # fail closed: in_scope is False for every work package
        loggable: set | None = None
        if need_loggable:
            try:
                loggable = self.available_project_ids(refresh=refresh_scope)
            except OPError:
                loggable = None
        return scope, loggable, self._statuses()

    def _wp_dict(self, raw: dict, *, scope: set | None, loggable: set | None, statuses: dict) -> dict | None:
        wid = _int_or_none(raw.get("id"))
        if wid is None:
            return None
        links = raw.get("_links") if isinstance(raw.get("_links"), dict) else {}
        project = links.get("project") if isinstance(links.get("project"), dict) else {}
        pid = self._href_id(project)
        key = raw.get("displayId") if isinstance(raw.get("displayId"), str) and _KEY_RE.fullmatch(raw["displayId"]) else None
        status_link = links.get("status") if isinstance(links.get("status"), dict) else {}
        sid = self._href_id(status_link)
        type_link = links.get("type") if isinstance(links.get("type"), dict) else {}
        assignee = links.get("assignee") if isinstance(links.get("assignee"), dict) else {}
        if "logTime" in links:
            can_log: bool | None = True
        elif pid is not None and loggable is not None:
            can_log = pid in loggable
        else:
            can_log = None
        due = raw.get("dueDate")
        return {
            "id": wid,
            "key": key,
            "subject": _clean_text(raw.get("subject"), 500),
            "status": _clean_text(status_link.get("title"), 100) or None,
            "status_closed": bool(statuses.get(sid)) if sid is not None else False,
            "type": _clean_text(type_link.get("title"), 100) or None,
            "project": {
                "id": pid,
                "name": _clean_text(project.get("title"), 200) or None,
                "identifier": key.rsplit("-", 1)[0] if key else None,
            },
            "assignee": (_clean_text(assignee.get("title"), 200) or None) if assignee.get("href") else None,
            "due_date": due if isinstance(due, str) and _DAY_RE.fullmatch(due) else None,
            "can_log_time": can_log,
            "in_scope": bool(scope is not None and pid is not None and pid in scope),
        }

    def get_work_package(self, id_or_key: int | str) -> dict | None:
        """One work package by numeric id or semantic key (upper-cased: keys are case-sensitive).  None on 404."""
        if isinstance(id_or_key, bool):
            return None
        if isinstance(id_or_key, int):
            if id_or_key <= 0:
                return None
            ref = str(id_or_key)
        elif isinstance(id_or_key, str):
            ref = id_or_key.strip()
            if not _DIGITS_RE.fullmatch(ref):
                ref = ref.upper()
                if not _KEY_RE.fullmatch(ref):
                    return None
        else:
            return None
        if _DIGITS_RE.fullmatch(ref) and int(ref) <= 0:
            return None
        try:
            data = self._get(f"{API_PREFIX}/work_packages/{urllib.parse.quote(ref, safe='')}")
        except OPNotFound:
            return None
        scope, loggable, statuses = self._wp_context(need_loggable=True)
        wp = self._wp_dict(data, scope=scope, loggable=loggable, statuses=statuses)
        if wp is None:
            raise OPNetworkError("unexpected work package answer")
        return wp

    def resolve_key(self, key: str) -> dict | None:
        """Resolve ``APEX-17`` (any case) to a work package, one key at a time.  Keys whose prefix is not a known
        project identifier are rejected without a call; hits are cached 24 h, misses 1 h."""
        if not isinstance(key, str):
            return None
        key = key.strip().upper()
        if not _KEY_RE.fullmatch(key):
            return None
        cached = self._cache_get(("key", key))
        if cached is not None:
            return dict(cached) if cached != "miss" else None
        try:
            known = self.project_identifiers()
        except OPError:
            known = None  # prefilter is an optimisation only
        if known is not None and key.rsplit("-", 1)[0] not in known:
            self._cache_put(("key", key), "miss", KEY_MISS_TTL_S)
            return None
        wp = self.get_work_package(key)
        if wp is None:
            self._cache_put(("key", key), "miss", KEY_MISS_TTL_S)
            return None
        self._cache_put(("key", key), dict(wp), KEY_HIT_TTL_S)
        return wp

    def work_packages_by_ids(self, ids: Iterable[int], *, refresh_scope: bool = False) -> dict[int, dict]:
        """FRESH data for the given numeric ids with ONE batched GET (chunked at 100): current project, can_log_time
        (from ``_links.logTime``, else the permission map) and in_scope.  Ids that do not exist or are invisible
        are simply absent (an unknown id makes OpenProject fail the whole batch with 400, so that case falls back
        to one GET per id).  Never served from a cache."""
        wanted: list[int] = []
        for i in ids:
            if isinstance(i, bool) or not isinstance(i, int) or i <= 0:
                raise ValueError("work package ids must be positive integers")
            if i not in wanted:
                wanted.append(i)
        if not wanted:
            return {}
        raws: dict[int, dict] = {}
        for start in range(0, len(wanted), 100):
            chunk = wanted[start:start + 100]
            flt = [{"id": {"operator": "=", "values": [str(i) for i in chunk]}},
                   {"status": {"operator": "*", "values": []}}]
            try:
                data = self._get(API_PREFIX + "/work_packages",
                                 {"filters": _json_param(flt), "pageSize": len(chunk), "offset": 1})
                elements = self._elements(data)
                total = data.get("total")
                if not isinstance(total, int) or total > len(elements):
                    _bad("incomplete work package batch")
            except OPQueryError:
                elements = []
                for wid in chunk:
                    try:
                        elements.append(self._get(f"{API_PREFIX}/work_packages/{wid}"))
                    except OPNotFound:
                        continue
            for el in elements:
                if isinstance(el, dict) and _int_or_none(el.get("id")) in chunk:
                    raws[el["id"]] = el
        scope, loggable, statuses = self._wp_context(
            need_loggable=any("logTime" not in (r.get("_links") or {}) for r in raws.values()),
            refresh_scope=refresh_scope)
        out: dict[int, dict] = {}
        for wid, raw in raws.items():
            wp = self._wp_dict(raw, scope=scope, loggable=loggable, statuses=statuses)
            if wp is not None:
                out[wid] = wp
        return out

    def search_work_packages(self, query: str, *, scope: str = "mine", limit: int = 25) -> list[dict]:
        """Picker search.  ``mine``: open work packages assigned to me (out-of-scope ones included, flagged);
        ``recent``: work packages I logged time on lately; ``all``: everything inside the allowed scope."""
        if scope not in ("mine", "recent", "all"):
            raise ValueError("scope must be mine, recent or all")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("limit must be an integer")
        limit = max(1, min(limit, 100))
        query = _clean_text(query, 200) if isinstance(query, str) else ""
        if scope == "all" and not self._roots:
            return []  # an empty allowed scope allows nothing
        if scope == "recent":
            return self._recent_work_packages(query, limit)
        filters: list[dict] = []
        if scope == "mine":
            filters.append({"assignee": {"operator": "=", "values": ["me"]}})
            filters.append({"status": {"operator": "o", "values": []}})
        else:
            filters.append({"project": {"operator": "=", "values": [str(r) for r in self._roots]}})
            filters.append({"status": {"operator": "*", "values": []}})
        if query:
            filters.append({"typeahead": {"operator": "**", "values": [query]}})
        data = self._get(API_PREFIX + "/work_packages", {
            "filters": _json_param(filters), "sortBy": _json_param([["updatedAt", "desc"]]),
            "pageSize": limit, "offset": 1, "select": _WP_SELECT})
        elements = self._elements(data)
        ctx_scope, loggable, statuses = self._wp_context(need_loggable=True)
        out = []
        for el in elements[:limit]:
            if isinstance(el, dict):
                wp = self._wp_dict(el, scope=ctx_scope, loggable=loggable, statuses=statuses)
                if wp is not None:
                    out.append(wp)
        return out

    def _recent_work_packages(self, query: str, limit: int) -> list[dict]:
        today = datetime.fromtimestamp(self._wall()).date()
        entries = self.time_entries((today - timedelta(days=14)).isoformat(), today.isoformat())
        order: list[int] = []
        for e in sorted(entries, key=lambda e: (e["spent_on"], e["id"]), reverse=True):
            if e["wp_id"] is not None and e["wp_id"] not in order:
                order.append(e["wp_id"])
        found = self.work_packages_by_ids(order[:100])
        needle = query.lower()
        out = []
        for wid in order:
            wp = found.get(wid)
            if wp is None:
                continue
            if needle and needle not in (wp["subject"] or "").lower() and needle not in (wp["key"] or "").lower():
                continue
            out.append(wp)
            if len(out) >= limit:
                break
        return out

    # ------------------------------------------------------------------ time entries (read)
    def _entry_dict(self, raw: dict) -> dict:
        eid = _int_or_none(raw.get("id"))
        spent = raw.get("spentOn")
        if eid is None or not isinstance(spent, str) or not _DAY_RE.fullmatch(spent):
            _bad("malformed time entry")
        ongoing = raw.get("ongoing") is True
        hours = raw.get("hours")
        try:
            seconds = parse_iso_duration_seconds(hours)
        except ValueError:
            if not ongoing:
                _bad("unparsable hours on a time entry")  # fail closed: never count an unreadable entry as zero
            # a running timer has no final duration (OpenProject may send null): it is never counted anywhere
            # (the cap and every sum skip ``ongoing`` entries), so unreadable hours cannot understate anything
            seconds = Fraction(0)
        links = raw.get("_links") if isinstance(raw.get("_links"), dict) else {}
        entity = links.get("entity") if isinstance(links.get("entity"), dict) else {}
        entity_path = self._href_path(entity.get("href"))
        wp_id = None
        if entity_path and "/work_packages/" in entity_path:
            m = _ID_TAIL_RE.search(entity_path)
            wp_id = int(m.group(1)) if m else None
        key = entity.get("displayId") if isinstance(entity.get("displayId"), str) and _KEY_RE.fullmatch(entity["displayId"]) else None
        activity = links.get("activity") if isinstance(links.get("activity"), dict) else {}
        comment = raw.get("comment")
        return {
            "id": eid,
            "spent_on": spent,
            "seconds": ceil(seconds),
            "minutes": ceil(seconds / 60),
            "hours_iso": hours if isinstance(hours, str) else None,
            "ongoing": ongoing,
            "comment": _clean_text(comment.get("raw") if isinstance(comment, dict) else "", 600),
            "wp_id": wp_id,
            "wp_key": key,
            "project_id": self._href_id(links.get("project")),
            "user_id": self._href_id(links.get("user")),
            "activity_id": self._href_id(activity),
            "activity_name": _clean_text(activity.get("title"), 100) or None,
            "start_ts": parse_iso_datetime(raw.get("startTime")),
            "end_ts": parse_iso_datetime(raw.get("endTime")),
            "created_ts": parse_iso_datetime(raw.get("createdAt")),
        }

    def time_entries(self, day_from: str, day_to: str, *, include_ongoing: bool = False) -> list[dict]:
        """The key owner's own entries with ``spent_on`` in the inclusive range, all projects (the cap needs them
        all): ``user_id`` filter always explicit, ``sortBy`` always passed, the ``<>d`` operator, page-number
        pagination until ``total``.  Running timers (``ongoing``) are skipped unless asked for.  Raises on any
        failure or incomplete read."""
        day_from, day_to = _check_range(day_from, day_to)
        me = self.me()
        flt = [{"user_id": {"operator": "=", "values": [str(me["id"])]}},
               {"spent_on": {"operator": "<>d", "values": [day_from, day_to]}}]
        return self._entries(flt, [["spent_on", "asc"]], PAGE_SIZE_ENTRIES, me["id"], include_ongoing)

    def _entries(self, flt: list, sort: list, page_size: int, my_id: int, include_ongoing: bool) -> list[dict]:
        raws = self._paged(TIME_ENTRIES_PATH, {"filters": _json_param(flt), "sortBy": _json_param(sort)},
                           page_size=page_size)
        out = []
        for raw in raws:
            entry = self._entry_dict(raw)
            if entry["user_id"] is not None and entry["user_id"] != my_id:
                continue  # never count somebody else's hours, even if a server ignored the filter
            if entry["ongoing"] and not include_ongoing:
                continue
            out.append(entry)
        return out

    def logged_minutes_by_day(self, day_from: str, day_to: str) -> dict[str, int]:
        """Integer minutes logged per day (every day of the range present, zero-filled).  Raises OPError on any
        failure or incomplete page: the cap is never computed from partial data."""
        day_from, day_to = _check_range(day_from, day_to)
        totals: dict[str, int] = {}
        d = date.fromisoformat(day_from)
        end = date.fromisoformat(day_to)
        while d <= end:
            totals[d.isoformat()] = 0
            d += timedelta(days=1)
        for entry in self.time_entries(day_from, day_to):
            if entry["spent_on"] in totals:
                totals[entry["spent_on"]] += entry["minutes"]
        return totals

    def time_entry_exists(self, op_id: int) -> bool | None:
        """``GET /time_entries/<id>``: True, False (404) or None (could not tell)."""
        if isinstance(op_id, bool) or not isinstance(op_id, int) or op_id <= 0:
            return None
        try:
            data = self._get(f"{TIME_ENTRIES_PATH}/{op_id}")
        except OPNotFound:
            return False
        except OPError:
            return None
        if data.get("_type") == "TimeEntry" and data.get("id") == op_id:
            return True
        return None

    def get_time_entry(self, op_id: int) -> dict | None:
        """``GET /time_entries/<id>`` normalised like ``time_entries`` (ongoing included; ``user_id`` is reported so the
        caller can refuse somebody else's entry).  None when OpenProject answers 404; any other trouble raises
        ``OPError`` (the outcome is unknown), a bad id ``ValueError`` (nothing is sent)."""
        if isinstance(op_id, bool) or not isinstance(op_id, int) or op_id <= 0:
            raise ValueError("op_id must be a positive integer")
        try:
            data = self._get(f"{TIME_ENTRIES_PATH}/{op_id}")
        except OPNotFound:
            return None
        if data.get("_type") != "TimeEntry" or data.get("id") != op_id:
            _bad("not the requested time entry")
        return self._entry_dict(data)

    # ------------------------------------------------------------------ activities
    def _activity_resource(self, aid: int) -> dict | None:
        """One activity (cached 24 h per id; negative answers too): ``{id, name, position, project_ids}``.
        ``project_ids`` is empty for an activity enabled nowhere and None when it is enabled somewhere but the answer
        does not say where."""
        cached = self._cache_get(("activity", aid))
        if cached is not None:
            return None if cached == "absent" else dict(cached)
        self._pacer.wait()
        try:
            data = self._get(f"{TIME_ENTRIES_PATH}/activities/{aid}")
        except (OPNotFound, OPPermissionError):
            self._cache_put(("activity", aid), "absent", DAY_TTL_S)
            return None
        if _int_or_none(data.get("id")) != aid:
            self._cache_put(("activity", aid), "absent", DAY_TTL_S)
            return None
        links = data.get("_links") if isinstance(data.get("_links"), dict) else {}
        projects = links.get("projects") if isinstance(links.get("projects"), list) else []
        pids = {p for p in (self._href_id(link) for link in projects) if p is not None}
        # OpenProject names the projects of an activity by identifier in the links ("/projects/APEX"), so the numeric ids
        # come from the embedded project objects (and from numeric links, which older versions send)
        embedded = data.get("_embedded") if isinstance(data.get("_embedded"), dict) else {}
        for proj in embedded.get("projects") if isinstance(embedded.get("projects"), list) else []:
            pid = _int_or_none(proj.get("id")) if isinstance(proj, dict) else None
            if pid is not None:
                pids.add(pid)
        if projects and not pids:
            # enabled somewhere, but nothing says where: unknown ("None"), not "nowhere" (an empty set hides the activity)
            log.warning("activity %s lists projects but none could be read as ids", aid)
        pos = data.get("position")
        act = {"id": aid, "name": _clean_text(data.get("name"), 100),
               "position": pos if isinstance(pos, int) and not isinstance(pos, bool) else 10**6,
               "project_ids": pids if pids or not projects else None}
        self._cache_put(("activity", aid), dict(act), DAY_TTL_S)
        return act

    def _own_entries_90d(self) -> list[dict]:
        cached = self._cache_get("own90")
        if cached is not None:
            return list(cached)
        today = datetime.fromtimestamp(self._wall()).date()
        entries = self.time_entries((today - timedelta(days=90)).isoformat(), today.isoformat())
        self._cache_put("own90", tuple(entries), SHORT_TTL_S)
        return entries

    def _probe_many(self, ids: list[int]) -> dict[int, dict | None]:
        """``_activity_resource`` for every id, at most ``_PROBE_CONCURRENCY`` at once and paced.  The first failure is
        raised (after the running probes finished); probes that have not started are cancelled."""
        if len(ids) <= 1:
            return {i: self._activity_resource(i) for i in ids}
        out: dict[int, dict | None] = {}
        with ThreadPoolExecutor(max_workers=_PROBE_CONCURRENCY, thread_name_prefix="kiply-probe") as pool:
            futures = [(i, pool.submit(self._activity_resource, i)) for i in ids]
            try:
                for aid, fut in futures:
                    out[aid] = fut.result()
            except BaseException:
                for _aid, fut in futures:
                    fut.cancel()
                raise
        return out

    def _activity_catalogue(self, extra_ids: Iterable[int] = ()) -> list[dict]:
        """Activities have no list endpoint: seed ids from my own entries, probe the ids around them and outwards until
        a window of ids holds none, add explicitly requested ids (configured defaults, rule activities).  Holiday and
        activities enabled nowhere are dropped.  One discovery at a time (a second caller finds everything cached)."""
        with self._catalogue_lock:
            seeds = sorted({e["activity_id"] for e in self._own_entries_90d() if e["activity_id"] is not None
                            and (e["activity_name"] or "").strip().lower() not in _NEVER_OFFER_ACTIVITY_NAMES})
            found: dict[int, dict | None] = {}

            def probe(ids: Iterable[int]) -> dict[int, dict | None]:
                found.update(self._probe_many(sorted({i for i in ids if i > 0 and i not in found})))
                return found

            first = set(i for i in extra_ids if isinstance(i, int) and not isinstance(i, bool) and i > 0)
            clusters: list[list[int]] = []
            for aid in seeds:
                if clusters and aid - clusters[-1][1] <= _ACTIVITY_CLUSTER_GAP:
                    clusters[-1][1] = aid
                else:
                    clusters.append([aid, aid])
            if clusters:
                for lo, hi in clusters:
                    first.update(range(lo, hi + 1))
            else:
                first.update(range(1, _ACTIVITY_PROBE_FALLBACK + 1))
            probe(first)
            for lo, hi in clusters:
                for edge, step in ((hi, 1), (lo, -1)):
                    steps = 0
                    while steps < _ACTIVITY_EXPAND_MAX:
                        window = [edge + step * k for k in range(1, _ACTIVITY_PROBE_WINDOW + 1)]
                        window = [i for i in window if i > 0]
                        if not window:
                            break
                        probe(window)
                        steps += len(window)
                        hits = [i for i in window if found[i] is not None]
                        if not hits:
                            break
                        edge = max(hits) if step > 0 else min(hits)
            out = [a for a in found.values() if a and (a["project_ids"] or a["project_ids"] is None)
                   and a["name"].strip().lower() not in _NEVER_OFFER_ACTIVITY_NAMES]
        out.sort(key=lambda a: (a["position"], a["id"]))
        return out

    def activity_catalogue(self) -> list[dict]:
        """Every activity enabled in at least one project, ``[{"id", "name"}]`` by OpenProject's order: what Settings
        offers as the default activity (no work package needed)."""
        return [{"id": a["id"], "name": a["name"]} for a in self._activity_catalogue()]

    def activities_for(self, wp_id: int, *, project_id: int | None = None,
                       extra_ids: Iterable[int] = ()) -> list[dict]:
        """Activities enabled in the work package's CURRENT project: ``[{"id", "name", "is_default"}]``.
        ``is_default`` is derived (OpenProject marks none): my latest activity on this work package, else my most
        frequent one in the project over 90 days, else a name hint (Engineering).  At most one is default.
        ``project_id`` may be passed when the caller already holds the fresh project of the work package."""
        if isinstance(wp_id, bool) or not isinstance(wp_id, int) or wp_id <= 0:
            raise ValueError("wp_id must be a positive integer")
        if project_id is None:
            wp = self.get_work_package(wp_id)
            if wp is None or wp["project"]["id"] is None:
                raise OPNotFound("work package not found")
            project_id = wp["project"]["id"]
        allowed = [a for a in self._activity_catalogue(extra_ids)
                   if a["project_ids"] is None or project_id in a["project_ids"]]
        default = self._default_activity(wp_id, project_id, allowed)
        return [{"id": a["id"], "name": a["name"], "is_default": a["id"] == default} for a in allowed]

    def _default_activity(self, wp_id: int, project_id: int, allowed: list[dict]) -> int | None:
        allowed_ids = {a["id"] for a in allowed}
        if not allowed_ids:
            return None
        try:
            me = self.me()
            flt = [{"user_id": {"operator": "=", "values": [str(me["id"])]}},
                   {"entity_type": {"operator": "=", "values": ["WorkPackage"]}},
                   {"entity_id": {"operator": "=", "values": [str(wp_id)]}}]
            entries = self._entries(flt, [["spent_on", "desc"]], 10, me["id"], False)
            for e in sorted(entries, key=lambda e: (e["spent_on"], e["id"]), reverse=True):
                if e["activity_id"] in allowed_ids:
                    return e["activity_id"]
            counts: dict[int, int] = {}
            for e in self._own_entries_90d():
                if e["project_id"] == project_id and e["activity_id"] in allowed_ids:
                    counts[e["activity_id"]] = counts.get(e["activity_id"], 0) + 1
            if counts:
                position = {a["id"]: (a["position"], a["id"]) for a in allowed}
                return sorted(counts, key=lambda a: (-counts[a], position[a]))[0]
        except OPError:
            log.debug("activity default derivation failed")  # only a prefill: degrade to the name hint
        by_name = {a["name"].strip().lower(): a["id"] for a in allowed}
        for hint in _DEFAULT_ACTIVITY_NAME_HINTS:
            if hint in by_name:
                return by_name[hint]
        return None

    # ------------------------------------------------------------------ calendar: holidays, leave, schedule
    def days(self, day_from: str, day_to: str) -> dict[str, dict]:
        """``/days``: ``{date: {"working": bool, "name": weekday name}}`` for every day of the range (cached 24 h)."""
        day_from, day_to = _check_range(day_from, day_to)
        key = ("days", day_from, day_to)
        cached = self._cache_get(key)
        if cached is not None:
            return {k: dict(v) for k, v in cached.items()}
        flt = [{"date": {"operator": "<>d", "values": [day_from, day_to]}}]
        out: dict[str, dict] = {}
        for item in self._paged(API_PREFIX + "/days", {"filters": _json_param(flt)}, page_size=PAGE_SIZE_MAX):
            d = item.get("date")
            if isinstance(d, str) and _DAY_RE.fullmatch(d) and isinstance(item.get("working"), bool):
                out[d] = {"working": item["working"], "name": _clean_text(item.get("name"), 40)}
        self._cache_put(key, {k: dict(v) for k, v in out.items()}, DAY_TTL_S)
        return out

    def non_working_days(self, day_from: str, day_to: str) -> dict[str, str]:
        """``/days/non_working``: ``{date: holiday name}`` (company and public holidays; cached 24 h)."""
        day_from, day_to = _check_range(day_from, day_to)
        key = ("nonworking", day_from, day_to)
        cached = self._cache_get(key)
        if cached is not None:
            return dict(cached)
        flt = [{"date": {"operator": "<>d", "values": [day_from, day_to]}}]
        out: dict[str, str] = {}
        for item in self._paged(API_PREFIX + "/days/non_working", {"filters": _json_param(flt)},
                                page_size=PAGE_SIZE_MAX):
            d = item.get("date")
            if isinstance(d, str) and _DAY_RE.fullmatch(d):
                out[d] = _clean_text(item.get("name"), 100) or "non-working day"
        self._cache_put(key, dict(out), DAY_TTL_S)
        return out

    def non_working_times(self) -> list[dict]:
        """``/users/<me>/non_working_times``: personal leave as ``[{"start": day, "end": day, "name"}]`` (24 h)."""
        cached = self._cache_get("leave")
        if cached is not None:
            return [dict(x) for x in cached]
        data = self._get(f"{API_PREFIX}/users/{self.me()['id']}/non_working_times", {"pageSize": PAGE_SIZE_MAX})
        raw_items = data.get("_embedded", {}).get("elements") if isinstance(data.get("_embedded"), dict) else None
        out = []
        for item in raw_items or []:
            if isinstance(item, dict):
                a, b = item.get("startDate"), item.get("endDate") or item.get("startDate")
                if isinstance(a, str) and isinstance(b, str) and _DAY_RE.fullmatch(a) and _DAY_RE.fullmatch(b):
                    out.append({"start": a, "end": b, "name": _clean_text(item.get("name"), 100) or "leave"})
        self._cache_put("leave", [dict(x) for x in out], DAY_TTL_S)
        return out

    def working_hours(self) -> list[dict]:
        """``/users/<me>/working_hours`` schedule records (cached 24 h); a soft hint only."""
        cached = self._cache_get("hours")
        if cached is not None:
            return [dict(x) for x in cached]
        data = self._get(f"{API_PREFIX}/users/{self.me()['id']}/working_hours", {"pageSize": PAGE_SIZE_MAX})
        raw_items = data.get("_embedded", {}).get("elements") if isinstance(data.get("_embedded"), dict) else None
        out = []
        names = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        for item in raw_items or []:
            if not isinstance(item, dict) or not isinstance(item.get("validFrom"), str):
                continue
            rec: dict[str, Any] = {"valid_from": item["validFrom"]}
            for i, name in enumerate(names):
                try:
                    rec[i] = float(item.get(f"{name}Hours"))
                except (TypeError, ValueError):
                    rec[i] = None
            out.append(rec)
        self._cache_put("hours", [dict(x) for x in out], DAY_TTL_S)
        return out

    @staticmethod
    def scheduled_hours(records: list[dict], day: str) -> float | None:
        """Scheduled hours of ``day`` from the record with the latest ``valid_from`` not after it."""
        applicable = [r for r in records if r["valid_from"] <= day]
        if not applicable:
            return None
        rec = max(applicable, key=lambda r: r["valid_from"])
        return rec.get(date.fromisoformat(day).weekday())

    def calendar(self, day_from: str, day_to: str) -> dict[str, dict]:
        """Per day: ``{"working": bool, "holiday_name": str|None, "leave": bool, "scheduled_hours": float|None}``.
        Raises when the holiday or leave calls fail (callers flag the days: fail closed); the personal schedule is
        only a soft hint, so its failure just leaves ``scheduled_hours`` None."""
        day_from, day_to = _check_range(day_from, day_to)
        days = self.days(day_from, day_to)
        holidays = self.non_working_days(day_from, day_to)
        leave = self.non_working_times()
        try:
            schedule = self.working_hours()
        except OPError:
            schedule = []
        out: dict[str, dict] = {}
        d = date.fromisoformat(day_from)
        end = date.fromisoformat(day_to)
        while d <= end:
            iso = d.isoformat()
            info = days.get(iso)
            out[iso] = {
                "working": None if info is None else info["working"],
                "holiday_name": holidays.get(iso),
                "leave": any(r["start"] <= iso <= r["end"] for r in leave),
                "scheduled_hours": self.scheduled_hours(schedule, iso) if schedule else None,
            }
            d += timedelta(days=1)
        return out

    # ------------------------------------------------------------------ the one write
    def create_time_entry(self, approval: PushApproval, wp_id: int, spent_on: str, minutes: int, comment: str,
                          activity_id: int | None) -> dict:
        """THE ONLY WRITE.  Needs the single-use :class:`PushApproval` minted by ``pushplan.execute_plan`` and
        exactly the values it approved.  Returns ``{"id", ...}`` on 2xx; raises one of DEFINITIVE_POST_FAILURES when
        OpenProject refused, :class:`OPAmbiguousError` for every outcome that cannot be proven (never retry it)."""
        if not isinstance(approval, PushApproval):
            raise OPApprovalError("create_time_entry requires a PushApproval issued by pushplan.execute_plan")
        approval._consume(wp_id, spent_on, minutes, activity_id)
        _check_day(spent_on)
        hours = format_iso_duration(minutes)
        if not isinstance(comment, str):
            raise OPApprovalError("comment must be a string")
        links: dict[str, dict] = {
            "entity": {"href": f"{API_PREFIX}/work_packages/{approval.wp_id}"},
            "project": {"href": f"{API_PREFIX}/projects/{approval.project_id}"},
            # only ever the key owner's own id: never another user
            "user": {"href": f"{API_PREFIX}/users/{approval.user_id}"},
        }
        if activity_id is not None:
            links["activity"] = {"href": f"{TIME_ENTRIES_PATH}/activities/{int(activity_id)}"}
        body = {"spentOn": spent_on, "hours": hours, "comment": {"format": "plain", "raw": comment}, "_links": links}
        data = self._request("POST", TIME_ENTRIES_PATH, body=body)
        eid = _int_or_none(data.get("id"))
        if eid is None or eid <= 0:
            raise OPAmbiguousError("OpenProject accepted the request but returned no entry id", status=201)
        mismatch = []
        if data.get("spentOn") != spent_on:
            mismatch.append("spentOn")
        try:
            if ceil(parse_iso_duration_seconds(data.get("hours")) / 60) != minutes:
                mismatch.append("hours")
        except ValueError:
            mismatch.append("hours")
        rlinks = data.get("_links") if isinstance(data.get("_links"), dict) else {}
        if self._href_id(rlinks.get("entity")) not in (None, approval.wp_id):
            mismatch.append("entity")
        return {"id": eid, "spent_on": spent_on, "minutes": minutes, "wp_id": approval.wp_id,
                "project_id": approval.project_id, "activity_id": activity_id, "mismatch": mismatch}


def _bad(reason: str) -> Any:
    raise OPNetworkError(f"unexpected OpenProject answer: {reason}")


def make_client(cfg: dict | None = None) -> OpenProjectClient:
    """The client factory: the one place that reads the API key (``config.get_api_key``).  Raises
    ``OPAuthError`` (``not_configured``) when no URL or no key is set and ``config.ConfigError`` for an untrusted
    base URL."""
    cfg = cfg if cfg is not None else config.load_cached()
    if not str(config.get(cfg, "openproject.base_url") or "").strip():
        raise OPAuthError("OpenProject is not set up: trust its host (kiply config trust-host <host>), then set its URL "
                          "in Settings", code="not_configured")
    key, _source = config.get_api_key(cfg)
    if not key:
        raise OPAuthError("OpenProject API key is not configured", code="not_configured")
    return OpenProjectClient(
        config.get(cfg, "openproject.base_url"), key,
        timeout=config.get(cfg, "openproject.request_timeout_s", 20),
        allowed_project_ids=config.get(cfg, "openproject.allowed_project_ids", []),
        trusted_hosts=config.get(cfg, "openproject.trusted_hosts"),
    )
