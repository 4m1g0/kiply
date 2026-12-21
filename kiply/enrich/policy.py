"""The privacy policy derived from the user's config, compiled once per distinct config.

``classify`` runs on every heartbeat, so the lists of the ``tracking`` section are turned into
lower-cased tuples and compiled globs behind a cache keyed by the *values* (the config object is
usually the same cached dict, but tests and the UI mutate it in place). No regex ever comes from the
user here: title redaction is ``fnmatch`` only (a user regex against attacker-controlled titles is a
ReDoS).
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Any

from .. import config
from . import _common as C

# Chrome PWA ids that are always Teams / Outlook (the ids Chrome gives those web apps; config cannot unmap them).
BUILTIN_PWA = {
    "ompifgpmddkgmclendfeacglnodjjndh": "teams",
    "faolnafnngnfdaknnbpnkhgohbobgegn": "outlook",
}
_PWA_ID = re.compile(r"^[a-p]{32}$")

DEFAULT_INCOGNITO_MARKERS = (
    "incognito",
    "inprivate",
    "private browsing",
    "navegacion privada",  # Firefox es
    "navegacion en privado",
    "ventana privada",
)

# Chrome-family window titles are ``<page> - Google Chrome`` and, in a special mode, ``<page> - Google Chrome (<mode>)``:
# Incognito, Guest, and the same words translated (the Chrome locale packs hold "(Anonym)", "(Navigation privée)",
# "（シークレット モード）", "(инкогнито)", ... and "(Gast)", "(invité)", ...), "(Private)" in Brave / Opera / Vivaldi. Matching the
# SHAPE (a parenthesised group right after the browser name, at the end, an optional profile name after it) needs no
# list of translations and fails closed for a locale nobody listed. Applied to the ASCII-folded title (fullwidth
# parentheses become ASCII ones). The browser name must follow a dash, so a page called "Opera (disambiguation)" stays.
_CHROME_MODE_GROUP = re.compile(
    r"[-\u2013\u2014]\s+(?:google chrome|chromium|microsoft edge|brave|vivaldi|opera)"
    r"(?:\s+(?:beta|dev|canary|nightly|for testing|developer edition))?\s*\([^()]{1,60}\)"
    r"(?:\s+[-\u2013\u2014]\s+[^-\u2013\u2014]+)?\s*$"
)
# Firefox puts the mode after the brand, with no parentheses: the titles of a private window ("browser-main-private-window-title",
# Linux variant, from the language packs shipped with Firefox) end in these phrases. Looked up in the last
# dash-separated part of the title only, so a page whose own title says "Privater Modus" is not hidden.
_FIREFOX_PRIVATE_PHRASES = (
    "Private Browsing", "التصفح الخاص", "Məxfi Səyahət", "Прыватнае агляданне", "Поверително сърфиране", "ব্যক্তিগত ব্রাউজিং",
    "Merdeiñ prevez", "privatno pregledanje", "Navegació privada", "Pori Preifat", "Privat browsing", "Privater Modus",
    "Priwatny modus", "Ιδιωτική περιήγηση", "Privata retumo", "Navegación privada", "privaatne veebilehitsemine",
    "Nabigatze Pribatua", "مرور ناشناس", "Yksityinen selaus", "Navigation privée", "Navigazion privade", "priveenavigaasje",
    "Brabhsadh prìobhaideach", "Kundaha ñemi", "גלישה פרטית", "privatno pregledavanje", "privát böngészés", "գաղտնի դիտարկում",
    "Navigation private", "Meramban Privat", "huliðsvafur", "Navigazione anonima", "プライベートブラウジング", "პირადი თვალიერება",
    "Tunigin tusligt", "Жекелік шолу", "사생활 보호 모드", "Navegaçion Privâ", "privātā pārlūkošana", "Pelayaran Peribadi",
    "Privat nettlesing", "privénavigatie", "navegacion privada", "ਪ੍ਰਾਈਵੇਟ ਬਰਾਊਜ਼ਿੰਗ", "tryb prywatny", "navegação privativa",
    "Navegação privada", "Modus privat", "Navigare privată", "Приватный просмотр", "Navigatzione privada", "Súkromné prehliadanie",
    "Zasebno brskanje", "Shfletim Privat", "приватно прегледање", "Privat surfning", "Тамошобинии хусусии", "การเรียกดูแบบส่วนตัว",
    "Gizli Gezinti", "Приватний перегляд", "duyệt web riêng tư", "隐私浏览", "隱私瀏覽",
)
_FIREFOX_TAIL_SPLIT = re.compile(r"\s+[\u2013\u2014]\s+")

# Redaction globs see the whole title as it would be stored (titles are cut to ``MAX_TITLE`` = 512 characters): a match
# beyond a shorter cut would let a stored title through. The cut still bounds the matching work; ``fnmatch.translate``
# patterns cannot backtrack catastrophically, and there are at most 500 patterns of at most 500 characters.
_GLOB_SUBJECT_MAX = C.MAX_TITLE


def norm_domain(value: str) -> str:
    d = value.strip().lower()
    for prefix in ("*.", "."):
        if d.startswith(prefix):
            d = d[len(prefix):]
    return d.rstrip(".")[:253]


@dataclass(frozen=True)
class Policy:
    ignore_apps: tuple[str, ...] = ()
    ignore_domains: tuple[str, ...] = ()
    globs: tuple[Any, ...] = ()
    no_title_apps: tuple[str, ...] = ()
    no_title_domains: tuple[str, ...] = ()
    store_unmatched: bool = False
    pwa_map: dict[str, str] = field(default_factory=dict)
    server_port: int = config.DEFAULT_PORT
    incognito_markers: tuple[str, ...] = DEFAULT_INCOGNITO_MARKERS
    teams_patterns: tuple[Any, ...] = ()  # raw user pattern entries (compiled lazily in teams.py)
    outlook_patterns: tuple[Any, ...] = ()
    terminal_proc: bool = True
    terminal_all_titles: bool = False
    mail_details: bool = True  # tracking.mail_details: subjects (and recipients) of every mail client
    local_hostnames: tuple[str, ...] = ()  # tracking.local_hostnames: prompt hosts that are this machine (terminal.py)

    # ---- queries
    def app_ignored(self, *ids: str | None) -> bool:
        for ident in ids:
            if ident:
                low = ident.lower()
                if any(entry in low for entry in self.ignore_apps):
                    return True
        return False

    def domain_ignored(self, domain: str | None) -> bool:
        return bool(domain) and domain_matches(domain, self.ignore_domains)

    def no_title_domain(self, domain: str | None) -> bool:
        return bool(domain) and domain_matches(domain, self.no_title_domains)

    def no_title_app(self, app: str, *ids: str | None) -> bool:
        for entry in self.no_title_apps:
            if entry == app:
                return True
            for ident in ids:
                if ident and entry in ident.lower():
                    return True
        return False

    def title_redacted(self, title: str | None) -> bool:
        if not title or not self.globs:
            return False
        subject = title[:_GLOB_SUBJECT_MAX].lower()
        return any(rx.match(subject) for rx in self.globs)

    def incognito_title(self, title: str | None, kind: str | None = None) -> bool:
        """A private / incognito / guest window, by the markers (configurable substrings) and, for ``kind`` ``chrome`` and
        ``firefox``, by the title shape of that browser family in any locale (see the patterns above)."""
        if not title:
            return False
        folded = C.ascii_fold(title[: C.MAX_TITLE])
        if any(marker in folded for marker in self.incognito_markers):
            return True
        if kind == "chrome":
            return _CHROME_MODE_GROUP.search(folded) is not None
        if kind == "firefox":
            tail = _FIREFOX_TAIL_SPLIT.split(folded)[-1]
            return any(phrase in tail for phrase in _FIREFOX_PHRASES)
        return False


_FIREFOX_PHRASES = tuple(C.ascii_fold(p) for p in _FIREFOX_PRIVATE_PHRASES)


def domain_matches(host: str, patterns: tuple[str, ...]) -> bool:
    """Suffix match on label boundaries: ``bitwarden.com`` covers ``vault.bitwarden.com`` but not
    ``notbitwarden.com``."""
    host = host.lower().rstrip(".")
    return any(host == p or host.endswith("." + p) for p in patterns)


def _compile_globs(patterns: list[str]) -> tuple[Any, ...]:
    out = []
    for pattern in patterns[:500]:
        pattern = pattern.strip().lower()
        if not pattern or len(pattern) > 500:
            continue
        try:
            out.append(re.compile(fnmatch.translate(pattern), re.DOTALL))
        except re.error:  # pragma: no cover - fnmatch.translate output always compiles
            continue
    return tuple(out)


def _raw(cfg: Any) -> tuple:
    """Everything the policy depends on, as a hashable tuple (cheap: a handful of short lists)."""
    c = cfg if isinstance(cfg, dict) else {}
    g = config.get
    pwa = g(c, "tracking.pwa_apps", {})
    pwa_items = tuple(sorted((k, v) for k, v in pwa.items() if isinstance(k, str) and isinstance(v, str))) if isinstance(pwa, dict) else ()

    def lst(path: str) -> tuple:
        value = g(c, path, [])
        return tuple(x for x in value if isinstance(x, str)) if isinstance(value, (list, tuple)) else ()

    def pats(path: str) -> tuple:
        value = g(c, path, [])
        if not isinstance(value, (list, tuple)):
            return ()
        return tuple(
            (str(e.get("kind")), str(e.get("pattern")), str(e.get("strength", "")))
            for e in value[:50]
            if isinstance(e, dict)
        )

    port = g(c, "server.port", config.DEFAULT_PORT)
    return (
        lst("tracking.ignore_apps"),
        lst("tracking.ignore_domains"),
        lst("tracking.redact_title_globs"),
        lst("tracking.no_title_apps"),
        lst("tracking.no_title_domains"),
        g(c, "tracking.store_unmatched_browser_titles", False) is True,
        pwa_items,
        port if isinstance(port, int) and not isinstance(port, bool) else config.DEFAULT_PORT,
        lst("tracking.incognito_markers"),
        pats("meetings.teams_title_patterns"),
        pats("meetings.outlook_title_patterns"),
        g(c, "tracking.terminal_proc_enrich", True) is not False,
        g(c, "tracking.store_all_terminal_titles", False) is True,
        config.mail_details(c),
        lst("tracking.local_hostnames"),
    )


_cache: dict[tuple, Policy] = {}


def get_policy(cfg: Any) -> Policy:
    raw = _raw(cfg)
    policy = _cache.get(raw)
    if policy is not None:
        return policy
    (ign_apps, ign_dom, globs, nt_apps, nt_dom, store_unmatched, pwa_items, port, markers, teams_p, outlook_p,
     proc, all_titles, mail_details, local_hosts) = raw
    pwa_map = {k.lower(): v.strip()[:100] for k, v in pwa_items if k.strip() and v.strip()}
    pwa_map = {k: v for k, v in pwa_map.items() if _PWA_ID.match(k)}
    pwa_map.update(BUILTIN_PWA)
    extra_markers = tuple(C.ascii_fold(m.strip()) for m in markers if m.strip())
    policy = Policy(
        ignore_apps=tuple(e.strip().lower() for e in ign_apps if e.strip()),
        ignore_domains=tuple(d for d in (norm_domain(x) for x in ign_dom) if d),
        globs=_compile_globs(list(globs)),
        no_title_apps=tuple(e.strip().lower() for e in nt_apps if e.strip()),
        no_title_domains=tuple(d for d in (norm_domain(x) for x in nt_dom) if d),
        store_unmatched=store_unmatched,
        pwa_map=pwa_map,
        server_port=port,
        incognito_markers=DEFAULT_INCOGNITO_MARKERS + extra_markers,
        teams_patterns=teams_p,
        outlook_patterns=outlook_p,
        terminal_proc=proc,
        terminal_all_titles=all_titles,
        mail_details=mail_details,
        local_hostnames=tuple(h.strip().lower() for h in local_hosts[:500] if h.strip()),
    )
    if len(_cache) > 16:
        _cache.clear()
    _cache[raw] = policy
    return policy


def reset_caches() -> None:
    _cache.clear()
