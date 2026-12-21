"""Git repository / branch lookup straight from the files, no subprocess (SPEC 10.2).

``.git`` can be a directory (normal repo), a file ``gitdir: <path>`` (linked worktree, submodule, relative
paths allowed) and ``HEAD`` can be ``ref: refs/heads/<branch>`` or a bare sha (detached). An unborn
repository still has ``ref: refs/heads/main`` (``git rev-parse --abbrev-ref HEAD`` says ``HEAD`` there,
parsing the file is better). Everything is cached: the walk-up by path for a few seconds, the parsed
``HEAD`` by its stat signature, so a branch switch is seen on the next sample without re-reading files
that did not change.

The files live in directories the user does not necessarily control (a cloned repo can ship a hostile
``.git`` file), so reads are bounded (4 KiB), only regular files are opened and ``gitdir`` is only ever
used to read ``HEAD``/``commondir`` from.
"""

from __future__ import annotations

import os
import re
import stat
from typing import Any

from . import _common as C

_MAX_WALK = 48
_READ_MAX = 4096
_HEX = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_walk_cache = C.TTLCache(ttl=15.0, maxsize=512)
_head_cache: dict[str, tuple[tuple, dict[str, Any]]] = {}


def _read_small(path: str) -> str | None:
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        with open(path, "rb") as fh:
            return fh.read(_READ_MAX).decode("utf-8", "replace")
    except (OSError, ValueError):
        return None


def _resolve_gitdir(workdir: str, dotgit: str) -> str | None:
    """``.git`` entry -> the git directory that holds HEAD (or None)."""
    try:
        st = os.lstat(dotgit)
    except OSError:
        return None
    if stat.S_ISDIR(st.st_mode):
        return dotgit
    if not stat.S_ISREG(st.st_mode):
        return None
    text = _read_small(dotgit)
    if not text:
        return None
    m = re.match(r"^gitdir:\s*(.+?)\s*$", text.splitlines()[0] if text.splitlines() else "")
    if not m:
        return None
    target = m.group(1)
    if "\x00" in target:
        return None
    if not os.path.isabs(target):
        target = os.path.join(workdir, target)
    target = os.path.normpath(target)
    return target if os.path.isdir(target) else None


def _find(path: str) -> tuple[str, str] | None:
    """Walk up from ``path`` to the first directory holding a usable ``.git`` -> (workdir, git_dir)."""
    cur = path
    try:
        if not os.path.isdir(cur):
            cur = os.path.dirname(cur)
    except (OSError, ValueError):
        return None
    for _ in range(_MAX_WALK):
        if not cur:
            return None
        gitdir = _resolve_gitdir(cur, os.path.join(cur, ".git"))
        if gitdir and os.path.isfile(os.path.join(gitdir, "HEAD")):
            return cur, gitdir
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    return None


def _parse_head(git_dir: str) -> dict[str, Any]:
    head_path = os.path.join(git_dir, "HEAD")
    try:
        st = os.stat(head_path)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return {"branch": None, "sha": None, "detached": False}
    cached = _head_cache.get(git_dir)
    if cached is not None and cached[0] == sig:
        return cached[1]
    text = (_read_small(head_path) or "").strip()
    info: dict[str, Any] = {"branch": None, "sha": None, "detached": False}
    m = re.match(r"^ref:\s*refs/heads/(.+)$", text)
    if m:
        info["branch"] = C.clean(m.group(1), C.MAX_VALUE) or None
    elif _HEX.match(text):
        info["sha"] = text[:12]
        info["detached"] = True
    elif text.startswith("ref:"):
        info["detached"] = True  # a symbolic ref outside refs/heads: no branch to report
    if len(_head_cache) > 512:
        _head_cache.clear()
    _head_cache[git_dir] = (sig, info)
    return info


def _main_root(workdir: str, git_dir: str) -> str:
    """Root of the main working tree for a linked worktree (via ``commondir``), else the workdir itself."""
    text = _read_small(os.path.join(git_dir, "commondir"))
    if text:
        common = os.path.normpath(os.path.join(git_dir, text.strip().splitlines()[0]))
        if os.path.basename(common) == ".git":
            return C.realpath(os.path.dirname(common))
    return C.realpath(workdir)


def repo_info(path: str | None) -> dict[str, Any] | None:
    """``{repo_path, git_dir, branch, sha, detached, worktree, main_repo_path}`` for a path inside a repo.

    ``repo_path`` is the realpath of the working tree that contains ``path`` (for a linked worktree that is
    the worktree itself; ``main_repo_path`` groups worktrees of one repository). Only ``HEAD`` is re-checked on
    every call (one ``stat``); the location facts are cached with the walk-up."""
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    real = C.realpath(path)
    static = _walk_cache.get(real, C.MISSING)
    if static is C.MISSING:
        found = _find(real)
        static = None
        if found is not None:
            workdir, git_dir = found
            static = {
                "repo_path": C.realpath(workdir),
                "git_dir": git_dir,
                "worktree": os.path.isfile(os.path.join(workdir, ".git")),
                "main_repo_path": _main_root(workdir, git_dir),
            }
        _walk_cache.set(real, static)
    if static is None:
        return None
    head = _parse_head(static["git_dir"])
    return {**static, "branch": head["branch"], "sha": head["sha"], "detached": head["detached"]}


def git_branch(path: str | None) -> str | None:
    """Current branch of the repository containing ``path`` (None: no repo, detached HEAD, odd ref). Cached."""
    info = repo_info(path)
    return info["branch"] if info else None


def repo_root(path: str | None) -> str | None:
    info = repo_info(path)
    return info["repo_path"] if info else None


def reset_caches() -> None:
    _walk_cache.clear()
    _head_cache.clear()
