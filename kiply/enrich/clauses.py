"""Context clauses and detail nodes (SPEC 3): built from the facets only, so the resolver never parses a ctx_key.

A clause is ``{facet: matcher}``; a matcher is a string (case-insensitive equality) or ``{"op", "value"}``.
Every clause returned here is satisfied by the facets it was built from (property-tested), and a detail clause is
always the context clause plus extra conditions.
"""

from __future__ import annotations

import re
from typing import Any

from . import _common as C
from .browser import url_detail_node
from .titles import MAIL_APPS

# Apps whose time can never be assigned or billed (idle/locked are `kind`s too; the Kiply UI is not work).
NOT_COUNTED_APPS = frozenset({"idle", "locked", "kiply"})

GENERIC_MEETING_TITLES = frozenset({"call", "meeting", "llamada", "reunion", "reunión", ""})
_VOLATILE_RE = re.compile(
    r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}:\d{2}(?::\d{2})?|\d+"
)
_EDGE_PUNCT = " \t-_/.,:;()[]#|\u2013\u2014"


def is_assignable(facets_or_app: Any) -> bool:
    """False for idle / locked / the Kiply UI (they never get a work package)."""
    app = facets_or_app.get("app") if isinstance(facets_or_app, dict) else facets_or_app
    return isinstance(app, str) and app not in NOT_COUNTED_APPS


def _s(facets: dict[str, Any], key: str) -> str | None:
    value = facets.get(key)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return str(value)
    return value if isinstance(value, str) and value else None


def context_clause(facets: Any) -> dict[str, Any]:
    """The clause that selects exactly the time of this facets' context. Never raises; ``{}`` only for non-dict input."""
    if not isinstance(facets, dict):
        return {}
    app = _s(facets, "app")
    if app is None:
        return {}
    clause: dict[str, Any] = {"app": app}
    if app in ("vscode", "ide"):
        clause["project"] = _s(facets, "project") or "(none)"
    elif app in ("chrome", "firefox"):
        pwa = _s(facets, "pwa")
        if pwa:  # unknown PWA: {app: chrome, pwa}
            clause["pwa"] = pwa
        else:
            clause["domain"] = _s(facets, "domain") or "(unmatched)"
    elif app == "teams":
        section = _s(facets, "section")
        if section == "chat" and _s(facets, "chat"):
            clause["chat"] = _s(facets, "chat")
        elif section == "channel" and _s(facets, "team") and _s(facets, "channel"):
            clause["team"] = _s(facets, "team")
            clause["channel"] = _s(facets, "channel")
        else:
            clause["section"] = section or "other"
    elif app in MAIL_APPS:  # outlook, gmail, thunderbird, evolution, geary
        clause["section"] = _s(facets, "section") or "other"
    elif app == "terminal":
        clause["cwd"] = _s(facets, "cwd") or "(unknown)"
    elif app in ("other", "files"):
        clause["wm_class"] = _s(facets, "wm_class") or "unknown"
    elif app == "meeting":
        clause["meeting_app"] = _s(facets, "meeting_app") or "other"
        clause["meeting"] = _s(facets, "meeting") or "Call"
    # private / idle / locked / kiply: {app} only
    return clause


def detail_nodes(facets: Any) -> list[dict[str, Any]]:
    """Leaf nodes for the Assign tree: ``[{id, label, clause}]``, each clause = the context clause + more conditions.

    * vscode / ide: the branch (the caller shows it only when it saw more than one branch under the context);
    * chrome/firefox: github owner/repo or pull/issue, an OpenProject work package, else the first two path segments;
      the site's root page is ``/`` and urls with a masked segment share one "masked paths" node, so that the nodes
      of a domain cover all of its time;
    * a mail client (outlook, gmail, thunderbird, evolution, geary): the open message (subject and recipients), when the
      user allows it (``tracking.mail_details``) and the title or the page named it;
    * other/files: a ``title contains`` escape hatch;
    * every other app: none.
    At most one node is returned so sibling nodes are disjoint and seconds never double count. A node may carry
    ``only_with_siblings``: the resolver then lists it only next to other nodes (a lone ``/`` would just repeat its
    context)."""
    if not isinstance(facets, dict):
        return []
    base = context_clause(facets)
    app = base.get("app")
    nodes: list[dict[str, Any]] = []
    if app in ("vscode", "ide"):
        branch = _s(facets, "branch")
        if branch:
            nodes.append({"id": f"branch={branch}", "label": branch, "clause": {**base, "branch": C.cap(branch)}})
    elif app in ("chrome", "firefox") and "domain" in base and base["domain"] != "(unmatched)":
        node = url_detail_node(facets)
        if node:
            detail = {
                "id": node["id"],
                "label": node["label"],
                "clause": {**base, "url": {"op": node.get("op", "prefix"), "value": node["value"]}},
            }
            if node.get("only_with_siblings"):
                detail["only_with_siblings"] = True
            nodes.append(detail)
    elif app in MAIL_APPS:
        node = _mail_detail(facets)
        if node:
            nodes.append({**node, "clause": {**base, **node["clause"]}})
    elif app in ("other", "files"):
        title = _s(facets, "title")
        if title:
            fragment = C.stable_fragment(title)
            if len(fragment) >= 2:
                nodes.append({
                    "id": f"title={fragment}",
                    "label": C.cap(fragment, 160),
                    "clause": {**base, "title": {"op": "contains", "value": fragment}},
                })
    return nodes


def _mail_detail(facets: dict[str, Any]) -> dict[str, Any] | None:
    """The open message of a mail segment: ``<Subject> (To: a@b.c)``, as the user reads it in their mailbox. The clause names
    the subject and the recipients, so two messages that only share a subject stay two nodes that do not overlap."""
    subject, to = _s(facets, "subject"), _s(facets, "to")
    if subject is None and to is None:
        return None
    clause = {key: value for key, value in (("subject", subject), ("to", to)) if value}
    label = subject or "(no subject)"
    if to:
        label += f" (To: {to})"
    return {"id": "mail=" + "|".join(f"{k}={v.casefold()}" for k, v in clause.items()), "label": C.cap(label, 300), "clause": clause}


def _glob_literal(text: str) -> str:
    """``text`` as literal glob characters (``*``, ``?`` and ``[`` in a title match themselves only)."""
    return re.sub(r"[*?\[]", lambda m: "[" + m[0] + "]", text)


def meeting_proposed_clause(facets: Any) -> dict[str, Any] | None:
    """The clause the UI proposes for a *permanent* rule on a meeting: the WHOLE title, its changing parts (dates, times,
    numbers) as wildcards, whatever app it is held in. "Weekly sync 2026-12-03" proposes ``meeting glob "Weekly sync *"``
    (next week's matches), "Sprint 42 review" ``meeting glob "Sprint * review"`` (never every meeting that merely contains
    "Sprint"), and a title with nothing that changes ``meeting = "Weekly sync"``. Always satisfied by the facets it was built
    from. None (propose nothing) for a generic title such as ``Call`` (it would swallow every unnamed call), a title that is
    nothing but changing parts, or one too long to be a rule value."""
    if not isinstance(facets, dict) or facets.get("app") != "meeting":
        return None
    title = _s(facets, "meeting") or ""
    if title.strip().lower() in GENERIC_MEETING_TITLES:
        return None
    parts = _VOLATILE_RE.split(title)
    stable = " ".join("".join(parts).split()).strip(_EDGE_PUNCT)
    if len(stable) < 2 or stable.lower() in GENERIC_MEETING_TITLES:
        return None
    value: Any = title if len(parts) == 1 else {"op": "glob", "value": "*".join(_glob_literal(p) for p in parts)}
    if len(value if isinstance(value, str) else value["value"]) > C.MAX_VALUE:
        return None
    return {"app": "meeting", "meeting": value}
