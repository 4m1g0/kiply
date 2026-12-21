"""Git evidence: the user's commits and branch checkouts, stored as ``evidence`` rows.

Why this exists: only ~12 % of commits carry a work-package key, so git is *supporting* evidence for
suggestions ("a commit on branch apex-17 at 11:42 -> APEX-17 for the VS Code context of that repo around
then"), never a classifier on its own. Everything here is offline, cheap and privacy-conscious:

* the repo's file contents are never read; the commit *subject* is stored, a diff never is;
* the only files read inside ``.git`` are ``HEAD``, ``commondir`` and ``logs/HEAD`` (size capped, parsed
  with a strict regex);
* every ``git`` invocation goes through :func:`run_git` which pins the hygiene flags of SPEC 10.2 so a
  hostile repository (hooks, fsmonitor, ``log.showSignature`` + ``gpg.program``, ext:: transports) cannot run
  code just because the daemon looked at it.

Results are cached per ``(repo, day)`` in the ``cache`` table so a repeat scan costs a directory walk and a
few SELECTs (the budget is well under 1 s on a 26-repo machine).
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import subprocess
import time
from dataclasses import dataclass, field
from typing import Iterable

from . import config, enrich, rules as rules_mod, timeutil

log = logging.getLogger("kiply.gitevidence")

# --------------------------------------------------------------------------- tunables (module level so tests can shrink them)

GIT_TIMEOUT_S = 8.0          # one git call
SCAN_DEADLINE_S = 25.0       # all repos of one scan_commits call
MAX_REPOS = 300              # a git.roots entry that is really "~" must not make the scan unbounded
MAX_SPAN_DAYS = 400          # same bound as the HTTP API's parse_range
REFLOG_MAX_BYTES = 8 * 1024 * 1024   # read only the tail of a larger reflog
TODAY_TTL_S = 120.0          # a scan of a day that is still running is re-done after this long
SUBJECT_MAX = 200

# git flags that neutralise repository-controlled code execution (SPEC 10.2). ``log.showSignature=false``
# is an addition: with it on, ``git log`` would run the repo-configured ``gpg.program``.
GIT_HYGIENE_ARGS = (
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "protocol.ext.allow=never",
    "-c", "log.showSignature=false",
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9.-]{1,255}")  # used with fullmatch: "$" would accept a trailing newline
_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "target", "build", "dist", "venv"})

# --------------------------------------------------------------------------- work-package references (SPEC 10.3)


def extract_hints(*texts: str | None, source: str, cfg: dict | None = None, explicit_only: bool = False,
                  max_len: int = 2000) -> list[dict]:
    """Work-package hints (``{"kind": "key"|"id", "value", "source"}``) found in ``texts``: ``enrich.extract_hints``,
    the one definition of the SPEC 10.3 patterns and of the project identifiers and exclusions they honour, as dicts.
    ``explicit_only`` (a pull request body) keeps just ``OP#...`` references and ``/work_packages/...`` links;
    ``max_len`` bounds the text scanned."""
    return [{"kind": h.kind, "value": h.value, "source": h.source}
            for h in enrich.extract_hints(*texts, source=source, cfg=cfg, explicit_only=explicit_only, max_len=max_len)]


# --------------------------------------------------------------------------- subprocess hygiene


# Variables that would point git at a different repository or make it run an external program. The environment
# belongs to the user (trusted); the point is only that a stray GIT_DIR from whatever started the daemon must not
# redirect the scan.
_SCRUBBED_ENV = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_EXTERNAL_DIFF", "GIT_EXEC_PATH", "GIT_ASKPASS",
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_PROXY_COMMAND", "GIT_CEILING_DIRECTORIES",
})


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_ENV}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C", "GIT_PAGER": "cat"})
    return env


def run_git(repo: str, *args: str, timeout: float | None = None, ok_codes: tuple[int, ...] = (0,)) -> str | None:
    """Run ``git -C <repo> <args>``; stdout on success, ``None`` on any failure (missing git, timeout, exit code not in
    ``ok_codes``). ``repo`` must be a realpath the caller already validated against ``git.roots`` (:func:`inside_roots`)."""
    cmd = ["git", *GIT_HYGIENE_ARGS, "-C", repo, *args]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                              timeout=timeout or GIT_TIMEOUT_S, env=_clean_env(), check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode not in ok_codes:
        return None
    return proc.stdout


# --------------------------------------------------------------------------- repository discovery


@dataclass(frozen=True)
class Repo:
    """A checkout under ``git.roots``. ``common`` identifies the shared object store: a linked worktree and its
    main repository have different ``path`` but the same ``common``, and are scanned once."""

    path: str          # realpath of the work tree
    gitdir: str        # realpath of the git dir that owns this checkout's HEAD reflog
    common: str        # realpath of the common git dir
    linked: bool       # ``.git`` is a file (linked worktree / submodule)

    @property
    def name(self) -> str:
        return os.path.basename(self.path)


@dataclass
class RepoGroup:
    scan_path: str                      # the path git is run in (always inside a root)
    name: str
    members: list[Repo] = field(default_factory=list)


def configured_roots(cfg: dict) -> list[str]:
    """``git.roots`` expanded and realpath-ed (this machine has ``/home/x@domain`` -> ``/home/x``)."""
    roots: list[str] = []
    for raw in config.get(cfg, "git.roots", []) or []:
        if not isinstance(raw, str) or not raw.strip():
            continue
        real = os.path.realpath(os.path.expanduser(raw.strip()))
        if os.path.isdir(real) and real not in roots:
            roots.append(real)
    return roots


def inside_roots(path: str, roots: Iterable[str]) -> bool:
    """True when ``realpath(path)`` equals or lies below one of the (already realpath-ed) roots."""
    real = os.path.realpath(path)
    for root in roots:
        if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def _read_regular(path: str, limit: int) -> bytes | None:
    """Bytes of a regular file (at most ``limit``, the TAIL when larger); None for anything else. A hostile repo can
    plant a FIFO or device where git expects a file: ``O_NONBLOCK`` plus an ``fstat`` check keep the daemon from
    blocking on it, and only regular files are ever read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > limit:
            os.lseek(fd, st.st_size - limit, os.SEEK_SET)
        chunks, left = [], limit
        while left > 0:
            chunk = os.read(fd, min(left, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_small(path: str, limit: int = 4096) -> str | None:
    raw = _read_regular(path, limit)
    return None if raw is None else raw.decode("utf-8", errors="replace").strip()


def _resolve_gitdir(work: str) -> tuple[str, str, bool] | None:
    """(gitdir, common, linked) of a work tree, or None when ``<work>/.git`` is not a usable git dir."""
    dot = os.path.join(work, ".git")
    linked = False
    try:
        if os.path.isdir(dot) and not os.path.islink(dot):
            gitdir = os.path.realpath(dot)
        elif os.path.isfile(dot):
            text = _read_small(dot) or ""
            m = re.match(r"^gitdir:\s*(.+)$", text.splitlines()[0] if text else "")
            if not m:
                return None
            target = m.group(1).strip()
            gitdir = os.path.realpath(target if os.path.isabs(target) else os.path.join(work, target))
            linked = True
        else:
            return None
    except OSError:
        return None
    if not os.path.isfile(os.path.join(gitdir, "HEAD")):
        return None
    common = gitdir
    cd = _read_small(os.path.join(gitdir, "commondir"))
    if cd and "\n" not in cd:
        cand = os.path.realpath(cd if os.path.isabs(cd) else os.path.join(gitdir, cd))
        if os.path.isfile(os.path.join(cand, "HEAD")):
            common = cand
    return gitdir, common, linked


def discover_repos(roots: Iterable[str], depth: int = 2) -> list[Repo]:
    """Checkouts (``.git`` directory *or* file) up to ``depth`` below each root, never descending into a repo,
    skipping hidden and heavy directories. Symlinks are not followed so a link cannot lead out of the root."""
    found: dict[str, Repo] = {}

    def walk(d: str, level: int) -> None:
        if len(found) >= MAX_REPOS:
            return
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        if any(e.name == ".git" for e in entries):
            real = os.path.realpath(d)
            resolved = _resolve_gitdir(real)
            if resolved:
                found.setdefault(real, Repo(real, *resolved))
                return
        if level < depth:
            for e in sorted(entries, key=lambda x: x.name):
                try:
                    if e.is_dir(follow_symlinks=False) and not e.name.startswith(".") and e.name not in _SKIP_DIRS:
                        walk(e.path, level + 1)
                except OSError:
                    continue

    for root in roots:
        walk(root, 0)
    return sorted(found.values(), key=lambda r: r.path)


def group_repos(repos: Iterable[Repo]) -> list[RepoGroup]:
    """One group per object store; the main checkout (if under the roots) represents it."""
    groups: dict[str, list[Repo]] = {}
    for r in repos:
        groups.setdefault(r.common, []).append(r)
    out = []
    for members in groups.values():
        members.sort(key=lambda r: (r.linked, r.path))
        out.append(RepoGroup(members[0].path, members[0].name, members))
    return sorted(out, key=lambda g: g.scan_path)


def reflog_files(group: RepoGroup) -> list[str]:
    """HEAD reflogs of a group: the main checkout's plus every ``worktrees/*/logs/HEAD`` of its git dir (linked
    worktrees keep their own HEAD log there), or just the member's own log when the main repo is outside the roots."""
    files: list[str] = []
    for m in group.members:
        files.append(os.path.join(m.gitdir, "logs", "HEAD"))
        if not m.linked:
            wt = os.path.join(m.gitdir, "worktrees")
            try:
                for w in sorted(os.scandir(wt), key=lambda e: e.name):
                    if w.is_dir(follow_symlinks=False):
                        files.append(os.path.join(w.path, "logs", "HEAD"))
            except OSError:
                pass
    return list(dict.fromkeys(files))


# --------------------------------------------------------------------------- reflog parsing

_REFLOG_RE = re.compile(r"^(?P<old>[0-9a-f]{40,64}) (?P<new>[0-9a-f]{40,64}) .*? <[^>]*> (?P<ts>\d{1,12}) [+-]\d{4}\t(?P<msg>.*)$")
_CHECKOUT_RE = re.compile(r"^checkout: moving from (?P<a>.+) to (?P<b>.+)$")


def _read_tail(path: str, limit: int) -> str:
    raw = _read_regular(path, limit)
    if raw is None:
        return ""
    text = raw.decode("utf-8", errors="replace")
    try:
        big = os.stat(path).st_size > limit
    except OSError:
        big = False
    return text.split("\n", 1)[1] if big and "\n" in text else text  # drop the partial first line of a tail


def parse_reflog(path: str) -> list[dict]:
    """Events of one HEAD reflog, oldest first: ``{"ts", "new", "msg", "from", "to"}`` (``from``/``to`` only for checkouts)."""
    events = []
    for line in _read_tail(path, REFLOG_MAX_BYTES).splitlines():
        m = _REFLOG_RE.match(line)
        if not m:
            continue
        ev = {"ts": int(m["ts"]), "new": m["new"], "msg": m["msg"], "from": None, "to": None}
        c = _CHECKOUT_RE.match(m["msg"])
        if c:
            ev["from"], ev["to"] = c["a"], c["b"]
        events.append(ev)
    return events


def checkouts(events: Iterable[dict], since_ts: float = 0, until_ts: float = float("inf")) -> list[tuple[int, str, str]]:
    """``[(ts, from_branch, to_branch)]`` of the checkout events inside the window, ascending. A name may be a SHA
    when HEAD was detached."""
    return sorted((e["ts"], e["from"], e["to"]) for e in events
                  if e["to"] is not None and since_ts <= e["ts"] < until_ts)


def _is_detached(name: str | None) -> bool:
    """``checkout: moving from A to <x>`` where ``<x>`` is a commit (``git checkout --detach`` logs ``HEAD``)."""
    return bool(name) and (re.fullmatch(r"[0-9a-f]{7,64}", name) is not None or name.startswith("HEAD"))


def commit_branches(events: Iterable[dict]) -> dict[str, str]:
    """sha -> branch for the commits the reflog saw being made (``commit``, ``commit (amend)``, ...). The current
    branch is tracked through the checkout events (a rebase re-attaches HEAD with ``rebase (finish): returning to``);
    a detached HEAD yields no mapping."""
    ordered = sorted(events, key=lambda ev: ev["ts"])
    initial = next((e["from"] for e in ordered if e["to"] is not None), None)
    current = None if _is_detached(initial) else initial
    out: dict[str, str] = {}
    for e in ordered:
        msg = e["msg"]
        if e["to"] is not None:
            current = None if _is_detached(e["to"]) else e["to"]
        elif msg.startswith("rebase (finish): returning to refs/heads/"):
            current = msg[len("rebase (finish): returning to refs/heads/"):] or None
        elif msg.startswith(("commit", "cherry-pick")) and current:
            out[e["new"]] = current
    return out


def commit_branches_by_reflog(logs: Iterable[list[dict]]) -> dict[str, str]:
    """:func:`commit_branches` over several HEAD reflogs (a repository and its linked worktrees). Each reflog is mapped
    on its own, because every worktree has its own HEAD and therefore its own current branch: merged into one timeline,
    a commit made in one worktree would get the branch another worktree had just checked out. A commit named by more
    than one reflog keeps the first mapping."""
    out: dict[str, str] = {}
    for events in logs:
        for sha, branch in commit_branches(events).items():
            out.setdefault(sha, branch)
    return out


# --------------------------------------------------------------------------- commits


def valid_email(value: str) -> bool:
    return isinstance(value, str) and _EMAIL_RE.fullmatch(value) is not None


def author_emails(cfg: dict, repo_path: str) -> list[str] | None:
    """E-mails identifying the user: ``git.author_emails`` plus ``git config user.email`` of the repo (falls back to
    the global value). Matching by name is useless here (the git user.name is not the person's real name).
    ``None`` when git itself could not be run (as opposed to "no e-mail configured")."""
    found: list[str] = []
    for e in config.get(cfg, "git.author_emails", []) or []:
        if valid_email(e):
            found.append(e.strip())
    own = run_git(repo_path, "config", "--get", "user.email", ok_codes=(0, 1))  # exit 1 = key not set
    if own is None:
        return None
    if valid_email(own.strip()):
        found.append(own.strip())
    seen: set[str] = set()
    return [e for e in found if not (e.lower() in seen or seen.add(e.lower()))]


def my_commits(repo_path: str, since_ts: float, until_ts: float, emails: Iterable[str]) -> list[dict] | None:
    """Commits by ``emails`` with commit time in ``[since_ts, until_ts)`` across every local and remote-tracking branch
    (``None`` when git itself failed).

    ``--fixed-strings`` plus ``<email>`` makes ``--author`` an exact address match (``+`` and ``.`` are not regex
    syntax), and the author address is verified again here, so a loose pattern can never smuggle another author in."""
    wanted = {e.lower() for e in emails if valid_email(e)}
    if not wanted:
        return []
    args = ["log", "--all", "--source", "--no-merges", "--fixed-strings", "--regexp-ignore-case",
            f"--since=@{int(since_ts)}", f"--until=@{int(until_ts)}"]
    args += [f"--author=<{e}>" for e in sorted(wanted)]
    args += ["--format=%H%x1f%at%x1f%ct%x1f%ae%x1f%S%x1f%s"]
    out = run_git(repo_path, *args)
    if out is None:
        return None  # git failed (as opposed to "no commits")
    commits = []
    for line in out.splitlines():
        parts = line.split("\x1f", 5)
        if len(parts) != 6:
            continue
        sha, at, ct, ae, src, subject = parts
        if ae.strip().lower() not in wanted or not _SHA_RE.match(sha):
            continue
        try:
            author_ts, commit_ts = int(at), int(ct)
        except ValueError:
            continue
        commits.append({"sha": sha, "author_ts": author_ts, "commit_ts": commit_ts,
                        "ref": re.sub(r"^refs/(?:heads|remotes/[^/]+|tags)/", "", src) or None,
                        "subject": subject})
    return commits


def _clean_subject(text: str) -> str:
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return re.sub(r"\s+", " ", text).strip()[:SUBJECT_MAX]


# --------------------------------------------------------------------------- scan with per-(repo, day) cache

FAIL_TTL_S = 600.0  # a repository whose git call failed is not retried on every request


def _cache_key(repo: str, day: str) -> str:
    return f"git:scan:{repo}:{day}"


def _cache_fresh(value: str, fetched_at: float, day: str, now: float) -> bool:
    """A scan done after the day ended is final. A scan of the running day expires quickly; a past day that was
    only scanned while it was still running is not complete and must be scanned again. A failed scan is retried
    after :data:`FAIL_TTL_S`."""
    try:
        failed = bool(json.loads(value).get("failed"))
    except (ValueError, AttributeError):
        failed = False
    if failed:
        return now - fetched_at < FAIL_TTL_S
    if fetched_at >= timeutil.day_bounds(day)[1]:
        return True
    return day == timeutil.local_day(now) and now - fetched_at < TODAY_TTL_S


def _pending_days(conn, repo: str, days: list[str], now: float) -> list[str]:
    todo = []
    for day in days:
        row = conn.execute("SELECT value, fetched_at FROM cache WHERE key = ?", (_cache_key(repo, day),)).fetchone()
        if row is None or not _cache_fresh(row[0], row[1], day, now):
            todo.append(day)
    return todo


def _store(conn, rows: list[tuple], marks: list[tuple]) -> int:
    """Insert evidence rows (idempotent through UNIQUE(kind, ref)) and the cache marks in one transaction."""
    inserted = 0
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            cur = conn.execute(
                "INSERT OR IGNORE INTO evidence(day, ts, kind, ref, label, repo, wp_hints, data) VALUES (?,?,?,?,?,?,?,?)", row)
            inserted += max(cur.rowcount, 0)
        for key, value, fetched in marks:
            conn.execute("INSERT OR REPLACE INTO cache(key, value, fetched_at) VALUES (?,?,?)", (key, value, fetched))
        if own_tx:
            conn.execute("COMMIT")
    except Exception:
        if own_tx:
            conn.execute("ROLLBACK")
        raise
    return inserted


def _dumps(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True)


def _scan_group(conn, cfg: dict, group: RepoGroup, todo: list[str], now: float, hints_fn) -> int:
    """Scan one repository group for the days in ``todo``; returns the number of new evidence rows. A failed git call
    stores a short-lived "failed" mark instead of an empty result."""
    start = timeutil.day_bounds(min(todo))[0]
    end = timeutil.day_bounds(max(todo))[1]
    emails = author_emails(cfg, group.scan_path)
    commits_raw = None if emails is None else (my_commits(group.scan_path, start, end, emails) if emails else [])
    if commits_raw is None:
        _store(conn, [], [(_cache_key(group.scan_path, d), _dumps({"failed": True}), now) for d in todo])
        return 0

    logs = [parse_reflog(path) for path in reflog_files(group)]
    events = [e for log in logs for e in log]  # checkouts: each one is an event of its own, from any worktree
    sha_branch = commit_branches_by_reflog(logs)
    todo_set = set(todo)
    rows: list[tuple] = []

    for c in commits_raw:
        # Author time survives rebases and is when the work happened; fall back to commit time when the author
        # time lies outside the scanned window so the row always belongs to a day that is being cached.
        ts = c["author_ts"] if start <= c["author_ts"] < end else c["commit_ts"]
        day = timeutil.local_day(ts)
        if day not in todo_set:
            continue
        branch = sha_branch.get(c["sha"]) or c["ref"]
        subject = _clean_subject(c["subject"])
        hints = hints_fn(subject, "commit") + (hints_fn(branch, "branch") if branch else [])
        data = {"sha": c["sha"], "branch": branch, "repo_path": group.scan_path,
                "author_ts": c["author_ts"], "commit_ts": c["commit_ts"]}
        rows.append((day, float(ts), "commit", f"{group.scan_path}:{c['sha']}", f"{c['sha'][:7]} {subject}",
                     group.name, _dumps(hints), _dumps(data)))

    for ts, frm, to in checkouts(events, start, end):
        day = timeutil.local_day(ts)
        if day not in todo_set:
            continue
        hints = [] if _is_detached(to) else hints_fn(to, "branch")
        data = {"from": frm, "to": to, "branch": to, "repo_path": group.scan_path}
        rows.append((day, float(ts), "reflog", f"{group.scan_path}:checkout:{ts}:{to}", f"checkout {_clean_subject(to)}",
                     group.name, _dumps(hints), _dumps(data)))

    counts: dict[str, int] = {}
    for row in rows:
        counts[row[0]] = counts.get(row[0], 0) + 1
    marks = [(_cache_key(group.scan_path, d), _dumps({"n": counts.get(d, 0)}), now) for d in todo]
    return _store(conn, rows, marks)


def scan_commits(conn, cfg: dict, day_from: str, day_to: str, *, now: float | None = None) -> int:
    """Store the user's commits and branch checkouts of ``[day_from, day_to]`` as ``evidence`` (kinds ``commit`` and
    ``reflog``). Returns the number of new rows. Never raises: no git, an unreadable repo or a timeout just means
    less evidence. Cached per ``(repo, day)``."""
    try:
        if not config.get(cfg, "git.enabled", True):
            return 0
        now = time.time() if now is None else now
        today = timeutil.local_day(now)
        earliest = timeutil.add_days(today, -MAX_SPAN_DAYS)
        days = list(timeutil.iter_days(max(day_from, earliest), min(day_to, today)))
        roots = configured_roots(cfg)
        if not days or not roots:
            return 0
        depth = int(config.get(cfg, "git.max_depth", 2) or 2)
        deadline = time.monotonic() + SCAN_DEADLINE_S
        hints_fn = _hints_fn(cfg)
        total = 0
        for group in group_repos(discover_repos(roots, depth)):
            if time.monotonic() > deadline:
                break
            if not inside_roots(group.scan_path, roots):  # re-checked right before git runs
                continue
            todo = _pending_days(conn, group.scan_path, days, now)
            if not todo:
                continue
            try:
                total += _scan_group(conn, cfg, group, todo, now, hints_fn)
            except Exception as exc:  # noqa: BLE001 - one broken repo must not abort the scan
                log.warning("git scan failed for one repository: %s", type(exc).__name__)
        return total
    except Exception as exc:  # noqa: BLE001 - never raise into the server
        log.warning("git evidence scan failed: %s", type(exc).__name__)
        return 0


def _hints_fn(cfg: dict):
    def fn(text: str | None, source: str) -> list[dict]:
        return extract_hints(text, source=source, cfg=cfg)
    return fn


# --------------------------------------------------------------------------- rules that end with their branch ("Link this branch")

#: Where "the default branch" may live: the local main/master/dev/develop, and origin's HEAD (and the same names on origin),
#: so that a pull request merged on the server counts as soon as it is fetched. Read with ONE ``for-each-ref``.
DEFAULT_REFS = (tuple(f"refs/heads/{b}" for b in rules_mod.DEFAULT_BRANCHES) + ("refs/remotes/origin/HEAD",)
                + tuple(f"refs/remotes/origin/{b}" for b in rules_mod.DEFAULT_BRANCHES))


def repo_watchable(cfg: dict, repo_path: str) -> bool:
    """Can the scanner look at this repository? Only a git checkout inside ``git.roots`` is ever read (SPEC 10.2)."""
    if not isinstance(repo_path, str) or not repo_path.startswith("/"):
        return False
    roots = configured_roots(cfg)
    real = os.path.realpath(repo_path)
    return bool(roots) and inside_roots(real, roots) and _resolve_gitdir(real) is not None


def branch_state(repo_path: str, branch: str) -> dict | None:
    """``{"tip": sha | None, "merged": bool}`` of ``refs/heads/<branch>``: ``tip`` None when the branch is gone, ``merged``
    when its tip is reachable from a default ref (:data:`DEFAULT_REFS`). None when git could not answer. Reads refs only:
    nothing is written to the repository or its configuration. The caller checked :func:`repo_watchable`."""
    if not rules_mod.valid_branch_name(branch):
        return None
    own = f"refs/heads/{branch}"
    out = run_git(repo_path, "for-each-ref", "--format=%(objectname) %(refname)", own, *DEFAULT_REFS)
    if out is None:
        return None
    refs: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition(" ")
        if _SHA_RE.match(sha):
            refs[name] = sha
    tip = refs.get(own)
    if tip is None:
        return {"tip": None, "merged": False}
    for sha in dict.fromkeys(sha for name, sha in refs.items() if name in DEFAULT_REFS and name != own):
        if sha == tip:
            return {"tip": tip, "merged": True}
        base = run_git(repo_path, "merge-base", tip, sha, ok_codes=(0, 1))  # exit 1: no common ancestor
        if base is None:
            return None
        if base.strip() == tip:
            return {"tip": tip, "merged": True}
    return {"tip": tip, "merged": False}


def branch_baseline(cfg: dict, repo_path: str, branch: str) -> dict | None:
    """The state of a branch when a rule is linked to it (None when it cannot be read now: the scanner records it later)."""
    try:
        if not config.get(cfg, "git.enabled", True) or not repo_watchable(cfg, repo_path):
            return None
        return branch_state(os.path.realpath(repo_path), branch)
    except Exception as exc:  # noqa: BLE001 - a baseline is an optimisation
        log.warning("branch baseline failed: %s", type(exc).__name__)
        return None


def check_branch_rules(conn, cfg: dict, *, now: float | None = None) -> int:
    """End the rules whose branch was merged into the default branch or deleted (``rules.end_branch_rule``: the rule stops
    applying after the day this is noticed; the days before keep their assignment). Returns how many ended. Never raises.

    A branch created a moment ago points at a commit of the default branch, so "reachable from the default branch" alone is
    not a merge: the tip and that fact are remembered the first time the branch is seen (``set_branch_baseline``), and a
    branch whose tip is where it was and was already reachable then is left alone. A repository outside ``git.roots``, or
    one that cannot be read, is never treated as "deleted"."""
    try:
        if not config.get(cfg, "git.enabled", True):
            return 0
        now = time.time() if now is None else now
        ended = 0
        for rule in rules_mod.branch_rules(conn, timeutil.local_day(now)):
            ub = rule["until_branch"]
            if not repo_watchable(cfg, ub["repo_path"]):
                continue
            state = branch_state(os.path.realpath(ub["repo_path"]), ub["branch"])
            if state is None:
                continue
            if state["tip"] is None:
                ended += rules_mod.end_branch_rule(conn, rule["id"], reason="deleted", ts=now, now=now)
            elif ub.get("base_tip") is None:
                rules_mod.set_branch_baseline(conn, rule["id"], state["tip"], state["merged"])
            elif state["merged"] and not (state["tip"] == ub["base_tip"] and ub.get("base_merged")):
                ended += rules_mod.end_branch_rule(conn, rule["id"], reason="merged", ts=now, now=now)
        return ended
    except Exception as exc:  # noqa: BLE001 - never raise into the worker
        log.warning("branch rule check failed: %s", type(exc).__name__)
        return 0


def evidence_in_range(conn, ts_from: float, ts_to: float, *, only_hinted: bool = True) -> list[dict]:
    """Evidence rows with ``ts_from <= ts < ts_to`` as dicts (``wp_hints``/``data`` parsed), for suggestions."""
    sql = "SELECT id, ts, kind, ref, label, repo, wp_hints, data FROM evidence WHERE ts >= ? AND ts < ?"
    if only_hinted:
        sql += " AND wp_hints != '[]'"
    out = []
    for row in conn.execute(sql + " ORDER BY ts", (ts_from, ts_to)):
        try:
            hints = json.loads(row["wp_hints"] or "[]")
            data = json.loads(row["data"] or "{}")
        except ValueError:
            continue
        out.append({"id": row["id"], "ts": row["ts"], "kind": row["kind"], "ref": row["ref"], "label": row["label"],
                    "repo": row["repo"], "wp_hints": hints if isinstance(hints, list) else [],
                    "data": data if isinstance(data, dict) else {}})
    return out
