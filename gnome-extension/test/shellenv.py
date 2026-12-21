"""Infrastructure for the Kiply GNOME extension harness: a throw-away headless GNOME Shell.

Everything runs inside one temporary directory (/tmp/kiply-gext-XXXXXXXX):

  * a private *session* bus and a private stand-in *system* bus (two dbus-daemon processes we
    started ourselves, minimal config, no service activation) so nothing in the user's real
    session, logind or GDM can be reached or modified;
  * HOME / XDG_* / KIPLY_CONFIG_DIR pointing into the temp dir, GSETTINGS_BACKEND=memory;
  * gnome-shell --headless --wayland --no-x11 --virtual-monitor on its own Wayland socket;
  * the extension under test (and the test-only helper extension) copied into the temp
    XDG_DATA_HOME, so ~/.local/share/gnome-shell is never touched.

The environment given to child processes is built from scratch (whitelist), never copied from
os.environ, so a stray DBUS_SESSION_BUS_ADDRESS / WAYLAND_DISPLAY of the real session cannot leak
in. That includes PATH: it is the stand-in launcher's directory plus fixed system directories, never
the caller's, so the user's real `kiply` (~/.local/bin) cannot be found by the shell. The config
dir also pins the daemon port (config.json), so even a launcher that did run would never use the
default 8731. Only PIDs started by this module are ever signalled.

Standard library + PyGObject (Gio/GLib).
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
EXT_ROOT = os.path.dirname(HERE)
EXTENSION_UUID = "kiply@kiply.com"
EXTENSION_SRC = os.path.join(EXT_ROOT, EXTENSION_UUID)
HELPER_UUID = "kiply-test-helper@kiply.com"
HELPER_SRC = os.path.join(HERE, "helper-extension", HELPER_UUID)
USERONLY_UUID = "kiply-test-useronly@kiply.com"
USERONLY_SRC = os.path.join(HERE, "helper-extension", USERONLY_UUID)
TMP_PREFIX = "kiply-gext-"


# The only directories (after the stand-in's) on the PATH of every child. Never the caller's PATH: the
# shell's "Open Kiply" runs the first `kiply` it finds, and a real one must not exist there.
SYSTEM_PATH = "/usr/bin:/bin"
# server.port of the sandbox until the harness pins it to its mock daemon: privileged and never listening,
# so a stray launcher gets "connection refused" and nothing else (the product's default is the user's 8731).
UNREACHABLE_PORT = 1


class HarnessError(RuntimeError):
    pass


def tool(name):
    """Absolute path of a helper program, looked up in the CALLER's PATH (children get a fixed one)."""
    return shutil.which(name) or name


def _wait_for(predicate, timeout, what, interval=0.1):
    deadline = time.monotonic() + timeout
    last_exc = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001 - predicate may legitimately fail while starting
            last_exc = exc
        time.sleep(interval)
    raise HarnessError(f"timeout waiting for {what}" + (f" (last error: {last_exc})" if last_exc else ""))


wait_for = _wait_for


class Sandbox:
    """The temp tree, the private buses, the shell and the helper processes."""

    def __init__(self, keep=False, shell_log=None, backend="memory", default_config=False):
        """
        backend         GSETTINGS_BACKEND: "memory" (nothing persists, shell restarts start from the
                        schema defaults) or "keyfile" (persists inside the temp HOME only; used to
                        emulate "enabled in dconf, then log in again").
        default_config  do not set KIPLY_CONFIG_DIR / XDG_CONFIG_HOME so the extension has to
                        find <HOME>/.config/kiply by itself.
        """
        if shutil.which("kiply", path=SYSTEM_PATH):
            raise HarnessError(f"a `kiply` launcher exists in the fixed system PATH ({SYSTEM_PATH}): the 'missing "
                               "launcher' scenario cannot tell it from the stand-in, refusing to start")
        self.keep = keep
        self.backend = backend
        self.default_config = default_config
        self.root = tempfile.mkdtemp(prefix=TMP_PREFIX, dir="/tmp")
        os.chmod(self.root, 0o700)
        self.home = os.path.join(self.root, "home")
        self.runtime = os.path.join(self.root, "rt")
        self.cfg = os.path.join(self.root, "cfg")  # KIPLY_CONFIG_DIR
        if default_config:
            self.cfg = os.path.join(self.home, ".config", "kiply")
        for d in (self.home, self.runtime, self.cfg,
                  os.path.join(self.home, ".config"), os.path.join(self.home, ".cache"),
                  os.path.join(self.home, ".local", "share"), os.path.join(self.home, ".local", "state")):
            os.makedirs(d, exist_ok=True)
        os.chmod(self.runtime, 0o700)
        self.data_home = os.path.join(self.home, ".local", "share")
        # A stand-in `kiply` launcher first in the shell's PATH (and the only one on it, see SYSTEM_PATH):
        # the "Open Kiply" menu item must never reach a real installation. It only appends its
        # arguments to open-calls.log.
        self.fake_bin = os.path.join(self.root, "bin")
        self.open_log = os.path.join(self.root, "open-calls.log")
        os.makedirs(self.fake_bin, exist_ok=True)
        self.fake_kiply = os.path.join(self.fake_bin, "kiply")
        with open(self.fake_kiply, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{self.open_log}'\n")
        os.chmod(self.fake_kiply, 0o755)
        self.pin_daemon_port(UNREACHABLE_PORT)
        self.ext_dir = os.path.join(self.data_home, "gnome-shell", "extensions")
        self.wayland_display = "ttx-wl-" + os.path.basename(self.root)[-6:]
        self.shell_log_path = shell_log or os.path.join(self.root, "gnome-shell.log")
        self._procs = {}   # name -> Popen (only processes we started)
        self.session_addr = None
        self.system_addr = None
        self._session_conn = None
        self._loop_thread = None
        self._loop = None

    # ------------------------------------------------------------------ environment
    def pin_daemon_port(self, port):
        """Write <config dir>/config.json with server.port = `port`: where `kiply` (open, doctor, ...) looks
        for the daemon. Without it the product's default (8731, the user's real daemon) would be used."""
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("port must be an integer in 1-65535")
        path = os.path.join(self.cfg, "config.json")
        os.makedirs(self.cfg, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"server": {"port": port}}, fh)
        os.chmod(path, 0o600)

    def env(self, extra=None):
        env = {
            # fixed, never the caller's PATH (see SYSTEM_PATH): the stand-in is the only `kiply` here
            "PATH": self.fake_bin + ":" + SYSTEM_PATH,
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "HOME": self.home,
            "USER": os.environ.get("USER", "tester"),
            "XDG_RUNTIME_DIR": self.runtime,
            "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
            "XDG_DATA_HOME": self.data_home,
            "XDG_CACHE_HOME": os.path.join(self.home, ".cache"),
            "XDG_STATE_HOME": os.path.join(self.home, ".local", "state"),
            "XDG_DATA_DIRS": "/usr/local/share:/usr/share",
            "XDG_CONFIG_DIRS": "/etc/xdg",
            "XDG_SESSION_TYPE": "wayland",
            "XDG_CURRENT_DESKTOP": "GNOME",
            "GSETTINGS_BACKEND": self.backend,
            "KIPLY_CONFIG_DIR": self.cfg,
            "KIPLY_DATA_DIR": os.path.join(self.root, "data"),
            "DBUS_SESSION_BUS_ADDRESS": self.session_addr or "",
            "DBUS_SYSTEM_BUS_ADDRESS": self.system_addr or "",
            "GIO_USE_VFS": "local",
            "GIO_USE_VOLUME_MONITOR": "unix",
            "GVFS_DISABLE_FUSE": "1",
            "GTK_A11Y": "none",
            "NO_AT_BRIDGE": "1",
            "GSK_RENDERER": "cairo",
        }
        if self.default_config:
            del env["KIPLY_CONFIG_DIR"]
            del env["XDG_CONFIG_HOME"]
        if extra:
            env.update(extra)
        return env

    # ------------------------------------------------------------------ buses
    def _start_bus(self, name, listen):
        conf = os.path.join(self.root, f"{name}-bus.conf")
        with open(os.path.join(HERE, "dbus-test.conf.in"), encoding="utf-8") as fh:
            template = fh.read()
        with open(conf, "w", encoding="utf-8") as fh:
            fh.write(template.replace("@LISTEN@", listen))
        proc = subprocess.Popen(
            [tool("dbus-daemon"), "--nofork", "--config-file=" + conf, "--print-address=1"],
            stdout=subprocess.PIPE, stderr=open(os.path.join(self.root, f"{name}-bus.log"), "wb"),
            env={"PATH": SYSTEM_PATH, "HOME": self.home},
            start_new_session=True)
        self._procs[name + "-bus"] = proc
        line = proc.stdout.readline().decode().strip()
        if not line.startswith("unix:"):
            raise HarnessError(f"{name} bus did not start: {line!r}")
        return line

    def start_buses(self):
        self.session_addr = self._start_bus("session", f"unix:path={self.root}/session_bus_socket")
        self.system_addr = self._start_bus("system", f"unix:path={self.root}/system_bus_socket")
        assert self.session_addr != os.environ.get("DBUS_SESSION_BUS_ADDRESS"), "refusing to reuse the real bus"
        self._session_conn = Gio.DBusConnection.new_for_address_sync(
            self.session_addr,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None)

    def start_system_mocks(self, version="49.0"):
        """Own org.gnome.DisplayManager on the stand-in system bus.

        gnome-shell only creates Main.screenShield (needed for lock-state tests) when GDM answers
        a Version property read. Nothing else on the system bus is mocked: logind, polkit,
        accountsservice, ... are simply absent, which the shell tolerates.
        """
        xml = """<node><interface name="org.gnome.DisplayManager.Manager">
                   <property name="Version" type="s" access="read"/></interface></node>"""
        ready = threading.Event()
        errors = []

        def serve():
            try:
                ctx = GLib.MainContext.new()
                ctx.push_thread_default()
                conn = Gio.DBusConnection.new_for_address_sync(
                    self.system_addr,
                    Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                    None, None)
                node = Gio.DBusNodeInfo.new_for_xml(xml)
                conn.register_object(
                    "/org/gnome/DisplayManager/Manager", node.interfaces[0], None,
                    lambda *_args: GLib.Variant("s", version), None)
                Gio.bus_own_name_on_connection(conn, "org.gnome.DisplayManager",
                                               Gio.BusNameOwnerFlags.NONE, None, None)
                self._sys_conn = conn
                self._loop = GLib.MainLoop(ctx)
                ready.set()
                self._loop.run()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                ready.set()

        self._loop = None
        self._loop_thread = threading.Thread(target=serve, name="sysbus-mock", daemon=True)
        self._loop_thread.start()
        ready.wait(10)
        if errors:
            raise HarnessError(f"system bus mock failed: {errors[0]}")

    # ------------------------------------------------------------------ session bus calls
    def call(self, dest, path, iface, method, params=None, reply_type=None, timeout_ms=15000):
        return self._session_conn.call_sync(dest, path, iface, method, params, reply_type,
                                            Gio.DBusCallFlags.NONE, timeout_ms, None)

    def shell_ext_call(self, method, params=None, reply_type=None):
        # The shell exports org.gnome.Shell.Extensions on its own name at /org/gnome/Shell (the
        # separate "org.gnome.Shell.Extensions" bus name used by the gnome-extensions CLI is a
        # D-Bus-activated proxy service that does not exist on our minimal private bus).
        return self.call("org.gnome.Shell", "/org/gnome/Shell",
                         "org.gnome.Shell.Extensions", method, params, reply_type)

    def list_extensions(self):
        res = self.shell_ext_call("ListExtensions", None, GLib.VariantType("(a{sa{sv}})"))
        return res.unpack()[0]

    def extension_info(self, uuid=EXTENSION_UUID):
        return self.list_extensions().get(uuid)

    def enable_extension(self, uuid=EXTENSION_UUID):
        return self.shell_ext_call("EnableExtension", GLib.Variant("(s)", (uuid,)), GLib.VariantType("(b)")).unpack()[0]

    def disable_extension(self, uuid=EXTENSION_UUID):
        return self.shell_ext_call("DisableExtension", GLib.Variant("(s)", (uuid,)), GLib.VariantType("(b)")).unpack()[0]

    def helper(self, method, *args, sig=None):
        """Call the test-only helper extension (org.kiply.TestHelper).

        GNOME Shell disables and re-enables extensions that were enabled after one that changes (the
        "rebase" described in the README), so the helper's D-Bus object can be missing for a moment:
        such calls are retried for a short while."""
        params = GLib.Variant("(" + (sig or "") + ")", args) if sig else None
        deadline = time.monotonic() + 3.0
        while True:
            try:
                res = self.call("org.kiply.TestHelper", "/org/kiply/TestHelper", "org.kiply.TestHelper",
                                method, params, None)
                return res.unpack()[0]
            except GLib.Error as exc:
                transient = any(k in str(exc) for k in ("UnknownMethod", "UnknownObject", "ServiceUnknown", "NameHasNoOwner"))
                if not transient or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)

    def helper_windows(self):
        return json.loads(self.helper("Windows"))

    def helper_eval(self, code):
        return self.helper("Eval", code, sig="s")

    # ------------------------------------------------------------------ extensions install
    def install_extensions(self, with_helper=True, with_ours=True, with_useronly=True):
        os.makedirs(self.ext_dir, exist_ok=True)
        if with_ours:
            self.reinstall_extension()
        if with_helper:
            shutil.copytree(HELPER_SRC, os.path.join(self.ext_dir, HELPER_UUID), dirs_exist_ok=True)
        if with_useronly:
            shutil.copytree(USERONLY_SRC, os.path.join(self.ext_dir, USERONLY_UUID), dirs_exist_ok=True)

    def write_enabled_extensions(self, uuids):
        """Pre-seed org.gnome.shell enabled-extensions (keyfile backend only): the 'next login' state."""
        assert self.backend == "keyfile"
        d = os.path.join(self.home, ".config", "glib-2.0", "settings")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "keyfile"), "w", encoding="utf-8") as fh:
            fh.write("[org/gnome/shell]\nenabled-extensions=[" + ", ".join(f"'{u}'" for u in uuids) + "]\n")

    def reinstall_extension(self):
        dst = os.path.join(self.ext_dir, EXTENSION_UUID)
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        shutil.copytree(EXTENSION_SRC, dst)

    # ------------------------------------------------------------------ shell
    def start_shell(self, timeout=60):
        log = open(self.shell_log_path, "ab")
        args = [tool("gnome-shell"), "--headless", "--wayland", "--no-x11",
                f"--wayland-display={self.wayland_display}", "--virtual-monitor", "1280x720"]
        proc = subprocess.Popen(args, env=self.env(), stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
        self._procs["shell"] = proc
        self.shell_pid = proc.pid

        def ready():
            if proc.poll() is not None:
                raise HarnessError(f"gnome-shell exited early with {proc.returncode}; see {self.shell_log_path}")
            return self.shell_alive()

        _wait_for(ready, timeout, "gnome-shell to export org.gnome.Shell.Extensions", interval=0.3)
        return proc

    def restart_shell(self):
        """Stop and start the shell again (same buses, same temp tree): a 'log out and in again'."""
        self.stop_shell()
        self._procs.pop("shell", None)
        return self.start_shell()

    def shell_alive(self):
        try:
            self.list_extensions()
            return True
        except GLib.Error:
            return False

    def shell_log(self):
        with open(self.shell_log_path, "rb") as fh:
            return fh.read().decode("utf-8", "replace")

    def stop_shell(self, sig=signal.SIGTERM, timeout=15):
        proc = self._procs.get("shell")
        if proc is None or proc.poll() is not None:
            return proc.returncode if proc else None
        os.killpg(proc.pid, sig)  # the shell was started in its own session/process group
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            return proc.wait(timeout=5)

    # ------------------------------------------------------------------ load evidence
    def shell_schedstat(self):
        """(cpu_s, runqueue_wait_s) of the shell's main thread since it started, from /proc: the
        run-queue wait is the time the shell was runnable but not given a CPU, i.e. direct proof of
        CPU starvation by other processes."""
        with open(f"/proc/{self.shell_pid}/schedstat", encoding="ascii") as fh:
            cpu_ns, wait_ns, _slices = fh.read().split()
        return int(cpu_ns) / 1e9, int(wait_ns) / 1e9

    @staticmethod
    def loadavg():
        with open("/proc/loadavg", encoding="ascii") as fh:
            return float(fh.read().split()[0])

    def open_calls(self):
        """Argument lines the stand-in `kiply` received."""
        try:
            with open(self.open_log, encoding="utf-8") as fh:
                return fh.read().splitlines()
        except FileNotFoundError:
            return []

    # ------------------------------------------------------------------ client app
    def start_client(self):
        return TestClient(self)

    # ------------------------------------------------------------------ cleanup
    @staticmethod
    def process_name(pid):
        """The executable name of a pid (never its arguments: they may hold private data)."""
        try:
            with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as fh:
                return fh.read().strip()
        except OSError:
            return None

    def stray_pids(self):
        """PIDs of processes that still carry this sandbox's temp tree in their environment or
        command line (the shell, both buses and the GTK client all do)."""
        needle = self.root.encode()
        found = []
        for entry in os.listdir("/proc"):
            if not entry.isdigit() or int(entry) == os.getpid():
                continue
            try:
                with open(f"/proc/{entry}/environ", "rb") as fh:
                    env = fh.read()
                with open(f"/proc/{entry}/cmdline", "rb") as fh:
                    cmd = fh.read()
            except OSError:
                continue
            if needle in env or needle in cmd:
                found.append(int(entry))
        return found

    def close(self):
        """Stop everything this sandbox started and remove the temp tree.

        Returns the PIDs that could not be stopped (empty on a clean shutdown)."""
        for name in list(self._procs):
            proc = self._procs[name]
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + 8
        for proc in self._procs.values():
            try:
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=5)
        if self._loop is not None:
            self._loop.quit()
        if self._session_conn is not None:
            try:
                self._session_conn.close_sync(None)
            except GLib.Error:
                pass  # the bus daemon is already gone
            self._session_conn = None
        # A process can still be on its way out (a child of the shell or of a bus that was just
        # signalled) when its parent has been reaped: give those a moment instead of calling them leaks.
        strays = self.stray_pids()
        names = {pid: self.process_name(pid) for pid in strays}
        settle = time.monotonic() + 3
        while strays and time.monotonic() < settle:
            time.sleep(0.1)
            strays = self.stray_pids()
        for pid in strays:
            print(f"    (stray process {pid}: {names.get(pid) or self.process_name(pid)})", flush=True)
        if not self.keep:
            shutil.rmtree(self.root, ignore_errors=True)
        return strays


class TestClient:
    """The GTK4 test client (gtk_client.py) running against the throw-away compositor."""

    __test__ = False  # not a pytest class

    def __init__(self, sandbox):
        self.sandbox = sandbox
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "gtk_client.py")],
            env=sandbox.env({"WAYLAND_DISPLAY": sandbox.wayland_display, "GDK_BACKEND": "wayland"}),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=open(os.path.join(sandbox.root, "gtk-client.log"), "ab"),
            start_new_session=True, text=True, bufsize=1)
        sandbox._procs[f"client-{self.proc.pid}"] = self.proc
        import select
        ready, _, _ = select.select([self.proc.stdout], [], [], 30)
        line = self.proc.stdout.readline().strip() if ready else ""
        if line != "READY":
            raise HarnessError(f"gtk client did not start (got {line!r}); see gtk-client.log")

    def send(self, command, timeout=10):
        import select
        self.proc.stdin.write(command + "\n")
        self.proc.stdin.flush()
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            raise HarnessError(f"client command {command!r} timed out")
        line = self.proc.stdout.readline().strip()
        if not line.startswith("OK"):
            raise HarnessError(f"client command {command!r} failed: {line!r}")
        return line

    def quit(self):
        if self.proc.poll() is None:
            try:
                self.send("quit")
            except Exception:  # noqa: BLE001
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
