"""App detection and the classifier: ``classify`` / ``classify_tab`` / ``meeting_hint`` / ``meeting_activity``.

THE CLASSIFIER DECIDES WHAT TEXT IS PERSISTED (SPEC 5.1). Order of the privacy gates in :func:`classify`, each one
returning a facet-less ``private`` (or ``kiply``) Activity so nothing downstream can store what was refused:

1. the Kiply UI itself (loopback host on ``server.port``) -> ``kiply`` (not counted);
2. ``tracking.ignore_apps`` (substring of wm_class / app_id);
3. incognito: the extension's flag, a marker (Incognito / InPrivate / Private Browsing ...) in a browser window title, or the
   title shape of a private / guest window of the Chrome family and Firefox in any locale (``policy``);
4. ``tracking.ignore_domains`` (suffix match);
5. ``tracking.redact_title_globs`` (fnmatch on the window title and the tab title).

Only then is the app routed; ``no_title_apps`` / ``no_title_domains`` drop title-like facets afterwards, and Teams and
the mail clients (Outlook, Gmail, Thunderbird, Evolution, Geary) never store a raw title at all: a mail client keeps its
section and, while ``tracking.mail_details`` is on, the subject (and the recipients a mail page reports). Code editors other
than VS Code are routed by the developer-written title table of ``titles`` (app ``ide``). ``wp_hints`` are derived from the final facets, so redacted text can never leak
through a hint. Nothing here raises: malformed input degrades to a safe Activity.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from ..model import MEETING_APPS, Activity, is_chromium_ident
from . import _common as C
from . import browser as B
from . import gitinfo, hints
from . import teams as T
from . import terminal as TM
from . import titles as TT
from . import vscode as VS
from .clauses import NOT_COUNTED_APPS
from .policy import Policy, get_policy

log = logging.getLogger("kiply.enrich")

UNMATCHED_DOMAIN = "(unmatched)"

_VSCODE_IDS = frozenset({
    "code", "code-insiders", "code - insiders", "code-oss", "code - oss", "vscodium", "codium",
    "com.visualstudio.code", "com.visualstudio.code.oss", "com.vscodium.codium", "visual-studio-code",
    # the window class of current Microsoft builds on Wayland (``com.microsoft.VSCode``), compared lowercased
    "com.microsoft.vscode", "com.microsoft.vscodeinsiders",
    "cursor", "windsurf",  # editors built on VS Code: same titles (vscode.py) and user-data layout
})
_TERMINAL_IDS = frozenset({
    "org.gnome.ptyxis", "ptyxis", "gnome-terminal", "gnome-terminal-server", "org.gnome.terminal", "kitty",
    "alacritty", "foot", "footclient", "konsole", "org.kde.konsole", "wezterm", "org.wezfurlong.wezterm", "xterm",
    "uxterm", "tilix", "com.gexperts.tilix", "terminator", "xfce4-terminal", "lxterminal", "mate-terminal", "st",
    "st-256color", "urxvt", "rxvt", "ghostty", "com.mitchellh.ghostty", "com.raggesilver.blackbox", "terminology",
    "cool-retro-term", "io.elementary.terminal", "org.gnome.console", "kgx",
})
_FILES_IDS = frozenset({
    "org.gnome.nautilus", "nautilus", "nemo", "dolphin", "org.kde.dolphin", "thunar", "pcmanfm", "caja",
    "org.gnome.files",
})
_TEAMS_NATIVE = frozenset({
    "teams", "teams-for-linux", "com.github.ismaelmartinez.teams_for_linux", "microsoft teams",
    "microsoft teams - preview", "ms-teams", "com.microsoft.teams",
})
_OUTLOOK_NATIVE = frozenset({"outlook", "outlook-for-linux", "prospect-mail"})
_FIREFOX_IDS = frozenset({"firefox", "firefox-esr", "navigator", "org.mozilla.firefox", "librewolf", "org.mozilla.firefox_beta"})
_BROWSER_KINDS = frozenset({"chrome", "firefox", "pwa", "teams", "outlook"})
_REVERSE_DNS = frozenset({"org", "com", "io", "net", "de", "fr", "me", "dev", "app", "eu", "es", "uk"})

_fail_logged: set[str] = set()


# --------------------------------------------------------------------------- activity builders (single owner of ctx/label)


def _activity(app: str, label: str, facets: dict[str, Any], ctx_key: str, cfg: Any, redacted: bool = False) -> Activity:
    facets["wp_hints"] = hints.hints_for_facets(facets, cfg if isinstance(cfg, dict) else None)
    return Activity(app=app, label=C.cap(label, 200), facets=facets, ctx_key=ctx_key, redacted=redacted)


def private_activity() -> Activity:
    """Ignored / redacted / incognito: no title, url, wm_class or pid anywhere."""
    return Activity("private", "Private", {"app": "private", "track": "foreground", "wp_hints": []}, "private", True)


def kiply_activity() -> Activity:
    """Kiply's own UI: shown, never counted, nothing stored from it."""
    return Activity("kiply", "Kiply (not counted)",
                    {"app": "kiply", "track": "foreground", "wp_hints": []}, "kiply", True)


def idle_activity() -> Activity:
    return Activity("idle", "Idle", {"app": "idle", "track": "foreground", "wp_hints": []}, "idle")


def locked_activity() -> Activity:
    return Activity("locked", "Locked", {"app": "locked", "track": "foreground", "wp_hints": []}, "locked")


def no_focus_activity() -> Activity:
    """``focus == null`` while not locked/idle (SPEC 5.1)."""
    return Activity("other", "No focused window",
                    {"app": "other", "track": "foreground", "wm_class": "none", "wp_hints": []}, "other|wm=none")


def _fallback_activity() -> Activity:
    return Activity("other", "Unknown app",
                    {"app": "other", "track": "foreground", "wm_class": "unknown", "wp_hints": []}, "other|wm=unknown")


def meeting_activity(meeting_app: Any, title: Any, cfg: Any = None) -> Activity:
    """The meeting entity (SPEC 3): ``meeting|<meeting_app>|<title>``. A title matching a redaction glob is replaced so a
    private subject never reaches the table."""
    try:
        pol = get_policy(cfg)
        app = meeting_app.strip().lower() if isinstance(meeting_app, str) else "other"
        if app not in MEETING_APPS:
            app = "other"
        text = C.clean(title, C.MAX_VALUE) or "Call"
        if pol.title_redacted(text):
            text = "Private meeting"
        facets: dict[str, Any] = {"app": "meeting", "track": "meeting", "meeting_app": app, "meeting": text}
        return _activity("meeting", f"Meeting · {text}", facets, f"meeting|{app}|{text}", cfg)
    except Exception as exc:  # pragma: no cover - defensive
        _log_failure(exc)
        facets = {"app": "meeting", "track": "meeting", "meeting_app": "other", "meeting": "Call", "wp_hints": []}
        return Activity("meeting", "Meeting · Call", facets, "meeting|other|Call")


# --------------------------------------------------------------------------- input normalisation


def _norm_window(window: dict) -> dict[str, Any]:
    raw_title = window.get("title")
    pid = window.get("pid")
    wid = window.get("id")
    return {
        "id": wid if isinstance(wid, (int, str)) and not isinstance(wid, bool) else None,
        "wm_class": C.clean(window.get("wm_class"), C.MAX_IDENT) or None,
        "app_id": C.clean(window.get("app_id"), C.MAX_IDENT) or None,
        "title": C.clean(raw_title, C.MAX_TITLE),
        "raw_title": raw_title if isinstance(raw_title, str) and len(raw_title) <= 600 else None,
        "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid < 2**31 else None,
        "browser_connected": window.get("_browser_connected") is True,
        "recent": window.get("_recent_repo") if isinstance(window.get("_recent_repo"), dict) else None,
    }


def _norm_tab(tab: dict) -> dict[str, Any]:
    url = tab.get("url")
    return {
        "parsed": B.parse_url(url),
        "title": C.clean(tab.get("title"), C.MAX_TITLE) or None,
        "incognito": tab.get("incognito") is True,
        "label": C.clean(tab.get("label"), 100) or None,
        "active": tab.get("active") is True,
        "mail": T.clean_mail(tab.get("mail")),
        "call": T.clean_call(tab.get("call")),
    }


def _base(app: str, w: dict[str, Any]) -> dict[str, Any]:
    facets: dict[str, Any] = {"app": app, "track": "foreground"}
    if w["wm_class"]:
        facets["wm_class"] = w["wm_class"]
    if w["app_id"]:
        facets["app_id"] = w["app_id"]
    if w["pid"] is not None:
        facets["pid"] = w["pid"]
    return facets


_EMPTY_WINDOW: dict[str, Any] = {"id": None, "wm_class": None, "app_id": None, "title": "", "raw_title": None, "pid": None,
                                 "browser_connected": False, "recent": None}


# --------------------------------------------------------------------------- detection


_PWA_NAME_KINDS = (
    (re.compile(r"^(?:microsoft\s+)?teams\b", re.IGNORECASE), "teams"),
    (re.compile(r"^(?:microsoft\s+)?outlook\b", re.IGNORECASE), "outlook"),
)


def _pwa_kind_from_name(name: str | None) -> str | None:
    """``teams`` / ``outlook`` for a PWA launcher named like the Microsoft apps ("Microsoft Teams", "Outlook"), else None."""
    if not name:
        return None
    for rx, kind in _PWA_NAME_KINDS:
        if rx.match(name.strip()):
            return kind
    return None


def detect_app(wm_class: str | None, app_id: str | None, pol: Policy) -> tuple[str, dict[str, Any]]:
    """``(kind, info)`` with kind in vscode, terminal, files, firefox, chrome, pwa, teams, outlook, ide, mail, other. ``ide`` and
    ``mail`` come from the title table (``info["format"]``)."""
    ids = tuple(x.lower() for x in (wm_class, app_id) if x)
    for ident in ids:
        pwa_id = B.pwa_id_from(ident)
        if pwa_id:
            mapped = pol.pwa_map.get(pwa_id)
            if mapped == "teams":
                return "teams", {"pwa": pwa_id}
            if mapped == "outlook":
                return "outlook", {"pwa": pwa_id}
            discovered = None if mapped else B.discover_pwas().get(pwa_id)
            # A PWA installed under another id (every install of the same site has its own) is still Teams or Outlook:
            # its launcher is named after the site, and without this it would be a generic "Outlook (PWA)" context.
            by_name = _pwa_kind_from_name(discovered)
            if by_name:
                return by_name, {"pwa": pwa_id}
            name = mapped or discovered or f"crx_{pwa_id[:8]}"
            return "pwa", {"id": pwa_id, "name": C.cap(name, 100)}
    for ident in ids:
        host = B.app_window_host(ident)
        if host:
            return "pwa", {"id": None, "name": host, "domain": host}
    for ident in ids:
        if ident in _VSCODE_IDS or ident.startswith("code-insiders"):
            return "vscode", {}
    for ident in ids:
        if ident in _TERMINAL_IDS:
            return "terminal", {}
    for ident in ids:
        if ident in _TEAMS_NATIVE:
            return "teams", {}
        if ident in _OUTLOOK_NATIVE:
            return "outlook", {}
    for ident in ids:
        if ident in _FILES_IDS:
            return "files", {}
    for ident in ids:
        if ident in _FIREFOX_IDS or ident.startswith("firefox"):
            return "firefox", {}
        if is_chromium_ident(ident):
            return "chrome", {}
    fmt = TT.format_for_ids(*ids)
    if fmt is not None:
        return ("ide" if fmt.app == "ide" else "mail"), {"format": fmt}
    return "other", {}


def pretty_wm_class(wm: str | None) -> str:
    """``org.gnome.Nautilus`` -> ``Nautilus``, ``gnome-text-editor`` -> ``Gnome Text Editor``."""
    if not wm:
        return "Unknown app"
    name = wm.strip()
    parts = name.split(".")
    if len(parts) >= 3 and parts[0].lower() in _REVERSE_DNS:
        name = parts[-1]
    words = re.sub(r"[-_]+", " ", name).split()
    pretty = " ".join(w.capitalize() if w.islower() else w for w in words)
    return C.cap(pretty or "Unknown app", 60)


# --------------------------------------------------------------------------- per-app builders


def _drop_title_like(facets: dict[str, Any]) -> None:
    for key in ("title", "page_title", "file"):
        facets.pop(key, None)


def _vscode(w: dict[str, Any], pol: Policy, cfg: Any) -> Activity:
    ctx = VS.vscode_context(w["id"], w["raw_title"] if w["raw_title"] is not None else w["title"])
    facets = _base("vscode", w)
    facets["project"] = ctx["project"]
    for key in ("repo_path", "branch", "file", "profile", "remote"):
        if ctx[key]:
            facets[key] = ctx[key]
    if ctx["title"]:
        facets["title"] = ctx["title"]
    if pol.no_title_app("vscode", w["wm_class"], w["app_id"]):
        _drop_title_like(facets)
    return _activity("vscode", f"VS Code · {ctx['project']}", facets, f"vscode|project={ctx['project']}", cfg)


def _terminal(w: dict[str, Any], pol: Policy, cfg: Any) -> Activity:
    parsed = TM.parse_terminal_title(w["raw_title"], local_hosts=pol.local_hostnames)
    clean = TM.prompt_is_clean(parsed)  # False when text other than a directory follows ``user@host:`` (PRV-008)
    cwd: str | None = None
    command: str | None = None
    remote = bool(parsed and parsed["remote"])
    if clean and parsed["path"]:
        cwd = C.realpath(parsed["path"])
    if pol.terminal_proc and not remote:
        enriched = TM.proc_enrich(w["pid"], cwd)
        if enriched:
            command = enriched["command"]
            if cwd is None and enriched["cwd"]:
                cwd = C.realpath(enriched["cwd"])
    vim = None
    if cwd is None and not remote and not clean:
        vim = TM.parse_vim_title(w["raw_title"])  # an editor in the terminal names the folder of its file
        if vim:
            cwd = C.realpath(vim["path"])
    inferred = False
    recent = None
    if cwd is None and not remote:
        recent = TM.infer_cwd(w["recent"])
        if recent:
            cwd, inferred = recent["cwd"], True
    facets = _base("terminal", w)
    facets["cwd"] = C.cap(cwd, C.MAX_VALUE) if cwd else TM.UNKNOWN_CWD
    if cwd:
        repo = gitinfo.repo_info(cwd)
        if repo:
            facets["repo_path"] = repo["repo_path"]
            if repo["branch"]:
                facets["branch"] = repo["branch"]
        elif recent:
            if recent["repo_path"]:
                facets["repo_path"] = recent["repo_path"]
            if recent["branch"]:
                facets["branch"] = recent["branch"]
        if "branch" not in facets and recent and recent["branch"]:
            facets["branch"] = recent["branch"]
    if command:
        facets["command"] = command
    if vim and vim["file"]:
        facets["file"] = vim["file"]
    if w["title"] and (clean or pol.terminal_all_titles):
        facets["title"] = w["title"]
    if pol.no_title_app("terminal", w["wm_class"], w["app_id"]):
        _drop_title_like(facets)
    shown = facets["cwd"]
    label = f"Terminal · {shown}" + (" (inferred)" if inferred else "")
    return _activity("terminal", label, facets, f"terminal|cwd={shown}", cfg)


def _launcher_name(w: dict[str, Any]) -> str | None:
    """The name of the PWA launcher of this window (``Microsoft Teams``, ``Outlook``), None when it is no PWA window."""
    for ident in (w["wm_class"], w["app_id"]):
        pwa_id = B.pwa_id_from((ident or "").lower())
        if pwa_id:
            return B.discover_pwas().get(pwa_id)
    return None


def _page_title(w: dict[str, Any]) -> str:
    """The window title without the app name Chrome puts before the page title in a PWA window."""
    return T.strip_pwa_prefix(w["title"], _launcher_name(w)) if w["title"] else ""


def _teams(w: dict[str, Any], tab: dict[str, Any] | None, pol: Policy, cfg: Any) -> Activity:
    title = tab["title"] if tab and tab["title"] else _page_title(w)
    facets = _base("teams", w)
    facets.update(T.teams_facets(title, pol.teams_patterns))
    ctx_key, label = T.teams_context(facets)
    return _activity("teams", label, facets, ctx_key, cfg)


def _outlook(w: dict[str, Any], tab: dict[str, Any] | None, pol: Policy, cfg: Any, record: bool = True) -> Activity:
    title = tab["title"] if tab and tab["title"] else _page_title(w)
    url = tab["parsed"].masked_url() if tab and tab["parsed"] else None
    facets = _base("outlook", w)
    # the open message (subject, recipients) comes from the page report and only while the user's switch is on
    mail = tab["mail"] if tab and pol.mail_details else None
    facets.update(T.outlook_facets(title, url, pol.outlook_patterns, record=record, mail=mail))
    ctx_key, label = T.outlook_context(facets)
    return _activity("outlook", label, facets, ctx_key, cfg)


def _mail(w: dict[str, Any], tab: dict[str, Any] | None, pol: Policy, cfg: Any, fmt: TT.TitleFormat,
          details: bool = True) -> Activity:
    """A mail client other than Outlook: a desktop client (its window title) or Gmail (the page title and the message the
    page reported). The title is never stored; the subject only while ``tracking.mail_details`` is on. A Gmail window whose
    tab is not known gives its section only: like any unmatched browser title, it is not trusted with more."""
    details = details and pol.mail_details
    if fmt.app == "gmail":
        title = tab["title"] if tab and tab["title"] else ""
        segs = tab["parsed"].segments if tab and tab["parsed"] else []
        section = "chat" if segs and segs[0].lower() == "chat" else None  # Google Chat inside Gmail
        details = details and tab is not None
    else:
        title, section = w["title"], None
    facets = _base(fmt.app, w)
    facets.update(TT.mail_facets(fmt, title, details, tab["mail"] if tab else None, section))
    ctx_key, label = TT.mail_context(fmt.app, facets)
    return _activity(fmt.app, label, facets, ctx_key, cfg)


def _ide(w: dict[str, Any], pol: Policy, cfg: Any, fmt: TT.TitleFormat) -> Activity:
    """A code editor of the title table: one ``ide`` app, project-centric like VS Code, the product in the label."""
    ctx = TT.editor_context(fmt, w["raw_title"] if w["raw_title"] is not None else w["title"], w["wm_class"], w["app_id"])
    facets = _base("ide", w)
    facets["project"] = ctx["project"]
    for key in ("repo_path", "branch", "file"):
        if ctx[key]:
            facets[key] = ctx[key]
    if w["title"]:
        facets["title"] = w["title"]
    if pol.no_title_app("ide", w["wm_class"], w["app_id"]):
        _drop_title_like(facets)
    return _activity("ide", f"{ctx['product']} \u00b7 {ctx['project']}", facets, f"ide|project={ctx['project']}", cfg)


def _pwa(w: dict[str, Any], tab: dict[str, Any] | None, info: dict[str, Any], cfg: Any) -> Activity:
    name = info["name"]
    facets = _base("chrome", w)
    facets["pwa"] = name
    domain = tab["parsed"].domain if tab and tab["parsed"] else info.get("domain")
    if domain:
        facets["domain"] = C.cap(domain)
    if tab and tab["label"]:
        facets["browser_label"] = tab["label"]
    return _activity("chrome", f"{name} (PWA)", facets, f"pwa|{name}", cfg)


def _browser(w: dict[str, Any], tab: dict[str, Any] | None, pol: Policy, kind: str, cfg: Any) -> Activity:
    app = "firefox" if kind == "firefox" else "chrome"
    shown = "Firefox" if app == "firefox" else "Chrome"
    parsed = tab["parsed"] if tab else None
    facets = _base(app, w)
    # An OWA-shaped title (``<text> - Outlook``) names a mailbox and often a subject whatever the host is (on-premises
    # Exchange, a tenant host nobody listed): it is routed to the section-only Outlook row instead of being stored. It is
    # not added to the ring of unclassified titles either: that ring is a tuning aid for Teams and the Outlook app, and a
    # browser title that only looks like Outlook would put a raw subject in it that nothing was ever meant to show.
    if B.looks_like_owa_title(tab["title"] if tab and tab["title"] else w["title"]):
        return _outlook(w, tab, pol, cfg, record=False)
    if parsed is not None:
        domain = parsed.domain
        if T.is_teams_domain(domain):
            return _teams(w, tab, pol, cfg)
        if T.is_outlook_domain(domain):
            return _outlook(w, tab, pol, cfg)
        if B.is_gmail_host(domain):
            return _mail(w, tab, pol, cfg, TT.GMAIL)
        facets["domain"] = C.cap(domain)
        facets["host"] = C.cap(parsed.host)
        if not pol.no_title_domain(domain):
            facets["url"] = parsed.masked_url()
            if tab["title"]:
                facets["page_title"] = facets["title"] = tab["title"]
        if tab["label"]:
            facets["browser_label"] = tab["label"]
        if pol.no_title_app(app, w["wm_class"], w["app_id"]):
            _drop_title_like(facets)
        return _activity(app, f"{shown} · {facets['domain']}", facets, f"{app}|domain={facets['domain']}", cfg)
    if TT.looks_like_gmail_title(B.strip_browser_suffix(w["title"])):  # a Gmail page whose tab is not known: its section only
        return _mail(w, None, pol, cfg, TT.GMAIL)
    # no usable tab: unmatched. Titles are stored only when the extension is not connected AND the user opted in.
    facets["domain"] = UNMATCHED_DOMAIN
    may_store = pol.store_unmatched and (kind == "firefox" or not w["browser_connected"])
    if may_store and w["title"] and not pol.no_title_app(app, w["wm_class"], w["app_id"]):
        # only when the title ends in the browser's plain name: a private window, a guest session, a locale or a fork
        # nobody listed all leave something else after it, and then nothing is stored
        page = B.plain_page_title(w["title"], kind)
        if page:
            facets["page_title"] = facets["title"] = page
    return _activity(app, f"{shown} (unmatched)", facets, f"{app}|unmatched", cfg)


def _other(w: dict[str, Any], pol: Policy, kind: str, cfg: Any) -> Activity:
    app = "files" if kind == "files" else "other"
    wm = w["wm_class"] or w["app_id"] or "unknown"
    facets = _base(app, w)
    facets["wm_class"] = wm
    if w["title"]:
        facets["title"] = w["title"]
    if pol.no_title_app(app, w["wm_class"], w["app_id"]):
        _drop_title_like(facets)
    return _activity(app, pretty_wm_class(wm), facets, f"{app}|wm={wm}", cfg)


# --------------------------------------------------------------------------- classify


def classify(window: Any, browser_tab: Any, cfg: Any) -> Activity:
    """Classify one GNOME window (+ its matched browser tab). Pure apart from the TTL caches; never raises."""
    try:
        return _classify(window, browser_tab, cfg)
    except Exception as exc:
        _log_failure(exc)
        return _fallback_activity()


def pwa_tab_match(window: Any, tab: Any, cfg: Any) -> bool | None:
    """Is ``tab`` the page of this Teams or Outlook PWA window? ``None`` when the window is not such a PWA (or nothing can be said).

    A PWA window is titled with the app's name ("Microsoft Teams (PWA)"), by itself or followed by the page title ("Microsoft
    Teams (PWA) - Calendar | Microsoft Teams"), so the title join of the sessionizer cannot always find its tab. The browser
    reports the tab of an ``app`` window together with its URL, and a Teams window can only hold a Teams page (an Outlook
    window an Outlook page): that is enough to tell which tab is meant."""
    try:
        if not isinstance(window, dict) or not isinstance(tab, dict):
            return None
        w = _norm_window(window)
        if not any(B.pwa_id_from(ident) for ident in (w["wm_class"], w["app_id"])):
            return None
        kind, _info = detect_app(w["wm_class"], w["app_id"], get_policy(cfg))
        if kind not in ("teams", "outlook"):
            return None
        parsed = B.parse_url(tab.get("url"))
        domain = parsed.domain if parsed else None
        if not domain:
            return None
        return T.is_teams_domain(domain) if kind == "teams" else T.is_outlook_domain(domain)
    except Exception as exc:  # noqa: BLE001
        _log_failure(exc)
        return None


def _private_gate(w: dict[str, Any], tab: dict[str, Any] | None, kind: str, info: dict[str, Any], pol: Policy) -> Activity | None:
    if tab is not None and B.is_kiply_url(tab["parsed"], pol.server_port):
        return kiply_activity()
    if pol.app_ignored(w["wm_class"], w["app_id"]):
        return private_activity()
    if tab is not None and tab["incognito"]:
        return private_activity()
    if kind in ("chrome", "firefox") and pol.incognito_title(w["title"], kind):
        return private_activity()
    domain = tab["parsed"].domain if tab is not None and tab["parsed"] else info.get("domain")
    if pol.domain_ignored(domain):
        return private_activity()
    if pol.title_redacted(w["title"]) or (tab is not None and pol.title_redacted(tab["title"])):
        return private_activity()
    if tab is not None and tab["mail"] and pol.mail_details and pol.title_redacted(tab["mail"]["subject"]):
        return private_activity()  # a message whose subject matches a redaction pattern is private like a window title
    return None


def _classify(window: Any, browser_tab: Any, cfg: Any) -> Activity:
    if not isinstance(window, dict):
        return no_focus_activity()
    pol = get_policy(cfg)
    w = _norm_window(window)
    kind, info = detect_app(w["wm_class"], w["app_id"], pol)
    tab = _norm_tab(browser_tab) if isinstance(browser_tab, dict) and kind in _BROWSER_KINDS else None
    gate = _private_gate(w, tab, kind, info, pol)
    if gate is not None:
        return gate
    if kind == "vscode":
        return _vscode(w, pol, cfg)
    if kind == "terminal":
        return _terminal(w, pol, cfg)
    if kind == "teams":
        return _teams(w, tab, pol, cfg)
    if kind == "outlook":
        return _outlook(w, tab, pol, cfg)
    if kind == "ide":
        return _ide(w, pol, cfg, info["format"])
    if kind == "mail":
        return _mail(w, None, pol, cfg, info["format"])
    if kind == "pwa":
        if tab and tab["parsed"] and B.is_gmail_host(tab["parsed"].domain):  # Gmail installed as an app
            return _mail(w, tab, pol, cfg, TT.GMAIL)
        return _pwa(w, tab, info, cfg)
    if kind in ("chrome", "firefox"):
        return _browser(w, tab, pol, kind, cfg)
    if kind == "other":
        fmt = TT.format_for_title(w["title"])  # an editor whose ids are not listed, known by its title's product suffix
        if fmt is not None:
            return _ide(w, pol, cfg, fmt)
    return _other(w, pol, kind, cfg)


def classify_tab(tab: Any, window: Any, cfg: Any) -> Activity:
    """Classify a browser tab for ``tab_spans``. ``window`` is the browser window dict (``incognito`` honoured). Only an
    ACTIVE tab keeps url/title (masked / parsed like the foreground path); every other tab keeps its domain only."""
    try:
        return _classify_tab(tab, window, cfg)
    except Exception as exc:
        _log_failure(exc)
        return _unmatched_tab(cfg)


def _unmatched_tab(cfg: Any) -> Activity:
    facets = {"app": "chrome", "track": "foreground", "domain": UNMATCHED_DOMAIN}
    return _activity("chrome", "Chrome (unmatched)", facets, "chrome|unmatched", cfg)


def _classify_tab(tab: Any, window: Any, cfg: Any) -> Activity:
    if not isinstance(tab, dict):
        return _unmatched_tab(cfg)
    pol = get_policy(cfg)
    t = _norm_tab(tab)
    t["mail"] = None  # the inventory (tab_spans) keeps the section of an Outlook tab, never the message that is open in it
    win = window if isinstance(window, dict) else {}
    if t["parsed"] is not None and B.is_kiply_url(t["parsed"], pol.server_port):
        return kiply_activity()
    if t["incognito"] or win.get("incognito") is True:
        return private_activity()
    parsed = t["parsed"]
    if parsed is None:
        return _unmatched_tab(cfg)
    if pol.domain_ignored(parsed.domain) or pol.title_redacted(t["title"]):
        return private_activity()
    if t["active"] and B.is_gmail_host(parsed.domain):  # the inventory keeps Gmail's section too, never the open message
        return _mail(_EMPTY_WINDOW, t, pol, cfg, TT.GMAIL, details=False)
    if not t["active"]:
        facets: dict[str, Any] = {"app": "chrome", "track": "foreground", "domain": C.cap(parsed.domain),
                                  "host": C.cap(parsed.host)}
        if t["label"]:
            facets["browser_label"] = t["label"]
        return _activity("chrome", f"Chrome · {facets['domain']}", facets, f"chrome|domain={facets['domain']}", cfg)
    return _browser(_EMPTY_WINDOW, t, pol, "chrome", cfg)


# --------------------------------------------------------------------------- meeting evidence


def meeting_hint(window: Any, browser_tab: Any, cfg: Any) -> dict[str, Any] | None:
    """Text-based meeting evidence ``{"app", "title", "strength"}`` or None. Private windows (ignored, incognito,
    redacted) never produce evidence. ``strength`` is ``strong`` only for things that cannot be anything else (Meet room
    code, Teams join URL, Zoom meeting window, a Teams page reporting that it is in a call); a Teams window is ``weak`` (mic + speaker
    must confirm)."""
    try:
        if not isinstance(window, dict):
            return None
        pol = get_policy(cfg)
        w = _norm_window(window)
        kind, info = detect_app(w["wm_class"], w["app_id"], pol)
        tab = _norm_tab(browser_tab) if isinstance(browser_tab, dict) and kind in _BROWSER_KINDS else None
        gate = _private_gate(w, tab, kind, info, pol)
        if gate is not None:
            return None
        url = tab["parsed"].masked_url() if tab is not None and tab["parsed"] else None
        hint = T.provider_hint(w["wm_class"], w["app_id"], _page_title(w), url, tab["title"] if tab else None,
                               pol.teams_patterns, assume_teams=kind == "teams")
        if tab is not None and tab["call"] is not None and tab["parsed"] is not None and T.is_teams_domain(tab["parsed"].domain):
            # The Teams page itself says that a call is going on (its hang-up button is there) and, when it shows it, how the meeting is
            # called: the most reliable evidence there is, and the only one while the window keeps the title of a section. The
            # microphone and the speaker have nothing to confirm (``call``: the sessionizer does not treat this like a room page).
            # How it is named: teams.call_name (the meeting chat's announcement, the page title, the chat the call started in).
            name, weak = T.call_name(tab["call"], tab["title"], pol.teams_patterns)
            hint = {"app": "teams", "title": name, "strength": "strong", "call": True}
            if tab["call"]["key"]:
                hint["key"] = tab["call"]["key"]
            if weak:
                hint["weak_name"] = True
        if hint is not None and hint["title"] is not None:
            title = C.clean(hint["title"], C.MAX_VALUE)
            hint["title"] = None if not title or pol.title_redacted(title) else title
        return hint
    except Exception as exc:
        _log_failure(exc)
        return None


# --------------------------------------------------------------------------- misc


def _log_failure(exc: Exception) -> None:
    name = type(exc).__name__
    if name not in _fail_logged and len(_fail_logged) < 20:
        _fail_logged.add(name)
        log.warning("classification failed (%s); a safe Activity was used", name)  # class only: messages may hold titles


def is_not_counted(facets_or_app: Any) -> bool:
    app = facets_or_app.get("app") if isinstance(facets_or_app, dict) else facets_or_app
    return app in NOT_COUNTED_APPS


def reset_caches() -> None:
    """Clear every cache of the package (tests, and the daemon after a settings change)."""
    from . import policy

    C.reset_caches()
    B.reset_caches()
    gitinfo.reset_caches()
    VS.reset_caches()
    TM.reset_caches()
    TT.reset_caches()
    policy.reset_caches()
