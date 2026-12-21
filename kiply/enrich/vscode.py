"""VS Code: title parsing, project -> folder mapping, sticky folder per window, and the opt-in "Set up VS Code".

Facts verified against VS Code 1.144.1:

* default title: ``${dirty}${activeEditorShort}${separator}${rootName}${separator}${profileName}${separator}${appName}``;
* an untitled multi-root workspace (a common setup) does not name the repo in the default title; the
  recommended template adds ``${folderName}`` (``... - proj-beta - multi (Workspace) - Visual Studio Code``);
  ``Untitled (Workspace)`` (and the Welcome tab / ``Untitled-<n>`` when no folder is open) are VS Code's own
  placeholders, never a project: the context is ``vscode|project=(none)`` unless a folder name is known;
* ``folderName`` is empty in a multi-root window without an active editor, hence a bounded TTL "last known
  folder" per window id;
* root name -> absolute folder comes from ``User/workspaceStorage/*/workspace.json`` and ``globalStorage/storage.json``
  (percent-encoded URIs, ``/home/rlee@corp.example`` is a symlink to ``/home/rlee``: always ``realpath``).

``vscode_setup_preview`` / ``apply_vscode_setup`` insert ONLY the missing ``window.title`` key as text into the
user's JSONC ``settings.json`` (comments and formatting untouched, timestamped backup, never overwriting an
existing ``window.title``); the result is re-parsed and compared before anything is written.
"""

from __future__ import annotations

import difflib
import functools
import json
import os
import re
import stat
import time
from typing import Any
from urllib.parse import unquote, urlparse

from . import _common as C
from . import _jsonc, gitinfo

RECOMMENDED_TITLE = (
    "${dirty}${activeEditorShort}${separator}${folderName}${separator}${rootName}"
    "${separator}${profileName}${separator}${appName}"
)

_APP_NAMES = r"Visual Studio Code(?: - (?:Insiders|Exploration))?|Code - OSS|VSCodium|Cursor|Windsurf"
_DEFAULT_SEP = r"\s[-—]\s"
_APP_SUFFIX = re.compile(rf"{_DEFAULT_SEP}(?:{_APP_NAMES})$")
_APP_ONLY = re.compile(rf"^(?:{_APP_NAMES})$")
_HOST_PREFIX = re.compile(r"^\[Extension Development Host\]\s+")
_ADMIN_SUFFIX = re.compile(r"\s+\[Administrator\]$")
_ROOT_RE = re.compile(r"^(?P<name>.*?)(?: \((?P<ws>Workspace)\))?(?: \[(?P<remote>[^\]]+)\])?$")
_EXTENSIONLESS = frozenset({
    "makefile", "dockerfile", "readme", "license", "licence", "jenkinsfile", "cmakelists", "procfile", "vagrantfile",
    "gemfile", "rakefile", "changelog", "authors", "contributing", "notice", "todo", "justfile", "brewfile",
})
NONE_PROJECT = "(none)"
# VS Code's own default names are not projects. ``Untitled`` is the root name of an unsaved multi-root workspace
# (``Untitled (Workspace)``, optionally with a remote suffix); ``Welcome`` and ``Untitled-<n>`` are the active editor
# (the Welcome tab, an unsaved file) and show up alone when no folder is open. Exact spelling on purpose: a real
# folder called ``untitled`` or ``welcome-app`` stays a project.
_PLACEHOLDER_ROOT = "Untitled"
_PLACEHOLDER_EDITOR = re.compile(r"^(?:Welcome|Untitled-\d+)$")

# --------------------------------------------------------------------------- title parsing


@functools.lru_cache(maxsize=16)
def _app_suffix(sep: str) -> re.Pattern:
    """The separator and app name that end a title. VS Code puts ``window.titleSeparator`` before ``${appName}`` too
    (``main.c | atlas | Visual Studio Code``), so a custom one must end the title as well as the default `` - ``."""
    if sep in (" - ", " — "):
        return _APP_SUFFIX
    return re.compile(rf"(?:{re.escape(sep)}|{_DEFAULT_SEP})(?:{_APP_NAMES})$")


def parse_vscode_title(title: Any, known_roots=(), known_profiles=(), sep: str = " - ", folder_template: bool = False):
    """Parse a VS Code window title (default AND recommended template). ``known_roots`` / ``known_profiles``
    disambiguate the optional segments (a file name may itself contain `` - ``). Returns
    ``dict(dirty, file, folder, root, workspace, remote, profile, extension_host)`` or ``None`` when the text is
    not a VS Code title."""
    t = C.clean(title, C.MAX_TITLE)
    if not t:
        return None
    if not isinstance(sep, str) or not sep:
        sep = " - "
    t = _ADMIN_SUFFIX.sub("", t, count=1)  # " [Administrator]" comes after the app name
    m = _app_suffix(sep).search(t)
    if m:
        body = t[: m.start()]
    elif _APP_ONLY.match(t):
        body = ""
    else:
        return None
    ext_host = bool(_HOST_PREFIX.match(body))
    body = _ADMIN_SUFFIX.sub("", _HOST_PREFIX.sub("", body, count=1), count=1)
    dirty = body.startswith("● ")
    if dirty:
        body = body[2:]
    segs = body.split(sep) if body else []
    roots = {r.lower() for r in known_roots}
    profiles = {p.lower() for p in known_profiles}

    profile = None
    if len(segs) > 1 and segs[-1].lower() in profiles:
        profile = segs.pop()

    root_idx = None
    for i in range(len(segs) - 1, -1, -1):  # rightmost marked / known root wins
        rm = _ROOT_RE.match(segs[i])
        if rm and (rm["ws"] or rm["remote"] or segs[i].lower() in roots or rm["name"].lower() in roots):
            root_idx = i
            break
    if root_idx is None:
        if len(segs) >= 2:
            root_idx = len(segs) - 1
        elif len(segs) == 1:
            only = segs[0]
            if "." not in only and only.lower() not in _EXTENSIONLESS and not _PLACEHOLDER_EDITOR.match(only):
                root_idx = 0  # 'proj' (folder, no editor) vs 'main.c' (editor, no folder)
    root = segs[root_idx] if root_idx is not None else None
    before = segs[:root_idx] if root_idx is not None else list(segs)

    folder = None
    if root is not None and before:
        name = _ROOT_RE.match(root)["name"]
        cand = before[-1]
        if cand == name or cand.lower() in roots or (folder_template and len(before) >= 2):
            folder = before.pop()
    rm = _ROOT_RE.match(root) if root else None
    return {
        "dirty": dirty,
        "file": sep.join(before) or None,
        "folder": folder,
        "root": (rm["name"] or None) if rm else None,
        "workspace": bool(rm and rm["ws"]),
        "remote": rm["remote"] if rm else None,
        "profile": profile,
        "extension_host": ext_host,
    }


# --------------------------------------------------------------------------- locations


def config_root() -> str:
    """The VS Code user-data directory that holds ``User/`` (``KIPLY_VSCODE_DIR`` overrides it for tests)."""
    env = os.environ.get("KIPLY_VSCODE_DIR")
    if env:
        return os.path.expanduser(env)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    for name in ("Code", "Code - Insiders", "VSCodium", "Code - OSS"):
        candidate = os.path.join(base, name)
        if os.path.isdir(os.path.join(candidate, "User")):
            return candidate
    return os.path.join(base, "Code")


#: User-data directories whose ``workspaceStorage`` names the folders opened: VS Code and the editors built on it (Cursor and
#: Windsurf keep the same layout under their own name).
USER_DATA_DIRS = ("Code", "Code - Insiders", "VSCodium", "Code - OSS", "Cursor", "Windsurf")


def _roots() -> list[str]:
    env = os.environ.get("KIPLY_VSCODE_DIR")
    if env:
        return [os.path.expanduser(env)]
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return [p for p in (os.path.join(base, n) for n in USER_DATA_DIRS) if os.path.isdir(os.path.join(p, "User"))]


def settings_path() -> str:
    return os.path.join(config_root(), "User", "settings.json")


# --------------------------------------------------------------------------- index root name -> folder

_READ_CAP = 4 * 1024 * 1024
_MAX_FOLDERS = 5000
_index_cache = C.TTLCache(ttl=60.0, maxsize=4)


def _read_json(path: str):
    try:
        with open(path, "rb") as fh:
            data = fh.read(_READ_CAP).decode("utf-8", "replace")
        return _jsonc.loads(data)
    except (OSError, ValueError):
        return None


def _uri_to_path(uri: Any) -> str | None:
    """``file:///a%40b/c`` -> realpath; remote URIs (``vscode-remote://``) cannot be mapped to a local folder."""
    if not isinstance(uri, str) or len(uri) > 4096:
        return None
    try:
        u = urlparse(uri)
    except ValueError:
        return None
    if u.scheme != "file":
        return None
    path = unquote(u.path)
    if not path.startswith("/") or "\x00" in path:
        return None
    return C.realpath(path)


def _workspace_file_folders(path: str) -> list[str]:
    """Folders of a ``.code-workspace`` / untitled ``workspace.json``: relative paths are relative to its directory."""
    data = _read_json(path)
    out: list[str] = []
    if not isinstance(data, dict):
        return out
    base = os.path.dirname(path)
    for entry in (data.get("folders") or [])[:200]:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("path"), str):
            out.append(C.realpath(os.path.join(base, entry["path"])))
        elif isinstance(entry.get("uri"), str):
            p = _uri_to_path(entry["uri"])
            if p:
                out.append(p)
    return out


def _build_index(roots: list[str]) -> dict[str, Any]:
    folders: dict[str, set[str]] = {}
    workspaces: dict[str, list[str]] = {}
    profiles: list[str] = []
    seen_ws: set[str] = set()

    def add_folder(p: str | None) -> None:
        if p and sum(len(v) for v in folders.values()) < _MAX_FOLDERS:
            folders.setdefault(os.path.basename(p).lower(), set()).add(p)

    def add_ws(uri: Any) -> None:
        p = _uri_to_path(uri)
        if not p or p in seen_ws:
            return
        seen_ws.add(p)
        base = os.path.basename(p)
        label = "untitled" if base == "workspace.json" else re.sub(r"\.code-workspace$", "", base)
        found = _workspace_file_folders(p)
        workspaces.setdefault(label.lower(), []).extend(found)
        for f in found:
            add_folder(f)

    for root in roots:
        ws_root = os.path.join(root, "User", "workspaceStorage")
        try:
            entries = list(os.scandir(ws_root))[:5000]
        except OSError:
            entries = []
        for d in entries:
            j = _read_json(os.path.join(d.path, "workspace.json"))
            if not isinstance(j, dict):
                continue
            if "folder" in j:
                add_folder(_uri_to_path(j["folder"]))
            if "workspace" in j:
                add_ws(j["workspace"])
        st = _read_json(os.path.join(root, "User", "globalStorage", "storage.json"))
        if isinstance(st, dict):
            assoc = (st.get("profileAssociations") or {}).get("workspaces") if isinstance(st.get("profileAssociations"), dict) else None
            for uri in list(assoc or {})[:5000]:
                if isinstance(uri, str) and uri.endswith((".json", ".code-workspace")):
                    add_ws(uri)
                else:
                    add_folder(_uri_to_path(uri))
            for prof in st.get("userDataProfiles") or []:
                if isinstance(prof, dict) and isinstance(prof.get("name"), str):
                    name = C.clean(prof["name"], 100)
                    if name and name not in profiles:
                        profiles.append(name)
    return {"folders": folders, "workspaces": workspaces, "profiles": profiles}


def vscode_index() -> dict[str, Any]:
    """``{'folders': {basename_lower: {abs_path}}, 'workspaces': {label_lower: [abs folders]}, 'profiles': [...]}``
    (cached 60 s: building it costs 4-7 ms)."""
    hit = _index_cache.get("index", C.MISSING)
    if hit is not C.MISSING:
        return hit
    idx = _build_index(_roots())
    _index_cache.set("index", idx)
    return idx


def resolve_vscode_folder(project: str) -> str | None:
    """Absolute folder of a VS Code root/folder name, or None when unknown or AMBIGUOUS (two folders with the same
    base name: guessing would attribute time to the wrong repository)."""
    if not isinstance(project, str) or not project or project == NONE_PROJECT:
        return None
    paths = vscode_index()["folders"].get(project.lower())
    if not paths:
        return None
    existing = sorted(p for p in paths if os.path.isdir(p))
    return existing[0] if len(existing) == 1 else None


# --------------------------------------------------------------------------- settings.json facts

_settings_cache = C.TTLCache(ttl=10.0, maxsize=4)


def settings_info(path: str | None = None) -> dict[str, Any]:
    """``{'exists','parsed','has_window_title','window_title','separator'}`` from the user's settings.json."""
    path = path or settings_path()
    hit = _settings_cache.get(path, C.MISSING)
    if hit is not C.MISSING:
        return hit
    info: dict[str, Any] = {"exists": False, "parsed": True, "has_window_title": False, "window_title": None, "separator": None}
    try:
        with open(path, "rb") as fh:
            text = fh.read(_READ_CAP).decode("utf-8", "replace")
        info["exists"] = True
        data = _jsonc.loads(text) if text.strip() else {}
        if isinstance(data, dict):
            title = data.get("window.title")
            info["has_window_title"] = "window.title" in data
            info["window_title"] = title if isinstance(title, str) else None
            sep = data.get("window.titleSeparator")
            info["separator"] = sep if isinstance(sep, str) and 0 < len(sep) <= 10 else None
        else:
            info["parsed"] = False
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        info["parsed"] = False
    _settings_cache.set(path, info)
    return info


def _template_has_folder(info: dict[str, Any]) -> bool:
    title = info.get("window_title")
    return isinstance(title, str) and ("${folderName}" in title or "${folderPath}" in title)


# --------------------------------------------------------------------------- sticky folder per window id

_sticky = C.TTLCache(ttl=12 * 3600.0, maxsize=256)


def vscode_context(window_id: Any, title: Any) -> dict[str, Any]:
    """Everything the classifier needs from a VS Code window: ``project`` (never empty), ``file``, ``profile``,
    ``remote``, ``repo_path``, ``branch`` and the title with the dirty marker stripped."""
    info = settings_info()
    idx = vscode_index()
    known_roots = set(idx["folders"]) | set(idx["workspaces"])
    parsed = parse_vscode_title(
        title, known_roots, idx["profiles"], info.get("separator") or " - ", _template_has_folder(info)
    )
    clean_title = C.clean(title, C.MAX_TITLE)
    if clean_title.startswith("● "):
        clean_title = clean_title[2:].strip()
    out: dict[str, Any] = {"project": NONE_PROJECT, "file": None, "profile": None, "remote": None,
                           "repo_path": None, "branch": None, "title": clean_title or None, "parsed": parsed is not None}
    if parsed is None:
        return out
    out["file"] = C.cap(parsed["file"], C.MAX_VALUE) if parsed["file"] else None
    out["profile"] = C.cap(parsed["profile"], 100) if parsed["profile"] else None
    out["remote"] = C.cap(parsed["remote"], 100) if parsed["remote"] else None
    wid = None if window_id is None else str(window_id)[:64]
    root = parsed["root"]
    named_root = None if root == _PLACEHOLDER_ROOT else root  # an unsaved workspace names no project
    project, from_folder = None, False
    if parsed["folder"]:
        project, from_folder = parsed["folder"], True
        if wid and parsed["workspace"]:
            _sticky.set(wid, (root, project))
    elif parsed["workspace"]:
        last = _sticky.get(wid) if wid else None
        if last and last[0] == root:
            project, from_folder = last[1], True
        else:
            project = named_root
    else:
        project, from_folder = named_root, bool(named_root)
    out["project"] = C.cap(project, C.MAX_VALUE) if project else NONE_PROJECT
    if from_folder and project and not parsed["remote"]:
        folder = resolve_vscode_folder(project)
        if folder:
            repo = gitinfo.repo_info(folder)
            if repo:
                out["repo_path"] = repo["repo_path"]
                out["branch"] = repo["branch"]
    return out


# --------------------------------------------------------------------------- "Set up VS Code"


def _display_path(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def _diff_preview(before: str, after: str, path: str) -> str:
    """Only the added lines (no context): settings.json can hold tokens of other extensions and the preview is
    shown in the UI."""
    name = os.path.basename(path)
    lines = difflib.unified_diff(before.splitlines(), after.splitlines(), f"{name}", f"{name} (proposed)", n=0, lineterm="")
    return "\n".join(lines)


def _plan(path: str) -> dict[str, Any]:
    template = RECOMMENDED_TITLE
    result: dict[str, Any] = {
        "configured": False,
        "settings_path": _display_path(path),
        "has_window_title": False,
        "proposed": {"window.title": template},
        "diff_preview": "",
        "can_apply": False,
        "reason": None,
        "_before": None,
        "_after": None,
    }
    try:
        real = os.path.realpath(path)
        parent = os.path.dirname(real)
        if not os.path.isdir(parent):
            result["reason"] = "VS Code user directory not found"
            return result
        before = ""
        if os.path.exists(real):
            if not os.path.isfile(real):
                result["reason"] = "settings.json is not a regular file"
                return result
            with open(real, "rb") as fh:
                raw = fh.read(_READ_CAP + 1)
            if len(raw) > _READ_CAP:
                result["reason"] = "settings.json is too large"
                return result
            before = raw.decode("utf-8")
        data = _jsonc.loads(before) if before.strip() else {}
        if not isinstance(data, dict):
            result["reason"] = "settings.json does not hold a JSON object"
            return result
    except (OSError, UnicodeDecodeError, _jsonc.JSONCError, ValueError):
        result["reason"] = "settings.json could not be parsed; it was left untouched"
        return result
    if "window.title" in data:
        result["has_window_title"] = True
        existing = data.get("window.title")
        result["configured"] = isinstance(existing, str) and ("${folderName}" in existing or "${folderPath}" in existing)
        result["proposed"] = {}
        result["reason"] = ("window.title is already set and will not be changed"
                            if not result["configured"] else "window.title already names the folder")
        return result
    try:
        after = _jsonc.insert_member(before, "window.title", json.dumps(template))
        new_data = _jsonc.loads(after)
    except (_jsonc.JSONCError, ValueError):
        result["reason"] = "settings.json could not be edited safely; it was left untouched"
        return result
    expected = dict(data)
    expected["window.title"] = template
    if new_data != expected:  # never write something that is not exactly old + the one key
        result["reason"] = "the proposed edit failed verification; settings.json was left untouched"
        return result
    result["can_apply"] = True
    result["diff_preview"] = _diff_preview(before, after, path)
    result["_before"], result["_after"] = before, after
    return result


def vscode_setup_preview(settings_path_override: str | None = None) -> dict[str, Any]:
    """What "Set up VS Code" would change, without touching anything (SPEC 7.10)."""
    plan = _plan(settings_path_override or settings_path())
    return {k: v for k, v in plan.items() if not k.startswith("_")}


def apply_vscode_setup(settings_path_override: str | None = None, now: float | None = None) -> dict[str, Any]:
    """Insert the missing ``window.title`` key. ``{"applied": True, "backup": path}`` or
    ``{"applied": False, "reason": ...}``; never overwrites an existing ``window.title``."""
    path = settings_path_override or settings_path()
    plan = _plan(path)
    if not plan["can_apply"]:
        return {"applied": False, "reason": plan["reason"], "backup": None}
    real = os.path.realpath(path)  # write through a symlink (dotfile managers) instead of replacing it
    before, after = plan["_before"], plan["_after"]
    backup = None
    mode = 0o644
    if os.path.exists(real):
        mode = stat.S_IMODE(os.stat(real).st_mode)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now if now is not None else C.wall()))
        backup = f"{real}.kiply-{stamp}.bak"
        n = 1
        while os.path.exists(backup):
            n += 1
            backup = f"{real}.kiply-{stamp}-{n}.bak"
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as fh:
            with open(real, "rb") as src:
                fh.write(src.read())
    tmp = f"{real}.kiply-{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(after.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return {"applied": False, "reason": "settings.json could not be written", "backup": backup}
    _settings_cache.clear()
    return {"applied": True, "backup": backup, "reason": None}


def reset_caches() -> None:
    _index_cache.clear()
    _settings_cache.clear()
    _sticky.clear()
