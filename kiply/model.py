"""Small shared data types (the contracts between modules). See docs/SPEC.md."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: wm_class / app_id names of the Chromium family (Chrome, Chromium, Brave, Edge, Vivaldi, Opera), alone or followed by
#: ``-`` / ``_`` (``google-chrome-beta``, ``brave-browser``), ``crx_`` (a Chrome PWA window) and the Flatpak ids of those
#: browsers. Shared by the classifier (a window of these is a browser window) and the sessionizer (its tabs are joined), so
#: that the two can never disagree about a browser.
CHROMIUM_NAMES = ("google-chrome", "chromium", "chrome", "brave", "microsoft-edge", "msedge", "vivaldi", "opera")
CHROMIUM_IDS = frozenset({
    "com.google.chrome", "com.google.chromedev", "org.chromium.chromium", "com.brave.browser", "com.microsoft.edge",
    "com.microsoft.edgedev", "com.vivaldi.vivaldi", "com.opera.opera",
})
_CHROMIUM_PREFIXES = ("crx_", *(n + sep for n in CHROMIUM_NAMES for sep in ("-", "_")))

#: The ``meeting_app`` of a meeting row (SPEC 3), defined once: ``enrich.meeting_activity`` accepts all of them, the meeting tracker
#: (``meetings.normalise_app``) every one but ``manual``, which only a block the user drew carries.
MEETING_APPS = ("teams", "zoom", "meet", "other", "manual")
DETECTED_MEETING_APPS = tuple(a for a in MEETING_APPS if a != "manual")


def is_chromium_ident(ident: Any) -> bool:
    """True for a wm_class / app_id of a Chromium-family browser window (case-insensitive). ``operator-console`` is not
    Opera: a name counts only alone or before a separator."""
    if not isinstance(ident, str) or not ident:
        return False
    low = ident.lower()
    return low in CHROMIUM_IDS or low in CHROMIUM_NAMES or low.startswith(_CHROMIUM_PREFIXES)


@dataclass
class Activity:
    """What the user was doing in a window / tab / meeting, as derived by ``kiply.enrich``.

    * ``app``      canonical app id: vscode, chrome, firefox, teams, outlook, terminal, files, other,
                   private (redacted by config), meeting (a meeting entity)
    * ``label``    short human label, e.g. "VS Code · atlas", "Chrome · github.com"
    * ``facets``   flat JSON-serialisable dict of matchable fields (see SPEC §Facets); always contains
                   ``app`` and ``track`` ("foreground" | "meeting")
    * ``ctx_key``  stable grouping key, e.g. "vscode|project=atlas" (see SPEC §Context keys)
    * ``redacted`` True when title/url must not be stored (ignore_apps / redact patterns)
    """

    app: str
    label: str
    facets: dict[str, Any]
    ctx_key: str
    redacted: bool = False


@dataclass
class Hint:
    """A possible work-package reference found in some text.

    * ``kind``   "key" (semantic key such as APEX-17) or "id" (numeric id, e.g. from OP#123 or /work_packages/123)
    * ``value``  the key (upper-case) or the numeric id as string
    * ``source`` where it was found: title | branch | url | commit | pr | file | cwd | calendar
    """

    kind: str
    value: str
    source: str


@dataclass
class AssignedInterval:
    """A piece of exclusive timeline time that resolves to a work package and is not yet pushed."""

    day: str
    start_ts: float
    end_ts: float
    wp_id: int
    track: str  # foreground | meeting
    label: str
    ctx_key: str
    source: str  # manual | rule
    rule_id: int | None = None
    wp_key: str | None = None
    wp_subject: str | None = None
    project_id: int | None = None
    project_name: str | None = None
    activity_id: int | None = None
    comment: str | None = None
    facets: dict[str, Any] = field(default_factory=dict)

    @property
    def seconds(self) -> float:
        return max(0.0, self.end_ts - self.start_ts)
