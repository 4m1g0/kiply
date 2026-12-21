"""GitHub pull-request enrichment through the user's own ``gh`` CLI.

A Chrome tab on ``https://github.com/<owner>/<repo>/pull/<n>`` says nothing about the work package, but the PR
does: by company convention the description carries ``OP#<id>`` and the branch usually carries the semantic key.
``gh`` is used (instead of an HTTP client) so no token is ever handled by Kiply; it is optional and every
failure mode (not installed, offline, not logged in, rate limited, timeout) yields ``None`` instead of an error.

Privacy and hygiene (SPEC 10.2): only URLs matching :data:`PR_URL_RE` are ever queried, with list arguments,
``GH_PROMPT_DISABLED=1``, a 10 s timeout and no stdin. The PR *body* is parsed in memory and never stored; the
cache keeps only the branch name, the title and the extracted hints; a branch or title matching a
``tracking.redact_title_globs`` entry is kept as ``Private``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time

from . import config, gitevidence
from .enrich import policy as _policy

log = logging.getLogger("kiply.github")

PR_URL_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+", re.ASCII)  # applied with fullmatch
GH_TIMEOUT_S = 10.0
OK_TTL_S = 24 * 3600.0     # a PR's branch, title and OP# reference rarely change
FAIL_TTL_S = 600.0         # offline / unauthenticated / not found: do not hammer gh on every request
BODY_SCAN_CHARS = 50_000   # the OP# line is often at the end of a templated description
_MAX_FIELD = 300


def is_pr_url(url: object) -> bool:
    """True only for ``https://github.com/<owner>/<repo>/pull/<n>`` exactly (no query, fragment, trailing path)."""
    if not isinstance(url, str) or len(url) > 300 or PR_URL_RE.fullmatch(url) is None:
        return False
    owner, repo = url.split("/")[3:5]
    return owner not in (".", "..") and repo not in (".", "..")


def normalise_pr_url(url: object) -> str | None:
    """Reduce a URL as seen in a browser tab or in a masked facet (``github.com/o/r/pull/12/files``, with or
    without scheme, with query or fragment) to the canonical PR URL, or ``None`` when it is not a PR page."""
    if not isinstance(url, str):
        return None
    text = url.strip()
    if text.startswith("github.com/"):
        text = "https://" + text
    if not text.startswith("https://github.com/"):
        return None
    path = re.split(r"[?#]", text, maxsplit=1)[0].split("/")
    # ['https:', '', 'github.com', owner, repo, 'pull', n, ...]
    if len(path) < 7 or path[5] != "pull" or not path[6].isascii() or not path[6].isdigit():
        return None
    canonical = "/".join(path[:7])
    return canonical if is_pr_url(canonical) else None


def _cache_key(url: str) -> str:
    return f"gh:pr:{url}"


def cached_pr_info(url: str, conn, *, now: float | None = None) -> tuple[str, dict | None]:
    """``("hit", info)``, ``("failed", None)`` (recent failure, do not retry yet) or ``("miss", None)``."""
    now = time.time() if now is None else now
    try:
        row = conn.execute("SELECT value, fetched_at FROM cache WHERE key = ?", (_cache_key(url),)).fetchone()
        if row is None:
            return "miss", None
        entry = json.loads(row[0])
        age = now - row[1]
        if entry.get("ok") and isinstance(entry.get("info"), dict) and age < OK_TTL_S:
            return "hit", entry["info"]
        if not entry.get("ok") and age < FAIL_TTL_S:
            return "failed", None
    except Exception:  # noqa: BLE001 - a broken cache row is just a miss
        pass
    return "miss", None


def _remember(conn, url: str, entry: dict, now: float) -> None:
    try:
        conn.execute("INSERT OR REPLACE INTO cache(key, value, fetched_at) VALUES (?,?,?)",
                     (_cache_key(url), json.dumps(entry, separators=(",", ":")), now))
    except Exception as exc:  # noqa: BLE001 - caching is an optimisation
        log.warning("could not cache a PR lookup: %s", type(exc).__name__)


def _gh_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update({"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1", "LC_ALL": "C", "GH_SPINNER_DISABLED": "1"})
    return env


def run_gh(url: str, timeout: float = GH_TIMEOUT_S) -> dict | None:
    """``gh pr view <url> --json headRefName,title,body,url`` parsed, or ``None`` on any failure. ``url`` has already
    been validated by :func:`is_pr_url`, so it cannot be read as an option and carries no shell syntax."""
    cmd = ["gh", "pr", "view", url, "--json", "headRefName,title,body,url"]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                              timeout=timeout, env=_gh_env(), cwd="/", check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def parse_pr(url: str, data: dict, cfg: dict | None = None) -> dict | None:
    """Reduce ``gh``'s JSON to what suggestions need. The body is parsed for explicit ``OP#`` references and dropped."""
    branch, title, body = data.get("headRefName"), data.get("title"), data.get("body")
    if not isinstance(branch, str) or not isinstance(title, str):
        return None
    body = body if isinstance(body, str) else ""
    owner, repo, number = url.split("/")[3], url.split("/")[4], int(url.rsplit("/", 1)[1])
    hints = (gitevidence.extract_hints(body, source="pr", cfg=cfg, explicit_only=True, max_len=BODY_SCAN_CHARS)
             + gitevidence.extract_hints(branch[:_MAX_FIELD], source="branch", cfg=cfg)
             + gitevidence.extract_hints(title[:_MAX_FIELD], source="pr", cfg=cfg))
    seen: set[tuple[str, str, str]] = set()
    unique = []
    for h in hints:
        k = (h["kind"], h["value"], h["source"])
        if k not in seen:
            seen.add(k)
            unique.append(h)
    # the hints above were read from the real text; what is KEPT as text honours ``tracking.redact_title_globs``
    redacted = _policy.get_policy(cfg).title_redacted
    branch, title = branch[:_MAX_FIELD], title[:_MAX_FIELD]
    return {"url": url, "owner": owner, "repo": repo, "number": number,
            "branch": "Private" if redacted(branch) else branch, "title": "Private" if redacted(title) else title,
            "op_ids": [int(h["value"]) for h in unique if h["kind"] == "id"],
            "wp_hints": unique}


def pr_info(url: str, cfg: dict, conn, *, now: float | None = None, offline: bool = False, runner=None) -> dict | None:
    """Parsed PR data for ``url`` (see :func:`parse_pr`) or ``None``.

    ``None`` means "nothing known": ``github.enabled`` is off, the URL is not exactly a PR URL, ``gh`` is missing /
    offline / unauthenticated / timed out, or a recent attempt failed (remembered for :data:`FAIL_TTL_S`). With
    ``offline=True`` only the cache is consulted (used when a request has already spent its network budget).
    ``runner`` replaces :func:`run_gh` in tests. Never raises."""
    try:
        if not config.get(cfg, "github.enabled", True) or not is_pr_url(url):
            return None
        now = time.time() if now is None else now
        state, info = cached_pr_info(url, conn, now=now)
        if state == "hit":
            return info
        if state == "failed" or offline:
            return None
        data = (runner or run_gh)(url)
        info = parse_pr(url, data, cfg) if data else None
        if info is None:
            _remember(conn, url, {"ok": False}, now)
            return None
        info["fetched_at"] = now
        _remember(conn, url, {"ok": True, "info": info}, now)
        return info
    except Exception as exc:  # noqa: BLE001 - never raise into the server
        log.warning("PR lookup failed: %s", type(exc).__name__)
        return None
