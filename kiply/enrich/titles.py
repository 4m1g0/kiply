"""Window-title formats of code editors and mail clients: a table written by developers, never a user regex.

Each entry names the app ids it applies to (exact ids and prefixes, lower-case, compared with the wm_class and the app_id)
and the title patterns of that app, tried in order (first match wins). The named groups of a pattern are facet names only,
so ``rules.FACET_RANK`` needs no new names:

* code editors (one app, ``ide``, the product is part of the label): ``project``, ``file``, ``branch`` and ``cwd`` (a
  directory the title shows; it is resolved with realpath to its git repository, ``repo_path`` / ``branch``, the same way
  as for VS Code and terminals, and is not stored itself). A ``file`` that is a path keeps its base name; an absolute (or
  ``~``) path also gives the ``cwd``;
* mail clients (one app per client, shaped like Outlook): ``section`` (mail, calendar, people, tasks, other) and
  ``subject``. A mail client's window title is never stored: the section always, the subject only while
  ``tracking.mail_details`` is on. A pattern without groups is the section ``mail`` without a subject (a folder view).

Every format was read in the application's source (named in the comment of its entry) unless the entry says UNVERIFIED.
A title that no pattern matches fails safe: an editor gets no project (``(none)``), a mail client no subject.
"""

from __future__ import annotations

import glob
import html
import os
import re
from dataclasses import dataclass, field
from typing import Any

from . import _common as C
from . import gitinfo
from . import vscode as VS
from .teams import clean_mail

NONE_PROJECT = "(none)"
_TITLE_CAP = 300  # the patterns only ever run on this much text

# --------------------------------------------------------------------------- the table


@dataclass(frozen=True)
class TitleFormat:
    app: str  # "ide", or the app of a mail client ("thunderbird", "gmail", ...)
    product: str  # shown in the label ("PyCharm · atlas", "Thunderbird · Mail")
    ids: frozenset[str] = frozenset()  # exact wm_class / app_id, lower-case
    prefixes: tuple[str, ...] = ()  # wm_class / app_id prefixes, lower-case
    patterns: tuple[tuple["re.Pattern[str]", bool], ...] = ()  # (regex, known_only)
    by_title: bool = False  # the title alone names the app (a product suffix nothing else writes)
    names: dict[str, str] = field(default_factory=dict)  # id, or id without its prefix -> product name


def _fmt(app: str, product: str, *patterns: str | tuple[str, bool], ids: tuple[str, ...] = (), prefixes: tuple[str, ...] = (),
         by_title: bool = False, names: dict[str, str] | None = None) -> TitleFormat:
    """``known_only`` (a pattern given as ``(regex, True)``): a title that names a project and neither a file nor a folder is
    also the title of the app's dialogs ("Settings", "Welcome to ..."): the project is taken only when it is already known."""
    compiled = tuple((re.compile(p[0] if isinstance(p, tuple) else p), isinstance(p, tuple) and p[1]) for p in patterns)
    return TitleFormat(app, product, frozenset(ids), prefixes, compiled, by_title, names or {})


_EN, _EM = "–", "—"  # en dash, em dash

EDITORS: tuple[TitleFormat, ...] = (
    # JetBrains IDEs. intellij-community ProjectFrameHelper.kt (updateTitle: project, then file, joined by " – ") and
    # PlatformFrameTitleBuilder.kt (getProjectTitle: "<name> [<~/path>]" when two open projects share a name or full paths
    # are on). The file may end in " [<module>]". WM_CLASS: AppUIUtil.getFrameClass ("jetbrains-" + product code).
    _fmt("ide", "JetBrains IDE",
         rf"^(?P<project>[^\[{_EN}]*?)\s*(?:\[(?P<cwd>[~/][^\]]*)\])?\s+{_EN}\s+(?P<file>.+?)(?:\s+\[[^\]]*\])*$",
         (rf"^(?P<project>[^\[{_EN}]+?)(?:\s+\[(?P<cwd>[~/][^\]]*)\])?(?:\s+\[[^\]]*\])*$", True),
         prefixes=("jetbrains-", "com.jetbrains."), ids=("com.google.androidstudio",),
         names={
             "idea": "IntelliJ IDEA", "idea-ce": "IntelliJ IDEA CE", "intellij-idea-ultimate": "IntelliJ IDEA",
             "intellij-idea-community": "IntelliJ IDEA CE", "pycharm": "PyCharm", "pycharm-ce": "PyCharm CE",
             "pycharm-professional": "PyCharm", "pycharm-community": "PyCharm CE", "clion": "CLion", "goland": "GoLand",
             "rustrover": "RustRover", "rider": "Rider", "webstorm": "WebStorm", "phpstorm": "PhpStorm", "rubymine": "RubyMine",
             "datagrip": "DataGrip", "dataspell": "DataSpell", "studio": "Android Studio", "com.google.androidstudio": "Android Studio",
         }),
    # Zed. crates/workspace/src/workspace.rs (window_title_format "${projectName}${separator}${fileName}", separator " — ";
    # project_window_title: worktree names joined by ", ", "empty project" without one; " ↗" / " ↙" when shared).
    # App id: crates/release_channel ("dev.zed.Zed", "-Preview", "-Nightly", "-Dev").
    _fmt("ide", "Zed",
         r"^empty project$",
         rf"^(?P<project>.+?)(?:\s+[↗↙])?\s+{_EM}\s+(?P<file>.+)$",
         r"^(?P<project>.+?)(?:\s+[↗↙])?$",
         prefixes=("dev.zed.zed",), ids=("zed", "zeditor")),
    # Sublime Text: "<file path> (<project>) - Sublime Text". UNVERIFIED (closed source; forum threads and the Default
    # Preferences show_full_path / show_rel_path); the WM_CLASS sublime_text is from distribution launchers.
    _fmt("ide", "Sublime Text",
         r"^(?:[•*]\s*)?(?P<file>.+?)(?:\s+\((?P<project>[^()]+)\))?\s+-\s+Sublime Text(?:\s+\(UNREGISTERED\))?$",
         r"^Sublime Text(?:\s+\(UNREGISTERED\))?$",
         ids=("sublime_text", "sublime-text", "subl", "com.sublimetext.three"), by_title=True),
    # Eclipse and the IDEs built on it (STM32CubeIDE). eclipse.platform.ui IDEWorkbenchWindowAdvisor.computeTitle: workspace
    # name, editor tooltip (FileEditorInput: "<Project>/<path>/<file>"), product name, joined by " - ". WM_CLASS: the product's
    # appName ("Eclipse"). STM32CubeIDE's ids are UNVERIFIED.
    _fmt("ide", "Eclipse",
         r"^.+?\s+-\s+(?P<project>[^/\s][^/]*?)/(?P<file>[^/].*?)\s+-\s+[^/]+$",
         ids=("eclipse", "org.eclipse.java", "org.eclipse.javascript", "org.eclipse.cpp"), prefixes=("org.eclipse.", "stm32cube"),
         names={"stm32cubeide": "STM32CubeIDE", "stm32cube": "STM32CubeIDE"}),
    # Qt Creator. editormanager.cpp updateWindowTitleForDocument: document, " " + "@ <project>" or "(<dir> @ <project>)"
    # (projectmanager.cpp locationInProject), " [<vcs topic>]", " - <session>", " - Qt Creator"; with no file
    # "[<topic>] - <project> - Qt Creator". App id org.qt-project.qtcreator (IDE_APP_ID); the WM_CLASS "QtCreator" is UNVERIFIED.
    _fmt("ide", "Qt Creator",
         r"^(?P<file>[^()@\[]+?)\*?\s+@\s+(?P<project>[^\[]+?)(?:\s+\[(?P<branch>[^\]]+)\])?(?:\s+-\s+.+?)?\s+-\s+Qt Creator$",
         r"^(?P<file>[^()@\[]+?)\*?\s+\((?P<cwd>.+?)\s+@\s+(?P<project>[^()]+?)\)(?:\s+\[(?P<branch>[^\]]+)\])?(?:\s+-\s+.+?)?"
         r"\s+-\s+Qt Creator$",
         (r"^(?:\[(?P<branch>[^\]]+)\]\s+-\s+)?(?P<project>[^\[\]]+?)\s+-\s+Qt Creator$", True),
         r"^Qt Creator$",
         ids=("qtcreator", "org.qt-project.qtcreator", "io.qt.qtcreator"), by_title=True),
    # Arduino IDE 2. arduino-ide window-title-updater.ts and electron-app/package.json ("${rootName}${activeEditorShort}${appName}":
    # "<sketch> - <file> | Arduino IDE <version>", the file only when it is not the sketch's .ino). Sketch names have no spaces.
    # The WM_CLASS / app ids are UNVERIFIED ("Arduino IDE" from electron-builder's productName, cc.arduino.IDE2 on Flathub).
    _fmt("ide", "Arduino IDE",
         r"^(?:\[Cloud\]\s+)?(?P<project>[^\s|]+?)(?:\s+-\s+(?P<file>[^|]+?))?\s+\|\s+Arduino IDE(?:\s+\S+)?$",
         r"^Arduino IDE(?:\s+\S+)?$",
         ids=("arduino ide", "arduino-ide", "cc.arduino.ide2", "cc.arduino.arduinoide"), by_title=True),
    # GNOME Text Editor. editor-window.c transform_window_title: "%s (%s) - Text Editor" (translated), document title and
    # the folder with "~" for the home (editor-page.c; "Draft" for an unsaved one). App id org.gnome.TextEditor (meson.build).
    _fmt("ide", "Text Editor",
         r"^(?:[•*]\s*)?(?P<file>.+?)\s+\((?P<cwd>[^()]+)\)\s+-\s+[^()]+$",
         prefixes=("org.gnome.texteditor",), ids=("gnome-text-editor",)),
)

# Folder names that are never a subject (English and Spanish, as the Outlook patterns).
_FOLDERS = (
    "Inbox|Drafts|Sent|Sent Items|Sent Mail|Archive|Archives|Templates|Junk|Junk E-mail|Spam|Trash|Bin|Outbox|Unsent Messages|"
    "All Mail|Starred|Snoozed|Important|Scheduled|Local Folders|Bandeja de entrada|Recibidos|Borradores|Enviados|"
    "Elementos enviados|Archivo|Archivos|Plantillas|Correo no deseado|Papelera|Bandeja de salida|Todos|Destacados|"
    "Pospuestos|Importantes|Programados|Carpetas locales"
)
_ADDRESS = r"[^\s@]+@[^\s@]+"
_TB = r"\s+-\s+Mozilla Thunderbird(?:\s+(?:Beta|Daily|Nightly))?$"

MAIL_CLIENTS: tuple[TitleFormat, ...] = (
    # Thunderbird (comm-central). tabmail.js setDocumentTitle: "<tab title> - Mozilla Thunderbird" (brandFullName); the
    # folder tab is "<folder> - <account>" (about3Pane.js), a message tab or window the subject (aboutMessage.js,
    # messageWindow.js); the compose window "Write: <subject> - Thunderbird" (messengercompose.ftl compose-window-title,
    # brandShortName). A folder of an account that is not named by its address is read as a subject: nothing tells them apart.
    _fmt("thunderbird", "Thunderbird",
         r"^(?:Write|Redactar):\s+(?P<subject>.*?)\s+-\s+(?:Mozilla\s+)?Thunderbird(?:\s+(?:Beta|Daily|Nightly))?$",
         r"^(?P<section>Calendar|Tasks|Address Book|Settings|Account Settings|Add-ons Manager|Chat|Calendario|Tareas|"
         r"Libreta de direcciones|Ajustes)" + _TB,
         rf"^(?:{_FOLDERS})(?:\s+\(\d+\))?(?:\s+-\s+.+?)?{_TB}",
         rf"^.+?\s+-\s+{_ADDRESS}{_TB}",
         rf"^{_ADDRESS}{_TB}",
         r"^Mozilla Thunderbird(?:\s+(?:Beta|Daily|Nightly))?$",
         r"^(?P<subject>.+?)" + _TB,
         prefixes=("thunderbird", "org.mozilla.thunderbird", "net.thunderbird.")),
    # Evolution. e-shell-window-private.c: the title is the view's title ("<folder> (<n> unread)", "Mail", ...; e-mail-shell-
    # view-private.c), with " — Evolution" after it only when the header bar is off; a message window (e-mail-browser.c)
    # and the composer (e-msg-composer.c) are titled with the subject ("Compose Message" without one). With the header bar
    # on (the default) a folder whose name is not listed and that has no unread mail reads as a subject.
    _fmt("evolution", "Evolution",
         rf"^(?P<section>Mail|Calendar|Contacts|Tasks|Memos|Correo|Calendario|Contactos|Tareas|Notas)(?:\s+{_EM}\s+Evolution)?$",
         rf"^.+\s+{_EM}\s+Evolution$",
         r"^.+?\s+\(\d+\s+(?:unread|sin leer)\)$",
         rf"^(?:{_FOLDERS})$",
         r"^Evolution$",
         r"^(?P<subject>.+)$",
         prefixes=("org.gnome.evolution",), ids=("evolution",)),
    # Geary. application-main-window.vala update_title: "<folder> — <account>" ("Geary" without one); composer-widget.vala
    # update_window_title: the subject, "New Message" without one.
    _fmt("geary", "Geary",
         r"^Geary$",
         r"^(?:New Message|Mensaje nuevo)$",
         rf"^.+?\s+{_EM}\s+.+$",
         r"^(?P<subject>.+)$",
         prefixes=("org.gnome.geary",), ids=("geary",)),
    # Gmail on the web: "<page> - <address> - Gmail", the page being a folder ("Inbox (3)", Mailvelope's gmailIntegration.js),
    # a label or the subject of the open message. Labels with unread mail and the listed folders are sections; a label
    # without unread mail reads as a subject. Label, search and Google Workspace titles are UNVERIFIED (a Workspace
    # title that does not end in "Gmail" gives the section only).
    _fmt("gmail", "Gmail",
         rf"^(?:{_FOLDERS}|Search results|Resultados de búsqueda|Chats|Promotions|Social|Updates|Forums|Purchases|"
         rf"Promociones|Notificaciones|Foros|Compras)(?:\s+\([\d.,]+\))?\s+-\s+.+?\s+-\s+Gmail$",
         rf"^.+?\s+\([\d.,]+\)\s+-\s+{_ADDRESS}\s+-\s+Gmail$",
         rf"^(?P<subject>.+)\s+-\s+{_ADDRESS}\s+-\s+Gmail$",
         ids=()),
)

MAIL_PRODUCTS: dict[str, str] = {"outlook": "Outlook", **{f.app: f.product for f in MAIL_CLIENTS}}
#: The apps that are mail clients: context ``{app, section}``, detail node = the open message (subject, recipients).
MAIL_APPS = frozenset(MAIL_PRODUCTS)
GMAIL = next(f for f in MAIL_CLIENTS if f.app == "gmail")

_SECTION_CANON = {
    "mail": "mail", "correo": "mail",
    "calendar": "calendar", "calendario": "calendar",
    "contacts": "people", "contactos": "people", "address book": "people", "libreta de direcciones": "people",
    "tasks": "tasks", "tareas": "tasks", "memos": "tasks", "notas": "tasks",
}
#: What a client writes when there is no subject: not a subject.
_NO_SUBJECT = frozenset({"(no subject)", "(sin asunto)", "compose message", "new message", "mensaje nuevo"})
_GMAIL_TITLE = re.compile(rf"\S\s+-\s+{_ADDRESS}\s+-\s+Gmail$")


# --------------------------------------------------------------------------- lookup


def format_for_ids(*idents: str | None) -> TitleFormat | None:
    """The editor or mail client whose ids match one of the window's wm_class / app_id, or None."""
    ids = [i.lower() for i in idents if isinstance(i, str) and i]
    for fmt in (*EDITORS, *MAIL_CLIENTS):
        for ident in ids:
            if ident in fmt.ids or (fmt.prefixes and ident.startswith(fmt.prefixes)):
                return fmt
    return None


def format_for_title(title: str | None) -> TitleFormat | None:
    """An editor recognised by its title alone (``by_title``: a product suffix such as `` - Sublime Text``), for a window
    whose ids are not in the table. Only a pattern that names something counts (``Sublime Text`` alone is not enough)."""
    t = C.clean(title, _TITLE_CAP)
    if not t:
        return None
    for fmt in EDITORS:
        if fmt.by_title and any(rx.match(t) and rx.groupindex for rx, _known in fmt.patterns):
            return fmt
    return None


def looks_like_gmail_title(title: str | None) -> bool:
    """``<page> - <address> - Gmail`` (browser suffix already stripped): the shape of a Gmail page."""
    return bool(title) and _GMAIL_TITLE.search(C.clean(title, _TITLE_CAP)) is not None


def product_name(fmt: TitleFormat, *idents: str | None) -> str:
    """The product of the window (``PyCharm CE`` from ``jetbrains-pycharm-ce``), else the entry's name."""
    for ident in idents:
        if not isinstance(ident, str) or not ident:
            continue
        low = ident.lower()
        if low in fmt.names:
            return fmt.names[low]
        for prefix in fmt.prefixes:
            if low.startswith(prefix) and low[len(prefix):] in fmt.names:
                return fmt.names[low[len(prefix):]]
    return fmt.product


def _match(fmt: TitleFormat, title: Any) -> tuple[dict[str, str], bool] | None:
    t = C.clean(title, _TITLE_CAP)
    if not t:
        return None
    for rx, known_only in fmt.patterns:
        m = rx.match(t)
        if m:
            groups = {k: C.clean(v, C.MAX_VALUE) for k, v in m.groupdict().items() if v and C.clean(v, C.MAX_VALUE)}
            return groups, known_only
    return None


# --------------------------------------------------------------------------- editors

_seen = C.TTLCache(ttl=12 * 3600.0, maxsize=256)  # projects seen with a file open: a project-only title of them is no dialog


def parse_editor_title(fmt: TitleFormat, title: Any) -> dict[str, str | None] | None:
    """``{project, file, cwd, branch}`` (each None when the title does not say) or None when no pattern matches."""
    hit = _match(fmt, title)
    if hit is None:
        return None
    groups, known_only = hit
    out: dict[str, str | None] = {k: groups.get(k) for k in ("project", "file", "cwd", "branch")}
    file = out["file"]
    if file and "/" in file.rstrip("/"):
        head, _, base = file.rstrip("/").rpartition("/")
        out["file"] = base or None
        if not out["cwd"] and head.startswith(("/", "~")):
            out["cwd"] = head
    project = out["project"]
    if project and (out["file"] or out["cwd"]):
        _seen.set((fmt.product, project.lower()), True)
    elif project and known_only and not _seen.get((fmt.product, project.lower())) and resolve_project_folder(project) is None:
        out["project"] = None  # "Settings", "Welcome to ...": a dialog of the app, not a project
    return out


def _folder_of(cwd: str | None, project: str | None) -> str | None:
    """The folder a title points at: its directory (absolute or under ``~``), else the folder of the project's name."""
    if cwd and cwd.startswith(("/", "~")):
        path = os.path.expanduser(cwd) if cwd.startswith("~") else cwd
        if os.path.isabs(path) and "\x00" not in path:
            return C.realpath(path)
    return resolve_project_folder(project) if project else None


def editor_context(fmt: TitleFormat, title: Any, *idents: str | None) -> dict[str, Any]:
    """Everything the classifier needs from an editor window: ``product``, ``project`` (never empty: ``(none)``), ``file``,
    ``repo_path`` and ``branch``. The project is the title's, else the base name of the repository the title points at."""
    out: dict[str, Any] = {"product": product_name(fmt, *idents), "project": NONE_PROJECT, "file": None, "repo_path": None,
                           "branch": None}
    parsed = parse_editor_title(fmt, title)
    if parsed is None:
        return out
    project = parsed["project"]
    folder = _folder_of(parsed["cwd"], project)
    repo = gitinfo.repo_info(folder) if folder else None
    if repo:
        out["repo_path"] = repo["repo_path"]
        if not project:
            project = os.path.basename(repo["repo_path"].rstrip("/")) or None
    out["branch"] = (repo["branch"] if repo else None) or parsed["branch"]
    out["project"] = C.cap(project, C.MAX_VALUE) if project else NONE_PROJECT
    out["file"] = C.cap(parsed["file"], C.MAX_VALUE) if parsed["file"] else None
    if out["branch"]:
        out["branch"] = C.cap(out["branch"], C.MAX_VALUE)
    return out


# --------------------------------------------------------------------------- project name -> folder

_index_cache = C.TTLCache(ttl=60.0, maxsize=2)
_READ_CAP = 1024 * 1024
_ENTRY = re.compile(r'<entry key="([^"]{1,1024})"')


def _jetbrains_folders() -> dict[str, set[str]]:
    """``{basename_lower: {folder}}`` from the recent projects of the JetBrains IDEs (and Android Studio): their
    ``options/recentProjects.xml`` keys are the project folders (``$USER_HOME$/...``). Cached 60 s."""
    hit = _index_cache.get("jetbrains", C.MISSING)
    if hit is not C.MISSING:
        return hit
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    home = os.path.expanduser("~")
    files = []
    for vendor, product in (("JetBrains", "*"), ("Google", "AndroidStudio*")):
        files += glob.glob(os.path.join(glob.escape(base), vendor, product, "options", "recentProjects.xml"))
    folders: dict[str, set[str]] = {}
    for path in sorted(files)[:50]:
        try:
            with open(path, "rb") as fh:
                text = fh.read(_READ_CAP).decode("utf-8", "replace")
        except OSError:
            continue
        for m in list(_ENTRY.finditer(text))[:2000]:
            raw = html.unescape(m.group(1)).replace("$USER_HOME$", home)
            if raw.startswith("/") and "\x00" not in raw:
                real = C.realpath(raw)
                folders.setdefault(os.path.basename(real.rstrip("/")).lower(), set()).add(real)
    _index_cache.set("jetbrains", folders)
    return folders


def resolve_project_folder(project: str | None) -> str | None:
    """The folder of an editor's project name, from the local lists that name folders (JetBrains' recent projects, the
    folders VS Code knows: the same name in another editor is the same folder), or None when it is unknown or AMBIGUOUS
    (two folders with that base name: guessing would give the time to the wrong repository)."""
    if not isinstance(project, str) or not project or project == NONE_PROJECT:
        return None
    key = project.lower()
    paths = set(_jetbrains_folders().get(key, ())) | set(VS.vscode_index()["folders"].get(key, ()))
    existing = sorted(p for p in paths if os.path.isdir(p))
    return existing[0] if len(existing) == 1 else None


# --------------------------------------------------------------------------- mail clients


def parse_mail_title(fmt: TitleFormat, title: Any) -> tuple[str, str | None]:
    """``(section, subject)`` of a mail client's window (or Gmail page) title; ``("mail", None)`` when nothing matches."""
    hit = _match(fmt, title)
    if hit is None:
        return "mail", None
    groups = hit[0]
    word = groups.get("section")
    section = _SECTION_CANON.get(C.ascii_fold(word.strip()), "other") if word else "mail"
    subject = groups.get("subject")
    if subject and subject.casefold() in _NO_SUBJECT:
        subject = None
    return section, subject


def mail_facets(fmt: TitleFormat, title: Any, details: bool, mail: Any = None, section: str | None = None) -> dict[str, Any]:
    """The section always; with ``details`` (``tracking.mail_details``) the subject (the page's report wins over the title)
    and the recipients the page reported. ``section`` overrides the one of the title (Gmail's chat, from the URL)."""
    parsed_section, subject = parse_mail_title(fmt, title)
    facets: dict[str, Any] = {"section": section or parsed_section}
    if not details:
        return facets
    report = clean_mail(mail)
    if report and report["subject"]:
        subject = report["subject"]
    if subject:
        facets["subject"] = subject
    if report and report["to"]:
        facets["to"] = C.cap(", ".join(report["to"]), C.MAX_VALUE)
    return facets


def mail_context(app: str, facets: dict[str, Any]) -> tuple[str, str]:
    """(ctx_key, label) of a mail client from its facets: ``thunderbird|section=mail``, ``Thunderbird · Mail``."""
    section = facets.get("section") or "other"
    return f"{app}|section={section}", f"{MAIL_PRODUCTS.get(app, app)} · {str(section).capitalize()}"


def reset_caches() -> None:
    _index_cache.clear()
    _seen.clear()
