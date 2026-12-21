"""Teams / Outlook window titles, meeting evidence and the in-memory ring of unclassified titles.

Title formats come from public behaviour, NOT from the user's live windows (reading Teams data is out of
bounds), so every format is an editable default:
``meetings.teams_title_patterns`` / ``meetings.outlook_title_patterns`` entries
(``{"kind": ..., "pattern": "<regex with named groups>", "strength": "strong|weak"}``) are tried
before the built-ins, and titles that match nothing are kept in a bounded in-memory ring
(:func:`unclassified_titles`) so the user can tune them. Raw Teams/Outlook titles are never
persisted: only the parsed section/chat/team/channel/meeting facets leave this module.

User patterns are regexes against attacker-influenced titles (chat names, page titles), so they are
validated (length, nested unbounded quantifiers, back-references) and only ever run on text capped
at 300 characters.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from typing import Any

from . import _common as C
from .browser import TEAMS_DOMAINS, is_outlook_host, parse_url, strip_browser_suffix

log = logging.getLogger("kiply.enrich")

_TITLE_CAP = 300
_UNREAD = r"(?:\(\d+\+?\)\s*)?"
_SECTION_WORDS = (
    "Chat|Chats|Activity|Teams|Calendar|Calls|Files|Apps|OneDrive|Notes|Viva Engage|"
    "Actividad|Equipos|Calendario|Llamadas|Archivos|Aplicaciones|Notas"
)
_FLAGS = re.IGNORECASE

# Ordered, first match wins. Named groups: section, chat, team, channel, meeting, tenant.
BUILTIN_TEAMS: tuple[tuple[str, "re.Pattern[str]", str], ...] = tuple(
    (kind, re.compile(rx, _FLAGS), strength)
    for kind, rx, strength in (
        ("app", rf"^{_UNREAD}Microsoft Teams$", ""),
        ("chat", rf"^{_UNREAD}(?:Chat|Chats)\s*\|\s*(?P<chat>[^|]+?)(?:\s*\|\s*(?P<tenant>[^|]+?))?\s*\|\s*Microsoft Teams$", ""),
        ("section", rf"^{_UNREAD}(?P<section>{_SECTION_WORDS})(?:\s*\|\s*(?P<tenant>[^|]+?))?\s*\|\s*Microsoft Teams$", ""),
        ("channel", rf"^{_UNREAD}(?P<channel>[^|]+?)\s*\|\s*(?P<team>[^|]+?)(?:\s*\|\s*(?P<tenant>[^|]+?))?\s*\|\s*Microsoft Teams$", ""),
        # one free-text part: a meeting subject, a 1:1 call, or a section name in a language we do not know
        ("meeting", rf"^{_UNREAD}(?P<meeting>[^|]+?)\s*\|\s*Microsoft Teams$", ""),
    )
)

BUILTIN_OUTLOOK: tuple[tuple[str, "re.Pattern[str]", str], ...] = (
    (
        "section",
        re.compile(
            r"^(?:.+?\s+-\s+)?(?P<section>Mail|Calendar|People|To Do|Tasks|Correo|Calendario|Contactos|Tareas pendientes|Tareas)"
            r"\s+-\s+(?P<account>.+?)\s+-\s+Outlook$",
            _FLAGS,
        ),
        "",
    ),
    ("app", re.compile(r"^Outlook$", _FLAGS), ""),
)

_SECTION_CANON = {
    "chat": "chat", "chats": "chat",
    "activity": "activity", "actividad": "activity",
    "calendar": "calendar", "calendario": "calendar",
    "teams": "channel", "equipos": "channel",
    "calls": "other", "llamadas": "other", "files": "other", "archivos": "other", "apps": "other",
    "aplicaciones": "other", "onedrive": "other", "notes": "other", "notas": "other", "viva engage": "other",
    "meeting": "meeting", "channel": "channel", "other": "other",
}
_OUTLOOK_CANON = {
    "mail": "mail", "correo": "mail",
    "calendar": "calendar", "calendario": "calendar",
    "people": "people", "contactos": "people",
    "to do": "tasks", "tasks": "tasks", "tareas": "tasks", "tareas pendientes": "tasks",
}
_OUTLOOK_PATH = {"mail": "mail", "calendar": "calendar", "people": "people", "tasks": "tasks", "todo": "tasks"}
TEAMS_SECTIONS = ("chat", "channel", "calendar", "activity", "meeting", "other")

_KINDS = frozenset({"app", "chat", "channel", "section", "meeting", "other"})

# --------------------------------------------------------------------------- user pattern validation

_UNBOUNDED = re.compile(r"[*+]|\{\d+,\}")  # a repeat without an upper bound (``?`` and ``{n,m}`` are bounded)
_BACKREF = re.compile(r"\\[1-9]|\(\?P=")


def _neutral(pattern: str) -> str:
    """``pattern`` with every escape and every character class replaced by one placeholder: each stands for ONE character,
    and a ``(``, ``)``, ``|`` or ``*`` in it is no syntax. Removing an escape instead would glue the neighbours together (the
    ``)`` of a group and the ``*`` of a following ``\\s*`` would read as a repeated group)."""
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
        elif ch == "[":
            i += 1
            i += i < n and pattern[i] == "^"
            i += i < n and pattern[i] == "]"  # a "]" first in the class is a member, not its end
            while i < n and pattern[i] != "]":
                i += 2 if pattern[i] == "\\" else 1
            i += 1
        else:
            out.append(ch)
            i += 1
            continue
        out.append("x")
    return "".join(out)


def _repeated_group_bodies(stripped: str):
    """The body of every group, at any depth, that an unbounded quantifier repeats (``stripped`` is :func:`_neutral`)."""
    opened: list[int] = []
    for i, ch in enumerate(stripped):
        if ch == "(":
            opened.append(i)
        elif ch == ")" and opened:
            start = opened.pop()
            if _UNBOUNDED.match(stripped, i + 1):
                yield stripped[start + 1 : i]


def _regex_is_safe(pattern: str) -> bool:
    """Reject the classic catastrophic-backtracking shapes: an unbounded repeat of a group that holds, at any depth of
    nesting, an unbounded repeat or an alternation, and back-references. Not a proof, a guard rail; matching is
    additionally limited to 300 characters (and saving a pattern runs ``config._scan_title_regex`` too)."""
    if len(pattern) > 300 or _BACKREF.search(pattern):
        return False
    return not any(_UNBOUNDED.search(body) or "|" in body for body in _repeated_group_bodies(_neutral(pattern)))


_compiled_cache: dict[tuple, tuple] = {}


def _compile_user(raw: tuple, which: str) -> tuple[tuple[str, "re.Pattern[str]", str], ...]:
    key = (which, raw)
    hit = _compiled_cache.get(key)
    if hit is not None:
        return hit
    out = []
    for i, (kind, pattern, strength) in enumerate(raw[:20]):
        if kind not in _KINDS or not pattern or not _regex_is_safe(pattern):
            log.warning("ignored invalid %s title pattern #%d", which, i)
            continue
        try:
            rx = re.compile(pattern, _FLAGS)
        except (re.error, OverflowError, RecursionError, ValueError):  # e.g. a{4294967296}: one bad entry never breaks the rest
            log.warning("ignored invalid %s title pattern #%d", which, i)
            continue
        out.append((kind, rx, strength if strength in ("strong", "weak") else ""))
    result = tuple(out)
    if len(_compiled_cache) > 32:
        _compiled_cache.clear()
    _compiled_cache[key] = result
    return result


# --------------------------------------------------------------------------- the unclassified ring


class _Ring:
    def __init__(self, maxlen: int = 200) -> None:
        self.maxlen = maxlen
        self._d: "OrderedDict[tuple[str, str], dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()

    def add(self, app: str, title: str, classified_as: str) -> None:
        title = C.clean(title, 200)
        if not title:
            return
        key = (app, title)
        with self._lock:
            entry = self._d.get(key)
            if entry is None:
                entry = {"app": app, "title": title, "count": 0, "last_ts": 0.0, "classified_as": classified_as}
                self._d[key] = entry
            entry["count"] += 1
            entry["last_ts"] = C.wall()
            entry["classified_as"] = classified_as
            self._d.move_to_end(key)
            while len(self._d) > self.maxlen:
                self._d.popitem(last=False)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in reversed(self._d.values())]

    def clear(self) -> None:
        with self._lock:
            self._d.clear()


_ring = _Ring()


def unclassified_titles() -> list[dict[str, Any]]:
    """Most recent first: ``[{"app","title","count","last_ts","classified_as"}]`` (in memory only, <= 200)."""
    return _ring.snapshot()


def clear_unclassified() -> None:
    _ring.clear()


# --------------------------------------------------------------------------- Teams


def canonical_section(word: str | None) -> str | None:
    if not word:
        return None
    return _SECTION_CANON.get(C.ascii_fold(word.strip()))


_PWA_APP_PREFIX = re.compile(r"^(?:Microsoft\s+)?(?:Teams|Outlook)\s*\(PWA\)\s+[-\u2013\u2014]\s+(?=\S)", re.IGNORECASE)


def strip_pwa_prefix(title: Any, launcher: str | None = None) -> str:
    """The page title of a Teams / Outlook PWA window. Chrome titles an app window ``<app name> - <page title>`` ("Microsoft
    Teams (PWA) - Calendar | Microsoft Teams"), and read as one title that prefix turns a section into a "meeting" called
    "Microsoft Teams (PWA) - Calendar" and a chat into a channel. ``launcher`` is the name the PWA's launcher carries (with
    or without its "(PWA)"); without it the names Chrome gives its own Teams and Outlook installs are recognised. A title
    that is only the app name ("Microsoft Teams (PWA)") has nothing after it and is returned unchanged."""
    t = title if isinstance(title, str) else ""
    if launcher:
        m = re.match(re.escape(launcher.strip()) + r"(?:\s*\(PWA\))?\s+[-\u2013\u2014]\s+(?=\S)", t, re.IGNORECASE)
        if m:
            return t[m.end():]
    return _PWA_APP_PREFIX.sub("", t, count=1)


def parse_teams_title(title: Any, user_patterns: tuple = ()) -> dict[str, Any] | None:
    """First matching rule -> ``{"kind", <named groups>, "strength"}``; ``None`` when nothing matches."""
    t = strip_pwa_prefix(strip_browser_suffix(C.clean(title, _TITLE_CAP))).strip()
    if not t:
        return None
    for kind, rx, strength in (*_compile_user(user_patterns, "teams"), *BUILTIN_TEAMS):
        m = rx.match(t)
        if m:
            groups = {k: C.clean(v, C.MAX_VALUE) for k, v in m.groupdict().items() if v and C.clean(v, C.MAX_VALUE)}
            return {"kind": kind, "strength": strength, **groups}
    return None


def _meeting_name_of_calendar_title(info: dict[str, Any] | None) -> str | None:
    """The meeting a Teams page is showing, from the title Teams gives it while a meeting is on: the Calendar page keeps its place and
    the meeting's name comes after it (``Calendar | Weekly sync | Microsoft Teams``; on the join screen the name is the last part:
    ``Calendar | <join-screen caption> | Weekly sync | Microsoft Teams``). Outside a meeting the title is only ``Calendar | Microsoft
    Teams``. Seen on the Spanish interface (December 2026), where the Calendar keeps its English name; ``Calendario`` is accepted
    too. Anything else with a third part (``Activity | <something> | ...``) is not read as a meeting."""
    if not info:
        return None
    kind = info.get("kind")
    first = info.get("section") if kind == "section" else info.get("channel") if kind == "channel" else None
    return info.get("tenant") if first and canonical_section(first) == "calendar" and info.get("tenant") else None


def teams_facets(title: Any, user_patterns: tuple = (), *, record: bool = True) -> dict[str, Any]:
    """Facets (section/chat/team/channel/meeting only) for a Teams window. Titles that are not understood are
    counted in the ring and classified as section ``other``."""
    info = parse_teams_title(title, user_patterns)
    if info is None:
        if record:
            _ring.add("teams", C.clean(title, 200), "other")
        return {"section": "other"}
    kind = info["kind"]
    if kind == "chat" and info.get("chat"):
        return {"section": "chat", "chat": info["chat"]}
    if kind == "channel" and info.get("channel") and info.get("team"):
        if _meeting_name_of_calendar_title(info) is not None:  # "Calendar | <join screen> | <meeting> | Microsoft Teams", not a channel
            return {"section": "calendar"}
        return {"section": "channel", "team": info["team"], "channel": info["channel"]}
    if kind == "meeting" and info.get("meeting"):
        return {"section": "meeting", "meeting": info["meeting"]}
    if kind == "section":
        section = canonical_section(info.get("section"))
        if section is None:
            if record:
                _ring.add("teams", C.clean(title, 200), "other")
            section = "other"
        return {"section": section}
    return {"section": "other"}  # app (splash) / other / malformed groups


def teams_context(facets: dict[str, Any]) -> tuple[str, str]:
    """(ctx_key, label) from the facets built by :func:`teams_facets`."""
    chat = facets.get("chat")
    if facets.get("section") == "chat" and chat:
        return f"teams|chat={chat}", f"Teams \u00b7 {chat}"
    team, channel = facets.get("team"), facets.get("channel")
    if team and channel and facets.get("section") == "channel":
        name = f"{team}/{channel}"
        return f"teams|channel={name}", f"Teams \u00b7 {name}"
    section = facets.get("section") or "other"
    return f"teams|section={section}", f"Teams \u00b7 {str(section).capitalize()}"


# --------------------------------------------------------------------------- Outlook


#: Recipients kept for one message: the ``to`` facet lists at most this many.
MAX_MAIL_TO = 3
#: A recipient shown by name (Outlook's reading pane shows display names, the address only appears on hover) is kept up to this length.
MAX_MAIL_NAME = 80
_MAIL_ADDRESS = re.compile(r"^[^\s@<>\"',;:()\[\]\\]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}$")


def clean_recipient(value: Any) -> str | None:
    """One recipient as the page showed it: a bare e-mail address (lower-cased) or a display name (one line, at most
    ``MAX_MAIL_NAME`` characters, kept as written). Anything with an ``@`` that is not a bare address (``Bob <bob@example.net>``) or
    with angle brackets, quotes or semicolons is dropped, so a text that merely sits near the recipients cannot slip in as one."""
    if not isinstance(value, str):
        return None
    text = C.clean(value, 254)
    if not text:
        return None
    if "@" in text:
        address = text.lower()
        return address if len(address) <= 254 and _MAIL_ADDRESS.match(address) else None
    if len(text) > MAX_MAIL_NAME or any(ch in text for ch in '<>"\\;'):
        return None
    return text


def clean_mail(raw: Any) -> dict[str, Any] | None:
    """The message an Outlook page reports (``{"subject", "to"}``) as ``{"subject": str | None, "to": [recipient, ...]}``, or None
    when it holds neither. The subject is plain single-line text; a recipient is a bare address or a display name
    (:func:`clean_recipient`), listed once (names compared without regard to case)."""
    if not isinstance(raw, dict):
        return None
    subject = C.clean(raw.get("subject"), C.MAX_VALUE) or None
    values = raw.get("to")
    if isinstance(values, str):
        values = [values]
    to: list[str] = []
    seen: set[str] = set()
    for value in (values[:20] if isinstance(values, (list, tuple)) else ()):
        recipient = clean_recipient(value)
        if recipient is not None and recipient.lower() not in seen:
            seen.add(recipient.lower())
            to.append(recipient)
            if len(to) == MAX_MAIL_TO:
                break
    if subject is None and not to:
        return None
    return {"subject": subject, "to": to}


_CALL_KEY = re.compile(r"^[A-Za-z0-9]{1,40}:[0-9]{1,9}$")


def clean_call(raw: Any) -> dict[str, Any] | None:
    """The call a Teams page reports as ``{"name", "key", "title"}``, or None when the page reports none. ``name`` is the meeting
    name the page shows, ``key`` tells one call of the page from the next, ``title`` is the page title when the call started (it
    names the chat a 1:1 call was started from). Text is one clean line; a malformed field is None."""
    if not isinstance(raw, dict):
        return None
    key = raw.get("key")
    return {"name": C.clean(raw.get("name"), C.MAX_VALUE) or None,
            "key": key if isinstance(key, str) and _CALL_KEY.match(key) else None,
            "title": C.clean(raw.get("title"), C.MAX_TITLE) or None}


def call_name(call: dict[str, Any] | None, page_title: Any, user_patterns: tuple = ()) -> tuple[str | None, bool]:
    """``(name, weak)`` of a call a Teams page reported. In order: the name the meeting chat announces; the meeting the page title
    names now or named when the call started (``Calendar | <meeting> | Microsoft Teams``); the chat the call was started from
    (``Chat | <person or group> | Microsoft Teams`` when the call started: a 1:1 call is named after the other person, a meeting
    joined from its chat after the meeting). Only the last is ``weak``: a call accepted while another chat was open would get that
    chat's name, so any of the others replaces it."""
    if not call:
        return None, False
    if call.get("name"):
        return call["name"], False
    for title in (page_title, call.get("title")):
        name = _meeting_name_of_calendar_title(parse_teams_title(title, user_patterns)) if title else None
        if name:
            return name, False
    info = parse_teams_title(call.get("title"), user_patterns) if call.get("title") else None
    if info and info["kind"] == "chat" and info.get("chat"):
        return info["chat"], True
    return None, False


def outlook_facets(title: Any, url: Any = None, user_patterns: tuple = (), *, record: bool = True,
                   mail: Any = None) -> dict[str, Any]:
    """The section always; the ``subject`` and ``to`` of the open message only when the caller passes ``mail`` (the page
    report, and only while the user's ``tracking.mail_details`` switch is on). The window title never names them: Outlook
    titles its window "Mail - <account> - Outlook". An OWA URL path is preferred for the section because it needs no title."""
    facets: dict[str, Any] = {"section": _outlook_section(title, url, user_patterns, record)}
    details = clean_mail(mail)
    if details:
        if details["subject"]:
            facets["subject"] = details["subject"]
        if details["to"]:
            facets["to"] = C.cap(", ".join(details["to"]), C.MAX_VALUE)
    return facets


def _outlook_section(title: Any, url: Any, user_patterns: tuple, record: bool) -> str:
    parsed = parse_url(url) if url else None
    if parsed is not None and parsed.segments:
        section = _OUTLOOK_PATH.get(parsed.segments[0].lower())
        if section:
            return section
    t = strip_browser_suffix(C.clean(title, _TITLE_CAP)).strip()
    if t:
        for kind, rx, _strength in (*_compile_user(user_patterns, "outlook"), *BUILTIN_OUTLOOK):
            m = rx.match(t)
            if m:
                if kind == "section":
                    word = m.groupdict().get("section")
                    section = _OUTLOOK_CANON.get(C.ascii_fold(word.strip())) if word else None
                    if section:
                        return section
                else:
                    return "other"
                break
        if record and (t.lower().endswith("outlook") or parsed is not None):
            _ring.add("outlook", t, "other")
    return "other"


def outlook_context(facets: dict[str, Any]) -> tuple[str, str]:
    section = facets.get("section") or "other"
    return f"outlook|section={section}", f"Outlook \u00b7 {section.capitalize()}"


# --------------------------------------------------------------------------- domain helpers


def is_teams_domain(domain: str | None) -> bool:
    return bool(domain) and (domain in TEAMS_DOMAINS or any(domain.endswith("." + d) for d in TEAMS_DOMAINS))


def is_outlook_domain(domain: str | None) -> bool:
    return is_outlook_host(domain)


# --------------------------------------------------------------------------- meeting evidence

_MEET_TITLE = re.compile(r"^Meet\s+[-\u2013]\s+[a-z]{3}-[a-z]{4}-[a-z]{3}$|\s-\sGoogle Meet$")
_MEET_URL_ROOM = re.compile(r"^[a-z]{3}-[a-z]{4}-[a-z]{3}$")
_ZOOM_TITLE_STRONG = re.compile(r"^Zoom Meeting$", re.IGNORECASE)
_ZOOM_TITLE_WEAK = re.compile(r"^Zoom(?: Workplace)?$", re.IGNORECASE)
_WEBEX_TITLE = re.compile(r"\bWebex\b")
_JITSI_TITLE = re.compile(r"\|\s*Jitsi Meet$")
_TEAMS_JOIN_SEGS = frozenset({"meetup-join", "meeting", "meet", "light-meetings", "pre-join"})
_ZOOM_WM = ("zoom", "us.zoom.zoom", "zoom.us", "zoom workplace")


def _hint(app: str, title: str | None, strength: str) -> dict[str, Any]:
    return {"app": app, "title": title, "strength": strength}


def provider_hint(wm_class: str | None, app_id: str | None, title: str, url: str | None, tab_title: str | None,
                  user_patterns: tuple = (), assume_teams: bool = False) -> dict[str, Any] | None:
    """Text-based meeting evidence for one window (+ its matched browser tab). Strong evidence is reserved for
    things that cannot be anything else (a Meet room code, a Teams join URL, a Zoom meeting window); a Teams
    window with a free-text title is only weak because the same title shape is also a chat in a language
    whose section names we do not know."""
    wm = (wm_class or "").lower()
    ident = (app_id or "").lower()
    parsed = parse_url(url) if url else None
    domain = parsed.domain if parsed else None
    segs = [s.lower() for s in parsed.segments] if parsed else []
    win_title = strip_browser_suffix(title or "")
    texts = [t for t in (strip_browser_suffix(tab_title or ""), win_title) if t]

    # ---- Teams
    teams_window = (
        assume_teams
        or is_teams_domain(domain)
        or wm in _TEAMS_WM
        or ident in _TEAMS_WM
        or any(t.endswith("| Microsoft Teams") or t == "Microsoft Teams" for t in texts)
    )
    if teams_window:
        subject: str | None = None
        strength = "weak"
        for t in texts:
            info = parse_teams_title(t, user_patterns)
            if info and info["kind"] == "meeting" and info.get("meeting") and subject is None:
                subject = info["meeting"]
            elif subject is None:
                subject = _meeting_name_of_calendar_title(info)
            if info and info.get("strength") == "strong":
                strength = "strong"
        if any(seg in _TEAMS_JOIN_SEGS for seg in segs[:3]):
            strength = "strong"
        return _hint("teams", subject, strength)

    # ---- Google Meet
    if domain == "meet.google.com" and len(segs) == 1 and _MEET_URL_ROOM.match(segs[0]):
        return _hint("meet", None, "strong")
    if any(_MEET_TITLE.search(t) for t in texts):
        return _hint("meet", None, "strong")

    # ---- Zoom
    if wm in _ZOOM_WM or ident in _ZOOM_WM or domain == "zoom.us" or (domain or "").endswith(".zoom.us"):
        if any(_ZOOM_TITLE_STRONG.match(t) for t in texts) or (segs and segs[0] in ("wc", "j")):
            return _hint("zoom", None, "strong")
        if any(_ZOOM_TITLE_WEAK.match(t) for t in texts):
            return _hint("zoom", None, "weak")
        return None

    # ---- Webex / Jitsi
    if domain and domain.endswith(".webex.com") and segs and segs[0] in ("meet", "wbxmjs"):
        return _hint("other", None, "strong")
    if domain == "meet.jit.si" and len(segs) == 1:
        return _hint("other", None, "strong")
    if any(_JITSI_TITLE.search(t) for t in texts):
        return _hint("other", None, "strong")
    if wm in ("webex", "cisco-webex") and any(_WEBEX_TITLE.search(t) for t in texts):
        return _hint("other", None, "weak")
    return None


_TEAMS_WM = frozenset({
    "teams", "teams-for-linux", "com.github.ismaelmartinez.teams_for_linux", "microsoft teams",
    "microsoft teams - preview", "ms-teams", "com.microsoft.teams",
})
