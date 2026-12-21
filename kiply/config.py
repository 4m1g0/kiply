"""Paths, configuration, secrets and tokens.

Files (all private, mode 0600, inside ``<config dir>`` = ``~/.config/kiply``):

* ``config.json``    user OVERRIDES only (never the defaults, never env overrides, never secrets)
* ``secrets.json``   ``{"openproject_api_key": "..."}``  (the only place the key is stored by the app)
* ``ingest-token``   token used by the collectors (header ``X-Kiply-Token``)
* ``ui-token``       token used by the web UI (``Authorization: Bearer``), never sent to collectors
* ``extension.json`` ``{"url", "token"}`` for the GNOME extension and, through the ``pairing.json`` symlink that
                     install-app makes in the Chrome extension directory, for Chrome (rewritten at every daemon start)
* ``open-nonce``     single-use pairing nonce written by ``kiply open`` (60 s TTL)

Modules read values with ``get(cfg, "section.key", default)``; a module may use a key that is not in
``DEFAULTS`` by passing its own default at the call site. ``load()`` NEVER returns the API key: only the
OpenProject client factory calls ``get_api_key()``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import schedule as schedule_mod  # stdlib only, like this module (the installer helper loads both from a source tree)

DEFAULT_PORT = 8731
SAFE_MAX_HOURS = 8.5  # the default daily cap: raising it above this needs an explicit safety confirmation

DEFAULTS: dict[str, Any] = {
    "server": {"port": DEFAULT_PORT},
    "openproject": {
        # Nothing is preconfigured: until the user trusts a host, sets its URL and the allowed projects, OpenProject
        # counts as not configured. Example: "https://openproject.acme.example".
        "base_url": "",
        # Hosts that may receive the API key. Not patchable through the API: `kiply config trust-host <host>`.
        "trusted_hosts": [],
        # Optional path of a file holding the key (a file only you can read). secrets.json wins.
        "api_key_file": None,
        # Root projects whose work packages may receive time (descendants included), e.g. [100, 200, 300]. Empty
        # until the user sets it: nothing is in scope, so nothing can be pushed. The API refuses to empty it again.
        "allowed_project_ids": [],
        "default_activity_id": None,
        "activity_by_project": {},  # {"<project id>": activity id}
        "request_timeout_s": 20,
    },
    "tracking": {
        "idle_threshold_s": 300,
        "max_gap_s": 20,
        "retention_days": 180,
        "inventory_retention_days": 30,  # window_spans / tab_spans
        # Case-insensitive substrings of wm_class / app_id -> recorded as "Private", nothing else stored.
        "ignore_apps": ["bitwarden", "keepassxc", "1password", "seahorse"],
        # Browser domains recorded as "Private" (suffix match: "bitwarden.com" also covers "vault.bitwarden.com").
        "ignore_domains": ["accounts.google.com", "bitwarden.com"],
        # Case-insensitive glob patterns (fnmatch) over window titles -> "Private". No regex (ReDoS).
        "redact_title_globs": [],
        # Apps whose window title is never stored (only the app is recorded).
        "no_title_apps": ["outlook"],
        # Domains whose page title/path is never stored (domain only).
        "no_title_domains": ["outlook.office.com", "outlook.office365.com", "outlook.live.com", "mail.google.com"],
        # Chrome window without a matching tab report while the extension is connected: store its title?
        "store_unmatched_browser_titles": False,
        # Chrome PWA id -> canonical app id (wm_class crx_<id> / chrome-<id>-<profile>)
        "pwa_apps": {
            "ompifgpmddkgmclendfeacglnodjjndh": "teams",
            "faolnafnngnfdaknnbpnkhgohbobgegn": "outlook",
        },
        "track_open_windows": True,
        "track_tabs": True,
        # Every mail client (Outlook, Gmail, Thunderbird, Evolution, Geary): also record the subject of the message that is
        # open and, where the page shows them (Outlook and Gmail on the web, read by the Chrome extension), its recipients, as
        # "<Subject> (To: a@b.c)". Desktop clients give the subject through their window title. With this off nothing of the
        # message is asked for, kept or stored and a mail client is only "<client> · <section>". Bodies and attachments are never
        # read. Not tied to ``no_title_apps`` / ``no_title_domains``: this is the switch of the mail clients.
        "mail_details": True,
        # Host names in a terminal prompt (``user@host:path``) that are this machine, so the prompt's directory is used:
        # containers and other aliases the code cannot detect. This machine's own name, ``localhost``, Toolbx containers
        # (``toolbx``, ``toolbox``) and the user's Podman containers (Distrobox) are local without being listed.
        "local_hostnames": [],
        # When samples are recorded at all (``kiply/schedule.py``, SPEC 5.1). Off by default. When on, a sample outside it is
        # dropped exactly like one during a pause (nothing stored, status ``pause_reason: "schedule"``). ``days`` are the days a
        # period starts on; an ``end`` not after ``start`` ends on the next day (22:00 to 06:00); ``start == end`` is 24 hours.
        "schedule": copy.deepcopy(schedule_mod.DEFAULT),
    },
    "meetings": {
        "enabled": True,
        "min_duration_s": 60,
        "end_grace_s": 45,
        "meeting_overrides_foreground": True,
        "count_while_locked": False,
        "calendar_ics": [],  # https ICS URLs or local .ics paths under $HOME (optional); masked in the UI
        # Extra Teams / Outlook window-title patterns, tried before the built-in ones (SPEC 12.3): a list of
        # ``{"kind", "pattern", "strength"}`` (see ``check_title_patterns``). Real titles are unverified, so these are the
        # way to teach the app a language or format it does not know.
        "teams_title_patterns": [],
        "outlook_title_patterns": [],
    },
    "push": {
        "round_minutes": 15,
        "round_mode": "nearest",  # nearest | up | down (half-up for nearest)
        "min_entry_minutes": 15,
        "max_hours_per_day": SAFE_MAX_HOURS,
        "allow_weekends": False,
        "include_today": False,
        "comment_detail": "apps",  # none | apps | contexts  (see SPEC §8.2)
    },
    "git": {"enabled": True, "roots": ["~/projects"], "max_depth": 2, "author_emails": []},
    "github": {"enabled": True},
    "integrations": {"chrome_extension_dir": None},  # set by install.sh; its pairing.json links to extension.json (read-only)
    "ui": {"week_starts_monday": True, "theme": "auto"},
    # Claude access through the MCP server (``kiply mcp``). Off until the user turns it on in Settings: while it is off every
    # /api/mcp/* route answers 403 and no activity leaves the daemon. ``exclude_apps`` are never shown to Claude (SPEC 7.11).
    "mcp": {"enabled": False, "exclude_apps": []},
    # A screenshot of the window in front now and then, to remember what each activity was (SPEC 5.5). Off until the user
    # turns it on: the GNOME extension takes one about 30 s after an activity comes to the front and then every
    # ``interval_min`` while it stays there; never of private time (ignored apps and domains, private windows, redacted
    # titles), of ``exclude_apps`` / ``exclude_domains``, or while a meeting runs unless ``in_meetings``. Kept for
    # ``retention_days`` and at most ``max_total_mb`` in all (the oldest go first). They never leave the machine.
    "screenshots": {"enabled": False, "interval_min": 15, "retention_days": 30, "max_total_mb": 1000,
                    "exclude_apps": [], "exclude_domains": [], "in_meetings": False},
    # Desktop notifications. ``daily_digest``: once a day at ``daily_digest_time`` (local), a summary of the day (tracked hours,
    # assigned and unassigned, the top 3 contexts, what is ready to push) through notify-send. Off by default; skipped on a
    # day with nothing tracked and on a day the tracking schedule (when it is on) does not include (``kiply/digest.py``).
    "notifications": {"daily_digest": False, "daily_digest_time": "18:00"},
}

# Keys the UI may change through PUT /api/settings (leaf paths; list/dict leaves are replaced whole).
# Anything else is rejected. ``server.*``, ``openproject.trusted_hosts`` and ``integrations.*`` are NOT patchable.
_SCHEMA: dict[str, str] = {
    "openproject.base_url": "url",
    "openproject.api_key_file": "path|null",
    "openproject.allowed_project_ids": "intlist+",
    "openproject.default_activity_id": "int|null",
    "openproject.activity_by_project": "intmap",
    "openproject.request_timeout_s": "num+",
    "tracking.idle_threshold_s": "num+",
    "tracking.max_gap_s": "num+",
    "tracking.retention_days": "num+",
    "tracking.inventory_retention_days": "num+",
    "tracking.ignore_apps": "strlist",
    "tracking.ignore_domains": "strlist",
    "tracking.redact_title_globs": "strlist",
    "tracking.no_title_apps": "strlist",
    "tracking.no_title_domains": "strlist",
    "tracking.store_unmatched_browser_titles": "bool",
    "tracking.pwa_apps": "strmap",
    "tracking.track_open_windows": "bool",
    "tracking.track_tabs": "bool",
    "tracking.mail_details": "bool",
    "tracking.local_hostnames": "strlist",
    "tracking.schedule": "schedule",
    "meetings.enabled": "bool",
    "meetings.min_duration_s": "num+",
    "meetings.end_grace_s": "num+",
    "meetings.meeting_overrides_foreground": "bool",
    "meetings.count_while_locked": "bool",
    "meetings.calendar_ics": "strlist",
    "meetings.teams_title_patterns": "titlepatterns",
    "meetings.outlook_title_patterns": "titlepatterns",
    "push.round_minutes": "num+",
    "push.round_mode": "enum:nearest,up,down",
    "push.min_entry_minutes": "num+",
    "push.max_hours_per_day": "hours",
    "push.allow_weekends": "bool",
    "push.include_today": "bool",
    "push.comment_detail": "enum:none,apps,contexts",
    "git.enabled": "bool",
    "git.roots": "strlist",
    "git.max_depth": "num+",
    "git.author_emails": "strlist",
    "github.enabled": "bool",
    "ui.week_starts_monday": "bool",
    "ui.theme": "enum:auto,light,dark",
    "mcp.enabled": "bool",
    "mcp.exclude_apps": "strlist",
    "screenshots.enabled": "bool",
    "screenshots.interval_min": "num+",
    "screenshots.retention_days": "num+",
    "screenshots.max_total_mb": "num+",
    "screenshots.exclude_apps": "strlist",
    "screenshots.exclude_domains": "strlist",
    "screenshots.in_meetings": "bool",
    "notifications.daily_digest": "bool",
    "notifications.daily_digest_time": "hhmm",
}

# Changes that weaken a company safety rule need ``"confirm_safety_change": true`` in the patch.
_SAFETY_CHECKS = ("push.allow_weekends", "push.max_hours_per_day", "openproject.allowed_project_ids")

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MISSING = object()


class ConfigError(ValueError):
    pass


# --------------------------------------------------------------------------- paths


def config_dir() -> Path:
    env = os.environ.get("KIPLY_CONFIG_DIR")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "kiply"


def data_dir() -> Path:
    env = os.environ.get("KIPLY_DATA_DIR")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "kiply"


def config_file() -> Path:
    return config_dir() / "config.json"


def secrets_file() -> Path:
    return config_dir() / "secrets.json"


def token_file() -> Path:
    return config_dir() / "ingest-token"


def ui_token_file() -> Path:
    return config_dir() / "ui-token"


def mcp_token_file() -> Path:
    """The token of ``kiply mcp``: it opens only the /api/mcp/* routes (never the UI, never a push)."""
    return config_dir() / "mcp-token"


def extension_file() -> Path:
    return config_dir() / "extension.json"


def nonce_file() -> Path:
    return config_dir() / "open-nonce"


def db_path() -> Path:
    return data_dir() / "kiply.db"


def ensure_dirs() -> None:
    """Create the config and data dirs (mode 0700). Only directories created here are chmod-ed."""
    for d in (config_dir(), data_dir()):
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)


# --------------------------------------------------------------------------- dict helpers


def deep_merge(base: dict, override: dict) -> dict:
    """New dict: ``override`` merged into ``base`` recursively (lists/scalars replaced)."""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def get(cfg: dict, dotted: str, default: Any = None) -> Any:
    """Read ``section.key`` from cfg, then DEFAULTS, then ``default``."""
    for source in (cfg, DEFAULTS):
        cur: Any = source
        for part in dotted.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                cur = _MISSING
                break
        if cur is not _MISSING:
            return cur
    return default


def _flatten(d: dict, prefix: str = "") -> list[tuple[str, Any]]:
    """Leaf paths of a settings patch. A path that is itself a schema entry (including list and map
    leaves) is a leaf; any other dict is descended into."""
    out: list[tuple[str, Any]] = []
    for k, v in d.items():
        path = f"{prefix}{k}"
        if path not in _SCHEMA and isinstance(v, dict) and v:
            out.extend(_flatten(v, path + "."))
        else:
            out.append((path, v))
    return out


def _refuse_dotted_keys(d: dict) -> None:
    """A settings patch names a setting by NESTING (``{"push": {"round_minutes": 30}}``). A dotted key
    (``{"push.round_minutes": 30}``) was accepted for some paths and stored where nothing reads it, and made the base URL
    check crash, so it is refused at every level. Descends like ``_flatten``: the keys inside a list or map LEAF are
    data (``tracking.pwa_apps`` maps host names, which hold dots) and are not looked at."""
    def walk(node: dict, prefix: str) -> None:
        for key, value in node.items():
            if not isinstance(key, str) or "." in key:
                raise ConfigError("setting names may not contain a dot: send settings inside nested objects, "
                                  "like {\"push\": {\"round_minutes\": 30}}")
            path = prefix + key
            if path not in _SCHEMA and isinstance(value, dict) and value:
                walk(value, path + ".")
    walk(d, "")


def _pget(d: dict, dotted: str) -> Any:
    """Read a dotted path from ``d`` only (NO fallback to DEFAULTS); None when absent."""
    cur: Any = d
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


# --------------------------------------------------------------------------- file io


def _atomic_write(path: Path, data: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    os.chmod(path, mode)


def _read_json_object(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ConfigError(f"{path.name} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} must contain a JSON object")
    return data


def _reject_constant(name: str) -> Any:
    raise ValueError(f"invalid JSON constant {name}")


# --------------------------------------------------------------------------- load / save


def load_raw() -> dict:
    """The user's overrides as stored (no defaults, no env overrides, no secrets)."""
    raw = _read_json_object(config_file())
    raw.pop("openproject_api_key", None)
    if isinstance(raw.get("openproject"), dict):
        raw["openproject"].pop("api_key", None)  # never honoured here: the key lives in secrets.json only
    return raw


def mail_details(cfg: Any) -> bool:
    """The switch of the mail clients (``tracking.mail_details``)."""
    c = cfg if isinstance(cfg, dict) else {}
    return get(c, "tracking.mail_details", True) is not False


def load() -> dict:
    """Defaults + user overrides (+ ``KIPLY_PORT``). Never contains the API key."""
    cfg = deep_merge(DEFAULTS, load_raw())
    port_env = os.environ.get("KIPLY_PORT")
    if port_env:
        cfg["server"]["port"] = int(port_env)
    validate(cfg)
    return cfg


_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "cfg": None, "warned": None}


def load_cached() -> dict:
    """``load()`` keyed on the file mtime. On a corrupt/invalid file returns the last good config
    (or the defaults) instead of raising, so ingest threads never fail because of a half-written file."""
    path = config_file()
    try:
        st = path.stat()
        key: Any = (st.st_mtime_ns, st.st_size, os.environ.get("KIPLY_PORT"))
    except FileNotFoundError:
        key = ("missing", os.environ.get("KIPLY_PORT"))
    with _cache_lock:
        if _cache["key"] == key and _cache["cfg"] is not None:
            return _cache["cfg"]
        try:
            cfg = load()
            _cache.update(key=key, cfg=cfg, warned=None)
        except ConfigError as exc:
            if _cache["warned"] != key:
                _cache["warned"] = key
                print(f"kiply: invalid config ignored ({exc}); using last good config", flush=True)
            if _cache["cfg"] is None:
                _cache["cfg"] = copy.deepcopy(DEFAULTS)
            _cache["key"] = key
        return _cache["cfg"]


def _store_raw(raw: dict) -> None:
    validate(deep_merge(DEFAULTS, raw))
    _atomic_write(config_file(), json.dumps(raw, indent=2, sort_keys=True) + "\n")
    with _cache_lock:
        _cache["key"] = None


def save_raw(raw: dict) -> None:
    """Replace the user overrides file (used by installers / CLI). Validates the merged result."""
    _store_raw(raw)


def update(patch: dict) -> dict:
    """Deep-merge ``patch`` into the RAW user overrides, validate, store only overrides; return ``load()``."""
    raw = deep_merge(load_raw(), patch)
    _store_raw(raw)
    return load()


# --------------------------------------------------------------------------- validation


def validate_base_url(url: str, trusted_hosts: list[str] | None = None) -> str:
    """Validate and normalise an OpenProject base URL (https, trusted host, no userinfo/query/fragment).
    Plain http is accepted only for loopback hosts when ``KIPLY_ALLOW_INSECURE_OP=1`` (tests)."""
    if not isinstance(url, str) or not url.strip():
        raise ConfigError("openproject.base_url must be a non-empty URL")
    url = url.strip()
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        _ = parts.port
    except ValueError as exc:
        raise ConfigError(f"openproject.base_url is not a valid URL: {exc}") from exc
    if "@" in parts.netloc or parts.username or parts.password:
        raise ConfigError("openproject.base_url must not contain credentials")
    if parts.query or parts.fragment:
        raise ConfigError("openproject.base_url must not contain a query or fragment")
    if not host or not host.isascii():
        raise ConfigError("openproject.base_url host must be ASCII (use punycode)")
    insecure_ok = os.environ.get("KIPLY_ALLOW_INSECURE_OP") == "1" and host in ("127.0.0.1", "localhost", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and insecure_ok):
        raise ConfigError("openproject.base_url must use https")
    trusted = [h.lower() for h in (trusted_hosts if trusted_hosts is not None else DEFAULTS["openproject"]["trusted_hosts"])]
    if host not in trusted and not insecure_ok:
        raise ConfigError(f"host {host!r} is not in openproject.trusted_hosts (trust it with: kiply config trust-host {host})")
    path = parts.path.rstrip("/")
    netloc = parts.netloc.lower()
    return f"{parts.scheme}://{netloc}{path}"


def _check_type(path: str, value: Any, spec: str) -> None:
    def bad(msg: str) -> None:
        raise ConfigError(f"{path}: {msg}")

    def is_num(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")

    if spec == "bool":
        if not isinstance(value, bool):
            bad("must be true or false")
    elif spec == "num+":
        if not (is_num(value) and value > 0):
            bad("must be a positive number")
    elif spec == "hours":
        if not (is_num(value) and 0 < value <= 24):
            bad("must be a number in (0, 24]")
    elif spec == "url":
        if not isinstance(value, str):
            bad("must be a string")
    elif spec == "path|null":
        if value is not None and not isinstance(value, str):
            bad("must be a string or null")
    elif spec == "int|null":
        if value is not None and not (isinstance(value, int) and not isinstance(value, bool)):
            bad("must be an integer or null")
    elif spec in ("intlist+", "intlist"):
        if not (isinstance(value, list) and all(isinstance(i, int) and not isinstance(i, bool) for i in value)):
            bad("must be a list of integers")
        if spec == "intlist+" and not value:
            bad("must not be empty (an empty scope would allow nothing)")
    elif spec == "strlist":
        if not (isinstance(value, list) and all(isinstance(i, str) and len(i) <= 2048 for i in value)):
            bad("must be a list of strings")
        if len(value) > 500:
            bad("too many entries")
    elif spec == "titlepatterns":
        # Deliberately NOT checked on load: these keys were free-form hand-edit keys before they were settings, and the
        # consumer (enrich.teams) already ignores every entry it cannot use. A strict check here would make one old entry
        # invalidate the whole config.json. ``apply_settings_patch`` (the only writer a user reaches) is strict.
        pass
    elif spec == "datelist":
        if not (isinstance(value, list) and all(isinstance(i, str) and _DAY_RE.match(i) for i in value)):
            bad("must be a list of YYYY-MM-DD dates")
    elif spec == "intmap":
        if not (isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
                                                 for k, v in value.items())):
            bad("must be an object mapping strings to integers")
    elif spec == "strmap":
        if not (isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())):
            bad("must be an object mapping strings to strings")
    elif spec == "schedule":  # a whole object (enabled, days, start, end); apply_settings_patch merges a partial one first
        try:
            schedule_mod.check(value)
        except schedule_mod.ScheduleError as exc:
            bad(str(exc))
    elif spec == "hhmm":
        try:
            schedule_mod.hhmm_minutes(value)
        except schedule_mod.ScheduleError:
            bad('must be a time like "18:00" (24-hour clock, HH:MM)')
    elif spec.startswith("enum:"):
        if value not in spec[5:].split(","):
            bad(f"must be one of {spec[5:]}")
    else:  # pragma: no cover
        raise AssertionError(spec)


# --------------------------------------------------------------------------- Teams / Outlook title patterns
#
# ``meetings.teams_title_patterns`` / ``meetings.outlook_title_patterns`` hold regular expressions that run against window
# titles, which other people influence (a chat name, a page title). The consumer (``enrich.teams``) already ignores what
# it cannot use and runs a guard rail; THIS is the gate every pattern a user saves passes. It is deliberately smaller than
# Python's ``re``: a pattern is accepted only when
#
#   1. its entry has exactly the shape the consumer reads (kind, pattern, strength) and passes the consumer's own checks,
#      so nothing is saved that would be silently ignored;
#   2. it stays inside a small grammar (literals, classes, ``.``, ``\d \s \w`` and their negations, ``^ $ \b``, ``(?:...)``
#      and ``(?P<known name>...)`` groups, ``| * + ? {m,n}``): no back-reference, look-around, inline flag, conditional,
#      atomic group or possessive quantifier; a repeated group may only hold plain characters; counts, depth, wide
#      quantifiers, wildcards (``.*``, ``[^x]+``, ``\S+``), repeats that can swallow each other's characters and choice
#      points are bounded (the polynomial shapes ``.*.*.*.*`` and ``.*;.*;.*;.*;`` cost n**k steps on n characters);
#   3. it survives ``probe_title_patterns``: compiled and run on adversarial 300-character titles built from the pattern's OWN
#      literals, in a child process where every match has a CPU budget (``_PROBE_MATCH_BUDGET_S``) and the whole run is
#      killed after a few seconds, because a runaway ``re`` match inside this process could not be interrupted.
#
# 2 makes the classic catastrophic shapes impossible and bounds the rest; 3 is the measurement behind the bounds (it is
# empirical, not a proof, and says so). Checked at save time only: ``load()`` stays lenient (see ``_check_type``), so a
# hand-edited pattern is still only as safe as the consumer's guard rail.

_TITLE_PATTERN_KEYS = ("teams_title_patterns", "outlook_title_patterns")
MAX_TITLE_PATTERNS = 20  # the consumer compiles the first 20 and ignores the rest
MAX_TITLE_PATTERN_LEN = 300  # the consumer refuses longer patterns; titles are matched on their first 300 characters
_TITLE_STRENGTHS = ("", "strong", "weak")
_TITLE_GROUPS = {
    "teams_title_patterns": frozenset({"section", "chat", "team", "channel", "meeting", "tenant"}),
    "outlook_title_patterns": frozenset({"section", "account"}),
}
_MAX_REPEAT = 300  # a count above the title length means nothing, and Python raises OverflowError far above it
_MAX_WIDE = 8  # quantifiers that can repeat (``* + {m,n}`` with n > 1); a channel pattern with literal separators has 3
_MAX_WILD = 3  # of those, the ones that repeat a wildcard (``.``, ``[^x]``, ``\S \W \D``): a channel/team/tenant pattern has 3
_MAX_LINKED = 3  # repeating items that can swallow each other's characters (``\w*\w*\w*``, ``.*;.*;.*;``): n**k steps, whole pattern
_MAX_OPTIONAL = 8  # ``?`` / ``{0,1}`` items
_MAX_BARS = 40  # ``|`` in the whole pattern
_MAX_ALT_GROUPS = 4  # groups that contain a ``|``
_MAX_DEPTH = 3
_PROBE_TIMEOUT_S = 5.0  # wall clock; a fine pattern needs about 30 ms, so this only matters to one that hangs
_PROBE_MATCH_BUDGET_S = 0.025  # CPU seconds one match may take on any probe title: natural patterns need about 0.0001
_probe_lock = threading.Lock()  # one probe process at a time, whatever the number of concurrent requests
_BRACE_RE = re.compile(r"\{(\d*)(?:(,)(\d*))?\}")
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,30}>")
_TITLE_CTRL_RE = re.compile("[\\x00-\\x1f\\x7f-\\x9f\ud800-\udfff  ​-‏‪-‮⁠-⁩﻿]")
_INF = float("inf")


class _Unsafe(Exception):
    """The reason a pattern is outside the safe subset (never contains the pattern itself)."""


_SAMPLE = tuple(chr(c) for c in range(32, 127)) + ("\x01", "\u00e9", "\u00f1", "\u20ac", "\u6f22")  # what an atom is asked about


def _atom_chars(atom: str, sample: tuple) -> frozenset:
    """The characters of ``sample`` that one pattern atom (a literal, ``.``, an escape or a ``[...]`` class, the scanner has just
    accepted it) can match. A fragment ``re`` cannot compile (the real compile refuses the whole pattern next) counts as
    matching everything."""
    try:
        rx = re.compile(atom, re.IGNORECASE | re.DOTALL)
    except (re.error, OverflowError, RecursionError, ValueError):
        return frozenset(sample)
    return frozenset(c for c in sample if rx.fullmatch(c))


def _linked(slots: list[tuple[frozenset, str]]) -> int:
    """How many repeating items of ``slots`` can swallow another one's characters. A title made of such characters is split
    between k linked items in n**k ways before the match gives up, and the counts of separate groups of them multiply, so
    the number is taken over the whole pattern. ``slots`` are ``(characters, kind)`` in pattern order, kind ``W`` a repeat
    of at least one, ``Z`` a repeat that may match nothing, ``O`` an optional item, ``M`` a character that has to be there.
    Two repeats are linked when they share a character and every item between them is skippable (``O``, ``Z``) or can
    match a shared character: ``.*;.*;.*`` (both sides can swallow the separator) and ``\\w*\\w*`` are linked;
    ``[^|]+? *[|] *[^|]+?`` is not (the ``|`` cannot be swallowed, so the split is unique)."""
    wide = [i for i, (_c, kind) in enumerate(slots) if kind in "WZ"]
    linked: set[int] = set()
    for jx, j in enumerate(wide):
        for i in wide[:jx]:
            shared = slots[i][0] & slots[j][0]
            if shared and all(kind in "OZ" or chars & shared for chars, kind in slots[i + 1:j]):
                linked.update((i, j))
    return len(linked)


def _scan_title_regex(pattern: str, groups_allowed: frozenset) -> None:
    """Raise ``_Unsafe`` unless ``pattern`` is inside the grammar described above. Pure: ``re`` only ever sees one atom at a
    time (``_atom_chars``), never the pattern, so no pattern can make this slow."""
    n = len(pattern)
    pos = 0
    count = {"wide": 0, "wild": 0, "optional": 0, "bars": 0, "alt_groups": 0}
    sample = _SAMPLE + tuple(sorted({c for c in pattern if ord(c) > 126} - set(_SAMPLE)))[:20]
    slots: list[tuple[frozenset, str]] = []  # every item in pattern order, for ``_longest_chain``
    skippable: list[tuple[int, int]] = []  # slot ranges of groups that may match nothing: (?:...)? and groups with a |

    def parse_class() -> bool:
        """Skip one ``[...]``; True when it is negated (``[^x]``: a wildcard)."""
        nonlocal pos
        pos += 1  # [
        negated = pos < n and pattern[pos] == "^"
        if negated:
            pos += 1
        first = True
        while pos < n:
            ch = pattern[pos]
            if ch == "]" and not first:
                pos += 1
                return negated
            first = False
            if ch == "\\":
                if pos + 1 >= n:
                    raise _Unsafe("a backslash at the end of the pattern")
                nxt = pattern[pos + 1]
                if not (nxt in "dDsSwW" or (nxt.isascii() and not nxt.isalnum())):
                    raise _Unsafe(f"the escape \\{nxt} is not allowed")
                pos += 2
                continue
            if ch == "[":
                raise _Unsafe("a [ inside a character class must be written \\[")
            if pattern[pos:pos + 2] in ("--", "&&", "~~", "||"):
                raise _Unsafe("a character class may not hold " + pattern[pos:pos + 2])
            pos += 1
        raise _Unsafe("a character class is not closed")

    def parse_alt(depth: int) -> dict:
        nonlocal pos
        info = {"quant": False, "alt": False, "group": False, "consuming": 0}
        while pos < n:
            ch = pattern[pos]
            if ch == ")":
                if depth == 0:
                    raise _Unsafe("a ) without its (")
                return info
            if ch == "|":
                info["alt"] = True
                count["bars"] += 1
                pos += 1
                continue
            body: dict | None = None
            assertion = broad = wide = optional = False
            lo, group_start, item_start = 1, len(slots), pos
            if ch == "(":
                if depth + 1 > _MAX_DEPTH:
                    raise _Unsafe(f"groups may be nested at most {_MAX_DEPTH} deep")
                pos += 1
                if pattern.startswith("?:", pos):
                    pos += 2
                elif pattern.startswith("?P<", pos):
                    m = _NAME_RE.match(pattern, pos + 3)
                    if not m or m.group(0)[:-1] not in groups_allowed:
                        raise _Unsafe("a named group must be one of " + ", ".join(sorted(groups_allowed)))
                    pos = m.end()
                elif pattern.startswith("?", pos):
                    raise _Unsafe("only (?:...) and (?P<name>...) groups are allowed (no look-around, flags or back-references)")
                body = parse_alt(depth + 1)
                if pos >= n or pattern[pos] != ")":
                    raise _Unsafe("a ( is not closed")
                pos += 1
                if body["alt"]:
                    count["alt_groups"] += 1
                info["group"] = True
            elif ch == "[":
                broad = parse_class()
            elif ch == "\\":
                if pos + 1 >= n:
                    raise _Unsafe("a backslash at the end of the pattern")
                nxt = pattern[pos + 1]
                if nxt in "dDsSwW" or (nxt.isascii() and not nxt.isalnum()):
                    broad = nxt in "SWD"
                elif nxt in "bB":
                    assertion = True
                else:
                    raise _Unsafe(f"the escape \\{nxt} is not allowed")
                pos += 2
            elif ch in "^$":
                assertion = True
                pos += 1
            elif ch in "*+?":
                raise _Unsafe("a quantifier with nothing to repeat")
            elif ch == "{":
                raise _Unsafe("a literal { must be written \\{")
            else:
                broad = ch == "."
                pos += 1  # a literal character or '.'
            atom_end = pos
            if pos < n and pattern[pos] in "*+?{":
                if pattern[pos] == "{":
                    m = _BRACE_RE.match(pattern, pos)
                    if m is None or (not m.group(1) and not m.group(3)):
                        raise _Unsafe("a literal { must be written \\{")
                    lo = int(m.group(1)) if m.group(1) else 0
                    hi = (int(m.group(3)) if m.group(3) else _INF) if m.group(2) else lo
                    pos = m.end()
                else:
                    lo, hi = {"*": (0, _INF), "+": (1, _INF), "?": (0, 1)}[pattern[pos]]
                    pos += 1
                if lo > _MAX_REPEAT or (hi != _INF and hi > _MAX_REPEAT) or lo > hi:
                    raise _Unsafe(f"a repeat count must be between 0 and {_MAX_REPEAT}")
                if assertion:
                    raise _Unsafe("an anchor cannot be repeated")
                if pos < n and pattern[pos] == "?":
                    pos += 1  # lazy
                if pos < n and (pattern[pos] in "*+?" or (pattern[pos] == "{" and _BRACE_RE.match(pattern, pos))):
                    raise _Unsafe("a quantifier cannot follow a quantifier")
                info["quant"] = True
                wide = hi == _INF or hi > 1
                optional = not wide and lo == 0
                if wide:
                    count["wide"] += 1
                    count["wild"] += broad
                    if body is not None and (body["quant"] or body["alt"] or body["group"] or not body["consuming"]):
                        raise _Unsafe("a group that repeats may only hold plain characters (no quantifier, | or group)")
                elif optional:
                    count["optional"] += 1
            if body is None and not assertion:
                atom = pattern[item_start:atom_end]
                slots.append((frozenset(sample) if atom == "." else _atom_chars(atom, sample),
                              ("W" if lo else "Z") if wide else "O" if optional else "M"))
            elif body is not None:  # the items of the group were appended while its body was parsed
                if wide:  # plain characters only: one repeat that can swallow any of them
                    chars = frozenset().union(*(c for c, _kind in slots[group_start:]))
                    del slots[group_start:]
                    slots.append((chars, "W" if lo else "Z"))
                elif optional or body["alt"]:
                    skippable.append((group_start, len(slots)))
            if body is None and not assertion:
                info["consuming"] += 1
        if depth:
            raise _Unsafe("a ( is not closed")
        return info

    parse_alt(0)
    if max(_linked([s for i, s in enumerate(slots) if not any(a <= i < b for a, b in gone)])
           for gone in [[], *([r] for r in skippable), skippable]) > _MAX_LINKED:  # each skippable group present, absent, all absent
        raise _Unsafe(f"at most {_MAX_LINKED} repeating items in all that can take each other's characters (such as .*.*.*.*, "
                      ".*;.*;.*;.*; or *[|] *[^|]+? *[|] *: write a single space between parts instead of ' *')")

    for key, limit, what in (("wide", _MAX_WIDE, "repeating quantifiers (* + {m,n})"),
                             ("wild", _MAX_WILD, "repeating wildcards (.* .+ [^x]* \\S+)"), ("optional", _MAX_OPTIONAL, "optional items (?)"),
                             ("bars", _MAX_BARS, "alternatives (|)"), ("alt_groups", _MAX_ALT_GROUPS, "groups with alternatives")):
        if count[key] > limit:
            raise _Unsafe(f"at most {limit} {what}")


def title_pattern_problem(key: str, pattern: str) -> str | None:
    """The reason (one sentence, never the pattern) ``pattern`` is outside the grammar ``apply_settings_patch`` enforces, or
    ``None``. ``key`` is ``teams_title_patterns`` or ``outlook_title_patterns``. Pure and fast (the pattern is scanned, never
    run): for the consumer, which meets patterns that never went through the gate (``load()`` is lenient, so a hand-edited
    ``config.json`` entry reaches the matcher untouched)."""
    if key not in _TITLE_GROUPS or not isinstance(pattern, str):
        return "not a title pattern"
    if len(pattern) > MAX_TITLE_PATTERN_LEN or _TITLE_CTRL_RE.search(pattern):
        return "too long or holds control characters"
    try:
        _scan_title_regex(pattern, _TITLE_GROUPS[key])
    except _Unsafe as exc:
        return str(exc)
    return None


def _title_check_failed(path: str, index: int | None, message: str) -> ConfigError:
    where = path if index is None else f"{path}[{index}]"
    return ConfigError(f"{where}: {message}")


def check_title_patterns(path: str, value: Any) -> list[dict]:
    """Validate the value of ``meetings.teams_title_patterns`` / ``meetings.outlook_title_patterns`` and return the
    canonical list ``[{"kind", "pattern", "strength"}]`` (``strength`` always present: ``""``, ``"strong"`` or ``"weak"``).
    Raises ``ConfigError`` naming the entry; nothing about the pattern text is echoed. Does not run the time probe."""
    key = path.rsplit(".", 1)[-1]
    if key not in _TITLE_GROUPS:  # pragma: no cover - only called for the two schema keys
        raise AssertionError(path)
    if not isinstance(value, list):
        raise _title_check_failed(path, None, "must be a list of {kind, pattern, strength} entries")
    if len(value) > MAX_TITLE_PATTERNS:
        raise _title_check_failed(path, None, f"at most {MAX_TITLE_PATTERNS} patterns")
    try:
        from .enrich import teams as consumer  # lazy: enrich imports config
        kinds, consumer_ok = consumer._KINDS, consumer._regex_is_safe  # noqa: SLF001 - the consumer's own gate
    except (ImportError, AttributeError):
        raise ConfigError(f"{path}: the pattern checks are unavailable") from None
    out: list[dict] = []
    for i, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise _title_check_failed(path, i, "must be an object {kind, pattern, strength}")
        extra = set(entry) - {"kind", "pattern", "strength"}
        if extra:
            raise _title_check_failed(path, i, "unknown field(s): " + ", ".join(sorted(str(k)[:30] for k in extra)))
        kind, pattern, strength = entry.get("kind"), entry.get("pattern"), entry.get("strength", "")
        if strength is None:
            strength = ""
        if not isinstance(kind, str) or kind not in kinds:  # not hashable input (a list, an object) must be a 400, not a 500
            raise _title_check_failed(path, i, "kind must be one of " + ", ".join(sorted(kinds)))
        if strength not in _TITLE_STRENGTHS:
            raise _title_check_failed(path, i, "strength must be strong, weak or empty")
        if not isinstance(pattern, str) or not pattern:
            raise _title_check_failed(path, i, "pattern must be a non-empty string")
        if len(pattern) > MAX_TITLE_PATTERN_LEN:
            raise _title_check_failed(path, i, f"pattern may have at most {MAX_TITLE_PATTERN_LEN} characters")
        if _TITLE_CTRL_RE.search(pattern):
            raise _title_check_failed(path, i, "pattern may not contain control or line-break characters")
        try:
            _scan_title_regex(pattern, _TITLE_GROUPS[key])
        except _Unsafe as exc:
            raise _title_check_failed(path, i, f"pattern not allowed: {exc}") from None
        try:
            re.compile(pattern, re.IGNORECASE)
        except (re.error, OverflowError, RecursionError, ValueError):
            raise _title_check_failed(path, i, "pattern is not a valid regular expression") from None
        if not consumer_ok(pattern):  # what the consumer would silently drop: say so instead of saving a dead entry
            raise _title_check_failed(path, i, "pattern not allowed: the title matcher would ignore it (a group that "
                                               "holds a repeat is directly followed by another repeat, such as \\s*)")
        out.append({"kind": kind, "pattern": pattern, "strength": strength})
    return out


_PROBE_BASE = " a|-1"  # characters titles are full of, whatever the pattern says
_PROBE_TAIL = "\x01"  # a character no literal accepts: a pattern that backtracks has to fail at the very end
_PROBE_LEN = 299  # plus the tail: the title matcher sees at most 300 characters


def _pattern_literals(pattern: str) -> tuple[list[str], list[str]]:
    """``(runs, chars)``: the runs of literal characters the pattern spells out, in order (``Chat: `` in ``^Chat: .*!$``),
    and every literal character it mentions, members of a ``[...]`` class included. A heuristic that builds probe titles,
    not a parser: a wrong guess only makes one probe title less nasty (``_scan_title_regex`` is what bounds the grammar)."""
    runs: list[str] = []
    chars: list[str] = []
    cur: list[str] = []
    n, i = len(pattern), 0
    literal = False  # the previous token was a literal character (a quantifier may make it optional)

    def end_run() -> None:
        if cur:
            runs.append("".join(cur))
            cur.clear()

    while i < n:
        ch = pattern[i]
        was_literal, literal = literal, False
        if ch == "\\" and i + 1 < n:
            nxt = pattern[i + 1]
            i += 2
            if nxt.isalnum():  # \d \s \w \b ...: a class or an anchor, not a character
                end_run()
            else:
                cur.append(nxt)
                chars.append(nxt)
                literal = True
        elif ch == "[":
            end_run()
            i += 1
            first = True
            while i < n and (pattern[i] != "]" or first):
                if pattern[i] == "\\" and i + 1 < n and not pattern[i + 1].isalnum():
                    chars.append(pattern[i + 1])
                    i += 1
                elif pattern[i] not in "^\\-" or (pattern[i] == "-" and not first):
                    chars.append(pattern[i])
                first = False
                i += 1
            i += 1
        elif ch in "*+?":
            if was_literal and ch in "*?" and cur:
                cur.pop()  # 'x*' / 'x?' may match nothing: it is not part of what the title has to spell
            end_run()
            i += 1
        elif ch == "{":
            close = pattern.find("}", i)
            if was_literal and cur and pattern.startswith(("{0", "{,"), i):
                cur.pop()
            end_run()
            i = close + 1 if close > i else i + 1
        elif ch in "(|)^$.":
            end_run()
            i += 1
            if ch == "(" and pattern.startswith("?:", i):
                i += 2
            elif ch == "(" and pattern.startswith("?P<", i):
                close = pattern.find(">", i)
                i = close + 1 if close > i else i + 1
        else:
            cur.append(ch)
            chars.append(ch)
            literal = True
            i += 1
    end_run()
    return runs, chars


def _probe_strings(pattern: str) -> list[str]:
    """Adversarial titles of at most 300 characters for ONE pattern, built from the characters the pattern itself spells
    out (a sampled alphabet missed ``;`` in ``.*;.*;.*;.*;``, and a literal prefix such as ``Chat: `` made every title
    fail at once): every literal character repeated; alternating pairs; two blocks of different characters (the cost of
    two chains multiplies); the pattern's leading literals followed by a long filler; each literal run repeated (a
    multi-character separator); and all the runs side by side. Each ends in ``_PROBE_TAIL``."""
    runs, mentioned = _pattern_literals(pattern)
    runs = [r[:60] for r in runs[:6]]
    short = [c for r in runs if len(r) <= 3 for c in r]  # separators and single literals: what a wildcard is likely to swallow
    punctuation = [c for c in mentioned if not c.isalnum()]
    alphabet = list(dict.fromkeys([*short[:6], *punctuation[:6], *_PROBE_BASE, *(c for c in mentioned if c.isalnum())]))[:16]
    bodies = [c * _PROBE_LEN for c in alphabet]
    head = alphabet[:7]
    bodies += [(a + b) * (_PROBE_LEN // 2) + a for a in head[:6] for b in head[:6] if a != b]
    for k in range(1, min(len(runs), 3) + 1):
        prefix = "".join(runs[:k])[:100]
        bodies += [prefix + f * _PROBE_LEN for f in alphabet[:8]]
        bodies += [lead * m + prefix + f * _PROBE_LEN for lead in alphabet[:4] for f in alphabet[:4] for m in (1, 100)]  # a wildcard first
    bodies += [a * cut + b * (_PROBE_LEN - cut) for a in head for b in head if a != b
               for cut in (_PROBE_LEN // 4, _PROBE_LEN // 2, 3 * _PROBE_LEN // 4)]  # two blocks: a chain after a chain
    bodies += [r * _PROBE_LEN for r in runs[:4]]
    if len(runs) > 1:
        share = _PROBE_LEN // len(runs)
        bodies.append("".join((r * _PROBE_LEN)[:share] for r in runs))
        bodies += ["".join(r + f * share for r in runs) for f in alphabet[:4]]
    return list(dict.fromkeys(b[:_PROBE_LEN] + _PROBE_TAIL for b in bodies))


# The child: every match gets a CPU budget enforced by a virtual-time timer (CPython's ``re`` checks for signals every few
# thousand steps, so a runaway match IS interrupted, in about the budget instead of at the wall-clock timeout); the process
# timeout and RLIMIT_CPU stay behind it as the backstop for a platform without the timer.
_PROBE_SCRIPT = (
    "import json, re, signal, sys, time\n"
    "try:\n"
    "    import resource\n"
    "    resource.setrlimit(resource.RLIMIT_CPU, (4, 4))\n"
    "    resource.setrlimit(resource.RLIMIT_AS, (768 << 20, 768 << 20))\n"
    "except Exception:\n"
    "    pass\n"
    "class Slow(Exception):\n"
    "    pass\n"
    "def on_timer(signum, frame):\n"
    "    raise Slow()\n"
    "timer = hasattr(signal, 'setitimer') and hasattr(signal, 'SIGVTALRM')\n"
    "if timer:\n"
    "    signal.signal(signal.SIGVTALRM, on_timer)\n"
    "job = json.load(sys.stdin)\n"
    "budget = job['budget']\n"
    "for i, (pattern, strings) in enumerate(job['items']):\n"
    "    sys.stdout.write('%d\\n' % i)\n"
    "    sys.stdout.flush()\n"
    "    rx = re.compile(pattern, re.IGNORECASE)\n"
    "    for text in strings:\n"
    "        started = time.process_time()\n"
    "        if timer:\n"
    "            signal.setitimer(signal.ITIMER_VIRTUAL, budget)\n"
    "        try:\n"
    "            rx.match(text)\n"
    "        except Slow:\n"
    "            sys.exit(3)\n"
    "        finally:\n"
    "            if timer:\n"
    "                signal.setitimer(signal.ITIMER_VIRTUAL, 0)\n"
    "        if time.process_time() - started > budget:\n"
    "            sys.exit(3)\n"
    "sys.stdout.write('done\\n')\n"
)


def probe_title_patterns(probes: list[tuple[str, int, str]]) -> None:
    """Run ``(path, index, pattern)`` probes in one child process (``python -I``, CPU and memory limited, killed after
    ``_PROBE_TIMEOUT_S``): each pattern is matched against its own adversarial titles (``_probe_strings``) and no single
    match may take more than ``_PROBE_MATCH_BUDGET_S`` of CPU. Raises ``ConfigError`` naming the first pattern that is too
    slow or cannot be checked: fail closed, an unavailable check never means accepted."""
    if not probes:
        return
    job = json.dumps({"budget": _PROBE_MATCH_BUDGET_S, "items": [[p, _probe_strings(p)] for _path, _i, p in probes]})
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ}
    reached = -1
    try:
        with _probe_lock:
            done = subprocess.run([sys.executable, "-I", "-c", _PROBE_SCRIPT], input=job, capture_output=True, text=True,
                                  errors="replace", timeout=_PROBE_TIMEOUT_S, env=env, check=False)
        out, ok = done.stdout or "", done.returncode == 0
    except subprocess.TimeoutExpired as exc:  # run() has killed and reaped the child by now
        out, ok = exc.stdout or "", False
        if isinstance(out, bytes):
            out = out.decode("ascii", "replace")
    except (OSError, ValueError):
        raise ConfigError("meetings: the title patterns could not be checked on this machine, so they were not saved") from None
    lines = [ln for ln in out.split() if ln.isdigit()]
    if lines:
        reached = int(lines[-1])
    if ok and out.split()[-1:] == ["done"]:
        return
    path, index, _p = probes[reached] if 0 <= reached < len(probes) else probes[0]
    raise _title_check_failed(path, index, "pattern is too slow on long titles (or could not be checked): simplify it")


def validate(cfg: dict) -> None:
    """Validate the merged config (called on every load and save)."""
    port = get(cfg, "server.port")
    if not (isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535):
        raise ConfigError("server.port must be 1-65535")
    hosts = get(cfg, "openproject.trusted_hosts")
    if not (isinstance(hosts, list) and all(isinstance(h, str) for h in hosts)):
        raise ConfigError("openproject.trusted_hosts must be a list of host names")
    base_url = get(cfg, "openproject.base_url")
    if not isinstance(base_url, str):
        raise ConfigError("openproject.base_url must be a string")
    if base_url.strip():  # empty: OpenProject is not configured yet
        validate_base_url(base_url, hosts)
    for path, spec in _SCHEMA.items():
        if path in ("openproject.base_url",):
            continue
        if spec == "intlist+":
            spec = "intlist"  # on disk an empty scope means "not set yet"; the API refuses to set it empty
        value = get(cfg, path, _MISSING)
        if value is _MISSING:
            continue
        _check_type(path, value, spec)
    for urlish in get(cfg, "meetings.calendar_ics", []):
        if not (urlish.startswith("https://") or urlish.startswith(("/", "~"))):
            raise ConfigError("meetings.calendar_ics entries must be https URLs or local .ics paths")


def apply_settings_patch(patch: dict) -> dict:
    """Apply a UI settings patch (PUT /api/settings).

    * unknown / non-patchable keys are rejected (``ConfigError``),
    * ``openproject.api_key`` is write-only and handled separately (stored in secrets.json, never in config.json);
      an empty string clears it; an absent key leaves it untouched,
    * changing the base URL's origin clears the stored key unless the same patch carries a new key,
    * weakening a safety rule needs ``"confirm_safety_change": true`` in the patch,
    * persists only overrides. Returns the new merged config (without secrets)."""
    _refuse_dotted_keys(patch)
    patch = copy.deepcopy(patch)
    confirm = patch.pop("confirm_safety_change", False) is True
    op = patch.get("openproject")
    new_key: Any = _MISSING
    if isinstance(op, dict):
        op.pop("api_key_set", None)
        op.pop("api_key_source", None)
        if "api_key" in op:
            new_key = op.pop("api_key")
            if not isinstance(new_key, str):
                raise ConfigError("openproject.api_key must be a string")
            new_key = new_key.strip()
        if not op:
            patch.pop("openproject")
    leaves = _flatten(patch)
    current = load()
    probes: list[tuple[str, int, str]] = []
    for path, value in leaves:
        spec = _SCHEMA.get(path)
        if spec is None:
            raise ConfigError(f"setting {path!r} is unknown or cannot be changed through the API")
        if path == "openproject.base_url":
            value = validate_base_url(value, get(current, "openproject.trusted_hosts"))
            _set_path(patch, path, value)
        elif spec == "titlepatterns":
            value = check_title_patterns(path, value)
            _set_path(patch, path, value)
            probes.extend((path, i, e["pattern"]) for i, e in enumerate(value))
        elif spec == "schedule":
            # the fields it leaves out keep their current value; what is stored is the whole canonical object
            try:
                value = schedule_mod.check(value, base=get(current, path))
            except schedule_mod.ScheduleError as exc:
                raise ConfigError(f"{path}: {exc}") from None
            _set_path(patch, path, value)
        else:
            _check_type(path, value, spec)
    probe_title_patterns(probes)  # still before anything is written: a refusal changes nothing
    if not confirm:
        if _pget(patch, "push.allow_weekends") is True and not get(current, "push.allow_weekends"):
            raise ConfigError("enabling weekend logging needs confirm_safety_change")
        cap = _pget(patch, "push.max_hours_per_day")
        if cap is not None and cap > SAFE_MAX_HOURS and cap > get(current, "push.max_hours_per_day"):
            raise ConfigError(f"raising the daily cap above {SAFE_MAX_HOURS} h needs confirm_safety_change")
        scope = _pget(patch, "openproject.allowed_project_ids")
        if scope is not None and sorted(scope) != sorted(get(current, "openproject.allowed_project_ids")):
            raise ConfigError("changing the allowed project scope needs confirm_safety_change")
        if _pget(patch, "mcp.enabled") is True and not get(current, "mcp.enabled"):
            raise ConfigError("letting Claude read your activity needs confirm_safety_change")
    old_origin = _origin(get(current, "openproject.base_url"))
    new_base = _pget(patch, "openproject.base_url")
    origin_changed = new_base is not None and _origin(new_base) != old_origin
    new_cfg = update(patch) if leaves else load()
    if new_key is not _MISSING:
        set_api_key(new_key)
    elif origin_changed:
        clear_api_key()
    return new_cfg


def _set_path(d: dict, dotted: str, value: Any) -> None:
    cur = d
    parts = dotted.split(".")
    for p in parts[:-1]:
        cur = cur[p]
    cur[parts[-1]] = value


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{(p.netloc or '').lower()}"


# --------------------------------------------------------------------------- API key (secrets)

_KEY_RE = re.compile(r"^[\x21-\x7e]{1,256}$")  # printable ASCII, no whitespace, max 256


def _check_key(key: str) -> str:
    if not _KEY_RE.match(key):
        raise ConfigError("API key must be 1-256 printable characters without whitespace")
    return key


def set_api_key(key: str) -> None:
    """Store (or, with an empty string, clear) the OpenProject API key in secrets.json (0600)."""
    secrets_data = _read_json_object(secrets_file())
    if key:
        secrets_data["openproject_api_key"] = _check_key(key)
    else:
        secrets_data.pop("openproject_api_key", None)
    _atomic_write(secrets_file(), json.dumps(secrets_data) + "\n")


def clear_api_key() -> None:
    set_api_key("")


def get_api_key(cfg: dict | None = None) -> tuple[str | None, str | None]:
    """(key, source) where source is ``"secrets"|"file"|"env"|None``. Only the OpenProject client
    factory should call this."""
    try:
        stored = _read_json_object(secrets_file()).get("openproject_api_key")
    except ConfigError:
        stored = None
    if isinstance(stored, str) and stored:
        return stored, "secrets"
    cfg = cfg if cfg is not None else load_cached()
    key_file = get(cfg, "openproject.api_key_file")
    if key_file:
        try:
            text = Path(key_file).expanduser().read_text(encoding="utf-8").strip()
            if text:
                return _check_key(text), "file"
        except (OSError, ConfigError):
            pass
    env = os.environ.get("KIPLY_OP_API_KEY", "").strip()
    if env:
        return _check_key(env), "env"
    return None, None


# --------------------------------------------------------------------------- views


def _public_title_patterns(value: Any) -> list[dict]:
    """The title patterns as the Settings editor shows them: what the consumer reads (at most 20 entries, each with text
    ``kind``, ``pattern`` and ``strength``). A hand-edited entry that cannot be used stays visible so it can be fixed."""
    out: list[dict] = []
    if isinstance(value, list):
        for entry in value:
            if isinstance(entry, dict):
                out.append({k: (entry.get(k) if isinstance(entry.get(k), str) else "")[:MAX_TITLE_PATTERN_LEN]
                            for k in ("kind", "pattern", "strength")})
            if len(out) >= MAX_TITLE_PATTERNS:
                break
    return out


def _host_only(url: str) -> str:
    if url.startswith(("/", "~")):
        return "local file"
    try:
        return (urlsplit(url).hostname or "?") + "/…"
    except ValueError:
        return "?"


def public_view(cfg: dict) -> dict:
    """Config safe to send to the UI: no key, ICS URLs reduced to their host."""
    out = copy.deepcopy(cfg)
    op = out.setdefault("openproject", {})
    op.pop("api_key", None)
    key, source = get_api_key(cfg)
    op["api_key_set"] = bool(key)
    op["api_key_source"] = source
    meetings = out.setdefault("meetings", {})
    meetings["calendar_ics_display"] = [_host_only(u) for u in meetings.get("calendar_ics", [])]
    meetings["calendar_ics"] = [None] * len(meetings.get("calendar_ics", []))
    for key in _TITLE_PATTERN_KEYS:
        meetings[key] = _public_title_patterns(meetings.get(key))
    return out


# --------------------------------------------------------------------------- tokens

_token_lock = threading.Lock()
_tokens: dict[str, str] = {}


def _load_or_create_token(path: Path, create: bool) -> str:
    if path.exists():
        st = path.stat()
        if st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) & 0o077:
            os.chmod(path, 0o600)
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 32:
            return token
    if not create:
        raise ConfigError(f"{path.name} missing or invalid")
    token = secrets.token_hex(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        _atomic_write(path, token + "\n")
    else:
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(token + "\n")
        except FileExistsError:  # lost a race with another process: use theirs
            return path.read_text(encoding="utf-8").strip()
    return token


def init_tokens() -> None:
    """Called ONCE at daemon start: load (or create) the three tokens into memory."""
    with _token_lock:
        _tokens["ingest"] = _load_or_create_token(token_file(), True)
        _tokens["ui"] = _load_or_create_token(ui_token_file(), True)
        _tokens["mcp"] = _load_or_create_token(mcp_token_file(), True)


def ingest_token() -> str:
    with _token_lock:
        if "ingest" not in _tokens:
            _tokens["ingest"] = _load_or_create_token(token_file(), True)
        return _tokens["ingest"]


def ui_token() -> str:
    with _token_lock:
        if "ui" not in _tokens:
            _tokens["ui"] = _load_or_create_token(ui_token_file(), True)
        return _tokens["ui"]


def mcp_token() -> str:
    with _token_lock:
        if "mcp" not in _tokens:
            _tokens["mcp"] = _load_or_create_token(mcp_token_file(), True)
        return _tokens["mcp"]


def mcp_token_matches(candidate: str | None) -> bool:
    return bool(candidate) and secrets.compare_digest(candidate.encode(), mcp_token().encode())


def ingest_token_matches(candidate: str | None) -> bool:
    """Constant-time comparison against the in-memory ingest token (never touches the disk)."""
    return bool(candidate) and secrets.compare_digest(candidate.encode(), ingest_token().encode())


def ui_token_matches(candidate: str | None) -> bool:
    return bool(candidate) and secrets.compare_digest(candidate.encode(), ui_token().encode())


def rotate_tokens() -> None:
    """New ingest, UI and MCP tokens. Only the three token files change: the caller rewrites extension.json with
    :func:`write_extension_file` (the Chrome extension follows it through its ``pairing.json`` link) and signals the daemon
    (SIGHUP)."""
    with _token_lock:
        for name, path in (("ingest", token_file()), ("ui", ui_token_file()), ("mcp", mcp_token_file())):
            token = secrets.token_hex(32)
            _atomic_write(path, token + "\n")
            _tokens[name] = token


def reload_tokens() -> None:
    """Re-read the tokens from disk (SIGHUP handler)."""
    with _token_lock:
        _tokens.clear()
    init_tokens()


def write_extension_file(port: int, cfg: dict | None = None) -> dict:
    """Write ``extension.json`` (``{"url", "token"}``), which the GNOME extension reads. A failure raises ``OSError``.

    The Chrome extension reads the same content through ``<chrome extension dir>/pairing.json``, a symlink to this
    file that ``install-app`` creates. The daemon therefore never writes into ``integrations.chrome_extension_dir``: the
    unit does not grant that directory (it holds code Chrome runs, so a compromised daemon must not be able to rewrite
    it), and an atomic write there would replace the link by a regular file that goes stale at the next rotation.
    ``cfg`` is accepted for the callers that pass it and is not used. See docs/CONTRACT-ingest.md."""
    info = {"url": f"http://127.0.0.1:{port}", "token": ingest_token()}
    _atomic_write(extension_file(), json.dumps(info) + "\n")
    return info


# --------------------------------------------------------------------------- pairing nonce


def create_open_nonce() -> str:
    """Written by ``kiply open``; consumed (single use, 60 s TTL) by POST /api/session."""
    nonce = secrets.token_urlsafe(16)
    _atomic_write(nonce_file(), json.dumps({"nonce": nonce, "expires": time.time() + 60}) + "\n")
    return nonce


def consume_open_nonce(candidate: str | None) -> bool:
    """Exchange the pending nonce (single use). A WRONG guess leaves it in place: the nonce has 128 bits, so burning it on
    a mismatch protected nothing and let any local process that can reach the port (no token is needed) lock the user out
    of ``kiply open`` by POSTing random nonces. It is removed when it matches, when it has expired, or when the file
    is unusable; the removal on a match is what makes the exchange single use (of several concurrent correct requests,
    only the one whose ``unlink`` succeeds wins)."""
    if not candidate:
        return False
    path = nonce_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        _unlink_quietly(path)
        return False
    try:
        nonce, expires = str(data["nonce"]) if isinstance(data["nonce"], str) else None, float(data["expires"])
    except (KeyError, TypeError, ValueError):
        nonce, expires = None, 0.0
    if nonce is None or time.time() > expires:
        _unlink_quietly(path)  # unusable or expired: nobody can ever exchange it
        return False
    if not secrets.compare_digest(nonce.encode(), candidate.encode()):
        return False
    try:
        path.unlink()  # not missing_ok: losing the race to a concurrent exchange means not winning it
    except OSError:
        return False
    return True


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------- permissions audit


def audit_permissions() -> list[str]:
    """Repair modes of private files (0600) and report what was changed (shown as status warnings)."""
    fixed: list[str] = []
    for path in (config_file(), secrets_file(), token_file(), ui_token_file(), mcp_token_file(), extension_file(), db_path()):
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        if stat.S_IMODE(st.st_mode) & 0o077:
            try:
                os.chmod(path, 0o600)
                fixed.append(f"repaired permissions of {path.name}")
            except OSError:
                fixed.append(f"cannot repair permissions of {path.name}")
    return fixed
