#!/usr/bin/env python3
"""End-to-end test of the Kiply GNOME Shell extension in a throw-away headless GNOME Shell.

Run through run-headless.sh. What happens:

  1. a temp tree, two private D-Bus daemons (session + stand-in system bus) and a headless
     `gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x720` are started
     (see shellenv.py: nothing of the real session is reachable);
  2. the extension under test, a test-only helper extension (focus / minimise / input simulation /
     leak detection / panel inspection / main-loop stall probe) and an inert 'user-only' extension are
     installed in the temp XDG_DATA_HOME;
  3. a mock ingest daemon (mock_ingest.py) plays the Kiply daemon;
  4. a GTK4 client (gtk_client.py) opens windows with changing titles;
  5. the scenarios below drive the shell and assert on what the mock daemon received.

Isolation: every scenario starts from the same state (reset()): the extension enabled, the mock daemon
up with the default config and no fault injected, the screen unlocked, exactly two client windows
titled "Kiply Window A" / "Kiply Window B" with A focused, and the extension's last report equal to the
compositor's truth. A scenario may leave anything behind; the next one repairs it.

Timing: the machine is shared, so wall-clock assertions are judged against measured jitter. The helper
extension runs a 100 ms ticker inside the shell and records every tick that was more than 150 ms late
(a blocked main loop or a starved shell); a timing check that fails while such a stall was recorded is
retried, and cadence bounds are widened by the stall that was actually observed in that interval.

Exit status 0 only if every check passed.
"""

import argparse
import datetime
import json
import os
import re
import shlex
import shutil
import signal
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # python -I does not add the script directory

from gi.repository import GLib  # noqa: E402

import static_checks  # noqa: E402
from mock_ingest import MockIngest, valid_pause_body  # noqa: E402
from shellenv import (EXTENSION_UUID, HELPER_UUID, USERONLY_UUID, HarnessError, Sandbox)  # noqa: E402

TOKEN = "ab" * 32
SCREENSAVER = ("org.gnome.Shell.ScreenShield", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver")
REASONS = {"heartbeat", "focus", "title", "windows", "lock", "unlock", "startup", "shutdown"}
CANON = {"A": "Kiply Window A", "B": "Kiply Window B"}
ACTIVE = 1.0   # org.gnome.Shell.Extensions state numbers
INACTIVE = 2.0
LOAD_NOTE = 8.0  # 1-minute load average above which the log mentions that the machine is busy


class TestAbort(Exception):
    """A scenario cannot continue (its precondition failed)."""


class Report:
    def __init__(self):
        self.checks = 0
        self.failures = []
        self.current = ""

    def check(self, cond, message, detail=None):
        self.checks += 1
        if cond:
            print(f"    ok    {message}")
        else:
            text = f"{self.current}: {message}" + (f" -- {detail}" if detail is not None else "")
            self.failures.append(text)
            print(f"    FAIL  {message}" + (f" -- {detail}" if detail is not None else ""))
        return bool(cond)


R = Report()
check = R.check

SCENARIOS = []


def scenario(name, slow=False, needs_shell=True, reset="full"):
    """reset: "full" (clean state incl. the two windows), "shell" (everything but the windows), None."""
    def deco(fn):
        SCENARIOS.append((name, slow, needs_shell, reset if needs_shell else None, fn))
        return fn
    return deco


def wait_until(pred, timeout, interval=0.05):
    """Poll `pred` until it returns something truthy (returned) or `timeout` seconds pass (None)."""
    deadline = time.monotonic() + timeout
    while True:
        value = pred()
        if value:
            return value
        if time.monotonic() >= deadline:
            return None
        time.sleep(interval)


# ---------------------------------------------------------------------------------------- context


def shell_quote(text):
    return shlex.quote(text)


class Ctx:
    def __init__(self, args):
        self.args = args
        self.sb = None
        self.mock = None
        self.mocks = []         # every mock daemon of the run (the final conformance check reads all)
        self.client = None
        self.cur = {}           # client window name -> its current title
        self.dialogs = set()
        self.titles = []        # every window title the test ever used (privacy check on the shell log)
        self.tokens = {TOKEN}   # every token the harness ever wrote to extension.json
        self.installed = False
        self.defaults_disabled = False
        self.log_mark = None
        self.nudges = 0

    # ---- mock daemon helpers
    def new_mock(self, token=None):
        mock = MockIngest(port=0, token=token or TOKEN)
        mock.start()
        self.mocks.append(mock)
        self.tokens.add(mock.token)
        return mock

    def write_config(self, url=None, token=None, raw=None):
        path = os.path.join(self.sb.cfg, "extension.json")
        os.makedirs(self.sb.cfg, exist_ok=True)
        token = token or self.mock.token
        self.tokens.add(token)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(raw if raw is not None else json.dumps({"url": url or self.mock.url, "token": token}))
        os.chmod(path, 0o600)

    def remove_config(self):
        os.unlink(os.path.join(self.sb.cfg, "extension.json"))

    def mark(self):
        return self.mock.count()

    def samples(self, since=0, reasons=None):
        out = self.mock.samples(since)
        return [s for s in out if reasons is None or s["reason"] in reasons]

    def wait_sample(self, pred, timeout=6.0, since=0):
        deadline = time.monotonic() + timeout
        seen = 0
        while True:
            smp = self.mock.samples(since)
            for s in smp[seen:]:
                if pred(s):
                    return s
            seen = len(smp)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    def next_heartbeat(self, since, timeout=9.0):
        return self.wait_sample(lambda s: s["reason"] == "heartbeat", timeout, since)

    def dump(self, since=0):
        base = None
        for s in self.mock.samples(since):
            base = base or s["ts"]
            print(f"      +{s['ts'] - base:7.2f} {s['reason']:9} idle={s['idle_ms']} focus={s['focus'] and s['focus']['title']!r} "
                  f"windows={None if s['windows'] is None else len(s['windows'])}")

    # ---- window helpers
    def truth(self):
        return self.sb.helper_windows()

    def truth_normal(self):
        return {w["id"]: w for w in self.truth() if w["type"] == "NORMAL"}

    def open_window(self, name, title):
        self.titles.append(title)
        self.cur[name] = title
        self.client.send(f"open {name} {shell_quote(title)}")

    def retitle(self, name, title):
        self.titles.append(title)
        self.cur[name] = title
        self.client.send(f"title {name} {shell_quote(title)}")

    def close_window(self, name):
        self.cur.pop(name, None)
        self.client.send(f"close {name}")

    def activate(self, title):
        if not self.sb.helper("Activate", title, sig="s"):
            raise TestAbort(f"no window titled {title!r} to activate")

    def focus(self, name):
        """Give keyboard focus to the client window `name` (by its current title)."""
        self.activate(self.cur[name])

    def nudge(self):
        """Retitle the focused window A with a unique title: an immediate change sample (and so an
        immediate POST result) without waiting for the next heartbeat."""
        self.nudges += 1
        self.retitle("A", f"TT nudge {self.nudges}")

    def close_client(self):
        if self.client:
            self.client.quit()
        self.client = None
        self.cur = {}
        self.dialogs.clear()

    def drop_client(self):
        """Forget the client after the shell it was connected to is gone."""
        if self.client and self.client.proc.poll() is None:
            try:
                os.killpg(self.client.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.client.proc.wait(timeout=5)
        self.client = None
        self.cur = {}
        self.dialogs.clear()

    def wait_state(self, uuid, states, timeout=10.0):
        info = None

        def reached():
            nonlocal info
            info = self.sb.extension_info(uuid)
            return info and info.get("state") in states
        wait_until(reached, timeout, 0.1)
        return info

    def shell_log_since_mark(self):
        return self.sb.shell_log()[self.log_mark or 0:]

    # ---- what the extension reported vs what the compositor says
    def ext_view(self):
        """(focused title, sorted window titles) as of the extension's latest samples.

        Ordered by the collector's own timestamp, not by arrival: the final 'shutdown' sample of a
        disabled instance is flushed from a detached session and may reach the daemon after the
        'startup' sample of the instance that replaced it (GNOME's first-lock rebase). Shutdown
        samples carry no state (focus null, windows []), so they are left out."""
        focus = None
        windows = None
        samples = [s for s in self.mock.samples(0) if s["reason"] != "shutdown"]
        for s in sorted(samples, key=lambda s: s["ts"]):
            focus = s["focus"]["title"] if s["focus"] else None
            if s["windows"] is not None:
                windows = sorted(w["title"] for w in s["windows"])
        return focus, windows

    def truth_view(self):
        wins = self.truth()
        titles = sorted(w["title"] for w in wins if w["type"] == "NORMAL")
        focused = next((w["title"] for w in wins if w["focused"] and w["type"] == "NORMAL"), None)
        return focused, titles

    def last_change_age(self):
        """Seconds since the latest accepted non-heartbeat sample arrived (inf if none)."""
        for rec in reversed(list(self.mock.requests)):
            body = rec["body"]
            if rec["path"] == "/api/ingest/window" and rec["status"] == 200 and body and body["reason"] != "heartbeat":
                return time.time() - rec["recv_ts"]
        return float("inf")

    # ---- jitter evidence
    def stalls(self, t0, t1):
        """Main-loop stalls recorded by the helper's ticker with wall time in [t0, t1]: [(wall, late_s)]."""
        entries = json.loads(self.sb.helper("Stalls"))
        return [(w, late / 1000.0) for w, late in entries if t0 <= w <= t1]

    def max_stall(self, t0, t1):
        return max([late for _w, late in self.stalls(t0, t1)], default=0.0)

    def timed(self, message, attempt_fn, attempts=3, report=None):
        """Run a timing-sensitive check. `attempt_fn()` returns (ok, detail, t0, t1) where [t0, t1] is the
        wall-clock span it measured. A failure while the shell's main loop was observed to stall in that
        span is attributed to machine load and retried (with fresh state); a failure without any stall
        is a real failure at once. `report` replaces check() (used by the harness self-test)."""
        report = report or check
        for attempt in range(1, attempts + 1):
            ok, detail, t0, t1 = attempt_fn()
            if ok:
                return report(True, message + (f" (attempt {attempt}, after load-induced stalls)" if attempt > 1 else ""))
            stalls = self.stalls(t0, t1 + 1.0)
            if not stalls or attempt == attempts:
                note = f"; shell main-loop stalls in the span: {[(round(w % 1000, 1), l) for w, l in stalls]}" if stalls else \
                    "; no main-loop stall was recorded, so this is not load"
                return report(False, message, f"{detail}{note}")
            print(f"    (retrying '{message}': the shell stalled {max(l for _w, l in stalls):.2f} s meanwhile, load {Sandbox.loadavg():.1f})")
            reset(self, windows=True)
        return False


def validate_window(w, where):
    errs = []
    want = {"id": int, "wm_class": (str, type(None)), "app_id": (str, type(None)), "title": str,
            "pid": (int, type(None)), "workspace": (int, type(None)), "minimized": bool}
    for key, typ in want.items():
        if key not in w:
            errs.append(f"{where}: missing {key}")
        elif not isinstance(w[key], typ) or (typ is int and isinstance(w[key], bool)):
            errs.append(f"{where}: {key} has type {type(w[key]).__name__}")
    if isinstance(w.get("title"), str) and len(w["title"]) > 512:
        errs.append(f"{where}: title longer than the contract's 512 characters")
    return errs


def validate_sample(s):
    errs = []
    for key in ("v", "ts", "reason", "locked", "idle_ms", "focus", "windows"):
        if key not in s:
            errs.append(f"missing {key}")
    if errs:
        return errs
    if s["v"] != 1:
        errs.append("v != 1")
    if not isinstance(s["ts"], float):
        errs.append("ts is not a float")
    if s["reason"] not in REASONS:
        errs.append(f"unknown reason {s['reason']}")
    if not isinstance(s["locked"], bool):
        errs.append("locked is not bool")
    if s["idle_ms"] is not None and (not isinstance(s["idle_ms"], int) or not 0 <= s["idle_ms"] <= 7 * 86400 * 1000):
        errs.append("idle_ms invalid")
    if s["focus"] is not None:
        errs += validate_window(s["focus"], "focus")
    if s["windows"] is not None:
        if not isinstance(s["windows"], list):
            errs.append("windows is not a list")
        else:
            if len(s["windows"]) > 300:
                errs.append("more than the contract's 300 windows")
            for i, w in enumerate(s["windows"]):
                errs += validate_window(w, f"windows[{i}]")
            if s["focus"] is not None and s["focus"] not in s["windows"]:
                errs.append("focused window missing from the windows list")
    if s["reason"] == "shutdown" and (s["focus"] is not None or s["windows"] != []):
        errs.append("shutdown sample must have focus null and windows []")
    return errs


def heartbeat_gaps(samples):
    """[(a, b, gap_s)] for heartbeats that directly follow each other (no other sample in between)."""
    return [(a, b, b["ts"] - a["ts"]) for a, b in zip(samples, samples[1:])
            if a["reason"] == "heartbeat" and b["reason"] == "heartbeat"]


# ---------------------------------------------------------------------------------------- fixtures


def ensure_installed(ctx):
    """The extension is copied before the shell starts (the way it is installed). The one scenario that
    studies discovery does the copy itself; every other scenario gets it here, once."""
    if ctx.installed:
        return
    sb = ctx.sb
    if EXTENSION_UUID not in sb.list_extensions():
        sb.reinstall_extension()
        sb.restart_shell()
        ctx.drop_client()
        ctx.defaults_disabled = False
    ctx.installed = True


def ensure_helper(ctx):
    sb = ctx.sb
    info = sb.extension_info(HELPER_UUID)
    if not info or info.get("state") != ACTIVE:
        if not sb.enable_extension(HELPER_UUID):
            raise HarnessError("the test helper extension cannot be enabled")
        info = ctx.wait_state(HELPER_UUID, {ACTIVE}, 10)
        if not info or info.get("state") != ACTIVE:
            raise HarnessError(f"the test helper extension did not become active: {info}")
        def answers():
            try:
                return sb.helper("IdleMs") is not None
            except GLib.Error:
                return False  # the helper has not exported its interface yet
        if not wait_until(answers, 8, 0.1):
            raise HarnessError("the test helper's D-Bus interface does not answer")
    if not ctx.defaults_disabled:
        defaults = json.loads(sb.helper_eval("JSON.stringify(global.settings.get_strv('enabled-extensions'))"))
        for uuid in defaults:
            if uuid not in (HELPER_UUID, EXTENSION_UUID):
                sb.disable_extension(uuid)  # deterministic extension order for the lock tests
        ctx.defaults_disabled = True


def ensure_unlocked(ctx):
    sb = ctx.sb
    state = json.loads(sb.helper("LockState"))
    if state["locked"] or state["active"] or state["mode"] != "user":
        sb.call(*SCREENSAVER, "SetActive", GLib.Variant("(b)", (False,)), None, timeout_ms=15000)
        if not wait_until(lambda: json.loads(sb.helper("LockState"))["mode"] == "user", 8):
            raise TestAbort("cannot unlock the session")


def ensure_mock(ctx):
    mock = ctx.mock
    if not mock.running:
        mock.start()
    mock.force_status = None
    mock.response_delay = 0.0
    mock.paused_until = None
    ctx.write_config()


def ensure_extension(ctx):
    sb = ctx.sb
    other = sb.extension_info(USERONLY_UUID)
    if other and other.get("state") == ACTIVE:
        sb.disable_extension(USERONLY_UUID)
    info = sb.extension_info()
    if not info or info.get("state") != ACTIVE:
        sb.enable_extension()
        info = ctx.wait_state(EXTENSION_UUID, {ACTIVE}, 10)
    if not info or info.get("state") != ACTIVE or info.get("error"):
        raise TestAbort(f"the extension is not active: {info and (info.get('state'), info.get('error'))}")


def ensure_windows(ctx):
    """Exactly two client windows with the canonical titles, A focused, no dialogs."""
    sb = ctx.sb
    if ctx.client is None or ctx.client.proc.poll() is not None:
        ctx.drop_client()
        ctx.client = sb.start_client()
    for name in sorted(ctx.dialogs):
        ctx.client.send(f"close {name}")
    ctx.dialogs.clear()
    for name, title in CANON.items():
        if name not in ctx.cur:
            ctx.open_window(name, title)
        elif ctx.cur[name] != title:
            ctx.retitle(name, title)
    if not wait_until(lambda: ctx.truth_view()[1] == sorted(CANON.values()), 10):
        raise TestAbort(f"the compositor does not show the canonical windows: {ctx.truth_view()}")
    # A new Wayland window is not always ready to take focus the instant it exists, and a window that
    # maps late can take focus away again: ask until A has held focus for a full second.
    deadline = time.monotonic() + 15
    held_since = None
    while True:
        if ctx.truth_view()[0] == CANON["A"]:
            held_since = held_since or time.monotonic()
            if time.monotonic() - held_since >= 1.0:
                break
            time.sleep(0.1)
            continue
        held_since = None
        if time.monotonic() > deadline:
            raise TestAbort(f"window A did not take focus: {ctx.truth_view()}")
        ctx.activate(CANON["A"])
        wait_until(lambda: ctx.truth_view()[0] == CANON["A"], 0.6, 0.05)


def sync(ctx, timeout=20.0):
    """Wait until the extension's last report equals the compositor's truth and its change samples
    have settled, so a scenario starts from reported, quiet state."""
    if ctx.ext_view()[1] is None:
        # The current daemon has never been given a window list (a freshly started mock; the periodic
        # refresh is up to 30 s away): a new extension instance reports it in its startup sample.
        restart_extension(ctx)

    def settled():
        return ctx.ext_view() == ctx.truth_view() and ctx.last_change_age() > 1.3
    if not wait_until(settled, timeout, 0.1):
        raise TestAbort(f"the extension's view never matched the compositor: reported {ctx.ext_view()}, "
                        f"truth {ctx.truth_view()}")


def reset(ctx, windows=True):
    ensure_installed(ctx)
    ensure_helper(ctx)
    ensure_unlocked(ctx)
    ensure_mock(ctx)
    ensure_extension(ctx)
    if ctx.log_mark is None:
        ctx.log_mark = len(ctx.sb.shell_log())
    if windows:
        ensure_windows(ctx)
        sync(ctx)


def restart_extension(ctx, wait_startup=True):
    """disable + enable: a fresh extension instance (fresh indicator state)."""
    sb = ctx.sb
    sb.disable_extension()
    ctx.wait_state(EXTENSION_UUID, {INACTIVE}, 5)
    m = ctx.mark()
    sb.enable_extension()
    info = ctx.wait_state(EXTENSION_UUID, {ACTIVE}, 10)
    if not info or info.get("state") != ACTIVE:
        raise TestAbort("the extension did not come back")
    if wait_startup and ctx.wait_sample(lambda s: s["reason"] == "startup", 6, since=m) is None:
        raise TestAbort("no startup sample after enabling")
    return m


# ---------------------------------------------------------------------------------------- panel helpers


def panel(ctx):
    return json.loads(ctx.sb.helper("PanelState"))


def level_of(state):
    match = re.search(r"kiply-(\w+)", state.get("iconClass") or "")
    return match.group(1) if match else None


def wait_level(ctx, want, timeout=8.0):
    def reached():
        st = panel(ctx)
        return st if st.get("present") and level_of(st) == want else None
    return wait_until(reached, timeout, 0.1)


def headline(state):
    return state["items"][0]["label"]


def last_error_line(state):
    item = state["items"][1]
    return item["label"] if item["visible"] else None


def item(state, label):
    return next((i for i in state["items"] if i["label"] == label), None)


# ---------------------------------------------------------------------------------------- scenarios


@scenario("static_validation", needs_shell=False)
def static_validation(ctx):
    static_checks.run(check)


@scenario("discovery_needs_restart", reset=None)
def discovery_needs_restart(ctx):
    """Answer: does a running GNOME Shell 51 notice a freshly copied extension? (it must not touch the real one)."""
    sb = ctx.sb
    if ctx.installed:
        raise TestAbort("this scenario needs a shell that started without the extension; run it first or alone")
    check(EXTENSION_UUID not in sb.list_extensions(), "precondition: not installed yet")
    sb.reinstall_extension()
    time.sleep(2.5)
    check(EXTENSION_UUID not in sb.list_extensions(), "a running shell does NOT discover an extension copied after startup")
    check(sb.enable_extension(EXTENSION_UUID) is False, "org.gnome.Shell.Extensions.EnableExtension returns false for it")
    # Writing enabled-extensions directly does not help either: only discovered extensions are loaded.
    sb.enable_extension(HELPER_UUID)
    time.sleep(0.5)
    sb.helper_eval("global.settings.set_strv('enabled-extensions', "
                   f"[...global.settings.get_strv('enabled-extensions'), '{EXTENSION_UUID}']); 1")
    time.sleep(2)
    check(EXTENSION_UUID not in sb.list_extensions(), "adding it to enabled-extensions live does not load it either")
    sb.restart_shell()  # == log out + log in on Wayland
    ctx.installed = True
    ctx.defaults_disabled = False
    ctx.drop_client()
    info = sb.extension_info()
    check(info is not None and not info.get("error"), "after the shell restarts it is discovered without errors", info and info.get("error"))
    check(info is not None and info.get("state") in (INACTIVE, 6.0), "state is INACTIVE/INITIALIZED (loaded but not enabled)", info and info.get("state"))


@scenario("setup", reset=None)
def setup(ctx):
    sb = ctx.sb
    ensure_installed(ctx)
    ensure_helper(ctx)
    check(sb.extension_info(HELPER_UUID).get("state") == ACTIVE, "test helper enabled")
    defaults = json.loads(sb.helper_eval("JSON.stringify(global.settings.get_strv('enabled-extensions'))"))
    print(f"    (enabled-extensions of this shell now: {defaults})")
    ensure_unlocked(ctx)
    ensure_mock(ctx)
    ctx.log_mark = len(sb.shell_log())
    if sb.extension_info().get("state") == ACTIVE:
        sb.disable_extension()
        ctx.wait_state(EXTENSION_UUID, {INACTIVE}, 5)
    m = ctx.mark()
    check(sb.enable_extension(EXTENSION_UUID), "extension enabled through org.gnome.Shell.Extensions")
    info = ctx.wait_state(EXTENSION_UUID, {ACTIVE}, 10)
    check(info and info.get("state") == ACTIVE and not info.get("error"), "extension state ACTIVE, no error",
          info and (info.get("state"), info.get("error")))
    check(ctx.wait_sample(lambda s: s["reason"] == "startup", 6, since=m) is not None, "the first sample is posted")


@scenario("startup_sample")
def startup_sample(ctx):
    sb = ctx.sb
    sb.disable_extension()
    ctx.wait_state(EXTENSION_UUID, {INACTIVE}, 5)
    m = ctx.mark()
    sb.enable_extension()
    s = ctx.wait_sample(lambda s: s["reason"] == "startup", 6, since=m)
    if not check(s is not None, "a 'startup' sample arrives right after enabling"):
        raise TestAbort("no startup sample")
    check(not validate_sample(s), "startup sample conforms to the contract", validate_sample(s))
    check(abs(s["ts"] - time.time()) < 5, "ts is the collector's UNIX time in seconds", s["ts"] - time.time())
    check(s["windows"] is not None, "startup sample carries the window list")
    check(isinstance(s["idle_ms"], int), "idle_ms is an integer from the idle monitor", s["idle_ms"])
    check(s["locked"] is False, "not locked")
    check(s["focus"] is not None and s["focus"]["title"] == CANON["A"], "startup sample names the focused window", s["focus"])
    rec = next(r for r in ctx.mock.requests[m:] if r["body"] and r["body"]["reason"] == "startup")
    check(rec["path"] == "/api/ingest/window", "POST /api/ingest/window")
    check(rec["token"] == ctx.mock.token, "X-Kiply-Token header carries the token from extension.json")
    check((rec["content_type"] or "").startswith("application/json"), "Content-Type: application/json", rec["content_type"])


@scenario("window_list", reset="shell")
def window_list(ctx):
    ctx.close_client()
    if not wait_until(lambda: not ctx.truth_normal(), 8):
        raise TestAbort("windows of the previous client did not go away")
    wait_until(lambda: ctx.ext_view()[1] == [], 10)
    ctx.client = ctx.sb.start_client()
    m = ctx.mark()
    ctx.open_window("A", CANON["A"])
    ctx.open_window("B", CANON["B"])
    s = ctx.wait_sample(lambda s: s["windows"] and set(CANON.values()) <= {w["title"] for w in s["windows"]}, 10, since=m)
    if not check(s is not None, "both new windows show up in a 'windows' sample"):
        raise TestAbort("windows not reported")
    check(s["reason"] in ("windows", "focus"), "reported through a change sample", s["reason"])
    truth = ctx.truth_normal()
    mine = {w["id"]: w for w in s["windows"]}
    check(set(mine) == set(truth), "reported ids == the compositor's NORMAL windows", (sorted(mine), sorted(truth)))
    for wid, w in mine.items():
        t = truth.get(wid, {})
        check(w["title"] == t.get("title") and w["wm_class"] == t.get("wm_class") and w["app_id"] == t.get("app_id") and
              w["pid"] == t.get("pid") and w["workspace"] == t.get("workspace") and w["minimized"] == t.get("minimized"),
              f"window {w['title']!r}: all fields match the compositor", (w, t))
    check(all(w["app_id"] == "org.kiply.TestClient" and w["pid"] == ctx.client.proc.pid for w in mine.values()),
          "app_id (GApplication id) and pid are reported")


@scenario("focus_changes")
def focus_changes(ctx):
    ids = {w["title"]: wid for wid, w in ctx.truth_normal().items()}
    for target in (CANON["B"], CANON["A"], CANON["B"]):
        m = ctx.mark()
        t0 = time.time()
        ctx.activate(target)
        s = ctx.wait_sample(lambda s, t=target: s["focus"] and s["focus"]["title"] == t, 5, since=m)
        if not check(s is not None, f"focus -> {target!r} reported"):
            continue
        check(s["reason"] == "focus", "reason is 'focus'", s["reason"])
        check(s["windows"] is None, "unchanged window list is sent as null")
        check(s["focus"]["id"] == ids[target], "focus.id is the window id")
        truth = [w for w in ctx.truth() if w["focused"]]
        check(len(truth) == 1 and truth[0]["id"] == s["focus"]["id"], "agrees with the compositor's focus window")
        latency = s["ts"] - t0
        allow = ctx.max_stall(t0, s["ts"] + 1)
        check(latency < 2.0 + allow, f"reported within 2 s (+{allow:.2f} s of measured stall)", round(latency, 2))


def jpeg_size(data):
    """(width, height) from the frame header of a JPEG, or None."""
    if len(data) < 4 or data[:3] != b"\xff\xd8\xff" or data[-2:] != b"\xff\xd9":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + length
    return None


@scenario("screenshot_on_request")
def screenshot_on_request(ctx):
    import base64
    ctx.activate(CANON["A"])
    if not ctx.wait_sample(lambda s: s["focus"] and s["focus"]["title"] == CANON["A"], 5):
        raise TestAbort("window A did not get the focus")
    ids = {w["title"]: wid for wid, w in ctx.truth_normal().items()}
    sid = "5c" * 12
    state = {"asked": 0}

    def ask(body, window=None):
        f = body.get("focus")
        if not f or state["asked"]:
            return None
        state["asked"] += 1
        return {"id": sid, "window_id": str(window if window is not None else f["id"]), "max_width": 640,
                "quality": 70, "thumb_width": 160, "thumb_quality": 60}

    try:
        m = ctx.mark()
        ctx.mock.screenshot_request = ask
        got = wait_until(lambda: ctx.mock.screenshots(m), 10)
        if not check(bool(got), "the focused window's screenshot is sent after a request"):
            raise TestAbort("no screenshot upload")
        rec = got[0]
        body = rec["body"] or {}
        check(rec["token"] == ctx.mock.token, "sent with the ingest token")
        check(body.get("id") == sid and body.get("window_id") == str(ids[CANON["A"]]),
              "it answers the request, for the focused window", {k: body.get(k) for k in ("id", "window_id")})
        full = base64.b64decode(body.get("full") or "")
        thumb = base64.b64decode(body.get("thumb") or "")
        fs, ts = jpeg_size(full), jpeg_size(thumb)
        check(fs is not None and 0 < fs[0] <= 640, "full: a JPEG at most 640 px wide", fs)
        check(ts is not None and 0 < ts[0] <= 160, "thumb: a JPEG at most 160 px wide", ts)
        check(len(full) < 512 * 1024 and len(thumb) < 64 * 1024, "small files", (len(full), len(thumb)))
        time.sleep(1.0)
        check(len(ctx.mock.screenshots(m)) == 1, "exactly one upload per request")

        # a request for a window that is not the focused one: nothing is taken
        state["asked"] = 0
        m = ctx.mark()
        ctx.mock.screenshot_request = lambda body: ask(body, window=ids[CANON["B"]])
        wait_until(lambda: state["asked"], 6)
        time.sleep(2.0)
        check(state["asked"] == 1 and not ctx.mock.screenshots(m), "no screenshot of a window that is not in front")

        # a request whose window changed title meanwhile: nothing is taken
        state["asked"] = 0
        m = ctx.mark()

        def ask_then_retitle(body):
            req = ask(body)
            if req is not None:
                ctx.retitle("A", CANON["A"] + " (changed)")
                time.sleep(0.5)  # the answer arrives after the window has its new title
            return req
        ctx.mock.screenshot_request = ask_then_retitle
        wait_until(lambda: state["asked"], 6)
        time.sleep(2.0)
        shots = ctx.mock.screenshots(m)
        check(not shots, "no screenshot once the title changed after the sample", len(shots))
    finally:
        ctx.mock.screenshot_request = None
        if ctx.cur.get("A") != CANON["A"]:
            ctx.retitle("A", CANON["A"])


@scenario("title_changes")
def title_changes(ctx):
    # focused window: immediate
    m = ctx.mark()
    ctx.retitle("A", "Kiply Window A v2")
    s = ctx.wait_sample(lambda s: s["focus"] and s["focus"]["title"] == "Kiply Window A v2", 3.5, since=m)
    if check(s is not None, "title change of the focused window reported within 3.5 s"):
        check(s["reason"] == "title", "reason is 'title'", s["reason"])
        check(s["windows"] is not None and "Kiply Window A v2" in [w["title"] for w in s["windows"]],
              "the changed title is also in the window list")

    # not focused: no immediate sample, picked up by the next heartbeat as a list change
    state = {"n": 0}

    def background_title():
        state["n"] += 1
        title = f"Kiply Window B v{state['n'] + 1}"
        if ctx.cur["B"] != CANON["B"]:
            ctx.retitle("B", CANON["B"])
            sync(ctx)
        hb = ctx.next_heartbeat(ctx.mark(), 9)  # right after a heartbeat the next one is ~5 s away
        t0 = time.time()
        m = ctx.mark()
        ctx.retitle("B", title)
        time.sleep(2.0)
        early = ctx.samples(m)
        t1 = time.time()
        state["m"], state["title"] = m, title
        ok = hb is not None and len(early) == 0
        return ok, [s["reason"] for s in early] if hb else "no heartbeat to synchronise on", t0, t1

    ctx.timed("title change of a background window does not trigger an immediate sample", background_title)
    title = state["title"]
    s = ctx.wait_sample(lambda s: s["windows"] and title in [w["title"] for w in s["windows"]], 9, since=state["m"])
    if check(s is not None, "the next heartbeat carries the updated window list"):
        check(s["reason"] == "windows", "reason is 'windows'", s["reason"])


@scenario("minimize")
def minimize(ctx):
    a, b = CANON["A"], CANON["B"]
    m = ctx.mark()
    ctx.sb.helper("Minimize", b, sig="s")
    s = ctx.wait_sample(lambda s: s["windows"] and any(w["title"] == b and w["minimized"] for w in s["windows"]), 5, since=m)
    check(s is not None, "minimised window stays in the list with minimized=true")
    if s:
        check(s["reason"] == "windows", "reason is 'windows'", s["reason"])
    m = ctx.mark()
    ctx.sb.helper("Unminimize", b, sig="s")
    s = ctx.wait_sample(lambda s: s["windows"] and any(w["title"] == b and not w["minimized"] for w in s["windows"]), 5, since=m)
    check(s is not None, "restored window reported with minimized=false")
    ctx.activate(a)
    sync(ctx)
    m = ctx.mark()
    ctx.sb.helper("Minimize", a, sig="s")
    s = ctx.wait_sample(lambda s: s["windows"] and any(w["title"] == a and w["minimized"] for w in s["windows"]), 5, since=m)
    if check(s is not None, "minimising the focused window is reported"):
        check(s["focus"] is None or s["focus"]["title"] != a, "focus moves away from the minimised window", s["focus"])
    ctx.activate(a)  # unminimises and focuses
    s = ctx.wait_sample(lambda s: s["focus"] and s["focus"]["title"] == a and not s["focus"]["minimized"], 5, since=m)
    check(s is not None, "window restored and focused again")


@scenario("dialog_attributed_to_parent")
def dialog_attributed_to_parent(ctx):
    a, b = CANON["A"], CANON["B"]
    ctx.activate(b)
    sync(ctx)
    m = ctx.mark()
    ctx.titles.append("TT Dialog D")
    ctx.client.send("dialog D A 'TT Dialog D'")
    ctx.dialogs.add("D")
    if not wait_until(lambda: any(w["title"] == "TT Dialog D" for w in ctx.truth()), 5):
        raise TestAbort("the dialog did not appear")
    ctx.activate("TT Dialog D")
    s = ctx.wait_sample(lambda s: s["focus"] and s["focus"]["title"] == a, 5, since=m)
    truth = {w["title"]: w for w in ctx.truth()}
    check("TT Dialog D" in truth and truth["TT Dialog D"]["type"] == "MODAL_DIALOG", "precondition: the compositor sees a MODAL_DIALOG",
          truth.get("TT Dialog D", {}).get("type"))
    check(truth.get("TT Dialog D", {}).get("focused"), "precondition: the dialog has keyboard focus")
    check(s is not None, "focus on a dialog is attributed to its parent window")
    time.sleep(1.2)
    seen = [w["title"] for smp in ctx.samples(m) for w in (smp["windows"] or [])]
    check("TT Dialog D" not in seen, "dialogs (non-NORMAL windows) never appear in the window list")
    ctx.client.send("close D")
    ctx.dialogs.discard("D")


@scenario("window_close")
def window_close(ctx):
    m = ctx.mark()
    ctx.close_window("B")
    s = ctx.wait_sample(lambda s: s["windows"] is not None and CANON["B"] not in [w["title"] for w in s["windows"]]
                        and len(s["windows"]) >= 1, 6, since=m)
    check(s is not None, "closing a window removes it from the list")
    if s:
        check(s["reason"] in ("windows", "focus", "title"), "reported through a change sample", s["reason"])


@scenario("change_debounce")
def change_debounce(ctx):
    m = ctx.mark()
    n = 12
    t0 = time.monotonic()
    for i in range(n):
        ctx.retitle("A", f"TT burst {i}")
        time.sleep(0.05)
    burst_s = time.monotonic() - t0
    final = f"TT burst {n - 1}"
    ctx.wait_sample(lambda s: s["focus"] and s["focus"]["title"] == final, 6, since=m)
    time.sleep(1.0)
    changes = [s for s in ctx.samples(m) if s["reason"] != "heartbeat"]
    # one change sample per 500 ms at most: a slow burst legitimately produces more of them
    limit = int(burst_s / 0.5) + 2
    check(1 <= len(changes) <= limit, f"{n} title changes within {burst_s:.1f} s are coalesced into at most {limit} samples", len(changes))
    gaps = [b["ts"] - a["ts"] for a, b in zip(changes, changes[1:])]
    check(all(g >= 0.45 for g in gaps), "change samples are at least ~500 ms apart", [round(g, 3) for g in gaps])
    check(bool(changes) and changes[-1]["focus"]["title"] == final, "the last sample carries the final title")


@scenario("idle_time")
def idle_time(ctx):
    sb = ctx.sb
    m = ctx.mark()
    t_input = time.time()
    sb.helper("SimulateActivity")
    ctx.nudge()
    title = ctx.cur["A"]
    s = ctx.wait_sample(lambda s: s["focus"] and s["focus"]["title"] == title, 5, since=m)
    if check(s is not None, "sample after simulated input"):
        bound = (s["ts"] - t_input) * 1000 + 300
        check(s["idle_ms"] is not None and 0 <= s["idle_ms"] <= bound,
              "idle_ms is at most the time since the input: it was reset (Mutter idle monitor)", (s["idle_ms"], round(bound)))
    beats = []
    m = ctx.mark()
    while len(beats) < 2:
        b = ctx.wait_sample(lambda x: x["reason"] == "heartbeat" and x not in beats, 10, since=m)
        if b is None:
            break
        beats.append(b)
        t_read = time.time()
        truth_idle = sb.helper("IdleMs")
        # the idle time the monitor had at the moment of the sample: undo the delay since then
        at_sample = truth_idle - (t_read - b["ts"]) * 1000
        check(abs(at_sample - b["idle_ms"]) < 350, "heartbeat idle_ms matches the shell's idle monitor at that instant",
              (round(at_sample), b["idle_ms"]))
        m = ctx.mark()
    if check(len(beats) == 2, "two heartbeats observed"):
        grew = beats[1]["idle_ms"] - beats[0]["idle_ms"]
        elapsed = (beats[1]["ts"] - beats[0]["ts"]) * 1000
        check(abs(grew - elapsed) < 350, "idle_ms grows exactly as fast as the collector clock between heartbeats (no input)",
              (grew, round(elapsed)))


@scenario("heartbeat_cadence", slow=True)
def heartbeat_cadence(ctx):
    sb = ctx.sb
    load0 = sb.loadavg()
    cpu0, wait0 = sb.shell_schedstat()
    t0 = time.time()
    m = ctx.mark()
    time.sleep(41)
    t1 = time.time()
    cpu1, wait1 = sb.shell_schedstat()
    allsamples = ctx.samples(m)
    beats = [s for s in allsamples if s["reason"] == "heartbeat"]
    others = [s["reason"] for s in allsamples if s["reason"] != "heartbeat"]
    stalls = ctx.stalls(t0, t1)
    print(f"    evidence: load {load0:.1f} -> {sb.loadavg():.1f}; shell cpu {cpu1 - cpu0:.2f} s, "
          f"run-queue wait {wait1 - wait0:.3f} s; main-loop stalls >150 ms: {len(stalls)} "
          f"(worst {max([late for _w, late in stalls], default=0):.2f} s)")
    check(len(beats) >= 7, "at least 7 heartbeats in 41 s", len(beats))
    bad = []
    for a, b, gap in heartbeat_gaps(allsamples):
        allow = ctx.max_stall(a["ts"] - 1.0, b["ts"] + 1.0)
        if not 4.6 - allow <= gap <= 5.4 + allow:
            bad.append((round(gap, 2), f"allowed {4.6 - allow:.2f}..{5.4 + allow:.2f}"))
    gaps = [round(g, 2) for _a, _b, g in heartbeat_gaps(allsamples)]
    check(gaps and not bad, "heartbeat cadence is 5 s on the collector's clock (bounds widened only by the measured stall)",
          {"outside": bad, "gaps": gaps})
    if not stalls:
        check(all(4.9 <= g <= 5.1 for g in gaps), "with no stall at all the cadence is within 5 s +- 0.1", gaps)
    check(all(b["focus"] is not None for b in beats), "every heartbeat carries the focused window")
    with_windows = [b for b in beats if b["windows"] is not None]
    check(1 <= len(with_windows) <= 3, "the full window list is refreshed every ~30 s, not on every heartbeat", len(with_windows))
    refresh_gaps = [b["ts"] - a["ts"] for a, b in zip(with_windows, with_windows[1:])]
    allow = max([ctx.max_stall(a["ts"], b["ts"] + 1) for a, b in zip(with_windows, with_windows[1:])], default=0.0)
    check(all(29.0 - allow <= g <= 36.0 + allow for g in refresh_gaps), "refresh interval is 30-35 s", refresh_gaps)
    check(others == [], "no spurious change samples while nothing happens", others)


@scenario("heartbeat_survives_stall")
def heartbeat_survives_stall(ctx):
    """Block the shell's main loop for 3 s (what a starved shell looks like from inside): the heartbeat must be
    late by about that much, once, and then return to its 5 s cadence without a catch-up burst or a loss."""
    sb = ctx.sb
    ctx.next_heartbeat(ctx.mark(), 9)
    t0 = time.time()
    m = ctx.mark()
    sb.helper("BlockLoop", 3000, sig="x")
    t1 = time.time()
    stalls = ctx.stalls(t0, t1 + 1)
    check(any(late >= 2.5 for _w, late in stalls), "the stall probe inside the shell sees the 3 s block", stalls)
    time.sleep(16)
    got = ctx.samples(m)
    beats = [s for s in got if s["reason"] == "heartbeat"]
    gaps = [round(b["ts"] - a["ts"], 2) for a, b in zip(beats, beats[1:])]
    print(f"    evidence: heartbeat gaps around a 3 s block of the main loop: {gaps} "
          "(one gap carries the block; a gap right after it can be short because GLib derives the next "
          "expiry from the start of the loop iteration that dispatched the late timer)")
    check(len(beats) >= 3, "heartbeats resume after the stall", len(beats))
    check(not gaps or min(gaps) >= 1.5, "no catch-up burst: heartbeats are never closer than 1.5 s", gaps)
    check(not gaps or max(gaps) <= 5.4 + 3.2, "no heartbeat is lost: the gap over the stall is at most 5 s + the block", gaps)
    check(len(gaps) < 2 or 4.6 <= gaps[-1] <= 5.4, "the cadence is back to 5 s after the stall", gaps)
    ts = [s["ts"] for s in got]
    check(len(set(ts)) == len(ts), "no duplicated samples")


@scenario("harness_timing_selftest")
def harness_timing_selftest(ctx):
    """The jitter machinery the other scenarios lean on: a timing failure that coincides with a recorded
    main-loop stall is retried (load), one without a stall is a real failure, and a failure that keeps
    coinciding with stalls is eventually reported."""
    sb = ctx.sb
    seen = []

    def reporter(cond, message, detail=None):
        seen.append((bool(cond), message, detail))
        return bool(cond)

    calls = []

    def flaky():
        calls.append(1)
        t0 = time.time()
        if len(calls) == 1:
            sb.helper("BlockLoop", 400, sig="x")  # a stall inside the measured span
            return False, "slow first attempt", t0, time.time()
        return True, None, t0, time.time()
    ok = ctx.timed("flaky", flaky, report=reporter)
    check(ok and len(calls) == 2 and seen[-1][0], "a failure that coincides with a stall is retried, and then passes", (calls, seen))

    seen.clear()
    calls.clear()

    def real_failure():
        calls.append(1)
        t0 = time.time()
        time.sleep(0.3)
        return False, "wrong value", t0, time.time()
    ok = ctx.timed("steady", real_failure, report=reporter)
    check(not ok and len(calls) == 1 and "not load" in str(seen[-1][2]),
          "a failure with no stall recorded is reported at once, labelled 'not load'", (calls, seen))

    seen.clear()
    calls.clear()

    def always_stalls():
        calls.append(1)
        t0 = time.time()
        sb.helper("BlockLoop", 400, sig="x")
        return False, "stalled every time", t0, time.time()
    ok = ctx.timed("doomed", always_stalls, attempts=2, report=reporter)
    check(not ok and len(calls) == 2 and "stalls" in str(seen[-1][2]),
          "a failure that keeps coinciding with stalls is reported after the last attempt, with the stalls", (calls, seen))
    check(max(ctx.max_stall(time.time() - 60, time.time()), 0) >= 0.2, "the probe measured the 400 ms blocks")


@scenario("lock_unlock")
def lock_unlock(ctx):
    sb = ctx.sb
    m = ctx.mark()
    sb.call(*SCREENSAVER, "Lock", None, None, timeout_ms=15000)

    def locked_state():
        st = json.loads(sb.helper("LockState"))
        return st if st["locked"] and st["active"] and st["mode"] == "unlock-dialog" else None
    state = wait_until(locked_state, 8)
    check(state is not None, "precondition: the shell reports a locked session", json.loads(sb.helper("LockState")))
    s = ctx.wait_sample(lambda s: s["locked"] is True, 6, since=m)
    if check(s is not None, "locking the screen is reported with locked=true"):
        check(s["reason"] == "lock", "reason is 'lock'", s["reason"])
    hb = ctx.wait_sample(lambda s: s["reason"] == "heartbeat" and s["locked"], 9, since=m)
    check(hb is not None, "heartbeats keep flowing (locked=true) while the screen is locked")
    m = ctx.mark()
    sb.call(*SCREENSAVER, "SetActive", GLib.Variant("(b)", (False,)), None, timeout_ms=15000)
    s = ctx.wait_sample(lambda s: s["locked"] is False, 6, since=m)
    if check(s is not None, "unlocking is reported with locked=false"):
        check(s["reason"] == "unlock", "reason is 'unlock'", s["reason"])
    check(wait_until(lambda: json.loads(sb.helper("LockState"))["mode"] == "user", 5) is not None, "session back in user mode")


@scenario("lock_with_extension_rebase")
def lock_with_extension_rebase(ctx):
    """An earlier extension that is not lock-screen capable makes GNOME Shell disable()+enable() ours on lock."""
    sb = ctx.sb
    sb.disable_extension(EXTENSION_UUID)
    ctx.wait_state(EXTENSION_UUID, {INACTIVE}, 5)
    sb.enable_extension(USERONLY_UUID)
    ctx.wait_state(USERONLY_UUID, {ACTIVE}, 5)
    sb.enable_extension(EXTENSION_UUID)
    if ctx.wait_state(EXTENSION_UUID, {ACTIVE}, 10).get("state") != ACTIVE:
        raise TestAbort("the extension did not re-enable")
    time.sleep(1.0)
    leak0 = json.loads(sb.helper("LeakReport"))
    n0 = len(leak0["handlers"])
    panel0 = panel(ctx)
    m = ctx.mark()
    sb.call(*SCREENSAVER, "Lock", None, None, timeout_ms=15000)

    def rebased():
        seq = [(s["reason"], s["locked"]) for s in ctx.samples(m)]
        return seq if ("shutdown", True) in seq and ("startup", True) in seq else None
    seq = wait_until(rebased, 8) or [(s["reason"], s["locked"]) for s in ctx.samples(m)]
    time.sleep(1.0)
    seq = [(s["reason"], s["locked"]) for s in ctx.samples(m)]
    print(f"    (samples around the lock: {seq})")
    check(("shutdown", True) in seq and ("startup", True) in seq, "GNOME rebased the extension: a shutdown and a startup sample, both locked=true (arrival order is not guaranteed)")
    check(seq.count(("startup", True)) == 1 and seq.count(("shutdown", True)) == 1, "exactly one rebase (no duplicate instances)")
    leak1 = json.loads(sb.helper("LeakReport"))
    check(len(leak1["handlers"]) == n0, "no duplicated signal handlers after the rebase", (n0, len(leak1["handlers"])))
    check(len(leak1["sources"]) <= 2, "one heartbeat source (+ at most one pending change timer)", leak1["sources"])
    panel1 = panel(ctx)
    check(panel1.get("present") and panel1["rightBoxChildren"] == panel0["rightBoxChildren"],
          "exactly one indicator after the rebase (the old one was destroyed)", (panel0.get("rightBoxChildren"), panel1.get("rightBoxChildren")))
    check(panel1.get("present") and panel1["containerVisible"] is False, "the indicator is hidden while the session is locked")
    hb = ctx.wait_sample(lambda s: s["reason"] == "heartbeat" and s["locked"], 9, since=m)
    check(hb is not None, "collector keeps running after the rebase")
    m = ctx.mark()
    sb.call(*SCREENSAVER, "SetActive", GLib.Variant("(b)", (False,)), None, timeout_ms=15000)
    s = ctx.wait_sample(lambda s: s["locked"] is False, 6, since=m)
    check(s is not None, "unlock reported after the rebase", s and s["reason"])
    check(wait_until(lambda: panel(ctx).get("containerVisible") is True, 5) is not None, "the indicator is visible again after unlock")
    sb.disable_extension(USERONLY_UUID)


@scenario("outage_and_recovery")
def outage_and_recovery(ctx):
    m = ctx.mark()
    log0 = len(ctx.sb.shell_log())
    ctx.mock.stop()
    t_down = time.time()
    ctx.activate(CANON["B"])
    time.sleep(1.5)
    ctx.retitle("B", "TT outage title")
    time.sleep(3.0)
    ctx.activate(ctx.cur["A"])
    time.sleep(3.0)
    ctx.retitle("A", "TT outage title 2")
    time.sleep(8.0)
    check(time.time() - t_down > 14, "outage lasted > 14 s")
    t_up = time.time()
    ctx.mock.start()
    after = wait_until(lambda: [s for s in ctx.samples(m) if s["ts"] > t_up + 1.0] or None, 25)
    time.sleep(1.0)
    got = ctx.samples(m)  # this scenario's samples only: earlier ones may legitimately be out of order (rebase)
    ts = [s["ts"] for s in got]
    check(ts == sorted(ts), "samples arrive in ts order (queued samples flushed oldest first)")
    during = [s for s in got if t_down < s["ts"] < t_up]
    check(len(during) >= 6, "samples generated during the outage were delivered afterwards", len(during))
    reasons = {s["reason"] for s in during}
    check({"focus", "title", "heartbeat"} <= reasons, "outage samples include focus, title and heartbeat", reasons)
    check(len(set(ts)) == len(ts), "no duplicated samples")
    worst = []
    for x, y in zip(got, got[1:]):
        if y["ts"] > t_down - 1:
            allow = ctx.max_stall(x["ts"] - 1.0, y["ts"] + 1.0)
            if y["ts"] - x["ts"] > 5.6 + allow:
                worst.append(round(y["ts"] - x["ts"], 2))
    check(not worst, "no gap > 5.6 s (+ measured stall) in the delivered stream: a daemon restart does not create holes", worst)
    # the first sample EMITTED after recovery (ts after the first arrival) carries the full list again
    first_arrival = next((rec["recv_ts"] for rec in ctx.mock.requests if rec["recv_ts"] > t_up and rec["body"]), None)
    fresh = [s for s in got if first_arrival and s["ts"] > first_arrival]
    check(bool(fresh) and fresh[0]["windows"] is not None, "the first fresh sample after reconnecting includes the full window list")
    log = ctx.sb.shell_log()[log0:]
    check(len(re.findall(r"Kiply: daemon unreachable", log)) == 1, "one 'unreachable' warning for the whole outage (no spam)")
    check(len(re.findall(r"Kiply: daemon reachable again", log)) == 1, "one 'reachable again' message")
    check(after is not None, "samples keep flowing after the daemon is back")
    ctx.dump(m)


@scenario("daemon_restart_new_port_and_token")
def daemon_restart_new_port_and_token(ctx):
    old = ctx.mock
    m_old = old.count()
    old.stop()
    time.sleep(3.0)  # delivery attempts fail meanwhile
    new = ctx.new_mock(token="cd" * 32)
    ctx.write_config(url=new.url, token=new.token)  # what the daemon does on every start
    ctx.mock = new
    s = ctx.wait_sample(lambda s: True, 12, since=0)
    check(s is not None, "samples reach a restarted daemon on a new port with a rotated token (extension.json re-read)")
    time.sleep(3)
    statuses = {r["status"] for r in new.requests}
    check(statuses == {200}, "no 401 from the new daemon (the fresh token is used from the first request)", statuses)
    check(old.count() == m_old, "nothing more was sent to the old address")


@scenario("auth_and_config_errors")
def auth_and_config_errors(ctx):
    mock = ctx.mock
    # (a) wrong token: 401 is retried, samples are kept and delivered once the config is fixed
    m = ctx.mark()
    ctx.write_config(token="ff" * 32)
    ctx.retitle("A", "TT while 401")
    time.sleep(7)
    r401 = [r for r in mock.requests[m:] if r["status"] == 401]
    check(len(r401) >= 2, "a wrong token yields 401s and the collector keeps retrying", len(r401))
    check(not [r for r in mock.requests[m:] if r["status"] == 200], "no sample is accepted with the wrong token")
    ctx.write_config(token=mock.token)
    s = ctx.wait_sample(lambda s: s["focus"] and s["focus"]["title"] == "TT while 401", 12, since=m)
    check(s is not None, "samples queued during the 401 period are delivered after the token is fixed")
    acc = [x["ts"] for x in ctx.samples(m)]
    check(acc == sorted(acc), "still in order")
    # (b) extension.json missing
    sync(ctx)
    m = ctx.mark()
    ctx.remove_config()
    ctx.retitle("A", "TT while no config")
    time.sleep(7)
    check(ctx.mark() == m, "nothing is sent while extension.json is missing")
    ctx.write_config(token=mock.token)
    s = ctx.wait_sample(lambda s: s["focus"] and s["focus"]["title"] == "TT while no config", 12, since=m)
    check(s is not None, "queued samples are delivered once extension.json reappears")
    # (c) loopback pinning: a URL that a lax parser would read as 127.0.0.1 but that is not the
    # canonical form must not be used. A second mock stands on a real loopback port to see any leak.
    sync(ctx)
    decoy = ctx.new_mock(token=mock.token)
    m = ctx.mark()
    for hostile in (f"http://evil.example@127.0.0.1:{decoy.port}", f"http://127.0.0.1:{decoy.port}/ingest",
                    f"http://127.0.0.1:{decoy.port}?x=1", f"https://127.0.0.1:{decoy.port}"):
        ctx.write_config(url=hostile, token=mock.token)
        ctx.nudge()
        time.sleep(1.2)
    time.sleep(2)
    check(decoy.count() == 0, "a non-canonical loopback URL in extension.json never reaches the network", decoy.count())
    check(ctx.mark() == m, "and the real daemon got nothing either (the collector is waiting for a valid config)")
    ctx.write_config(url=decoy.url, token=mock.token)
    got = wait_until(lambda: decoy.count() > 0, 12)
    check(got, "the same host in canonical form http://127.0.0.1:<port> is used (control for the check above)")
    ctx.write_config(url=mock.url, token=mock.token)


@scenario("server_error_statuses")
def server_error_statuses(ctx):
    mock = ctx.mock
    m = ctx.mark()
    mock.force_status = 400
    ctx.nudge()
    rejected = wait_until(lambda: len([r for r in mock.requests[m:] if r["status"] == 400]) >= 3, 22)
    rej = [r for r in mock.requests[m:] if r["status"] == 400]
    stamps = [r["body"]["ts"] for r in rej]
    check(rejected, "samples are posted while the daemon answers 400", len(rej))
    check(len(stamps) == len(set(stamps)), "4xx samples are dropped, never retried", len(stamps) - len(set(stamps)))
    # 5xx, 429 and 408 are retried: the same sample is posted again (a 429 is not even a value of
    # libsoup's status enum, which once turned it into a bogus 'network error')
    for status in (503, 429, 408):
        mock.force_status = status
        m2 = ctx.mark()
        title = f"TT during {status}"
        ctx.retitle("A", title)
        retried = wait_until(lambda: len([r for r in mock.requests[m2:] if r["status"] == status
                                          and r["body"]["focus"] and r["body"]["focus"]["title"] == title]) >= 2, 15)
        check(retried, f"a sample is posted again while the daemon answers {status} (retried)")
        check(not [r for r in mock.requests[m2:] if r["status"] == 200], f"nothing accepted while {status}")
        mock.force_status = None
        s = ctx.wait_sample(lambda s: s["focus"] and s["focus"]["title"] == title, 14, since=m2)
        check(s is not None, f"the {status} sample was kept and delivered after the daemon recovered")
        sync(ctx)
    log = ctx.shell_log_since_mark()
    check("is not a valid value for enumeration" not in log, "no Soup.Status enumeration error in the shell log")


@scenario("panel_indicator")
def panel_indicator(ctx):
    sb, mock = ctx.sb, ctx.mock
    # ---- a fresh instance: grey until the daemon has answered, then green
    mock.response_delay = 1.5
    restart_extension(ctx, wait_startup=False)
    st = wait_until(lambda: (lambda s: s if s.get("present") and level_of(s) == "unknown" else None)(panel(ctx)), 4, 0.1)
    check(st is not None, "right after enabling, before any answer, the indicator is grey ('unknown')")
    mock.response_delay = 0.0
    st = wait_level(ctx, "ok", 8)
    if not check(st is not None, "the first answer turns the indicator green"):
        raise TestAbort("indicator never turned green")
    check(st["inRightBox"], "the indicator sits in the top bar's right box")
    check(st["containerVisible"], "visible")
    check(st["name"] == "Kiply: Connected, tracking", "accessible name carries the state", st["name"])
    check("#57e389" in (st["iconStyle"] or ""), "green icon colour", st["iconStyle"])
    labels = [i["label"] for i in st["items"]]
    check(labels[3:] == ["Open Kiply", "Pause 30 min", "Pause until tomorrow", "Resume"], "menu entries", labels)
    check(headline(st) == "Connected, tracking" and last_error_line(st) is None, "headline says tracking, no error line yet")
    check(item(st, "Resume")["visible"] is False, "Resume is hidden while not paused")
    check(st["items"][0]["reactive"] is False, "the status lines are inert")

    # ---- error states and the last error text
    mock.force_status = 401
    ctx.nudge()
    st = wait_level(ctx, "error", 8)
    if check(st is not None, "HTTP 401 turns the indicator red"):
        check(headline(st) == "Token rejected (HTTP 401)", "headline names the 401", headline(st))
        check("401" in (last_error_line(st) or ""), "the last error text mentions 401", last_error_line(st))
        check("#ff7b63" in (st["iconStyle"] or ""), "red icon colour", st["iconStyle"])
    mock.force_status = None
    st = wait_level(ctx, "ok", 14)
    check(st is not None, "the retried sample is accepted: green again")
    check(st is not None and "401" in (last_error_line(st) or ""), "the last error stays in the menu after recovery")

    mock.force_status = 503
    ctx.nudge()
    st = wait_level(ctx, "error", 8)
    check(st is not None and headline(st) == "Daemon error" and "503" in (last_error_line(st) or ""),
          "HTTP 503 is red: 'Daemon error' with the status", st and (headline(st), last_error_line(st)))
    mock.force_status = None
    check(wait_level(ctx, "ok", 14) is not None, "green after the 503 clears")

    mock.stop()
    ctx.nudge()
    st = wait_level(ctx, "error", 8)
    check(st is not None and headline(st) == "Daemon unreachable" and "unreachable" in (last_error_line(st) or ""),
          "a stopped daemon is red: 'Daemon unreachable'", st and (headline(st), last_error_line(st)))
    mock.start()
    check(wait_level(ctx, "ok", 14) is not None, "green after the daemon is back")

    ctx.remove_config()
    ctx.nudge()
    st = wait_level(ctx, "error", 8)
    check(st is not None and headline(st) == "No daemon configuration", "a missing extension.json is red: 'No daemon configuration'",
          st and headline(st))
    ctx.write_config()
    check(wait_level(ctx, "ok", 14) is not None, "green once extension.json is back")
    sync(ctx)

    # ---- paused state comes from paused_until in the answers
    mock.paused_until = time.time() + 1800
    ctx.nudge()
    st = wait_level(ctx, "paused", 8)
    if check(st is not None, "a paused_until in the answer turns the indicator amber"):
        clock = datetime.datetime.fromtimestamp(mock.paused_until).strftime("%H:%M")
        check(headline(st).startswith("Paused until ") and clock in headline(st), "headline says until when", (headline(st), clock))
        check("#f5c211" in (st["iconStyle"] or ""), "amber icon colour", st["iconStyle"])
        check(item(st, "Resume")["visible"], "Resume is offered while paused")
    n_before = len(ctx.samples(0))
    hb = ctx.next_heartbeat(ctx.mark(), 9)
    check(hb is not None and len(ctx.samples(0)) > n_before, "the collector keeps posting while paused (the daemon discards them)")

    # ---- menu actions
    m = ctx.mark()
    check(sb.helper("PanelActivate", "Resume", sig="s"), "click Resume")
    reqs = wait_until(lambda: ctx.mock.pause_requests(m) or None, 4)
    check(reqs is not None and reqs[0]["body"] == {"v": 1, "action": "resume"}, "Resume posts {v:1, action:resume} to /api/ingest/pause",
          reqs and reqs[0]["body"])
    st = wait_level(ctx, "ok", 4)
    check(st is not None, "the indicator is green as soon as the answer says paused_until=null")
    check(st is not None and item(st, "Resume")["visible"] is False, "Resume disappears")

    m = ctx.mark()
    t_click = time.time()
    check(sb.helper("PanelActivate", "Pause 30 min", sig="s"), "click Pause 30 min")
    reqs = wait_until(lambda: ctx.mock.pause_requests(m) or None, 4)
    if check(reqs is not None, "a pause request reaches the daemon"):
        rec = reqs[0]
        check(rec["body"] == {"v": 1, "action": "pause", "minutes": 30}, "body is {v:1, action:pause, minutes:30}", rec["body"])
        check(rec["path"] == "/api/ingest/pause" and rec["token"] == mock.token, "POST /api/ingest/pause with the ingest token")
        check((rec["content_type"] or "").startswith("application/json"), "Content-Type: application/json", rec["content_type"])
        check(valid_pause_body(rec["body"]), "the body is valid under the contract")
        check(abs((mock.paused_until or 0) - (t_click + 1800)) < 15, "the daemon is paused for 30 minutes")
    st = wait_level(ctx, "paused", 4)
    check(st is not None, "the indicator turns amber from the pause answer itself")
    check(len(ctx.mock.pause_requests(m)) == 1, "exactly one request per click")

    m = ctx.mark()
    check(sb.helper("PanelActivate", "Pause until tomorrow", sig="s"), "click Pause until tomorrow")
    reqs = wait_until(lambda: ctx.mock.pause_requests(m) or None, 4)
    check(reqs is not None and reqs[0]["body"] == {"v": 1, "action": "pause", "until": "tomorrow"},
          "body is {v:1, action:pause, until:tomorrow}", reqs and reqs[0]["body"])
    st = wait_until(lambda: (lambda s: s if "tomorrow" in headline(s) else None)(panel(ctx)), 4)
    check(st is not None, "the headline shows the pause lasting until tomorrow", panel(ctx)["items"][0])
    m = ctx.mark()
    sb.helper("PanelActivate", "Resume", sig="s")
    check(wait_level(ctx, "ok", 5) is not None, "Resume again: green")

    # a failing control request is reported and never retried
    ctx.write_config(token="ee" * 32)
    m = ctx.mark()
    sb.helper("PanelActivate", "Pause 30 min", sig="s")
    st = wait_level(ctx, "error", 5)
    check(st is not None and "401" in headline(st), "pausing with a rejected token turns the indicator red with the 401")
    time.sleep(2.0)
    pauses = ctx.mock.pause_requests(m)
    check(len(pauses) == 1 and pauses[0]["status"] == 401, "the failed pause request is not retried", [p["status"] for p in pauses])
    ctx.write_config()
    check(wait_level(ctx, "ok", 14) is not None, "green after the token is fixed")
    check(ctx.mock.paused_until is None, "the daemon was never paused by the failed request")

    # Open Kiply runs `kiply open` (the stand-in first in the shell's PATH)
    before = len(sb.open_calls())
    check(sb.helper("PanelActivate", "Open Kiply", sig="s"), "click Open Kiply")
    check(wait_until(lambda: len(sb.open_calls()) > before, 4) is not None, "`kiply open` was started")
    time.sleep(0.5)
    check(sb.open_calls()[before:] == ["open"], "with exactly the argument 'open'", sb.open_calls()[before:])
    os.rename(sb.fake_kiply, sb.fake_kiply + ".off")
    try:
        # never click with another launcher reachable: it would be the user's real `kiply open`
        if shutil.which("kiply", path=sb.env()["PATH"]):
            raise TestAbort("another `kiply` is on the shell's PATH: refusing to click Open Kiply without the stand-in")
        before = len(sb.open_calls())
        sb.helper("PanelActivate", "Open Kiply", sig="s")
        note = wait_until(lambda: [n for n in json.loads(sb.helper("Notifications")) if n["title"] == "Kiply"], 4)
        check(note is not None and "not found" in note[0]["body"], "a missing launcher is reported to the user, not swallowed",
              note)
        check(len(sb.open_calls()) == before, "and nothing else is run")
    finally:
        os.rename(sb.fake_kiply + ".off", sb.fake_kiply)

    # the lock screen keeps extension indicators: ours must not be usable there
    sb.call(*SCREENSAVER, "Lock", None, None, timeout_ms=15000)
    check(wait_until(lambda: panel(ctx).get("containerVisible") is False, 5) is not None, "the indicator is hidden on the lock screen")
    sb.call(*SCREENSAVER, "SetActive", GLib.Variant("(b)", (False,)), None, timeout_ms=15000)
    check(wait_until(lambda: panel(ctx).get("containerVisible") is True, 5) is not None, "and visible again after unlocking")

    log = ctx.shell_log_since_mark()
    check(not re.search(r"JS ERROR.*kiply|Kiply: could not", log), "no extension error in the shell log")


@scenario("enable_disable_cycles")
def enable_disable_cycles(ctx):
    sb = ctx.sb
    handler_counts = []
    right0 = panel(ctx)["rightBoxChildren"]
    for i in range(8):
        m = ctx.mark()
        t0 = time.monotonic()
        check(sb.disable_extension(EXTENSION_UUID), f"cycle {i}: disable")
        s = ctx.wait_sample(lambda s: s["reason"] == "shutdown", 4, since=m)
        if check(s is not None, f"cycle {i}: final 'shutdown' sample received"):
            check(s["focus"] is None and s["windows"] == [], "shutdown: focus null, windows []")
        time.sleep(0.2)
        leak = json.loads(sb.helper("LeakReport"))
        check(leak["handlers"] == [] and leak["sources"] == [], f"cycle {i}: every signal handler and GLib source removed", leak)
        st = panel(ctx)
        check(not st["present"] and st["rightBoxChildren"] == right0 - 1,
              f"cycle {i}: the panel indicator is gone from the top bar", (st["present"], st["rightBoxChildren"], right0 - 1))
        info = sb.extension_info()
        check(info.get("state") == INACTIVE and not info.get("error"), f"cycle {i}: state INACTIVE, no error", (info.get("state"), info.get("error")))
        quiet_s = 0.0
        if i == 0:
            t_q = time.monotonic()
            m_quiet = ctx.mark()
            time.sleep(6.5)
            check(ctx.mark() == m_quiet, "no sample at all is sent after disable (heartbeat removed)")
            ctx.retitle("A", "TT while disabled")
            ctx.activate(CANON["B"])
            time.sleep(1.5)
            check(ctx.mark() == m_quiet, "window events after disable do not wake the collector")
            ctx.retitle("A", CANON["A"])
            ctx.activate(CANON["A"])
            quiet_s = time.monotonic() - t_q
        m = ctx.mark()
        check(sb.enable_extension(EXTENSION_UUID), f"cycle {i}: enable")
        s = ctx.wait_sample(lambda s: s["reason"] == "startup", 4, since=m)
        check(s is not None and s["windows"] is not None, f"cycle {i}: startup sample with the window list")
        st = wait_until(lambda: (lambda p: p if p["present"] else None)(panel(ctx)), 3)
        check(st is not None and st["rightBoxChildren"] == right0, f"cycle {i}: the indicator is back, one per instance", st and st["rightBoxChildren"])
        time.sleep(0.3)
        handler_counts.append(len(json.loads(sb.helper("LeakReport"))["handlers"]))
        # the one-off quiet-period checks of cycle 0 are not part of the cost of a cycle
        cycle_s = time.monotonic() - t0 - quiet_s
        check(cycle_s < 6, f"cycle {i}: disable+enable are quick", round(cycle_s, 2))
    check(len(set(handler_counts)) == 1, "the same number of handlers every cycle (no accumulation)", handler_counts)
    # disable while the daemon is down: must not hang or throw
    ctx.mock.stop()
    t0 = time.monotonic()
    check(sb.disable_extension(EXTENSION_UUID), "disable while the daemon is down")
    check(time.monotonic() - t0 < 1.5, "disable() returns immediately (never blocks the shell)", round(time.monotonic() - t0, 2))
    time.sleep(1.0)
    check(sb.extension_info().get("state") == INACTIVE, "clean INACTIVE state")
    ctx.mock.start()
    m = ctx.mark()
    check(sb.enable_extension(EXTENSION_UUID), "re-enable")
    s = ctx.wait_sample(lambda s: s["reason"] == "startup", 5, since=m)
    check(s is not None, "collector resumes after being disabled while the daemon was down")


@scenario("log_hygiene")
def log_hygiene(ctx):
    log = ctx.shell_log_since_mark()
    lines = log.splitlines()
    mine = [ln for ln in lines if "Kiply" in ln]
    chatter = [ln for ln in mine if re.search(r"Kiply: (enabled|disabled)$", ln)]
    print(f"    ({len(mine)} Kiply log lines in {len(lines)} shell log lines, {len(chatter)} of them enable/disable)")
    check(not any("CRITICAL" in ln and "Kiply" in ln for ln in lines), "no Kiply message is logged as CRITICAL/error")
    check(not [ln for ln in lines if "kiply@kiply.com" in ln or "JS ERROR" in ln or "JS LOG: Extension" in ln],
          "no JS stack trace / error mentions the extension", [ln for ln in lines if "kiply@kiply.com" in ln][:3])
    check(not [ln for ln in lines if re.search(r"Source ID \d+ was not found|disposed|already|GLib-CRITICAL|Gjs-CRITICAL", ln)],
          "no GLib/GObject warnings about sources or disposed objects",
          [ln for ln in lines if re.search(r"Source ID|disposed|GLib-CRITICAL", ln)][:3])
    check(len(mine) - len(chatter) <= 60, "logging is sparse (no spam): state changes only", len(mine) - len(chatter))
    leaked = sorted({t for t in ctx.titles if t and t in log})
    check(not leaked, "window titles are never written to the log", leaked)


@scenario("contract_conformance")
def contract_conformance(ctx):
    n = 0
    bad = []
    pause_bad = []
    reasons = set()
    tokens = set()
    biggest = 0
    for mock in ctx.mocks:
        for rec in mock.requests:
            tokens.add(rec["token"])
            biggest = max(biggest, rec["size"])
            if rec["path"] == "/api/ingest/pause" and rec["status"] == 200 and not valid_pause_body(rec["body"]):
                pause_bad.append(rec["body"])
        for s in mock.samples(0):
            n += 1
            reasons.add(s["reason"])
            errs = validate_sample(s)
            if errs:
                bad.append((n, errs))
    check(not bad, f"all {n} received samples ({len(ctx.mocks)} mock daemons) conform to the contract", bad[:3])
    if ctx.args.only:
        print(f"    (a partial run: coverage of the reason values is only judged in the full run; saw {sorted(reasons)})")
    else:
        check(n > 50, "a meaningful number of samples was collected", n)
        check({"startup", "heartbeat", "focus", "title", "windows", "shutdown", "lock", "unlock"} <= reasons,
              "every main reason value was exercised", sorted(reasons))
    check(tokens <= ctx.tokens, "only tokens written to extension.json were ever sent", len(tokens - ctx.tokens))
    check(biggest < 1024 * 1024, "payloads far below the 1 MiB limit", biggest)
    check(not pause_bad, "every pause request that was accepted is valid under the contract", pause_bad[:2])


@scenario("shell_shutdown")
def shell_shutdown(ctx):
    m = ctx.mark()
    t0 = time.monotonic()
    rc = ctx.sb.stop_shell(signal.SIGTERM)
    took = time.monotonic() - t0
    s = ctx.wait_sample(lambda s: s["reason"] == "shutdown", 4, since=m)
    check(s is not None, "SIGTERM to the shell (logout / shutdown path): a final 'shutdown' sample is delivered")
    check(rc == 0, "the shell exits cleanly", rc)
    check(took < 6, "the shell is not held up by the extension", round(took, 2))


def run_fresh_login(args):
    """A second throw-away shell: extension pre-enabled in the settings, default config dir (no env override)."""
    sb = Sandbox(keep=args.keep, backend="keyfile", default_config=True)
    mock = MockIngest(port=0, token=TOKEN)
    mock.start()
    sb.pin_daemon_port(mock.port)
    root = sb.root
    try:
        sb.start_buses()
        sb.start_system_mocks()
        sb.install_extensions(with_helper=True, with_useronly=False)
        sb.write_enabled_extensions([HELPER_UUID, EXTENSION_UUID])
        check(sb.cfg == os.path.join(sb.home, ".config", "kiply"), "config dir is the default <HOME>/.config/kiply")
        os.makedirs(sb.cfg, exist_ok=True)
        with open(os.path.join(sb.cfg, "extension.json"), "w", encoding="utf-8") as fh:
            json.dump({"url": mock.url, "token": TOKEN}, fh)
        sb.start_shell()
        s = wait_until(lambda: next((x for x in mock.samples(0) if x["reason"] == "startup"), None), 25, 0.2)
        check(s is not None, "extension listed in enabled-extensions is activated at shell start and posts to the daemon found in the default config dir")
        info = sb.extension_info()
        check(info is not None and info.get("state") == ACTIVE and not info.get("error"), "ACTIVE without any D-Bus enable call", info and (info.get("state"), info.get("error")))
        check(info is not None and info.get("enabled") is True, "reported as enabled")
        st = wait_until(lambda: (lambda p: p if p.get("present") and level_of(p) == "ok" else None)(json.loads(sb.helper("PanelState"))), 10, 0.2)
        check(st is not None, "the panel indicator is in the top bar and green after a normal login")
        rc = sb.stop_shell(signal.SIGTERM)
        time.sleep(0.5)
        check(any(x["reason"] == "shutdown" for x in mock.samples(0)), "shutdown sample on SIGTERM in this configuration too")
        check(rc == 0, "clean exit", rc)
    finally:
        mock.stop()
        strays = sb.close()
        check(not strays, "no process of the second shell survives its cleanup", strays)
        check(args.keep or not os.path.exists(root), "its temp tree was removed")


# ---------------------------------------------------------------------------------------- main


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", help="comma separated scenario names")
    parser.add_argument("--list", action="store_true", help="list scenarios and exit")
    parser.add_argument("--quick", action="store_true", help="skip the slow scenarios (heartbeat cadence)")
    parser.add_argument("--keep", action="store_true", help="keep the temp tree (logs) after the run")
    parser.add_argument("--hold", action="store_true", help="after setup keep the shell running until Ctrl-C")
    args = parser.parse_args()

    if args.list:
        for name, slow, _needs, _reset, _fn in SCENARIOS:
            print(f"{name}{'  (slow)' if slow else ''}")
        print("fresh_login_default_config")
        return 0

    only = set(args.only.split(",")) if args.only else None
    known = {s[0] for s in SCENARIOS} | {"fresh_login_default_config"}
    if only and only - known:
        print(f"unknown scenario(s): {', '.join(sorted(only - known))}", file=sys.stderr)
        return 2

    def on_signal(signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    ctx = Ctx(args)
    ctx.sb = Sandbox(keep=args.keep)
    ctx.mock = ctx.new_mock()
    ctx.sb.pin_daemon_port(ctx.mock.port)  # a launcher that ran anyway would talk to the mock, never to port 8731
    root = ctx.sb.root
    t_start = time.monotonic()
    aborted = False
    print(f"load average at start: {Sandbox.loadavg():.1f}" + ("  (busy machine: timing checks are judged against measured stalls)"
                                                               if Sandbox.loadavg() > LOAD_NOTE else ""))
    try:
        print(f"temp tree: {ctx.sb.root}")
        ctx.sb.start_buses()
        ctx.sb.start_system_mocks()
        ctx.sb.install_extensions(with_ours=False)
        ctx.sb.start_shell()
        ver = ctx.sb.call("org.gnome.Shell", "/org/gnome/Shell", "org.freedesktop.DBus.Properties", "Get",
                          GLib.Variant("(ss)", ("org.gnome.Shell", "ShellVersion")), GLib.VariantType("(v)")).unpack()[0]
        print(f"headless gnome-shell {ver} is up (wayland socket {ctx.sb.wayland_display}, session bus {ctx.sb.session_addr})")

        for name, slow, needs_shell, reset_mode, fn in SCENARIOS:
            if only and name not in only:
                continue
            if slow and args.quick:
                print(f"\n== {name}: skipped (--quick)")
                continue
            if aborted and needs_shell:
                continue
            R.current = name
            print(f"\n== {name}")
            t0 = time.monotonic()
            try:
                if reset_mode:
                    reset(ctx, windows=reset_mode == "full")
                fn(ctx)
            except TestAbort as exc:
                R.failures.append(f"{name}: aborted: {exc}")
                print(f"    ABORT {exc}")
            except (HarnessError, GLib.Error) as exc:
                R.failures.append(f"{name}: harness error: {exc}")
                print(f"    ERROR {exc}")
                traceback.print_exc(limit=-4)
                if not ctx.sb.shell_alive() and name != "shell_shutdown":
                    aborted = True
            except Exception as exc:  # noqa: BLE001
                R.failures.append(f"{name}: exception {exc!r}")
                traceback.print_exc()
            print(f"    ({time.monotonic() - t0:.1f}s, load {Sandbox.loadavg():.1f})")
            if name == "setup" and args.hold:
                print("\nholding: shell is running with the extension enabled. Ctrl-C to stop.")
                print(f"  DBUS_SESSION_BUS_ADDRESS={ctx.sb.session_addr}")
                print(f"  WAYLAND_DISPLAY={ctx.sb.wayland_display} XDG_RUNTIME_DIR={ctx.sb.runtime}")
                print(f"  mock daemon: {ctx.mock.url}")
                while True:
                    time.sleep(1)
        if ctx.client:
            ctx.client.quit()
    except KeyboardInterrupt:
        print("\ninterrupted")
        R.failures.append("interrupted")
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        R.failures.append(f"fatal: {exc!r}")
    finally:
        try:
            if args.keep or R.failures:
                print(f"\nshell log: {ctx.sb.shell_log_path}")
        finally:
            for mock in ctx.mocks:
                mock.stop()
            ctx.sb.keep = args.keep or bool(R.failures)
            strays = ctx.sb.close()

    R.current = "cleanup"
    print("\n== cleanup")
    check(not strays, "no process started by this run survives (shell, both buses, client)", strays)
    check(ctx.sb.keep or not os.path.exists(root), "the temp tree was removed", root)

    if (not only or "fresh_login_default_config" in only) and not R.failures[:1] == ["interrupted"]:
        R.current = "fresh_login_default_config"
        print("\n== fresh_login_default_config")
        try:
            run_fresh_login(args)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            R.failures.append(f"fresh_login_default_config: exception {exc!r}")

    print(f"\n{R.checks} checks, {len(R.failures)} failure(s), {time.monotonic() - t_start:.0f}s")
    for f in R.failures:
        print(f"  FAILED: {f}")
    return 1 if R.failures else 0


if __name__ == "__main__":
    sys.exit(main())
