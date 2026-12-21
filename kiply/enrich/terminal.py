"""Terminal windows: working directory from the title, optional /proc enrichment, inference from recent context.

Privacy: only the working directory and the NAME of the foreground program are ever derived. The ``command`` facet is
the basename of argv[0] (the kernel ``comm`` name), never arguments (they can hold tokens). A title that is not a
shell-prompt title (``user@host:path``) may be anything a program wrote into it, including its command line, so it is
not stored unless ``tracking.store_all_terminal_titles`` is set (deviation noted in the delivery). A title that only
STARTS like a prompt (a shell hook that appends the running command after the path) is not a prompt title either:
see :func:`prompt_is_clean`.

Ptyxis facts: shells are children of ``ptyxis-agent``, not of the window process; tabs
are session leaders with a ``/dev/pts/N`` stdin; the active tab is the one with the newest tty ``atime`` (8 s
granularity). The /proc reader sits behind a per-(pid, title) cache with a hard deadline and can be replaced
(:func:`set_proc_reader`) so tests never depend on the real process table.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable

from . import _common as C

TITLE_RE = re.compile(r"^(?P<user>[\w.\-]+)@(?P<host>[\w.\-]+):\s*(?P<path>[~/].*?)\s*$")
INFER_WINDOW_S = 600.0  # SPEC 3: "(inferred)" only for a VS Code/terminal context within 10 minutes
UNKNOWN_CWD = "(unknown)"

# Host names of this machine that are not its own name: a Toolbx container calls itself "toolbx" (older releases:
# "toolbox") and shares the home, so a prompt in it is a local prompt.
TOOLBOX_HOSTS = frozenset({"toolbx", "toolbox"})
# Distrobox gives a container its own name as host name. Distrobox and Toolbx containers are Podman containers, whose
# names containers/storage keeps in a small JSON list under the user's data directory: checking it costs a stat now and
# then and, when it changed, one read of at most 1 MiB; no subprocess.
_CONTAINER_LISTS = ("overlay-containers", "vfs-containers")
_CONTAINER_LIST_MAX = 1 << 20
_CONTAINER_RECHECK_S = 30.0

_local_names_cache: set[str] | None = None
_containers: dict[str, Any] = {}


def _local_names() -> set[str]:
    global _local_names_cache
    if _local_names_cache is None:
        names = {"localhost", *TOOLBOX_HOSTS}
        try:
            node = os.uname().nodename.lower()
            names.update({node, node.split(".")[0]})
        except OSError:  # pragma: no cover
            pass
        _local_names_cache = names
    return _local_names_cache


def _container_lists() -> list[str]:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return [os.path.join(base, "containers", "storage", d, "containers.json") for d in _CONTAINER_LISTS]


def _read_container_names(path: str) -> set[str]:
    try:
        with open(path, "rb") as fh:
            raw = fh.read(_CONTAINER_LIST_MAX + 1)
        items = json.loads(raw) if len(raw) <= _CONTAINER_LIST_MAX else []
    except (OSError, ValueError):
        return set()
    names: set[str] = set()
    for item in items[:1000] if isinstance(items, list) else ():
        listed = item.get("names") if isinstance(item, dict) else None
        for name in listed[:20] if isinstance(listed, list) else ():
            if isinstance(name, str) and 0 < len(name) <= 253:
                names.add(name.lower())
    return names


def container_names() -> frozenset[str]:
    """The names of the user's Podman containers (lower case); the lists are checked at most every 30 s and read again
    only when one changed."""
    now = C.mono()
    if _containers and now - _containers["at"] < _CONTAINER_RECHECK_S:
        return _containers["names"]
    paths = _container_lists()
    stamp = []
    for path in paths:
        try:
            st = os.stat(path)
            stamp.append((st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            stamp.append(None)
    if _containers.get("stamp") != stamp:
        found: set[str] = set()
        for path, mark in zip(paths, stamp):
            if mark is not None:
                found |= _read_container_names(path)
        _containers["names"] = frozenset(found)
        _containers["stamp"] = stamp
    _containers["at"] = now
    return _containers["names"]


def _home_of(user: str, me: str | None) -> str | None:
    try:
        import pwd

        if me is None:
            me = pwd.getpwuid(os.getuid()).pw_name
        if user == me:
            return os.path.expanduser("~")
        return pwd.getpwnam(user).pw_dir
    except (KeyError, ImportError, OSError):
        return None


def parse_terminal_title(title: Any, home: str | None = None, local_hosts=(), me: str | None = None) -> dict[str, Any] | None:
    """``user@host:~/projects/atlas`` -> ``{user, host, path, remote}`` (``path`` absolute, None for a remote host or an
    unknown home); None when the title is not a prompt title. ``~`` is expanded with the home of the *title's* user.

    The host is local (ignoring case, by its full name or its first label) when it is ``localhost``, this machine's name,
    a Toolbx container (:data:`TOOLBOX_HOSTS`), one of the user's Podman containers (:func:`container_names`, for
    Distrobox) or one of ``local_hosts`` (the ``tracking.local_hostnames`` setting)."""
    t = C.safe_text(title, 600)
    m = TITLE_RE.match(t) if t else None
    if not m:
        return None
    host = m["host"]
    extra = {h.strip().lower() for h in local_hosts if isinstance(h, str)}
    names = {host.lower(), host.split(".")[0].lower()}
    remote = not (names & _local_names() or names & extra or names & container_names())
    path: str | None = m["path"]
    if remote:
        path = None
    elif path == "~" or path.startswith("~/"):
        base = home if home is not None else _home_of(m["user"], me)
        path = (base + path[1:]) if base else None
    if path is not None and (not os.path.isabs(path) or "\x00" in path):
        path = None
    return {"user": m["user"], "host": host, "path": path, "remote": remote, "typed": m["path"]}


# Neovim / Vim with 'title' on and no 'titlestring': "<file> [+=-] (<dir>) - Nvim" (Neovim 0.12 options.txt; "- NVIM" in
# older releases, "- VIM" in Vim; the name may be the server name). The directory has "~" for the home; a "<" before it
# means it was cut, so it is not used.
VIM_TITLE_RE = re.compile(r"^(?P<file>[^()]+?)(?:\s+[-+=]{1,2})?\s+\((?P<path>[~/][^()]*)\)\s+-\s+(?:N?VIM|Nvim|GVIM)\b", re.IGNORECASE)


def parse_vim_title(title: Any) -> dict[str, Any] | None:
    """``{file, path}`` of a Neovim / Vim title whose directory exists here (absolute, ``~`` expanded), else None. A second
    parser next to the prompt one: the classifier uses it only when neither the prompt nor /proc gave a directory."""
    t = C.safe_text(title, 600)
    m = VIM_TITLE_RE.match(t) if t else None
    if not m:
        return None
    path = os.path.expanduser(m["path"]) if m["path"].startswith("~") else m["path"]
    if not os.path.isabs(path) or not _is_dir(path):
        return None
    file = C.clean(m["file"], C.MAX_VALUE)
    return {"file": file or None, "path": path}


# A path as a shell prompt prints it: no spaces and none of the characters that start a command tail (``$ ; | & # > <``
# quotes, ``=``, parentheses, ...). ``@`` is allowed (``/home/rlee@corp.example``), ``~`` only as the first character.
_PLAIN_PATH = re.compile(r"^[~/][\w.@+,\-/]*$")


def prompt_is_clean(parsed: dict[str, Any] | None) -> bool:
    """True when everything after ``user@host:`` in a prompt title is a working directory and nothing else.

    :data:`TITLE_RE` accepts any text after the first ``~`` or ``/``, so a title written by a shell hook that appends the
    running command (``me@host:~/proj$ export TOKEN=...``) parses as a prompt whose "path" is the whole tail. Such a title
    must neither become the cwd nor be stored. A path counts as clean when it has the plain shape above, or (a local host
    only, e.g. a folder with spaces) when it is an existing directory; text that is no directory fails closed."""
    if not parsed:
        return False
    typed = parsed.get("typed")
    if not isinstance(typed, str) or not typed or len(typed) > C.MAX_VALUE:
        return False
    if _PLAIN_PATH.match(typed):
        return True
    path = parsed.get("path")
    return isinstance(path, str) and not parsed.get("remote") and _is_dir(path)


def _is_dir(path: str) -> bool:
    try:
        return os.path.isdir(path)
    except (OSError, ValueError):
        return False


def command_basename(value: Any) -> str | None:
    """argv[0] basename only: arguments never pass through (``-bash`` login shells lose their dash)."""
    text = C.clean(value, 200)
    if not text:
        return None
    first = text.split(" ")[0].lstrip("-")
    name = os.path.basename(first.rstrip("/"))
    return C.cap(name, 64) or None


# --------------------------------------------------------------------------- /proc enrichment (optional)

_DEADLINE_S = 0.08
_proc_cache = C.TTLCache(ttl=8.0, maxsize=64)  # tty atime has 8 s granularity: a shorter TTL buys nothing


def _proc_table(deadline: float) -> dict[int, tuple]:
    """One pass over /proc for the current user's processes: {pid: (ppid, tty_nr, tpgid, comm, sid)}."""
    me = os.getuid()
    table: dict[int, tuple] = {}
    for entry in os.scandir("/proc"):
        if C.mono() > deadline:
            break
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != me:
                continue
            with open(f"/proc/{entry.name}/stat", "rb") as fh:
                stat_line = fh.read(4096).decode("utf-8", "replace")
            rp = stat_line.rindex(")")
            comm = stat_line[stat_line.index("(") + 1: rp]
            f = stat_line[rp + 2:].split()
            table[int(entry.name)] = (int(f[1]), int(f[4]), int(f[5]), comm, int(f[3]))
        except (OSError, ValueError, IndexError):
            continue
    return table


def terminal_tabs(window_pid: int, table: dict[int, tuple] | None = None, deadline: float | None = None) -> list[dict[str, Any]]:
    """Shells (session leaders with a pty) among the descendants of ``window_pid``."""
    deadline = deadline if deadline is not None else C.mono() + _DEADLINE_S
    table = table if table is not None else _proc_table(deadline)
    kids: dict[int, list[int]] = {}
    for pid, (ppid, *_rest) in table.items():
        kids.setdefault(ppid, []).append(pid)
    out: list[dict[str, Any]] = []
    stack, seen = list(kids.get(window_pid, [])), set()
    while stack and C.mono() <= deadline:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(kids.get(pid, []))
        _ppid, tty_nr, tpgid, comm, sid = table[pid]
        if tty_nr and tpgid > 0 and sid == pid:
            try:
                tty = os.readlink(f"/proc/{pid}/fd/0")
                st = os.stat(tty)
            except OSError:
                continue
            if not tty.startswith("/dev/pts/"):
                continue
            fg = table.get(tpgid)
            out.append({"shell_pid": pid, "tty": tty, "last_input": st.st_atime, "last_output": st.st_mtime,
                        "fg_pid": tpgid if fg else pid, "fg_comm": fg[3] if fg else comm})
    return out


def _cwd(pid: int) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def proc_context(window_pid: int, title_path: str | None = None) -> dict[str, Any] | None:
    """Best guess of what the focused terminal tab is doing: ``{cwd, command, how}`` or None."""
    tabs = terminal_tabs(window_pid)
    if not tabs:
        return None
    if title_path:
        for tab in tabs:
            if title_path in (_cwd(tab["shell_pid"]), _cwd(tab["fg_pid"])):
                return {"cwd": title_path, "command": command_basename(tab["fg_comm"]), "how": "title+proc"}
        return None
    tab = max(tabs, key=lambda t: t["last_input"])
    cwd = _cwd(tab["fg_pid"]) or _cwd(tab["shell_pid"])
    if not cwd:
        return None
    return {"cwd": cwd, "command": command_basename(tab["fg_comm"]), "how": "tty-atime"}


ProcReader = Callable[[int, "str | None"], "dict[str, Any] | None"]
_proc_reader: ProcReader = proc_context


def set_proc_reader(fn: ProcReader | None) -> None:
    """Replace the /proc reader (tests). ``None`` restores the real one."""
    global _proc_reader
    _proc_reader = fn or proc_context
    _proc_cache.clear()


def proc_enrich(pid: Any, title_path: str | None) -> dict[str, Any] | None:
    """Cached, never raising wrapper around the reader. A failure is cached too (negative cache)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return None
    key = (pid, title_path)
    hit = _proc_cache.get(key, C.MISSING)
    if hit is not C.MISSING:
        return hit
    try:
        result = _proc_reader(pid, title_path)
    except Exception:  # a process vanishing mid-scan, EACCES, anything: degrade silently
        result = None
    if isinstance(result, dict):
        cwd = result.get("cwd")
        result = {
            "cwd": C.safe_path(cwd),
            "command": command_basename(result.get("command")),
            "how": C.clean(result.get("how"), 20) or None,
        }
        if not result["cwd"] and not result["command"]:
            result = None
    else:
        result = None
    _proc_cache.set(key, result)
    return result


# --------------------------------------------------------------------------- inference from recent context


def infer_cwd(recent: Any, now: float | None = None) -> dict[str, Any] | None:
    """Pick a working directory from a recent VS Code/terminal context passed by the sessionizer in the window key
    ``_recent_repo``: ``{"cwd"?: str, "repo_path"?: str, "branch"?: str, "age_s"?: float | "ts"?: unix seconds}``.
    Returns ``{"cwd","repo_path","branch"}`` or None when the context is missing, stale (> 10 min) or has no usable
    path. A context without an age is ignored (fail closed)."""
    if not isinstance(recent, dict):
        return None
    age = recent.get("age_s")
    if isinstance(age, bool) or not isinstance(age, (int, float)):
        ts = recent.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return None
        age = (now if now is not None else C.wall()) - ts
    if not (-5.0 <= age <= INFER_WINDOW_S):  # a little negative skew is fine, the future is not
        return None
    path = C.safe_path(recent.get("cwd")) or C.safe_path(recent.get("repo_path"))
    if path is None:
        return None
    repo = C.safe_path(recent.get("repo_path"))
    branch = C.clean(recent.get("branch"), C.MAX_VALUE) or None
    return {"cwd": C.realpath(path), "repo_path": C.realpath(repo) if repo else None, "branch": branch}


def reset_caches() -> None:
    _proc_cache.clear()
    _containers.clear()
