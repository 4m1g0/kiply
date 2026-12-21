#!/usr/bin/env python3
"""GTK4 test client for the Kiply GNOME extension harness.

Opens real Wayland windows whose titles / state are driven by commands read from stdin, one per
line (shell-style quoting), so the harness can create focus / title / minimise / close events
inside the throw-away headless shell it started.

Commands
  open NAME TITLE        open a normal toplevel window identified by NAME
  title NAME TITLE       change the window title
  close NAME             destroy the window
  minimize NAME          ask the compositor to minimise it
  present NAME           present (raise + focus request) a window
  dialog NAME PARENT T   open a modal dialog transient for PARENT
  quit                   exit

Every command is acknowledged on stdout with a line "OK <command>" or "ERR <reason>"; the client
prints "READY" once the application is running. It must only be run against a throw-away
compositor: the harness passes WAYLAND_DISPLAY and a temporary XDG_RUNTIME_DIR, and this
script refuses to start unless XDG_RUNTIME_DIR is a /tmp/kiply-gext-* directory.

Never connects to anything but the Wayland display it is given.
"""

import os
import shlex
import sys

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402


class Client(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="org.kiply.TestClient", flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.windows = {}
        self.hold()

    def do_activate(self):
        os.set_blocking(sys.stdin.fileno(), False)
        self._buffer = b""
        GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, sys.stdin.fileno(),
                              GLib.IOCondition.IN | GLib.IOCondition.HUP, self._on_stdin)
        self._say("READY")

    def _say(self, text):
        sys.stdout.write(text + "\n")
        sys.stdout.flush()

    def _on_stdin(self, fd, condition):
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return True
        if not data:  # EOF: the harness went away
            self.quit()
            return False
        self._buffer += data
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            if line.strip():
                self._run(line.decode("utf-8", "replace"))
        return True

    def _run(self, line):
        try:
            argv = shlex.split(line)
            cmd, args = argv[0], argv[1:]
            handler = getattr(self, "cmd_" + cmd, None)
            if handler is None:
                self._say(f"ERR unknown command {cmd}")
                return
            handler(*args)
            self._say(f"OK {cmd}")
        except Exception as exc:  # report to the harness instead of crashing the client
            self._say(f"ERR {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ commands
    def cmd_open(self, name, title):
        win = Gtk.ApplicationWindow(application=self, title=title)
        win.set_default_size(400, 300)
        win.set_child(Gtk.Label(label=name))
        win.connect("close-request", lambda w: self.windows.pop(name, None) and False)
        self.windows[name] = win
        win.present()

    def cmd_title(self, name, title):
        self.windows[name].set_title(title)

    def cmd_close(self, name):
        self.windows.pop(name).destroy()

    def cmd_minimize(self, name):
        self.windows[name].minimize()

    def cmd_present(self, name):
        self.windows[name].present()

    def cmd_dialog(self, name, parent, title):
        dlg = Gtk.Window(application=self, title=title, modal=True, transient_for=self.windows[parent])
        dlg.set_default_size(300, 150)
        dlg.set_child(Gtk.Label(label=name))
        self.windows[name] = dlg
        dlg.present()

    def cmd_quit(self):
        GLib.idle_add(self.quit)


def main():
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not os.environ.get("WAYLAND_DISPLAY") or not runtime.startswith("/tmp/kiply-gext-"):
        sys.exit("refusing to start: this client only talks to the harness's throw-away compositor "
                 "(XDG_RUNTIME_DIR must be a /tmp/kiply-gext-* directory)")
    return Client().run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())
