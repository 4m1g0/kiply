"""Classification of what the user is doing (SPEC 3 and 4.1): the single owner of ctx_key, label, facets, context
clause and detail nodes. Nobody else builds or parses them.

Window dict keys the sessionizer may add to an ingest window before calling :func:`classify`:

* ``_browser_connected`` (bool): the browser extension reported within the last ~90 s. With a Chrome window and no
  matched tab this selects ``chrome|unmatched`` without a title (otherwise the title is stored only when
  ``tracking.store_unmatched_browser_titles``).
* ``_recent_repo`` (dict): ``{"cwd"?, "repo_path"?, "branch"?, "age_s" | "ts"}`` the most recent VS Code / terminal
  context; used only for terminals whose working directory is unknown (label gets ``(inferred)``, max 10 minutes old).
"""

from __future__ import annotations

from .apps import (
    MEETING_APPS,
    classify,
    classify_tab,
    detect_app,
    idle_activity,
    is_not_counted,
    locked_activity,
    meeting_activity,
    meeting_hint,
    no_focus_activity,
    private_activity,
    pwa_tab_match,
    reset_caches,
    kiply_activity,
)
from ._common import title_key
from .clauses import NOT_COUNTED_APPS, context_clause, detail_nodes, is_assignable, meeting_proposed_clause
from .gitinfo import git_branch, repo_info, repo_root
from .hints import extract_hints, set_known_project_identifiers
from .teams import clear_unclassified, unclassified_titles
from .vscode import apply_vscode_setup, resolve_vscode_folder, vscode_setup_preview

__all__ = [
    "MEETING_APPS", "NOT_COUNTED_APPS", "apply_vscode_setup", "classify", "classify_tab", "clear_unclassified",
    "context_clause", "detail_nodes", "detect_app", "extract_hints", "git_branch", "idle_activity", "is_assignable",
    "is_not_counted", "locked_activity", "meeting_activity", "meeting_hint", "meeting_proposed_clause",
    "no_focus_activity", "private_activity", "pwa_tab_match", "repo_info", "repo_root", "reset_caches", "resolve_vscode_folder",
    "set_known_project_identifiers", "kiply_activity", "title_key", "unclassified_titles", "vscode_setup_preview",
]
