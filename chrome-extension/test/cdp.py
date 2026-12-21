"""Minimal Chrome DevTools Protocol driver over --remote-debugging-pipe (stdlib only).

Why a pipe and not a WebSocket: on branded Chrome >= 137 `--load-extension` is ignored (verified
on 156: not even with --disable-features=DisableLoadExtensionCommandLineSwitch), and the supported
replacement, the CDP method `Extensions.loadUnpacked`, is only available over a pipe together with
--enable-unsafe-extension-debugging. The pipe protocol is trivial: UTF-8 JSON messages terminated
by a NUL byte, fd 3 = Chrome reads, fd 4 = Chrome writes.

Safety: Chrome always runs with a throw-away --user-data-dir (so it never hands off to a running
browser), in its own session/process group; only that process group is ever signalled.
"""
import fcntl
import json
import os
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time

CHROME = "/usr/bin/google-chrome"


class CDPError(Exception):
    pass


def system_snapshot():
    """Load and memory at this instant: the first thing needed to judge a timing flake."""
    try:
        with open("/proc/loadavg") as f:
            load = f.read().split()[:3]
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                if k in ("MemAvailable", "SwapFree", "SwapTotal"):
                    mem[k] = int(v.split()[0]) // 1024
        return "load=%s MemAvailable=%sMB swap_used=%sMB" % ("/".join(load), mem.get("MemAvailable"), mem.get("SwapTotal", 0) - mem.get("SwapFree", 0))
    except (OSError, ValueError):
        return "load=?"


def _move_high(fd):
    new = fcntl.fcntl(fd, fcntl.F_DUPFD, 10)
    os.close(fd)
    return new


class Chrome:
    def __init__(self, headless=True, extra_args=(), profile_parent="/tmp", start_args=("about:blank",), log_path=None, profile=None):
        self.log_path = log_path
        self.owns_profile = profile is None
        self.headless = headless
        self.start_args = list(start_args)
        self.extra_args = list(extra_args)
        if profile is None:
            profile = tempfile.mkdtemp(prefix="kiply-e2e-profile.", dir=profile_parent)
        real = os.path.realpath(profile)
        if real.startswith(os.path.realpath(os.path.expanduser("~/.config"))):
            raise RuntimeError("refusing to use a profile under ~/.config: " + real)
        self.profile = profile
        self.proc = None
        self._w = None  # we write -> Chrome reads
        self._r = None  # Chrome writes -> we read
        self._next_id = 0
        self._id_lock = threading.Lock()
        self._pending = {}  # id -> [Event, response]
        self.events = []  # all CDP events seen (bounded below)
        self.total_events = 0  # events ever received; events_since() stays correct when the list is trimmed
        self._trimmed_events = 0
        self._events_lock = threading.Lock()
        self._reader = None
        self._closed = False
        self._log = None
        self.slow_calls = []  # (method, seconds, system snapshot) of every call that took > 1 s

    # ---- process ----
    def start(self):
        r1, w1 = os.pipe()
        r2, w2 = os.pipe()
        r1, w1, r2, w2 = (_move_high(x) for x in (r1, w1, r2, w2))

        def child_setup():
            os.dup2(r1, 3)
            os.dup2(w2, 4)

        args = [
            CHROME,
            "--user-data-dir=" + self.profile,
            "--remote-debugging-pipe",
            "--enable-unsafe-extension-debugging",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--password-store=basic",
            "--use-mock-keychain",
        ]
        if self.headless:
            args.append("--headless=new")
        args += self.extra_args
        args += self.start_args
        self._log = open(self.log_path, "ab") if self.log_path else None
        log = self._log or subprocess.DEVNULL
        self.proc = subprocess.Popen(
            args,
            preexec_fn=child_setup,
            close_fds=False,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,  # own process group: we can signal exactly our own tree
        )
        os.close(r1)
        os.close(w2)
        self._w, self._r = w1, r2
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        return self

    def pgid(self):
        return self.proc.pid  # start_new_session=True makes the child a group leader

    def alive_pids(self):
        """PIDs still alive in our process group (for the final leak check)."""
        pids = []
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % name) as f:
                    stat = f.read()
                fields = stat[stat.rindex(")") + 2:].split()
                if int(fields[2]) == self.pgid() and fields[0] != "Z":
                    pids.append(int(name))
            except (OSError, ValueError):
                continue
        return pids

    def stop(self, keep_profile=False):
        """Graceful Browser.close, then SIGTERM/SIGKILL of OUR process group only."""
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                self.send("Browser.close", timeout=3)
            except Exception:
                pass
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                pass
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not self.alive_pids():
                break
            try:
                os.killpg(self.pgid(), sig)
            except ProcessLookupError:
                break
            time.sleep(1.5)
        self._closed = True
        for fd in (self._w, self._r):
            try:
                os.close(fd)
            except OSError:
                pass
        if self._log is not None:
            self._log.close()
            self._log = None
        if self.owns_profile and not keep_profile:
            shutil.rmtree(self.profile, ignore_errors=True)

    # ---- protocol ----
    def _read_loop(self):
        try:
            self._read_loop_inner()
        except Exception as exc:  # never let the reader die silently
            import sys
            import traceback

            traceback.print_exc(file=sys.stderr)
            print("CDP reader crashed: %r" % (exc,), file=sys.stderr, flush=True)

    def _read_loop_inner(self):
        buf = b""
        while not self._closed:
            try:
                rl, _, _ = select.select([self._r], [], [], 0.3)
                if not rl:
                    continue
                data = os.read(self._r, 1 << 20)
            except OSError:
                break
            if not data:
                break
            buf += data
            while b"\0" in buf:
                raw, buf = buf.split(b"\0", 1)
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if "id" in msg:
                    slot = self._pending.get(msg["id"])
                    if slot:
                        slot[1] = msg
                        slot[0].set()
                else:
                    with self._events_lock:
                        self.events.append(msg)
                        self.total_events += 1
                        if len(self.events) > 5000:
                            del self.events[:1000]
                            self._trimmed_events += 1000

    def send(self, method, params=None, session=None, timeout=15):
        with self._id_lock:
            self._next_id += 1
            mid = self._next_id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        slot = [threading.Event(), None]
        self._pending[mid] = slot
        started = time.time()
        os.write(self._w, json.dumps(msg).encode() + b"\0")
        if not slot[0].wait(timeout):
            self._pending.pop(mid, None)
            raise CDPError(
                "timeout waiting for %s after %.0f s (reader alive=%s, chrome exit code=%s, %s)"
                % (method, timeout, self._reader.is_alive() if self._reader else None, self.proc.poll() if self.proc else None, system_snapshot())
            )
        self._pending.pop(mid, None)
        took = time.time() - started
        if took > 1.0:
            self.slow_calls.append((method, round(took, 2), system_snapshot()))
        resp = slot[1]
        if "error" in resp:
            raise CDPError("%s: %s" % (method, resp["error"]))
        return resp.get("result", {})

    def events_snapshot(self):
        with self._events_lock:
            return list(self.events)

    def events_since(self, mark):
        """Events received after `mark` (a value of total_events taken earlier)."""
        with self._events_lock:
            return list(self.events[max(mark - self._trimmed_events, 0):])

    # ---- targets ----
    def targets(self):
        return self.send("Target.getTargets")["targetInfos"]

    def find_targets(self, type_=None, url_prefix=None, url_contains=None):
        out = []
        for t in self.targets():
            if type_ and t["type"] != type_:
                continue
            if url_prefix and not t["url"].startswith(url_prefix):
                continue
            if url_contains and url_contains not in t["url"]:
                continue
            out.append(t)
        return out

    def wait_target(self, timeout=15, **kw):
        end = time.time() + timeout
        while time.time() < end:
            found = self.find_targets(**kw)
            if found:
                return found[0]
            time.sleep(0.2)
        return None

    def attach(self, target_id):
        return self.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]

    def detach(self, session):
        try:
            self.send("Target.detachFromTarget", {"sessionId": session}, timeout=5)
        except CDPError:
            pass

    def evaluate(self, session, expression, timeout=20):
        """Evaluate JS (awaiting promises) in a target session; return the JSON-able value."""
        res = self.send(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True, "userGesture": True},
            session=session,
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            d = res["exceptionDetails"]
            raise CDPError("JS exception: %s" % (d.get("exception", {}).get("description") or d.get("text")))
        return res["result"].get("value")

    def create_tab(self, url, new_window=False, background=False):
        return self.send(
            "Target.createTarget",
            {"url": url, "newWindow": new_window, "background": background},
        )["targetId"]

    def close_target(self, target_id):
        try:
            self.send("Target.closeTarget", {"targetId": target_id}, timeout=5)
        except CDPError:
            pass

    def load_extension(self, path):
        return self.send("Extensions.loadUnpacked", {"path": path})["id"]
