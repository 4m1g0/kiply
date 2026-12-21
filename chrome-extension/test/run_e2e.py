#!/usr/bin/env python3
"""End-to-end test of the Kiply Chrome extension against a mock ingest server.

Launches the REAL /usr/bin/google-chrome (headless=new) with a throw-away profile, loads the
unpacked extension through CDP (Extensions.loadUnpacked over --remote-debugging-pipe), drives tabs
and windows through CDP and asserts what the mock daemon receives.

Phases (each one uses its own Chrome + profile):
  main       tabs, windows, internal/file URLs, query strings, options page (manual override), debounce,
             heartbeat, service-worker suspension, daemon outage + replay, 5xx/429/4xx/401 handling,
             stale samples, loopback pinning
  paired     pairing.json instead of the options page: no paste, rotated token re-read after a 401,
             invalid/remote pairing refused, manual override wins and can be cleared
  daemon     the same pairing with the REAL daemon (no mock): it writes extension.json, pairing.json is a link
             to it (as install.sh makes it), Chrome pairs, tokens are rotated with SIGHUP, the daemon is
             restarted; skipped when kiply/server.py is absent
  app        a PWA-like window (--app=...) is reported as type "app"
  incognito  incognito window: url/title null by default, real values when "track incognito" is on
  restart    the retry queue lives in memory only: it is never written to the profile on disk and a browser
             restart forgets it (the instance id and the heartbeat alarm survive)

The mock daemon is strict like the real one (no CORS headers, OPTIONS 405, Content-Type/Content-Length
required, token and timestamp windows, GET /api/health as in the contract).

The extension is never loaded from the source tree: the runtime files (the packaging allowlist) are copied
into a temp directory first, so a developer's pairing.json can never leak into a test run and the test
exercises what would be shipped.

Usage:  python3 run_e2e.py [--phases main,paired,daemon,app,incognito,restart]
Environment: KIPLY_EXT_DIR=<dir> runs the suite against another copy of the extension (mutation checks);
             KIPLY_FAIL_FAST=1 aborts a phase at its first failed check.
Exit code 0 only if every check passed. Requires Python >= 3.10, google-chrome, no network.
"""
import argparse
import hashlib
import base64
import glob
import http.client
import json
import os
import secrets
import signal
import subprocess
import shutil
import sys
import tempfile
import time
import traceback
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from cdp import CDPError, Chrome  # noqa: E402
from mock_ingest_server import MockDaemon, MockSite, write_pairing  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
import pack_extension  # noqa: E402

# KIPLY_EXT_DIR lets the mutation checks run the same suite against a deliberately broken copy.
EXT_DIR = os.environ.get("KIPLY_EXT_DIR") or os.path.dirname(HERE)

RESULTS = []  # (name, ok, detail)
NOTES = []  # observations that are not pass/fail
STAGED = []  # temp copies of the extension, removed at exit
FAIL_FAST = os.environ.get("KIPLY_FAIL_FAST") == "1"


class FailFast(Exception):
    pass


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(("  PASS  " if ok else "  FAIL  ") + name + (("  [" + str(detail) + "]") if detail and not ok else ""), flush=True)
    if FAIL_FAST and not ok:
        raise FailFast(name)
    return bool(ok)


def note(text):
    NOTES.append(text)
    print("  NOTE  " + text, flush=True)


def section(title):
    print("\n== " + title, flush=True)


def stage_extension(pairing=None):
    """Copy the runtime files into a fresh temp dir (optionally with a pairing.json) and return its path."""
    dst = tempfile.mkdtemp(prefix="kiply-e2e-ext.")
    STAGED.append(dst)
    for rel in pack_extension.runtime_files(EXT_DIR):
        target = os.path.join(dst, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(os.path.join(EXT_DIR, rel), target)
    if pairing:
        write_pairing(dst, *pairing)
    return dst


def expected_extension_id():
    with open(os.path.join(EXT_DIR, "manifest.json")) as f:
        key = json.load(f)["key"]
    digest = hashlib.sha256(base64.b64decode(key)).hexdigest()[:32]
    return "".join(chr(ord("a") + int(ch, 16)) for ch in digest)


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------

def sample_after(daemon, after, pred, timeout=10.0, status=200):
    """First recorded sample received at/after `after` whose body satisfies pred."""
    def find(samples):
        for s in samples:
            if s["recv"] >= after and s["status"] == status and s["body"] is not None and pred(s["body"]):
                return s
        return None
    return daemon.wait_for(find, timeout)


def tabs_of(body):
    for w in body["windows"]:
        for t in w["tabs"]:
            yield w, t


def find_tab(body, url=None, title=None, tab_id=None):
    for w, t in tabs_of(body):
        if url is not None and t["url"] != url:
            continue
        if title is not None and t["title"] != title:
            continue
        if tab_id is not None and t["id"] != tab_id:
            continue
        return w, t
    return None


class Options:
    """Drives the extension's options page (a real extension page, so chrome.* is available)."""

    def __init__(self, chrome, extid):
        self.c = chrome
        self.extid = extid
        self.target = None
        self.session = None

    def open(self, new_window=False):
        t = self.c.wait_target(type_="page", url_prefix="chrome-extension://%s/options.html" % self.extid, timeout=2)
        tid = t["targetId"] if t else self.c.create_tab("chrome-extension://%s/options.html" % self.extid, new_window=new_window)
        time.sleep(1.0)
        self.target = tid
        self.session = self.c.attach(tid)
        return self

    def js(self, expression, timeout=20):
        return self.c.evaluate(self.session, expression, timeout=timeout)

    def set_form(self, url=None, token=None, label=None, send_q=None, incog=None):
        def setv(i, v):
            return "(()=>{const e=document.getElementById(%s);e.value=%s;e.dispatchEvent(new Event('input',{bubbles:true}))})();" % (json.dumps(i), json.dumps(v))

        def setc(i, v):
            return "(()=>{const e=document.getElementById(%s);e.checked=%s;e.dispatchEvent(new Event('change',{bubbles:true}))})();" % (json.dumps(i), "true" if v else "false")

        code = ""
        if url is not None:
            code += setv("url", url)
        if token is not None:
            code += setv("token", token)
        if label is not None:
            code += setv("label", label)
        if send_q is not None:
            code += setc("sendQueryStrings", send_q)
        if incog is not None:
            code += setc("trackIncognito", incog)
        self.js(code + "true")

    def click(self, button_id, wait_ms=15000):
        """Click a button and return the #message text once it settled."""
        self.js("document.getElementById('message').textContent=''; document.getElementById(%s).click(); true" % json.dumps(button_id))
        end = time.time() + wait_ms / 1000
        while time.time() < end:
            msg = self.js("document.getElementById('message').textContent")
            if msg and msg != "Testing...":
                return msg
            time.sleep(0.2)
        return self.js("document.getElementById('message').textContent")

    def storage(self, area, key):
        return self.js("chrome.storage.%s.get(%s).then(x=>x[%s])" % (area, json.dumps(key), json.dumps(key)))

    def status(self):
        return self.storage("session", "status") or {}

    def queue(self):
        return self.storage("session", "queue") or []

    def badge(self):
        return self.js("chrome.action.getBadgeText({})")

    def raw_tabs(self):
        return self.js("chrome.tabs.query({}).then(ts=>ts.map(t=>({id:t.id,url:t.url,title:t.title,windowId:t.windowId})))")

    def wait_state(self, state, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if self.status().get("state") == state:
                return True
            time.sleep(0.25)
        return False


def sw_targets(chrome, extid):
    return chrome.find_targets(type_="service_worker", url_prefix="chrome-extension://%s/" % extid)


class WorkerControl:
    """Stops the extension's service worker through the CDP ServiceWorker domain."""

    def __init__(self, chrome, session, extid):
        self.c = chrome
        self.session = session
        self.extid = extid
        self.c.send("ServiceWorker.enable", session=session)
        time.sleep(0.5)

    def version_id(self):
        found = None
        for ev in self.c.events_snapshot():
            if ev.get("method") == "ServiceWorker.workerVersionUpdated":
                for v in ev["params"]["versions"]:
                    if self.extid in v["scriptURL"]:
                        found = v["versionId"]
        return found

    def stop(self):
        """Stop the worker and report whether it really stopped.

        "No service-worker target exists any more" is not a reliable signal: an alarm (the 30 s heartbeat) or a
        tab event can start the worker again within a fraction of a second, before the next poll. So the
        authoritative signal is the ServiceWorker.workerVersionUpdated event that reports the version as
        stopping/stopped after our call; the target disappearing is accepted as well.
        """
        vid = self.version_id()
        mark = self.c.total_events
        self.c.send("ServiceWorker.stopWorker", {"versionId": vid}, session=self.session)
        end = time.time() + 8
        while time.time() < end:
            for ev in self.c.events_since(mark):
                if ev.get("method") == "ServiceWorker.workerVersionUpdated":
                    if any(v["versionId"] == vid and v.get("runningStatus") in ("stopping", "stopped") for v in ev["params"]["versions"]):
                        return True
            if not sw_targets(self.c, self.extid):
                return True
            time.sleep(0.1)
        return False


def enable_error_collection(chrome):
    """Developer mode on = Chrome records extension errors (what chrome://extensions would show)."""
    page = chrome.create_tab("chrome://extensions/")
    time.sleep(1.5)
    sess = chrome.attach(page)
    try:
        chrome.evaluate(sess, "chrome.developerPrivate.updateProfileConfiguration({inDeveloperMode:true}).then(()=>true)")
    finally:
        chrome.detach(sess)
        chrome.close_target(page)


def extension_errors(chrome, extid):
    page = chrome.create_tab("chrome://extensions/")
    time.sleep(1.5)
    sess = chrome.attach(page)
    try:
        return chrome.evaluate(
            sess,
            "chrome.developerPrivate.getExtensionsInfo().then(a=>{const e=a.find(x=>x.id==%s);"
            "return {runtimeErrors:e.runtimeErrors.map(x=>x.message),manifestErrors:e.manifestErrors.map(x=>x.message),runtimeWarnings:e.runtimeWarnings}})" % json.dumps(extid),
        )
    finally:
        chrome.detach(sess)
        chrome.close_target(page)


def goto(chrome, target_id, url):
    s = chrome.attach(target_id)
    try:
        chrome.send("Page.navigate", {"url": url}, session=s)
    finally:
        chrome.detach(s)


def configure(opts, daemon, token, label="Work"):
    opts.set_form(url=daemon.url, token=token, label=label)
    return opts.click("save")


def new_environment(prefix, headless=True, start_args=("about:blank",), profile=None):
    token = secrets.token_hex(32)
    daemon = MockDaemon(token).start()
    site = MockSite().start()
    chrome = Chrome(
        headless=headless,
        start_args=start_args,
        profile=profile,
        extra_args=["--enable-logging=stderr", "--v=0"],
        log_path=os.path.join(tempfile.gettempdir(), "kiply-e2e-%s-chrome.log" % prefix),
    )
    if os.path.exists(chrome.log_path):
        os.unlink(chrome.log_path)
    chrome.start()
    return token, daemon, site, chrome


def report_slow_calls(chrome):
    """Any CDP call that took more than 1 s is a sign of machine load, not of an extension bug: say so."""
    for method, secs, snap in chrome.slow_calls:
        note("slow CDP call %s took %.1f s (%s)" % (method, secs, snap))


def teardown(chrome, daemon, site, keep_profile=False):
    report_slow_calls(chrome)
    try:
        chrome.stop(keep_profile=keep_profile)
    finally:
        daemon.stop()
        site.stop()
    left = chrome.alive_pids()
    check("no Chrome process of this test is left running", not left, left)


# ---------------------------------------------------------------------------------------------
# phase: main
# ---------------------------------------------------------------------------------------------

def phase_main():
    section("PHASE main: real Chrome, throw-away profile, mock daemon")
    expected_id = expected_extension_id()
    token, d, site, c = new_environment("main")
    files_root = tempfile.mkdtemp(prefix="kiply-e2e-files-")
    priv_dir = os.path.join(files_root, "PRIVATE_DIR_NAME")
    os.makedirs(priv_dir)
    with open(os.path.join(priv_dir, "report.html"), "w") as f:
        f.write("<!doctype html><title>File Report Title</title><p>hello</p>")
    d2 = MockDaemon(token, host="127.0.0.2").start()  # a loopback address that is NOT 127.0.0.1: pinning must refuse it
    ext_path = stage_extension()
    try:
        time.sleep(1.5)
        note("Chrome version: " + c.send("Browser.getVersion")["product"])

        # ---- load + identity ----
        extid = c.load_extension(ext_path)
        check("extension id equals the id derived from the pinned manifest key", extid == expected_id, "%s vs %s" % (extid, expected_id))
        opt_t = c.wait_target(type_="page", url_prefix="chrome-extension://%s/options.html" % extid, timeout=10)
        check("options page opens automatically on first install when there is no pairing file", opt_t is not None)
        sw = c.wait_target(type_="service_worker", url_prefix="chrome-extension://%s/" % extid, timeout=10)
        check("service worker target is running", sw is not None)
        opts = Options(c, extid).open()
        worker = WorkerControl(c, opts.session, extid)
        enable_error_collection(c)
        time.sleep(3)
        check("nothing is sent while the extension is unconfigured", len(d.snapshot()) == 0 and len(d.rejected_auth) == 0)
        check("badge shows '!' while unconfigured", opts.badge() == "!", opts.badge())
        check("status is 'unconfigured'", opts.status().get("state") == "unconfigured", opts.status())

        # ---- options page: validation, test connection, save ----
        section("options page")
        opts.set_form(url="not a url", token=token)
        msg = opts.click("save")
        check("save rejects an invalid URL", "loopback" in msg.lower(), msg)
        for bad_url in ("http://example.com:8731", "https://127.0.0.1:8731", d2.url, "http://127.0.0.1:%d/api" % d.port, "http://user:pw@127.0.0.1:%d" % d.port):
            opts.set_form(url=bad_url, token=token)
            msg = opts.click("save")
            check("save refuses %s" % bad_url.replace(str(d.port), "PORT").replace(str(d2.port), "PORT"), "loopback" in msg.lower() and opts.storage("local", "settings") is None, msg)
        opts.set_form(url=d.url, token="")
        msg = opts.click("test")
        check("test connection asks for the token (or a pairing file) when empty", "token" in msg.lower() and "pairing" in msg.lower(), msg)
        check("the options page says no source is active", opts.js("document.getElementById('st-source').textContent").startswith("None"), opts.js("document.getElementById('st-source').textContent"))
        opts.set_form(url=d.url, token="f" * 64)
        msg = opts.click("test")
        check("test connection with a wrong token reports 401/rejected", "rejected" in msg.lower() and "401" in msg, msg)
        opts.set_form(url=d.url, token=token)
        msg = opts.click("test")
        check("test connection with the right token reports OK and shows the health body", msg.startswith("Connection OK") and '"authenticated": true' in msg, msg)
        h = d.health[-2:]
        check(
            "GET /api/health carried the X-Kiply-Token header (wrong, then right)",
            len(h) == 2 and h[0]["token"] == "f" * 64 and h[1]["token"] == token and [x["ok"] for x in h] == [False, True],
            h,
        )
        check("test connection does not ingest anything", len(d.snapshot()) == 0)
        plain = opts.js("fetch(%s + '/api/health', {cache: 'no-store'}).then(async r => [r.status, await r.json()])" % json.dumps(d.url))
        check("GET /api/health without a token answers 200 {ok: true} without 'authenticated' (contract)", plain[0] == 200 and plain[1].get("ok") is True and "authenticated" not in plain[1], plain)
        note("Chrome sends on the options page's GET /api/health: Origin=%r Sec-Fetch-Site=%r" % (d.health[-1]["origin"], d.health[-1]["sec_fetch_site"]))
        opts.set_form(url=d.url + "/", token=token, label="Work")
        t_save = time.time()
        msg = opts.click("save")
        check("save succeeds", msg.startswith("Saved"), msg)
        stored = opts.storage("local", "settings")
        check(
            "settings persisted in chrome.storage.local (URL normalised, defaults off)",
            stored == {"url": d.url, "token": token, "label": "Work", "sendQueryStrings": False, "trackIncognito": False},
            stored,
        )
        first = sample_after(d, t_save, lambda b: b["reason"] == "settings", timeout=8)
        check("saving the options triggers an immediate sample (reason 'settings')", first is not None)
        if first:
            b = first["body"]
            check("first sample passes the strict contract validator", first["violations"] == [], first["violations"])
            check("token header present and correct", first["token"] == token)
            check("instance is a UUID persisted in storage", b["instance"] == opts.storage("local", "instance") and uuid.UUID(b["instance"]))
            check("label comes from the options page", b["label"] == "Work")
            check("browser is 'chrome', v is 1, ts is the collector clock", b["browser"] == "chrome" and b["v"] == 1 and abs(b["ts"] - first["recv"]) < 5)
            note("headless focus semantics: focused_window_id=%r of windows %r" % (b["focused_window_id"], [w["id"] for w in b["windows"]]))
        check("badge cleared once the daemon accepts samples", opts.wait_state("ok") and opts.badge() == "", (opts.status(), opts.badge()))
        alarms = opts.js("chrome.alarms.getAll()")
        hb = [a for a in alarms if a["name"] == "kiply-heartbeat"]
        check("heartbeat alarm exists with period 0.5 min (30 s)", len(hb) == 1 and hb[0]["periodInMinutes"] == 0.5, alarms)
        check("status reports the manual override as the active source", opts.status().get("source") == "manual" and opts.js("document.getElementById('st-source').textContent").startswith("Manual override"), opts.status())

        # ---- tab navigation, query stripping ----
        section("tabs, windows, privacy")
        t0 = time.time()
        tab_a = c.create_tab(site.url("/a/page?leak=SECRET_DEFAULT#FRAG_DEFAULT"))
        url_a = site.url("/a/page")
        s = sample_after(d, t0, lambda b: find_tab(b, url=url_a, title="Mock /a/page"), timeout=6)
        check("tab navigation produces a sample with url + title", s is not None)
        if s:
            w, t = find_tab(s["body"], url=url_a)
            check("query string and fragment are stripped by default", "SECRET_DEFAULT" not in json.dumps(s["body"]) and "FRAG_DEFAULT" not in json.dumps(s["body"]))
            check("new tab is the active tab of its window", t["active"] is True)
            check("event-driven sample has reason 'tab'", s["body"]["reason"] == "tab", s["body"]["reason"])
            check("event-driven sample arrived within ~1 s debounce + RTT", s["recv"] - t0 < 3.0, s["recv"] - t0)

        t0 = time.time()
        tab_b = c.create_tab(site.url("/b/other", host="localhost"))
        url_b = site.url("/b/other", host="localhost")
        s = sample_after(d, t0, lambda b: (find_tab(b, url=url_b) or (0, {"active": False}))[1]["active"] and not (find_tab(b, url=url_a) or (0, {"active": True}))[1]["active"], timeout=6)
        check("second tab becomes active, first becomes inactive (same window)", s is not None)
        t0 = time.time()
        c.send("Target.activateTarget", {"targetId": tab_a})
        s = sample_after(d, t0, lambda b: (find_tab(b, url=url_a) or (0, {"active": False}))[1]["active"] and not (find_tab(b, url=url_b) or (0, {"active": True}))[1]["active"], timeout=6)
        check("active-tab switch (Target.activateTarget) is reported", s is not None)

        # tab_b is a background tab now: what it does waits for the heartbeat (titles of background tabs tick all the time)
        t0 = time.time()
        goto(c, tab_b, site.url("/b/navigated?x=1"))
        navigated = lambda b: find_tab(b, url=site.url("/b/navigated", host="localhost")) or find_tab(b, url=site.url("/b/navigated"))
        s = sample_after(d, t0, lambda b: b["reason"] != "heartbeat" and navigated(b), timeout=3)
        check("a background tab that navigates makes no sample of its own", s is None, s and s["body"]["reason"])
        t0 = time.time()
        c.send("Target.activateTarget", {"targetId": tab_b})
        s = sample_after(d, t0, navigated, timeout=6)
        check("in-tab navigation (same tab id) updates url and title", s is not None)
        t0 = time.time()
        goto(c, tab_b, site.url("/b/again"))
        s = sample_after(d, t0, lambda b: b["reason"] == "tab" and (find_tab(b, url=site.url("/b/again", host="localhost")) or find_tab(b, url=site.url("/b/again"))), timeout=6)
        check("the active tab that navigates is sent at once", s is not None)

        # debounce: 10 tabs opened in a burst -> far fewer than 10 samples, last one complete
        before_n = len(d.snapshot())
        t0 = time.time()
        burst = [c.create_tab(site.url("/burst/%d" % i), background=True) for i in range(10)]
        s = sample_after(d, t0, lambda b: sum(1 for _w, t in tabs_of(b) if (t["url"] or "").find("/burst/") >= 0) == 10, timeout=8)
        check("burst of 10 new tabs ends in one complete sample", s is not None)
        time.sleep(1.5)
        n_burst = len([x for x in d.snapshot()[before_n:] if x["status"] == 200 and x["recv"] >= t0])
        check("event bursts are debounced (<= 5 samples for 10 tab creations)", n_burst <= 5, n_burst)
        for tid in burst:
            c.close_target(tid)
        sample_after(d, time.time(), lambda b: sum(1 for _w, t in tabs_of(b) if (t["url"] or "").find("/burst/") >= 0) == 0, timeout=8)

        # new window / closed window / popup
        t0 = time.time()
        n_before = len(opts.js("chrome.windows.getAll().then(w=>w.map(x=>x.id))"))
        win_tab = c.create_tab(site.url("/win2/p?q=1"), new_window=True)
        s = sample_after(d, t0, lambda b: find_tab(b, url=site.url("/win2/p")) is not None and len(b["windows"]) == n_before + 1, timeout=6)
        check("new window is reported (window count +1, tab present)", s is not None)
        if s:
            w, _t = find_tab(s["body"], url=site.url("/win2/p"))
            check("the new window has type 'normal' and carries OS focus in headless", w["type"] == "normal" and s["body"]["focused_window_id"] == w["id"])
        t0 = time.time()
        c.close_target(win_tab)
        s = sample_after(d, t0, lambda b: find_tab(b, url=site.url("/win2/p")) is None and len(b["windows"]) == n_before, timeout=6)
        check("closed window disappears from the next sample", s is not None)
        t0 = time.time()
        pop_id = opts.js("chrome.windows.create({type:'popup', url:%s}).then(w=>w.id)" % json.dumps(site.url("/popup/x?y=1")))
        s = sample_after(d, t0, lambda b: any(w["id"] == pop_id and w["type"] == "popup" for w in b["windows"]), timeout=6)
        check("popup window is reported with type 'popup'", s is not None)
        opts.js("chrome.windows.remove(%d).then(()=>true)" % pop_id)

        # internal URLs
        t0 = time.time()
        c.create_tab("chrome://version")
        c.create_tab("chrome://settings")
        c.create_tab("view-source:" + site.url("/vs/page?leak=SECRET_DEFAULT"))
        time.sleep(3)
        raw = opts.raw_tabs()
        internal = [t for t in raw if t["url"].startswith(("chrome://", "view-source:", "chrome-extension://", "about:", "devtools://"))]
        check("test has internal tabs open (chrome://, view-source:, extension page)", len(internal) >= 4, [t["url"] for t in internal])
        s = sample_after(d, t0, lambda b: all(find_tab(b, tab_id=t["id"]) for t in internal), timeout=8)
        check("internal tabs are all present in a sample", s is not None)
        if s:
            ok = True
            for t in internal:
                _w, st = find_tab(s["body"], tab_id=t["id"])
                ok = ok and st["url"] is None and st["title"] is None
            check("chrome://, view-source:, chrome-extension:// tabs have url=null and title=null", ok, [(t["url"]) for t in internal])
        for t in c.find_targets(type_="page", url_prefix="chrome://") + c.find_targets(type_="page", url_prefix="view-source:"):
            c.close_target(t["targetId"])

        # file://
        t0 = time.time()
        file_tab = c.create_tab("file://" + priv_dir + "/report.html?x=1#y")
        s = sample_after(d, t0, lambda b: find_tab(b, url="file:///report.html") is not None, timeout=6)
        check("file:// URL is reduced to file:/// + basename", s is not None)
        if s:
            _w, ft = find_tab(s["body"], url="file:///report.html")
            check("file:// title is kept when it is a document title", ft["title"] == "File Report Title", ft["title"])
        t0 = time.time()
        dir_tab = c.create_tab("file://" + priv_dir + "/")
        s = sample_after(d, t0, lambda b: find_tab(b, url="file:///", tab_id=None) is not None and any(t["url"] == "file:///" for _w, t in tabs_of(b)), timeout=6)
        check("file:// directory listing -> 'file:///' with title null (no path leak)", s is not None and all(t["title"] is None for _w, t in tabs_of(s["body"]) if t["url"] == "file:///"))
        c.close_target(file_tab)
        c.close_target(dir_tab)

        # closing the original tabs
        t0 = time.time()
        c.close_target(tab_a)
        s = sample_after(d, t0, lambda b: find_tab(b, url=url_a) is None, timeout=6)
        check("closed tab disappears from the next sample", s is not None)
        c.close_target(tab_b)

        # ---- send query strings ON ----
        section("send query strings option")
        opts.set_form(send_q=True)
        t0 = time.time()
        opts.click("save")
        q_tab = c.create_tab(site.url("/q/on?show=QS_ON#FRAG_ON"))
        s = sample_after(d, t0, lambda b: find_tab(b, url=site.url("/q/on?show=QS_ON#FRAG_ON")) is not None, timeout=8)
        check("with 'send query strings' enabled the full URL (query + fragment) is sent", s is not None)
        opts.set_form(send_q=False)
        t0 = time.time()
        opts.click("save")
        s = sample_after(d, t0, lambda b: find_tab(b, url=site.url("/q/on")) is not None, timeout=8)
        check("disabling it again strips the query from the already open tab", s is not None)
        c.close_target(q_tab)

        # ---- heartbeat + suspension ----
        section("heartbeat and service-worker suspension")
        natural_absent = False
        hb_deadline = time.time() + 75
        def hb_samples():
            return [x for x in d.snapshot() if x["status"] == 200 and x["body"]["reason"] == "heartbeat"]
        while len(hb_samples()) < 3 and time.time() < hb_deadline:
            if not sw_targets(c, extid):
                natural_absent = True
            time.sleep(1)
        hbs = hb_samples()
        check("at least 3 heartbeat samples were received", len(hbs) >= 3, len(hbs))
        gaps = [round(b["body"]["ts"] - a["body"]["ts"], 1) for a, b in zip(hbs, hbs[1:])]
        check("heartbeat period is ~30 s (all gaps within 27..36 s)", gaps and all(27 <= g <= 36 for g in gaps), gaps)
        check("heartbeat carries the full state (windows list present)", all(isinstance(x["body"]["windows"], list) and x["body"]["windows"] for x in hbs))
        note("heartbeat gaps (s): %s" % gaps)
        note("service worker naturally suspended between heartbeats: %s" % natural_absent)

        # forced suspension just after a heartbeat
        wait_end = time.time() + 40
        while time.time() < wait_end and len(hb_samples()) == len(hbs):
            time.sleep(0.5)
        hbs = hb_samples()
        stopped = worker.stop()
        t_stop = time.time()
        check("service worker was stopped (target gone) right after a heartbeat", stopped)
        time.sleep(0.5)
        hbs_before = len(hb_samples())
        end = time.time() + 45
        while time.time() < end and len(hb_samples()) == hbs_before:
            time.sleep(0.5)
        hbs_after = hb_samples()
        check("heartbeat arrives after the worker was suspended (alarm wakes it)", len(hbs_after) > hbs_before, "waited %.1fs" % (time.time() - t_stop))
        if len(hbs_after) > hbs_before:
            gap = hbs_after[-1]["body"]["ts"] - hbs_after[-2]["body"]["ts"]
            check("post-suspension heartbeat still ~30 s after the previous one (alarm kept its schedule)", 27 <= gap <= 36, round(gap, 1))
            check("same instance id before/after suspension", hbs_after[-1]["body"]["instance"] == hbs_after[-2]["body"]["instance"])
            check("service worker is running again after the alarm", bool(sw_targets(c, extid)))
        # event wake-up
        check("worker stopped again", worker.stop())
        time.sleep(0.3)
        t0 = time.time()
        wake_tab = c.create_tab(site.url("/wake/event"))
        s = sample_after(d, t0, lambda b: find_tab(b, url=site.url("/wake/event")) is not None, timeout=8)
        check("a tab event wakes a suspended worker and a sample is sent within seconds", s is not None and s["body"]["reason"] == "tab", s and s["body"]["reason"])
        # state change visible via heartbeat even without an event (minimise a window)
        c.close_target(wake_tab)

        # ---- 4xx / 5xx / 401 behaviour (while the daemon is up) ----
        section("daemon answers: 5xx retried, 4xx dropped, 401 pauses")
        time.sleep(3)
        d.force_status = 503
        t0 = time.time()
        c5 = c.create_tab(site.url("/five/xx"))
        s = d.wait_for(lambda ss: [x for x in ss if x["recv"] >= t0 and x["status"] == 503], timeout=8)
        check("a 503 answer is recorded for the sample", bool(s))
        ts_503 = s[0]["body"]["ts"] if s else None
        d.wait_for(lambda ss: len([x for x in ss if x["status"] == 503 and x["body"] and x["body"]["ts"] == ts_503]) >= 2, timeout=12)
        again = [x for x in d.snapshot() if x["status"] == 503 and x["body"] and x["body"]["ts"] == ts_503]
        check("the same sample (same ts) is retried after a 5xx", len(again) >= 2, len(again))
        check("status 'queued' and red badge '!' while the daemon fails", opts.status().get("state") == "queued" and opts.badge() == "!", (opts.status(), opts.badge()))
        d.force_status = None
        ok_sample = d.wait_for(lambda ss: [x for x in ss if x["status"] == 200 and x["body"]["ts"] == ts_503], timeout=25)
        check("after the daemon recovers the queued sample is delivered (same ts)", bool(ok_sample))
        t_ok = time.time()
        # Normally immediate; allow one heartbeat (30 s) so a worker that Chrome recycled mid-drain can self-heal.
        check("queue is empty again and state ok", (opts.wait_state("ok", 35) and len(opts.queue()) == 0), (opts.status(), len(opts.queue())))
        if time.time() - t_ok > 5:
            note("state took %.0f s to return to 'ok' after the 5xx burst (expected: immediately)" % (time.time() - t_ok))

        # 429 and 408 are "retry later" in the contract, like 5xx
        for code in (429, 408):
            d.force_status = code
            t0 = time.time()
            c429 = c.create_tab(site.url("/retry/%d" % code))
            s = d.wait_for(lambda ss: [x for x in ss if x["recv"] >= t0 and x["status"] == code], timeout=8)
            ts_c = s[0]["body"]["ts"] if s else None
            d.wait_for(lambda ss: len([x for x in ss if x["status"] == code and x["body"] and x["body"]["ts"] == ts_c]) >= 2, timeout=12)
            again = [x for x in d.snapshot() if x["status"] == code and x["body"] and x["body"]["ts"] == ts_c]
            check("HTTP %d is retried with the same sample (same ts)" % code, len(again) >= 2, len(again))
            d.force_status = None
            check("after HTTP %d the sample is delivered later" % code, bool(d.wait_for(lambda ss: [x for x in ss if x["status"] == 200 and x["body"]["ts"] == ts_c], timeout=25)))
            check("queue empty and state ok after HTTP %d" % code, opts.wait_state("ok", 35) and len(opts.queue()) == 0, (opts.status(), len(opts.queue())))
            c.close_target(c429)
            time.sleep(1.5)

        d.force_status = 400
        t0 = time.time()
        c4 = c.create_tab(site.url("/four/hundred"))
        d.wait_for(lambda ss: [x for x in ss if x["recv"] >= t0 and x["status"] == 400], timeout=8)
        time.sleep(6)
        s400 = [x for x in d.snapshot() if x["recv"] >= t0 and x["status"] == 400]
        by_ts = {}
        for x in s400:
            by_ts[x["body"]["ts"]] = by_ts.get(x["body"]["ts"], 0) + 1
        check("a 4xx answer is received", len(s400) >= 1)
        check("4xx samples are never retried (each ts posted exactly once)", s400 and all(n == 1 for n in by_ts.values()), by_ts)
        check("status 'rejected', badge '!' after 4xx; queue empty (sample dropped)", opts.status().get("state") == "rejected" and opts.badge() == "!" and len(opts.queue()) == 0, (opts.status(), opts.badge()))
        d.force_status = None
        c.close_target(c5)
        c.close_target(c4)
        time.sleep(2)

        # 401: token rotated on the daemon
        new_token = secrets.token_hex(32)
        d.token = new_token
        n401_before = len(d.rejected_auth)
        t0 = time.time()
        c401 = c.create_tab(site.url("/auth/rotated"))
        d.wait_for(lambda ss: len(d.rejected_auth) > n401_before, timeout=8)
        time.sleep(8)
        n401 = len(d.rejected_auth) - n401_before
        check("401 is received when the token no longer matches", n401 >= 1)
        check("the extension does not hammer the daemon on 401 (<= 6 requests in ~9 s)", n401 <= 6, n401)
        check("status 'auth' and badge '!' after 401", opts.status().get("state") == "auth" and opts.badge() == "!", (opts.status(), opts.badge()))
        kept = opts.queue()
        ts_401 = d.rejected_auth[n401_before]["body"]["ts"] if d.rejected_auth[n401_before]["body"] else None
        check("a 401 does NOT drop the sample: it stays in the persistent queue (contract: 401 is retried)", any(p["ts"] == ts_401 for p in kept), (ts_401, len(kept)))
        opts.set_form(token=new_token)
        t_fix = time.time()
        msg = opts.click("save")
        s = sample_after(d, t_fix, lambda b: b["reason"] == "settings", timeout=8)
        check("saving the new token in the options resumes sending immediately", s is not None and s["token"] == new_token, msg)
        check("the sample that was rejected with 401 is delivered later with its original ts", bool(d.wait_for(lambda ss: [x for x in ss if x["status"] == 200 and x["body"]["ts"] == ts_401], timeout=10)))
        check("state is ok again after the token fix", opts.wait_state("ok", 8) and len(opts.queue()) == 0, (opts.status(), len(opts.queue())))
        c.close_target(c401)

        # ---- daemon down -> queue -> replay ----
        section("daemon outage: bounded queue and replay (with a worker suspension in the middle)")
        t_down = time.time()
        port = d.port
        d.stop()
        n_before_outage = len(d.snapshot())
        goto(c, c.create_tab("about:blank"), site.url("/outage/one?leak=SECRET_DEFAULT"))
        time.sleep(2.5)
        goto(c, c.create_tab("about:blank"), site.url("/outage/two"))
        time.sleep(3)
        check("state 'queued' + red badge '!' while the daemon is down", opts.wait_state("queued", 10) and opts.badge() == "!", (opts.status(), opts.badge()))
        q1 = opts.queue()
        urls_q1 = [t["url"] for p in q1 for w in p["windows"] for t in w["tabs"]]
        check("samples are kept in chrome.storage.session while the daemon is down", len(q1) >= 2 and site.url("/outage/one") in urls_q1 and site.url("/outage/two") in urls_q1, (len(q1), urls_q1[-4:]))
        local_now = json.dumps(opts.js("chrome.storage.local.get(null)"))
        check("nothing of the queue is in chrome.storage.local (on disk, and seen by content scripts)", "/outage/" not in local_now and '"queue"' not in local_now, local_now[:200])
        check("persisted queue holds no query string (sanitised before storing)", "SECRET_DEFAULT" not in json.dumps(q1))
        stopped = worker.stop()
        time.sleep(1)
        q2 = opts.queue()
        ts_q2 = {p["ts"] for p in q2}
        check("queue survives a service-worker suspension (every queued sample still in storage while the worker is stopped)", stopped and all(p["ts"] in ts_q2 for p in q1), (stopped, len(q1), len(q2)))
        # let one heartbeat happen during the outage
        hb_n = len([x for x in d.snapshot()])
        outage_end = time.time() + 38
        while time.time() < outage_end:
            time.sleep(1)
        q3 = opts.queue()
        check("a heartbeat during the outage is queued but coalesced (queue stays small)", len(q1) <= len(q3) <= len(q1) + 2, (len(q1), len(q3)))
        check("nothing reached the (stopped) daemon", len(d.snapshot()) == n_before_outage)
        d.port = port
        d.start()
        t_up = time.time()
        check("daemon restarted on the same port", d.port == port)
        s_two = d.wait_for(lambda ss: [x for x in ss if x["recv"] >= t_up and x["status"] == 200 and find_tab(x["body"], url=site.url("/outage/two"))], timeout=50)
        replay_delay = (s_two[0]["recv"] - t_up) if s_two else None
        check("queued samples are replayed after the daemon is back (<= 50 s)", bool(s_two), replay_delay)
        note("replay started %.1f s after the daemon came back" % (replay_delay or -1))
        time.sleep(3)
        after = [x for x in d.snapshot() if x["recv"] >= t_up and x["status"] == 200]
        replayed_old = [x for x in after if x["body"]["ts"] < t_up - 2]
        check("replayed samples carry their ORIGINAL timestamps (taken during the outage)", len(replayed_old) >= 2, len(replayed_old))
        check("replayed samples cover both pages visited while the daemon was down",
              any(find_tab(x["body"], url=site.url("/outage/one")) for x in replayed_old) and any(find_tab(x["body"], url=site.url("/outage/two")) for x in replayed_old))
        tss = [x["body"]["ts"] for x in after]
        check("samples arrive in ts order after the replay (oldest first)", tss == sorted(tss), tss[:8])
        check("all replayed samples are older than the restart and newer than the outage start", all(t_down - 1 <= x["body"]["ts"] <= t_up + 60 for x in after), None)
        check("queue is empty and state ok after the replay", opts.wait_state("ok", 15) and len(opts.queue()) == 0, (opts.status(), len(opts.queue())))
        check("badge cleared after the replay", opts.badge() == "")

        # test connection while down
        d.stop()
        opts.set_form(url="http://127.0.0.1:%d" % port, token=new_token)
        msg = opts.click("test")
        check("test connection while the daemon is down says it cannot reach it", "cannot reach" in msg.lower(), msg)
        d.port = port
        d.start()
        time.sleep(1)

        # ---- samples older than the daemon accepts are dropped locally ----
        section("stale samples")
        stale_ts = time.time() - 700
        good_one = [x for x in d.snapshot() if x["status"] == 200][-1]["body"]
        stale = dict(good_one, ts=stale_ts, reason="tab")
        n_before_stale = len(d.snapshot())
        opts.js("chrome.storage.session.set({queue: [%s]}).then(()=>true)" % json.dumps(stale))
        tstale = c.create_tab(site.url("/stale/trigger"))
        s = sample_after(d, time.time() - 1, lambda b: find_tab(b, url=site.url("/stale/trigger")) is not None, timeout=8)
        check("a fresh sample is sent while a 700 s old one sits in the queue", s is not None)
        time.sleep(1.5)
        new = d.snapshot()[n_before_stale:]
        check("the 700 s old sample was never sent (the daemon would answer 400 bad_ts)", all(x["body"]["ts"] != stale_ts for x in new) and not any(x["status"] == 400 for x in new), [x["status"] for x in new])
        check("the stale sample is gone from the queue and the state is ok, not 'rejected'", opts.wait_state("ok", 8) and all(p["ts"] != stale_ts for p in opts.queue()), (opts.status(), len(opts.queue())))
        c.close_target(tstale)
        # The retry timer drains WITHOUT a new snapshot, so it must prune on its own: put a stale sample at the head of
        # the queue while the daemon is failing and let the retry timer (2 s) run into it.
        d.force_status = 503
        t0 = time.time()
        tret = c.create_tab(site.url("/stale/retry"))
        failing = d.wait_for(lambda ss: [x for x in ss if x["recv"] >= t0 and x["status"] == 503], timeout=8)
        stale2_ts = time.time() - 700
        if failing:
            opts.js("chrome.storage.session.get('queue').then(x => chrome.storage.session.set({queue: [%s].concat(x.queue || [])})).then(() => true)" % json.dumps(dict(failing[0]["body"], ts=stale2_ts, reason="tab")))
        n_before_retry = len(d.snapshot())
        d.force_status = None
        got = d.wait_for(lambda ss: [x for x in ss if x["status"] == 200 and x["recv"] >= t0 and find_tab(x["body"], url=site.url("/stale/retry"))], timeout=25)
        check("the failing sample is delivered once the daemon recovers", bool(failing) and bool(got))
        time.sleep(1.0)
        later = d.snapshot()[n_before_retry:]
        check("a stale sample at the head of the queue is skipped by the retry drain (never sent, no 400 bad_ts)", all(x["body"]["ts"] != stale2_ts for x in d.snapshot()) and not any(x["status"] == 400 for x in later), [x["status"] for x in later])
        check("queue empty and state ok afterwards", opts.wait_state("ok", 10) and len(opts.queue()) == 0, (opts.status(), len(opts.queue())))
        c.close_target(tret)

        # ---- loopback pinning: a settings value that bypassed the options page ----
        section("loopback pinning guard")
        before_d2 = len(d2.snapshot())
        orig = opts.storage("local", "settings")
        for bad_url in (d2.url, "http://evil.example:8731", "https://127.0.0.1:%d" % d.port):
            opts.js("chrome.storage.local.set({settings: Object.assign({}, %s, {url: %s})}).then(()=>true)" % (json.dumps(orig), json.dumps(bad_url)))
            ok = opts.wait_state("bad-url", 10)
            time.sleep(1.5)
            check("a non-pinned manual URL (%s) yields state 'bad-url' and badge '!'" % bad_url.split("//", 1)[1].split(":", 1)[0], ok and opts.badge() == "!", (opts.status(), opts.badge()))
        check("no request is ever attempted to a non-pinned host", len(d2.snapshot()) == before_d2 and len(d2.rejected_auth) == 0 and not d2.requests)
        check("nothing is queued while the URL is refused", len(opts.queue()) == 0, len(opts.queue()))
        opts.js("chrome.storage.local.set({settings: %s}).then(()=>true)" % json.dumps(orig))
        check("restoring the URL resumes sending", opts.wait_state("ok", 10))

        # ---- global assertions over everything recorded ----
        section("global assertions over all recorded samples")
        recs = d.snapshot()
        all_json = "\n".join(json.dumps(x["body"]) for x in recs if x["body"])
        good = [x for x in recs if x["status"] == 200]
        check("every received sample passed the strict contract validator", all(x["violations"] == [] for x in recs), [x["violations"] for x in recs if x["violations"]][:3])
        check("every ingest request carried the token header", all(x["token"] for x in recs + d.rejected_auth))
        check("every ingest request had Content-Type application/json and Content-Length, and no preflight (OPTIONS 405) was ever needed", all((x["content_type"] or "").startswith("application/json") and x["content_length"] for x in recs) and not d.options_requests, len(d.options_requests))
        check("the strict mock never had to refuse a request for protocol reasons (Host, Content-Type, Content-Length, size, query string)", not d.protocol_rejects, d.protocol_rejects[:3])
        check("no request URL ever carried a query string: the token is header-only", not [r["path"] for r in d.requests if "?" in r["path"]], [r["path"] for r in d.requests if "?" in r["path"]][:2])
        note("Chrome sends on ingest POSTs: Origin=%s Sec-Fetch-Site=%s" % (sorted({str(x["origin"]) for x in recs}), sorted({str(x["sec_fetch_site"]) for x in recs})))
        check("no sample ever contained a default-mode query string or fragment", "SECRET_DEFAULT" not in all_json and "FRAG_DEFAULT" not in all_json)
        check("no sample ever contained an internal URL scheme", all(m not in all_json for m in ("chrome://", "chrome-extension:", "devtools:", "about:", "view-source:")))
        check("no sample ever leaked a local file path", "PRIVATE_DIR_NAME" not in all_json and "kiply-e2e-files" not in all_json and "Index of" not in all_json)
        check("request bodies are well below the 1 MiB limit", max(x["size"] for x in recs) < 200 * 1024, max(x["size"] for x in recs))
        check("the same instance id was used for the whole run", len({x["body"]["instance"] for x in good}) == 1)
        note("total samples recorded by the mock daemon: %d (200: %d)" % (len(recs), len(good)))
        check("no internal error was recorded by the service worker", not opts.status().get("internalError"), opts.status().get("internalError"))
        errors = extension_errors(c, extid)
        check("chrome://extensions reports no runtime errors, manifest errors or warnings for the extension", errors == {"runtimeErrors": [], "manifestErrors": [], "runtimeWarnings": []}, errors)
        stderr_log = open(c.log_path, "rb").read().decode("utf-8", "replace") if c.log_path else ""
        errs = [ln for ln in stderr_log.splitlines() if extid in ln and ("ERROR" in ln or "Uncaught" in ln)]
        check("no extension errors in Chrome's log", not errs, errs[:3])
    finally:
        teardown(c, d, site)
        d2.stop()
        shutil.rmtree(files_root, ignore_errors=True)


# ---------------------------------------------------------------------------------------------
# phase: paired (pairing.json)
# ---------------------------------------------------------------------------------------------

def write_raw_pairing(directory, text):
    """Atomically replace pairing.json with arbitrary text (a corrupt or malicious file)."""
    tmp = os.path.join(directory, ".pairing.json.tmp")
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, os.path.join(directory, "pairing.json"))


def wait_status(opts, pred, timeout=10.0):
    end = time.time() + timeout
    st = {}
    while time.time() < end:
        st = opts.status()
        if pred(st):
            return st
        time.sleep(0.25)
    return None


def phase_paired():
    section("PHASE paired: pairing.json instead of the options page")
    token = secrets.token_hex(32)
    d = MockDaemon(token).start()
    site = MockSite().start()
    d_remote = MockDaemon(token, host="127.0.0.2").start()  # loopback, but not one of the two pinned hosts
    manual_token = secrets.token_hex(32)
    d_manual = MockDaemon(manual_token).start()
    ext_path = stage_extension(pairing=(d.url, token))
    log = os.path.join(tempfile.gettempdir(), "kiply-e2e-paired-chrome.log")
    if os.path.exists(log):
        os.unlink(log)
    c = Chrome(extra_args=["--enable-logging=stderr", "--v=0"], log_path=log)
    c.start()
    try:
        time.sleep(1.5)
        check("pairing.json sits next to manifest.json in the staged extension", os.path.exists(os.path.join(ext_path, "pairing.json")))
        extid = c.load_extension(ext_path)
        first = d.wait_for(lambda ss: [x for x in ss if x["status"] == 200], timeout=15)
        check("a sample arrives with NO manual configuration at all", bool(first))
        if first:
            f = first[0]
            check("the first sample is the 'startup' sample, contract-valid, with the pairing token", f["violations"] == [] and f["body"]["reason"] == "startup" and f["token"] == token, (f["violations"], f["body"]["reason"]))
            check("no label was configured, so label is null", f["body"]["label"] is None)
        time.sleep(2)
        check("no options page was opened on install (nothing to configure)", not c.find_targets(type_="page", url_prefix="chrome-extension://%s/options.html" % extid))
        opts = Options(c, extid).open(new_window=True)
        check("status: state ok, source 'pairing', badge cleared", wait_status(opts, lambda st: st.get("state") == "ok" and st.get("source") == "pairing") is not None and opts.badge() == "", (opts.status(), opts.badge()))
        src = opts.js("document.getElementById('st-source').textContent")
        pair_txt = opts.js("document.getElementById('st-pairing').textContent")
        check("options page names the active source: pairing file", src.startswith("Pairing file") and d.url in src, src)
        check("options page reports the pairing file as found", pair_txt.startswith("Found"), pair_txt)
        check("the token is neither in the options page nor copied into extension storage", token not in opts.js("document.documentElement.outerHTML + document.body.innerText + [...document.querySelectorAll('input')].map(i => i.value).join()") and token not in json.dumps(opts.js("chrome.storage.local.get(null)")), None)
        msg = opts.click("test")
        check("Test connection without a manual token uses the pairing file and works", msg.startswith("Connection OK") and "pairing file" in msg and '"authenticated": true' in msg, msg)
        check("... and sent the pairing token in the header", d.health and d.health[-1]["token"] == token and d.health[-1]["ok"] is True)
        # privacy settings work with the pairing source (label is a profile setting, not an override)
        opts.set_form(label="Paired label")
        t0 = time.time()
        msg = opts.click("save")
        check("saving only a label keeps the pairing file as the source", "pairing file is used" in msg and (opts.storage("local", "settings") or {}).get("token") == "", msg)
        s = sample_after(d, t0, lambda b: b["label"] == "Paired label", timeout=8)
        check("the label is sent through the pairing source", s is not None)

        # ---- token rotation: the daemon rewrites pairing.json while answering 401 ----
        section("token rotated on the daemon: re-read after a 401")
        rotated = secrets.token_hex(32)
        d.token = rotated
        d.on_auth_failure = lambda dm: write_pairing(ext_path, d.url, rotated)
        n401 = len(d.rejected_auth)
        t0 = time.time()
        tab1 = c.create_tab(site.url("/rot/a"))
        s = sample_after(d, t0, lambda b: find_tab(b, url=site.url("/rot/a")) is not None, timeout=10)
        d.on_auth_failure = None
        check("the sample is delivered with the NEW token", s is not None and s["token"] == rotated)
        check("exactly one request was rejected with 401 (the file was re-read, no retry storm)", len(d.rejected_auth) - n401 == 1, len(d.rejected_auth) - n401)
        gap = (s["recv"] - d.rejected_auth[-1]["recv"]) if s is not None else None
        check("the resend followed the 401 immediately (< 1.5 s; the first back-off step is 2 s, so this is the re-read, not a retry)", gap is not None and gap < 1.5, gap and round(gap, 2))
        note("the sample was resent %.2f s after the 401 that made the extension re-read pairing.json" % (gap if gap is not None else -1))
        check("state ok and queue empty after the rotation", wait_status(opts, lambda st: st.get("state") == "ok") is not None and len(opts.queue()) == 0, (opts.status(), len(opts.queue())))
        c.close_target(tab1)

        section("401 while pairing.json is stale: the sample is kept, the file is re-read on every retry")
        third = secrets.token_hex(32)
        d.token = third  # pairing.json still holds `rotated`
        n401 = len(d.rejected_auth)
        tab2 = c.create_tab(site.url("/rot/b"))
        d.wait_for(lambda ss: len(d.rejected_auth) > n401, timeout=8)
        check("state 'auth' and badge '!' while the file is stale", wait_status(opts, lambda st: st.get("state") == "auth") is not None and opts.badge() == "!", (opts.status(), opts.badge()))
        ts_rej = d.rejected_auth[-1]["body"]["ts"]
        check("the rejected sample stays in the persistent queue", any(p["ts"] == ts_rej for p in opts.queue()))
        write_pairing(ext_path, d.url, third)  # the daemon (or the user) fixes the file
        t_fix = time.time()
        got = d.wait_for(lambda ss: [x for x in ss if x["status"] == 200 and x["body"]["ts"] == ts_rej], timeout=25)
        check("the sample is delivered after the next retry picked up the rewritten file (original ts)", bool(got) and got[0]["token"] == third, got and got[0]["token"][:4])
        note("rewritten pairing.json was picked up %.1f s after it was written" % ((got[0]["recv"] - t_fix) if got else -1))
        check("state ok again, queue empty", wait_status(opts, lambda st: st.get("state") == "ok") is not None and len(opts.queue()) == 0, (opts.status(), len(opts.queue())))
        c.close_target(tab2)
        token = third

        # ---- loopback pinning applies to the pairing file as well ----
        section("pairing.json is validated: loopback pinning, token shape, JSON")
        n_good = len(d.snapshot())
        n_rej = len(d.rejected_auth)
        cases = [
            ("a loopback address that is not 127.0.0.1/localhost", json.dumps({"url": d_remote.url, "token": token}), "url is not exactly"),
            ("a remote host name", json.dumps({"url": "http://evil.example:8731", "token": token}), "url is not exactly"),
            ("https", json.dumps({"url": "https://127.0.0.1:%d" % d.port, "token": token}), "url is not exactly"),
            ("a URL with a path", json.dumps({"url": d.url + "/api", "token": token}), "url is not exactly"),
            ("a URL with credentials", json.dumps({"url": "http://u:p@127.0.0.1:%d" % d.port, "token": token}), "url is not exactly"),
            ("a short token", json.dumps({"url": d.url, "token": "abc"}), "token is not 64 hex"),
            ("corrupt JSON", '{"url": "http://127.0.0', "not valid JSON"),
        ]
        for label_, text, expect in cases:
            t_case = time.time()
            write_raw_pairing(ext_path, text)
            tabx = c.create_tab(site.url("/bad/%d" % int(t_case * 1000)))
            st = wait_status(opts, lambda st: st.get("state") == "pairing-invalid" and st.get("updatedTs", 0) > t_case and expect in (st.get("lastError") or ""), timeout=8)
            check("refused pairing file: %s" % label_, st is not None and opts.badge() == "!", (opts.status(), opts.badge()))
            c.close_target(tabx)
            time.sleep(1.2)
        check("nothing was sent to the pairing daemon, the 127.0.0.2 one or anywhere else while the file was invalid", len(d.snapshot()) == n_good and len(d.rejected_auth) == n_rej and not d_remote.requests and not d_remote.snapshot())
        check("nothing was queued while the file was invalid", len(opts.queue()) == 0, len(opts.queue()))
        check("the options page shows the pairing file as invalid", opts.js("document.getElementById('st-pairing').textContent").startswith("Invalid"), opts.js("document.getElementById('st-pairing').textContent"))
        os.unlink(os.path.join(ext_path, "pairing.json"))
        t_case = time.time()
        tabx = c.create_tab(site.url("/gone/1"))
        check("missing pairing.json: state 'unconfigured', badge '!'", wait_status(opts, lambda st: st.get("state") == "unconfigured" and st.get("updatedTs", 0) > t_case) is not None and opts.badge() == "!", (opts.status(), opts.badge()))
        write_pairing(ext_path, d.url, token)
        t_case = time.time()
        c.close_target(tabx)
        tabx = c.create_tab(site.url("/restored/1"))
        s = sample_after(d, t_case, lambda b: find_tab(b, url=site.url("/restored/1")) is not None, timeout=10)
        check("a valid pairing.json written later is picked up and sending resumes", s is not None and s["token"] == token)
        c.close_target(tabx)

        # ---- the manual override wins and can be cleared ----
        section("manual override beats the pairing file; clearing it goes back")
        n_d = len(d.snapshot())
        opts.set_form(url=d_manual.url, token=manual_token, label="Manual")
        opts.click("save")
        got = d_manual.wait_for(lambda ss: [x for x in ss if x["status"] == 200], timeout=10)
        check("with a manual token the samples go to the manually configured daemon", bool(got) and got[0]["token"] == manual_token)
        time.sleep(1.5)
        check("the pairing daemon receives nothing while the override is set", len(d.snapshot()) == n_d, len(d.snapshot()) - n_d)
        src = opts.js("document.getElementById('st-source').textContent")
        check("options page names the active source: manual override", src.startswith("Manual override") and d_manual.url in src and opts.status().get("source") == "manual", (src, opts.status().get("source")))
        pair_txt = opts.js("document.getElementById('st-pairing').textContent")
        check("... and says the pairing file is not used meanwhile", "not used" in pair_txt, pair_txt)
        t0 = time.time()
        msg = opts.click("clear")
        check("Clear override says the pairing file is used again", "pairing file is used" in msg, msg)
        settings = opts.storage("local", "settings") or {}
        check("clearing removes URL and token but keeps the profile label", settings.get("token") == "" and settings.get("url") == "http://127.0.0.1:8731" and settings.get("label") == "Manual", settings)
        s = sample_after(d, t0, lambda b: b["reason"] == "settings", timeout=10)
        check("after clearing, samples go to the pairing daemon again", s is not None and s["token"] == token)
        check("options page names the pairing file again", wait_status(opts, lambda st: st.get("source") == "pairing" and st.get("state") == "ok") is not None and opts.js("document.getElementById('st-source').textContent").startswith("Pairing file"), opts.status())

        # ---- pairing.json is private to the extension ----
        section("pairing.json is not readable by web pages")
        page = c.create_tab(site.url("/webpage"))
        time.sleep(1.5)
        ps = c.attach(page)
        try:
            for name in ("pairing.json", "manifest.json"):
                res = c.evaluate(ps, "fetch('chrome-extension://%s/%s').then(r => 'READ ' + r.status).catch(() => 'blocked')" % (extid, name))
                check("a web page cannot fetch %s from the extension (no web_accessible_resources)" % name, res == "blocked", res)
        finally:
            c.detach(ps)
        c.close_target(page)

        # ---- global ----
        check("no internal error was recorded by the service worker", not opts.status().get("internalError"), opts.status().get("internalError"))
        errors = extension_errors(c, extid)
        check("chrome://extensions reports no runtime errors for the paired extension", errors == {"runtimeErrors": [], "manifestErrors": [], "runtimeWarnings": []}, errors)
        check("strict mocks saw only well-formed requests", not d.protocol_rejects and not d.options_requests and not d_manual.protocol_rejects and not d_manual.options_requests)
        check("no request URL ever carried a query string (the token is header-only)", not [r["path"] for r in d.requests + d_manual.requests if "?" in r["path"]])
        check("every sample passed the strict validator", all(x["violations"] == [] for x in d.snapshot() + d_manual.snapshot()), [x["violations"] for x in d.snapshot() if x["violations"]][:2])
    finally:
        report_slow_calls(c)
        try:
            c.stop()
        finally:
            for dm in (d, d_remote, d_manual):
                dm.stop()
            site.stop()
        left = c.alive_pids()
        check("no Chrome process of this test is left running", not left, left)


# ---------------------------------------------------------------------------------------------
# phase: daemon (the real kiply daemon, no mock)
# ---------------------------------------------------------------------------------------------

def read_json(path):
    with open(path) as f:
        return json.load(f)


def daemon_status(port, ui_token):
    """GET /api/status of the real daemon (UI token from the temp config dir); None when it does not answer."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/api/status", headers={"Authorization": "Bearer " + ui_token})
        res = conn.getresponse()
        data = res.read()
    except OSError:
        return None
    finally:
        conn.close()
    return json.loads(data) if res.status == 200 else None


def phase_daemon():
    section("PHASE daemon: the REAL daemon writes extension.json, pairing.json links to it; Chrome pairs without any paste")
    import test_real_daemon as rd  # the daemon launcher shared with the Chrome-free integration test

    if not rd.HAS_DAEMON:
        note("kiply/server.py does not exist: phase daemon skipped")
        return
    tmp = tempfile.mkdtemp(prefix="kiply-e2e-daemon.")
    ext_path = stage_extension()
    config_dir, data_dir, home = (os.path.join(tmp, n) for n in ("config", "data", "home"))
    for dname in (config_dir, data_dir, home):
        os.makedirs(dname, mode=0o700)
    with open(os.path.join(config_dir, "config.json"), "w") as f:
        json.dump({"integrations": {"chrome_extension_dir": ext_path}}, f)
    port = rd.free_port()
    daemon = rd.Daemon(config_dir, data_dir, port, home)
    site = MockSite().start()
    pairing_path = os.path.join(ext_path, "pairing.json")
    log = os.path.join(tempfile.gettempdir(), "kiply-e2e-daemon-chrome.log")
    if os.path.exists(log):
        os.unlink(log)
    c = None
    try:
        daemon.start()
        rd.link_pairing(ext_path, config_dir)  # what install.sh does: the daemon never writes into the extension directory
        check("pairing.json (a link to the daemon's extension.json) resolves to the daemon's file",
              os.path.islink(pairing_path) and os.path.exists(pairing_path))

        def ui_token():
            with open(os.path.join(config_dir, "ui-token")) as fh:
                return fh.read().strip()

        def browser_source():
            st = daemon_status(port, ui_token())
            return (st or {}).get("tracker", {}).get("browser_source") or {}

        def wait_browser(pred, timeout):
            end_ = time.time() + timeout
            while time.time() < end_:
                src = browser_source()
                if pred(src):
                    return src
                time.sleep(0.5)
            return None

        check("the daemon reports no browser source before the extension is loaded", browser_source().get("connected") is False, browser_source())
        c = Chrome(extra_args=["--enable-logging=stderr", "--v=0"], log_path=log)
        c.start()
        time.sleep(1.5)
        extid = c.load_extension(ext_path)
        src = wait_browser(lambda s_: s_.get("connected") is True, 25)
        check("the daemon sees the browser source with no paste and no options page interaction", src is not None, browser_source())
        if src:
            check("one browser instance is connected and reports no label", len(src["instances"]) == 1 and src["instances"][0].get("label") in (None, ""), src)
        time.sleep(1)
        check("no options page was opened", not c.find_targets(type_="page", url_prefix="chrome-extension://%s/options.html" % extid))
        opts = Options(c, extid).open(new_window=True)
        check("extension state ok with source 'pairing'", wait_status(opts, lambda st: st.get("state") == "ok" and st.get("source") == "pairing") is not None, opts.status())
        msg = opts.click("test")
        check("Test connection against the real daemon works through the pairing file", msg.startswith("Connection OK") and "authenticated" in msg, msg)
        check("the real daemon's answers are accepted without errors (no 4xx dropped)", not opts.status().get("lastHttp") or opts.status().get("lastHttp") == 200, opts.status())

        # ---- token rotation on the real daemon ----
        section("daemon: tokens rotated (SIGHUP) while Chrome runs")
        before = read_json(pairing_path)
        subprocess.run(
            [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r); from kiply import config; config.rotate_tokens()" % rd.ROOT],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "KIPLY_CONFIG_DIR": config_dir, "KIPLY_DATA_DIR": data_dir, "PYTHONDONTWRITEBYTECODE": "1"},
            check=True, timeout=30,
        )
        os.kill(daemon.proc.pid, signal.SIGHUP)  # the PID of the daemon this test started, nothing else
        end = time.time() + 15
        while time.time() < end and read_json(pairing_path) == before:
            time.sleep(0.2)
        after = read_json(pairing_path)
        check("the daemon rewrote extension.json (seen through the pairing.json link) with the new token",
              after["token"] != before["token"] and after["url"] == before["url"] and os.path.islink(pairing_path))
        t_rot = time.time()
        tab = c.create_tab(site.url("/after/rotation"))
        # "fresh" = received after the rotation (not merely recent): its age is smaller than the time since t_rot
        src = wait_browser(lambda s_: s_.get("last_sample_age_s") is not None and s_["last_sample_age_s"] < time.time() - t_rot - 0.05, 25)
        check("a sample sent AFTER the rotation is accepted by the daemon, with nobody touching the extension", src is not None, browser_source())
        check("extension state ok again, queue empty", wait_status(opts, lambda st: st.get("state") == "ok", 20) is not None and len(opts.queue()) == 0, (opts.status(), len(opts.queue())))
        note("first fresh sample after the rotation was accepted %.1f s after the tab event" % (time.time() - t_rot))
        c.close_target(tab)

        # ---- daemon restart ----
        section("daemon: restart while Chrome runs (queue + replay)")
        daemon.stop()
        tab = c.create_tab(site.url("/during/outage"))
        check("state 'queued' with a red badge while the daemon is down", wait_status(opts, lambda st: st.get("state") == "queued", 15) is not None and opts.badge() == "!", (opts.status(), opts.badge()))
        queued = len(opts.queue())
        daemon.start()
        t_up = time.time()
        check("state ok again after the daemon is back (the queue is replayed, no human action)", wait_status(opts, lambda st: st.get("state") == "ok", 45) is not None and len(opts.queue()) == 0, (opts.status(), len(opts.queue())))
        note("%d sample(s) were queued during the restart; back to ok %.1f s after the daemon came up" % (queued, time.time() - t_up))
        src = wait_browser(lambda s_: s_.get("connected") is True, 20)
        check("the daemon sees the browser source again", src is not None)
        c.close_target(tab)
        check("no internal error was recorded by the service worker", not opts.status().get("internalError"), opts.status().get("internalError"))
        errors = extension_errors(c, extid)
        check("chrome://extensions reports no runtime errors against the real daemon", errors == {"runtimeErrors": [], "manifestErrors": [], "runtimeWarnings": []}, errors)
    finally:
        if c is not None:
            report_slow_calls(c)
            c.stop()
        daemon.stop()
        site.stop()
        shutil.rmtree(tmp, ignore_errors=True)
        if c is not None:
            left = c.alive_pids()
            check("no Chrome process of this test is left running", not left, left)
        check("the real daemon process is gone", daemon.proc is None or daemon.proc.poll() is not None)


# ---------------------------------------------------------------------------------------------
# phase: app window
# ---------------------------------------------------------------------------------------------

def phase_app():
    section("PHASE app: PWA-like window (--app) must be reported")
    token = secrets.token_hex(32)
    d = MockDaemon(token).start()
    site = MockSite().start()
    log = os.path.join(tempfile.gettempdir(), "kiply-e2e-app-chrome.log")
    c = Chrome(start_args=["--app=" + site.url("/pwa/home?z=1#x")], extra_args=["--enable-logging=stderr", "--v=0"], log_path=log)
    c.start()
    ext_path = stage_extension()
    try:
        time.sleep(2)
        extid = c.load_extension(ext_path)
        t = c.wait_target(type_="page", url_prefix="chrome-extension://%s/options.html" % extid, timeout=10)
        opts = Options(c, extid).open(new_window=t is None)
        t0 = time.time()
        configure(opts, d, token, label="PWA")
        s = sample_after(d, t0, lambda b: any(w["type"] == "app" for w in b["windows"]), timeout=8)
        check("window of type 'app' is present in the sample", s is not None)
        if s:
            app = [w for w in s["body"]["windows"] if w["type"] == "app"][0]
            check("app window carries its tab with url (query/fragment stripped) and title", app["tabs"][0]["url"] == site.url("/pwa/home") and app["tabs"][0]["title"] == "Mock /pwa/home", app["tabs"])
            check("sample is contract-valid", s["violations"] == [], s["violations"])
        # focus change between app window and normal window
        t0 = time.time()
        c.create_tab(site.url("/normal/page"), new_window=True)
        s = sample_after(d, t0, lambda b: any(w["type"] == "normal" and (w["tabs"][0]["url"] == site.url("/normal/page")) for w in b["windows"]), timeout=6)
        check("app + normal windows are reported side by side", s is not None and {w["type"] for w in s["body"]["windows"]} >= {"app", "normal"})
        t0 = time.time()
        app_target = c.find_targets(type_="page", url_prefix=site.url("/pwa/home"))
        c.send("Target.activateTarget", {"targetId": app_target[0]["targetId"]})
        s = sample_after(d, t0, lambda b: any(w["type"] == "app" and w["focused"] for w in b["windows"]) and b["focused_window_id"] == [w for w in b["windows"] if w["type"] == "app"][0]["id"], timeout=6)
        if s:
            check("activating the app window moves focused_window_id to it", True)
        else:
            note("headless Chrome did not report an OS-focus change when activating the app window (cannot verify onFocusChanged here)")
    finally:
        teardown(c, d, site)


# ---------------------------------------------------------------------------------------------
# phase: incognito
# ---------------------------------------------------------------------------------------------

def phase_incognito():
    section("PHASE incognito")
    token, d, site, c = new_environment("incognito")
    ext_path = stage_extension()
    try:
        time.sleep(1.5)
        extid = c.load_extension(ext_path)
        c.wait_target(type_="page", url_prefix="chrome-extension://%s/options.html" % extid, timeout=10)
        opts = Options(c, extid).open()
        configure(opts, d, token, label="Incog")
        check("extension is NOT allowed in incognito by default (Chrome's own toggle)", opts.js("new Promise(r=>chrome.extension.isAllowedIncognitoAccess(r))") is False)
        # Enable 'Allow in Incognito' like the user would in chrome://extensions (needs developer mode, which
        # unpacked extensions require anyway; toggling reloads the extension).
        ext_page = c.create_tab("chrome://extensions/")
        time.sleep(2)
        es = c.attach(ext_page)
        c.evaluate(es, "chrome.developerPrivate.updateProfileConfiguration({inDeveloperMode:true}).then(()=>true)")
        c.evaluate(es, "chrome.developerPrivate.updateExtensionConfiguration({extensionId:%s, incognitoAccess:true}).then(()=>true)" % json.dumps(extid))
        c.detach(es)
        c.close_target(ext_page)
        sw = c.wait_target(type_="service_worker", url_prefix="chrome-extension://%s/" % extid, timeout=10)
        check("extension reloaded with incognito access enabled", sw is not None)
        time.sleep(1)
        opts = Options(c, extid).open(new_window=True)
        check("incognito access is now on", opts.js("new Promise(r=>chrome.extension.isAllowedIncognitoAccess(r))") is True)
        check("settings survived the reload", (opts.storage("local", "settings") or {}).get("token") == token)
        t0 = time.time()
        inc_id = opts.js("chrome.windows.create({incognito:true, url:%s}).then(w=>w.id)" % json.dumps(site.url("/incog/p?leak=SECRET_DEFAULT#FRAG_DEFAULT")))
        s = sample_after(d, t0, lambda b: any(w["id"] == inc_id and w["incognito"] for w in b["windows"]), timeout=8)
        check("incognito window is reported with incognito=true", s is not None)
        if s:
            w = [w for w in s["body"]["windows"] if w["id"] == inc_id][0]
            check("default: incognito tabs have url=null and title=null", all(t["url"] is None and t["title"] is None for t in w["tabs"]), w["tabs"])
            check("default: incognito tab still reports active/pinned/audible flags", w["tabs"][0]["active"] is True)
        # enable tracking
        opts.set_form(incog=True)
        t0 = time.time()
        opts.click("save")
        s = sample_after(d, t0, lambda b: any(w["id"] == inc_id and w["tabs"][0]["url"] for w in b["windows"]), timeout=8)
        check("with 'track incognito windows' on the real url (query stripped) and title are sent", s is not None)
        if s:
            w = [w for w in s["body"]["windows"] if w["id"] == inc_id][0]
            check("tracked incognito tab: url + title correct", w["tabs"][0]["url"] == site.url("/incog/p") and w["tabs"][0]["title"] == "Mock /incog/p", w["tabs"])
        # disable again
        opts.set_form(incog=False)
        t0 = time.time()
        opts.click("save")
        s = sample_after(d, t0, lambda b: any(w["id"] == inc_id and w["incognito"] and w["tabs"][0]["url"] is None for w in b["windows"]), timeout=8)
        check("turning the option off hides the incognito url/title again", s is not None)
        opts.js("chrome.windows.remove(%d).then(()=>true)" % inc_id)
        all_json = "\n".join(json.dumps(x["body"]) for x in d.snapshot() if x["body"] and not any(w["tabs"] and w["tabs"][0]["url"] == site.url("/incog/p") for w in x["body"]["windows"]))
        check("outside the explicit tracking period no sample mentions the incognito page", "Mock /incog/p" not in all_json and "SECRET_DEFAULT" not in all_json)
    finally:
        teardown(c, d, site)


# ---------------------------------------------------------------------------------------------
# phase: browser restart
# ---------------------------------------------------------------------------------------------

def phase_restart():
    section("PHASE restart: the retry queue lives in memory only")
    token = secrets.token_hex(32)
    d = MockDaemon(token).start()
    site = MockSite().start()
    profile = tempfile.mkdtemp(prefix="kiply-e2e-profile-restart.")
    c = Chrome(profile=profile, extra_args=["--enable-logging=stderr", "--v=0"], log_path=os.path.join(tempfile.gettempdir(), "kiply-e2e-restart-chrome.log"))
    c.start()
    c2 = None
    ext_path = stage_extension()
    marker = "queued-" + secrets.token_hex(8)
    try:
        time.sleep(1.5)
        extid = c.load_extension(ext_path)
        c.wait_target(type_="page", url_prefix="chrome-extension://%s/options.html" % extid, timeout=10)
        opts = Options(c, extid).open()
        configure(opts, d, token, label="Restart")
        sample_after(d, 0, lambda b: True, timeout=6)
        instance = opts.storage("local", "instance")
        port = d.port
        d.stop()
        goto(c, c.create_tab("about:blank"), site.url("/before/restart/%s?leak=SECRET_DEFAULT" % marker))
        time.sleep(3.5)
        q = opts.queue()
        check("samples are queued (in chrome.storage.session) while the daemon is down", len(q) >= 1 and any(marker in json.dumps(p) for p in q), len(q))
        c.stop(keep_profile=True)
        check("first browser instance exited", not c.alive_pids())
        # chrome.storage.local is a LevelDB under the profile (its log keeps every write as written): the queue must not be there
        on_disk = []
        bases = glob.glob(os.path.join(profile, "*", "Local Extension Settings", extid)) + glob.glob(os.path.join(profile, "*", "Sync Extension Settings", extid))
        check("the extension's storage on disk was found (it holds the settings)", bool(bases), profile)
        for base in bases:
            for root, _dirs, files in os.walk(base):
                for name in files:
                    with open(os.path.join(root, name), "rb") as f:
                        if marker.encode() in f.read():
                            on_disk.append(os.path.relpath(os.path.join(root, name), profile))
        check("the queued sample was never written to the extension's storage on disk", on_disk == [], on_disk)
        d.port = port
        d.start()
        t_up = time.time()
        c2 = Chrome(profile=profile, extra_args=["--enable-logging=stderr", "--v=0"], log_path=os.path.join(tempfile.gettempdir(), "kiply-e2e-restart-chrome2.log"))
        c2.start()
        time.sleep(3)
        sw = sw_targets(c2, extid)
        if not sw:
            note("unpacked extension loaded via CDP is not auto-loaded after a restart; loading it again (storage is kept)")
            check("extension id unchanged after re-load", c2.load_extension(ext_path) == extid)
        else:
            note("extension was auto-loaded after the restart")
        s = sample_after(d, t_up, lambda b: True, timeout=60)
        check("a fresh sample is sent after the restart", s is not None)
        if s:
            check("instance id is the same before and after the restart", s["body"]["instance"] == instance)
        time.sleep(2)
        old = [x["body"]["ts"] for x in d.snapshot() if x["recv"] >= t_up and x["body"] and x["body"]["ts"] < t_up]
        check("nothing queued before the restart is replayed after it (the queue was in memory)", old == [], old)
        o2 = Options(c2, extid).open(new_window=True)
        check("state ok and queue empty after the restart", o2.wait_state("ok", 40) and len(o2.queue()) == 0, (o2.status(), len(o2.queue())))
        alarms = o2.js("chrome.alarms.getAll()")
        check("heartbeat alarm present after the restart", any(a["name"] == "kiply-heartbeat" for a in alarms), alarms)
    finally:
        for ch in (c2, c):
            if ch:
                try:
                    ch.stop()
                except Exception:
                    pass
        d.stop()
        site.stop()
        shutil.rmtree(profile, ignore_errors=True)
        check("no Chrome process of this test is left running", not (c.alive_pids() or (c2.alive_pids() if c2 else [])))


# ---------------------------------------------------------------------------------------------

PHASES = {"main": phase_main, "paired": phase_paired, "daemon": phase_daemon, "app": phase_app, "incognito": phase_incognito, "restart": phase_restart}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--phases", default="main,paired,daemon,app,incognito,restart")
    args = ap.parse_args()
    t_start = time.time()
    try:
        for name in args.phases.split(","):
            try:
                PHASES[name.strip()]()
            except FailFast:
                pass  # KIPLY_FAIL_FAST: the failing check is already recorded and printed
            except Exception as exc:  # a crashed phase is a failed test, not a silent skip
                traceback.print_exc()
                RESULTS.append(("phase %s ran to completion" % name, False, repr(exc)))
                print("  FAIL  phase %s ran to completion  [%r]" % (name, exc), flush=True)
    finally:
        for path in STAGED:  # also after a fail-fast abort: never leave temp copies behind
            shutil.rmtree(path, ignore_errors=True)
    failed = [r for r in RESULTS if not r[1]]
    print("\n== SUMMARY: %d checks, %d passed, %d failed (%.0f s)" % (len(RESULTS), len(RESULTS) - len(failed), len(failed), time.time() - t_start))
    for name, _ok, detail in failed:
        print("   FAILED: %s  [%s]" % (name, detail))
    for n in NOTES:
        print("   note: " + n)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
