"""Browser facets: URL parsing, URL masking (SPEC 5.1), PWA identification and URL based detail nodes.

The masking rules are the privacy boundary for everything that came from a tab: at most four path
segments survive, identifier-looking segments become ``*``, query strings and fragments never exist
here. Hardening beyond the SPEC's two regexes (segments holding ``@``/``%40``, JWT-looking or absurdly
long segments are masked too) is listed in the deviations of the delivery notes.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote, urlsplit

from . import _common as C

MAX_SEGMENTS = 4
_ID_LONG = re.compile(r"^[A-Za-z0-9_+-]{20,}$")  # SPEC floor, plus '+' (standard base64)
_ID_HEX = re.compile(r"^[0-9a-f]{16,}$")
_JWT = re.compile(r"^eyJ[A-Za-z0-9_-]{6,}\.")
_MAX_SEGMENT = 64
_TOKEN_PART = re.compile(r"^[A-Za-z0-9_+-]{20,}$")
# a delimiter that only makes sense in a URL of its own or in a query: an encoded redirect target / parameter in the path
_ENCODED_DELIMITER = re.compile(r"[/\\?#=&:@;]")

BROWSER_SUFFIX = re.compile(
    r"\s+[-–—]\s+(?:Google Chrome|Chromium|Microsoft Edge|Brave|Vivaldi|Opera|Mozilla Firefox)"
    r"(?:\s+[-–—]\s+[^-–—]+)?$"
)

TEAMS_DOMAINS = ("teams.microsoft.com", "teams.cloud.microsoft", "teams.live.com")
# Outlook on the web. Exact hosts (and their subdomains) ...
OUTLOOK_DOMAINS = (
    "outlook.office.com", "outlook.office365.com", "outlook.live.com", "outlook.cloud.microsoft",
    "outlook.office.us", "outlook.office365.us", "outlook.com",
)
# ... plus a pattern, so the sovereign / preview / future hosts need no list entry (PRV-001): a host whose label next to a
# Microsoft-owned suffix is ``outlook``, ``owa`` or ``outlook-<something>`` (``outlook-sdf.office.com``). Anchored on the
# suffix, so ``outlook.evil.example``, ``notoutlook.office.com`` and ``outlook.office.com.evil.example`` are not captured.
_OUTLOOK_SUFFIXES = (
    "office.com", "office365.com", "office365.cn", "office.us", "office365.us", "cloud.microsoft", "live.com", "microsoft.com",
)
_OUTLOOK_LABEL = re.compile(r"^(?:outlook|owa)(?:-[a-z0-9-]+)?$")
# The title of an OWA tab or window: ``<section or subject> - <mailbox> - Outlook`` (browser suffix already stripped). It
# names a mailbox and often a mail subject, so a tab that looks like this is never stored whatever its host (on-premises
# Exchange and custom tenants cannot be listed). The leading text is required: a bare ``Outlook`` is just a page title.
_OWA_TITLE = re.compile(r"\S\s+[-\u2013\u2014]\s+Outlook\s*$", re.IGNORECASE)

_DEFAULT_PORT = {"http": 80, "https": 443}
_HOST_OK = re.compile("^[a-z0-9._\\-\u00a1-\U0010ffff:]+$")


def strip_browser_suffix(title: str) -> str:
    """Chrome browser windows are ``<tab title> - Google Chrome``; PWA/app windows show the bare title."""
    return BROWSER_SUFFIX.sub("", title or "", count=1)


_FIREFOX_SUFFIX = re.compile(r"\s+[-\u2013\u2014]\s+Mozilla Firefox$")


def plain_page_title(title: str, kind: str = "chrome") -> str:
    """The page part of a browser window title when, and only when, the title ends in the browser's plain name; ``""``
    otherwise. Firefox has no profile part in its titles, so for it only ``<page> - Mozilla Firefox`` is plain. For the
    Chrome family a trailing profile name is allowed but not one carrying a parenthesised mode."""
    title = title or ""
    stripped = (_FIREFOX_SUFFIX if kind == "firefox" else BROWSER_SUFFIX).sub("", title, count=1)
    if stripped == title or any(ch in title[len(stripped):] for ch in "(\uff08"):
        return ""
    return stripped.strip()


def is_outlook_host(domain: str | None) -> bool:
    """True for every Outlook-on-the-web host: a listed one (or a subdomain of it) or the Microsoft pattern above."""
    if not isinstance(domain, str) or not domain:
        return False
    host = domain.lower().rstrip(".")
    if any(host == d or host.endswith("." + d) for d in OUTLOOK_DOMAINS):
        return True
    for suffix in _OUTLOOK_SUFFIXES:
        if host.endswith("." + suffix):
            label = host[: -len(suffix) - 1].rsplit(".", 1)[-1]
            if _OUTLOOK_LABEL.match(label):
                return True
    return False


#: Gmail on the web (keep in step with the Chrome extension's lib/mail.js GMAIL_HOSTS and manifest.json).
GMAIL_DOMAINS = ("mail.google.com",)


def is_gmail_host(domain: str | None) -> bool:
    return isinstance(domain, str) and domain.lower().rstrip(".") in GMAIL_DOMAINS


def looks_like_owa_title(title: str | None) -> bool:
    """``<text> - Outlook`` after the browser suffix: the title shape of an OWA page (see :data:`_OWA_TITLE`)."""
    return bool(title) and _OWA_TITLE.search(strip_browser_suffix(title)) is not None


def _random_looking(token: str) -> bool:
    """A long run that has a digit or both letter cases: an opaque token, not a slug made of lower-case words."""
    return any(ch.isdigit() for ch in token) or (token != token.lower() and token != token.upper())


def mask_segment(segment: str) -> str:
    """One path segment as it may be stored: ``*`` when it looks like a secret or an identifier.

    The SPEC 5.1 floor (20+ characters of ``[A-Za-z0-9_-]``, 16+ hex digits) is applied first, together with the
    hardening for ``@``, JWTs and absurd lengths. Beyond it, only shapes that are clearly secrets are masked, so that
    repository and page names stay readable: a dotted token one of whose parts passes the floor (``v2.local.<token>``,
    ``<token>.pdf``), base64 padding or any ``=`` (a query parameter smuggled into the path), an encoded delimiter
    (``https%3A%2F%2F...%3Fcode%3D...``). Matrix parameters (``home;jsessionid=...``) are dropped from the segment."""
    segment = segment.split(";", 1)[0]
    if not segment:
        return "*"
    if (
        _ID_LONG.match(segment)
        or _ID_HEX.match(segment)
        or "@" in segment
        or "%40" in segment.lower()
        or len(segment) > _MAX_SEGMENT
        or _JWT.match(segment)
        or "=" in segment
    ):
        return "*"
    if "%" in segment and _ENCODED_DELIMITER.search(unquote(segment)):
        return "*"
    if "." in segment:
        for part in segment.split("."):
            if _ID_HEX.match(part) or (_TOKEN_PART.match(part) and _random_looking(part)):
                return "*"
    return segment


class ParsedUrl:
    __slots__ = ("scheme", "hostname", "host", "domain", "segments", "port")

    def __init__(self, scheme: str, hostname: str, host: str, domain: str, segments: list[str], port: int | None):
        self.scheme = scheme
        self.hostname = hostname
        self.host = host  # hostname plus explicit non-default port
        self.domain = domain  # hostname without a leading www.
        self.segments = segments  # raw path segments (not masked)
        self.port = port

    @property
    def masked_segments(self) -> list[str]:
        return [mask_segment(s) for s in self.segments[:MAX_SEGMENTS]]

    def masked_url(self) -> str:
        path = "/" + "/".join(self.masked_segments) if self.segments else ""
        return C.cap(f"{self.scheme}://{self.host}{path}", C.MAX_URL)


def parse_url(url: Any) -> ParsedUrl | None:
    """Parse an http(s) URL defensively; ``None`` for anything else (other schemes are never tracked)."""
    if not isinstance(url, str):
        return None
    raw = C.clean(url, 2048)
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORT:
            return None
        hostname = (parts.hostname or "").lower().rstrip(".")
        port = parts.port
    except ValueError:
        return None
    if not hostname or len(hostname) > 253 or not _HOST_OK.match(hostname):
        return None
    port_suffix = "" if port is None or port == _DEFAULT_PORT[scheme] else f":{port}"
    host = (f"[{hostname}]" if ":" in hostname else hostname) + port_suffix
    domain = hostname[4:] if hostname.startswith("www.") and "." in hostname[4:] else hostname
    segments = [s for s in parts.path.split("/") if s]
    return ParsedUrl(scheme, hostname, host, domain, segments, port)


def is_kiply_url(parsed: ParsedUrl | None, server_port: int) -> bool:
    """Kiply's own UI: loopback host on the configured port (never counted as work)."""
    if parsed is None or parsed.hostname not in ("127.0.0.1", "localhost"):
        return False
    effective = parsed.port if parsed.port is not None else _DEFAULT_PORT[parsed.scheme]
    return effective == server_port


# --------------------------------------------------------------------------- PWA identification

_PWA_WM = re.compile(r"^(?:crx_|chrome-)([a-p]{32})(?:-.*)?$")
_APP_WINDOW_WM = re.compile(r"^chrome-([a-z0-9.-]+?)__.*?-[^-]+$")


def pwa_id_from(ident: str | None) -> str | None:
    """``crx_<id>`` (wm_class) or ``chrome-<id>-<profile>`` (Wayland app_id) -> the 32 char extension id."""
    if not ident:
        return None
    m = _PWA_WM.match(ident.lower())
    return m.group(1) if m else None


def app_window_host(ident: str | None) -> str | None:
    """``chrome-github.com__-Default``: a site opened with ``--app=URL`` (no extension id)."""
    if not ident:
        return None
    m = _APP_WINDOW_WM.match(ident.lower())
    return m.group(1) if m else None


# --------------------------------------------------------------------------- detail nodes from a stored url

_PR_TITLE_TAIL = re.compile(r"\s+by\s+[A-Za-z0-9-]+$")
MASKED_PATHS_LABEL = "Long or masked paths"


def _url_tail(url: str) -> tuple[str, list[str]] | None:
    """Split a *stored* url facet into (host-with-port, masked segments)."""
    rest = url.split("://", 1)[1] if "://" in url else url
    host, _, path = rest.partition("/")
    if not host:
        return None
    return host, [s for s in path.split("/") if s]


def _short_title(page_title: str | None, limit: int = 100) -> str:
    if not page_title:
        return ""
    first = re.split(r"\s+·\s+", page_title, maxsplit=1)[0]
    return C.cap(_PR_TITLE_TAIL.sub("", first).strip(), limit)


def url_detail_node(facets: dict[str, Any]) -> dict[str, Any] | None:
    """One leaf node for the Assign tree (leaf only: siblings must be disjoint so that seconds never double count).

    github.com -> ``owner/repo`` or ``owner/repo · pull/<n>``; a host with ``/work_packages/<id>`` -> that work package;
    anything else -> its first two path segments. The clause value uses the host exactly as stored in the ``url`` facet,
    so it always matches the facet it came from.

    Every stored url gets a node, so the nodes of a domain add up to the domain: the site's root page is ``/``
    (``op`` ``equals``), and a url whose named segments include one masked by the sessionizer (an id-like or long name
    such as a 22 letter repository) gets a ``prefix`` node that ends at that ``*`` (``github.com/AcmeLabs/*``, labelled
    ``AcmeLabs/* (long or masked paths)``; ``MASKED_PATHS_LABEL`` when the first segment is masked). A prefix on a segment
    boundary keeps the nodes disjoint: ``github.com/AcmeLabs/*`` never matches ``github.com/AcmeLabs/atlas/commit/*``,
    which belongs to the ``AcmeLabs/atlas`` node."""
    url = facets.get("url")
    if not isinstance(url, str):
        return None
    tail = _url_tail(url)
    if tail is None:
        return None
    host, segs = tail
    if not segs:
        return {"id": "url=" + host, "label": "/", "value": host, "op": "equals", "only_with_siblings": True}
    domain = str(facets.get("domain") or "").lower()
    title = _short_title(facets.get("page_title") if isinstance(facets.get("page_title"), str) else None)

    def node(prefix_segs: list[str], label: str) -> dict[str, Any] | None:
        if "*" in prefix_segs:  # a masked segment cannot be named: the node ends at it and holds every url below it
            prefix_segs = prefix_segs[: prefix_segs.index("*") + 1]
            named = "/".join(prefix_segs[:-1])
            label = f"{named}/* ({MASKED_PATHS_LABEL.lower()})" if named else MASKED_PATHS_LABEL
        value = host + "/" + "/".join(prefix_segs)
        if len(value) > C.MAX_VALUE:
            return None
        return {"id": "url=" + value, "label": C.cap(label, 160), "value": value}

    # OpenProject work package page
    for i, seg in enumerate(segs):
        if seg == "work_packages" and i + 1 < len(segs) and segs[i + 1].isdigit():
            label = f"WP #{segs[i + 1]}" + (f" · {title}" if title else "")
            return node(segs[: i + 2], label)
    if domain == "github.com" and len(segs) >= 2:
        owner_repo = f"{segs[0]}/{segs[1]}"
        if len(segs) >= 4 and segs[2] in ("pull", "issues") and segs[3].isdigit():
            label = f"{owner_repo} · {segs[2]}/{segs[3]}" + (f" · {title}" if title else "")
            return node(segs[:4], label)
        return node(segs[:2], owner_repo)
    return node(segs[:2], "/".join(segs[:2]))


# --------------------------------------------------------------------------- PWA display names

_pwa_names = C.TTLCache(ttl=600.0, maxsize=2)


def applications_dir() -> str:
    import os

    env = os.environ.get("KIPLY_APPLICATIONS_DIR")
    if env:
        return os.path.expanduser(env)
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "applications")


def discover_pwas() -> dict[str, str]:
    """``{extension id: display name}`` from Chrome's ``chrome-<id>-<Profile>.desktop`` launchers (cached 10 min), so an
    unknown PWA gets a readable label without any hard-coded id."""
    import glob
    import os

    hit = _pwa_names.get("names", C.MISSING)
    if hit is not C.MISSING:
        return hit
    names: dict[str, str] = {}
    pattern = os.path.join(glob.escape(applications_dir()), "chrome-*-*.desktop")
    for path in sorted(glob.glob(pattern))[:200]:
        try:
            with open(path, "rb") as fh:
                text = fh.read(65536).decode("utf-8", "replace")
        except OSError:
            continue
        wm = re.search(r"^StartupWMClass=crx_([a-p]{32})\s*$", text, re.M)
        nm = re.search(r"^Name=(.+)$", text, re.M)
        if wm and nm:
            name = C.clean(re.sub(r"\s*\(PWA\)$", "", nm.group(1)), 100)
            if name:
                names[wm.group(1)] = name
    _pwa_names.set("names", names)
    return names


def reset_caches() -> None:
    _pwa_names.clear()
