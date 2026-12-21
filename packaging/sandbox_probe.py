#!/usr/bin/env python3
"""Checks that the Kiply daemon can still do its job under the hardening of its systemd unit.

Run it through ``packaging/verify-sandbox.sh --run`` (a transient unit with the directives of the installed
unit). It can also be run by hand, but outside a sandbox the "enforced" checks are expected to fail.

    sandbox_probe.py --config-dir DIR --data-dir DIR [--relaxed DIR]...

Required checks decide the exit status. Optional ones (the desktop tools) report ``warn`` instead of failing,
because they depend on the session. The output is one ``state id: detail`` line per check and never contains
window titles, URLs, tokens, keys or stream names: only counts and error numbers.

``--relaxed DIR`` names a ReadWritePaths entry beyond the two private directories (the unit grants only the VS Code
settings directory; the Chrome extension directory is deliberately not granted, its pairing.json is a link into the
config directory). Each one gets a ``relaxed_path_N`` row: ``ok`` when the grant works, ``warn`` when it does not
(the feature that needs it would fail). It never decides the exit status. Such a directory holds files that another
program loads (VS Code runs settings.json and tasks.json), so a compromised daemon could rewrite them: the row says
"documented relaxation" so that the price of the grant stays visible.

What it writes: one empty file ``.sandbox-probe-<pid>`` in each of the two private directories and in each
``--relaxed`` directory (removed again), and one attempt to create ``~/.sandbox-probe-<pid>`` that must be
REFUSED (removed again if it was not).
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import socket
import subprocess
import sys

REFUSED = (errno.EROFS, errno.EACCES, errno.EPERM)


def _try_create(directory: str) -> tuple[bool, str]:
    """Create and remove a private empty file. Returns (created, errno name or '')."""
    path = os.path.join(directory, f".sandbox-probe-{os.getpid()}")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        return False, errno.errorcode.get(exc.errno or 0, "OSError")
    os.close(fd)
    os.unlink(path)
    return True, ""


def _run_tool(argv: list[str], timeout: float = 5.0) -> tuple[int, str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C", "HOME": os.path.expanduser("~")}
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if key in os.environ:
            env[key] = os.environ[key]
    try:
        done = subprocess.run(argv, env=env, capture_output=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""
    return done.returncode, done.stdout.decode("utf-8", "replace")


def _bus_path() -> str | None:
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    for part in address.split(","):
        if part.startswith("unix:path="):
            return part[len("unix:path="):]
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return os.path.join(runtime, "bus") if runtime else None


def run_checks(config_dir: str, data_dir: str, relaxed: tuple[str, ...] | list[str] = ()) -> list[tuple[str, str, str, bool]]:
    """Returns ``(state, id, detail, required)`` rows; state is ok, FAIL, warn or skip."""
    rows: list[tuple[str, str, str, bool]] = []

    def add(ok: bool, ident: str, detail: str, required: bool = True) -> None:
        rows.append(("ok" if ok else ("FAIL" if required else "warn"), ident, detail, required))

    # 1. the two private directories stay writable
    for ident, directory in (("config_dir_writable", config_dir), ("data_dir_writable", data_dir)):
        created, err = _try_create(directory)
        add(created, ident, "can create files" if created else f"cannot create files ({err})")

    # 1b. the documented relaxations: granted on purpose, so they must work; only the last two path components
    # are printed (the rest of the path is not needed to recognise "Code/User")
    for index, directory in enumerate(relaxed, 1):
        trimmed = directory.rstrip("/")
        label = "/".join(trimmed.split("/")[-2:])
        created, err = _try_create(directory)
        add(created, f"relaxed_path_{index}",
            f"{label} is writable as granted (documented relaxation: the daemon can rewrite files another program "
            "loads from there, such as VS Code's settings.json and tasks.json)" if created
            else f"{label} is listed in ReadWritePaths but cannot be written ({err}): the feature that needs it will fail",
            required=False)

    # 2. everything else is read-only, but still readable (ProtectSystem=strict, ProtectHome not set)
    home = os.path.expanduser("~")
    created, err = _try_create(home)
    add(not created, "home_is_read_only", f"creating a file in the home directory was refused ({err})" if not created
        else "a file could be created in the home directory: ProtectSystem=strict is NOT in effect")
    try:
        names = os.listdir(home)
        add(True, "home_is_readable", f"{len(names)} entries visible (repositories and VS Code storage must stay readable)")
    except OSError as exc:
        add(False, "home_is_readable", f"cannot list the home directory ({errno.errorcode.get(exc.errno or 0, 'OSError')})")

    # 3. process-level directives
    mask = os.umask(0)
    os.umask(mask)
    add(mask == 0o077, "umask", f"umask is {mask:04o}" + ("" if mask == 0o077 else " (UMask=0077 is NOT in effect)"))
    nnp = None
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as handle:
            for line in handle:
                if line.startswith("NoNewPrivs:"):
                    nnp = line.split(":", 1)[1].strip()
    except OSError:
        pass
    add(nnp == "1", "no_new_privs", f"NoNewPrivs is {nnp}" + ("" if nnp == "1" else " (NoNewPrivileges=yes is NOT in effect)"))

    # 4. the network the daemon needs: loopback TCP works, other address families are refused
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            client.settimeout(2)
            client.connect(server.getsockname())
            add(True, "loopback_tcp", "bind, listen and connect on 127.0.0.1 work")
    except OSError as exc:
        add(False, "loopback_tcp", f"loopback TCP failed ({errno.errorcode.get(exc.errno or 0, 'OSError')})")
    try:
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0)
    except OSError as exc:
        add(True, "other_families_refused", f"AF_NETLINK is refused ({errno.errorcode.get(exc.errno or 0, 'OSError')})")
    except AttributeError:
        rows.append(("skip", "other_families_refused", "AF_NETLINK is not available in this Python", False))
    else:
        sock.close()
        add(False, "other_families_refused", "AF_NETLINK could be opened: RestrictAddressFamilies is NOT in effect")

    # 5. the desktop tools the daemon spawns or talks to (optional: they depend on the session)
    bus = _bus_path()
    if bus is None:
        rows.append(("skip", "session_bus", "no XDG_RUNTIME_DIR in this environment", False))
    else:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(2)
                sock.connect(bus)
            add(True, "session_bus", "the session bus socket accepts connections (notify-send will work)", required=False)
        except OSError as exc:
            add(False, "session_bus", f"cannot connect to the session bus ({errno.errorcode.get(exc.errno or 0, 'OSError')})", required=False)
    rc, out = _run_tool(["pactl", "-f", "json", "list", "source-outputs"])
    if rc == 127:
        rows.append(("skip", "pactl", "pactl is not installed", False))
    else:
        try:
            count = len(json.loads(out)) if rc == 0 else -1
        except (ValueError, TypeError):
            count = -1
        add(count >= 0, "pactl", f"{count} microphone streams listed" if count >= 0 else f"pactl failed (exit {rc})", required=False)
    for tool in ("git", "notify-send"):
        rc, _ = _run_tool([tool, "--version"])
        if rc == 127:
            rows.append(("skip", tool.replace("-", "_"), f"{tool} is not installed", False))
        else:
            add(rc == 0, tool.replace("-", "_"), f"{tool} runs" if rc == 0 else f"{tool} failed (exit {rc})", required=False)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config-dir", required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--relaxed", action="append", default=[], metavar="DIR",
                        help="a ReadWritePaths entry beyond the private directories (repeatable)")
    args = parser.parse_args(argv)
    rows = run_checks(args.config_dir, args.data_dir, args.relaxed)
    for state, ident, detail, _required in rows:
        print(f"{state:4} {ident}: {detail}")
    failed = [ident for state, ident, _d, required in rows if state == "FAIL" and required]
    print("result: " + ("PASS" if not failed else "FAIL (" + ", ".join(failed) + ")"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
