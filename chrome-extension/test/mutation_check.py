#!/usr/bin/env python3
"""Mutation checks: prove that the tests FAIL when the extension is deliberately broken.

For every mutant the whole extension tree is copied to a temp directory (the real tree is never touched),
one line is changed there, and the suite that is supposed to catch it is run inside the copy:

  unit   node --test test/*.test.mjs        (pure logic + background.js with a fake chrome, no browser)
  e2e    python3 test/run_e2e.py --phases X (real headless Chrome; KIPLY_FAIL_FAST=1 stops at the first failure)

A mutant is KILLED when the suite exits non-zero. A control run on the unmodified copy must pass first, or
the table means nothing. Usage:

  python3 chrome-extension/test/mutation_check.py [--no-e2e] [--only NAME[,NAME]] [--list]

Heavy Chrome runs happen one at a time. Everything created lives under a temp dir that is removed at exit.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
EXT = os.path.dirname(HERE)

# name, file, exact text to replace, replacement, e2e phase (None = unit only), what it simulates
MUTANTS = [
    ("keep-query-strings", "lib/privacy.js", "out = u.origin + u.pathname;", "out = u.href;", "main",
     "URLs are sent with query string and fragment"),
    ("send-incognito-urls", "lib/privacy.js", "if (incognito && !settings.trackIncognito) return out;", "", "incognito",
     "incognito windows are sent with url and title"),
    ("drop-queue-persistence", "background.js", "await queueArea().set({ [QUEUE_KEY]: queue });", "/* mutant: the queue is not stored */", "main",
     "the retry queue is not written to chrome.storage.session (lost when the worker is suspended)"),
    ("queue-on-disk", "background.js", "const queueArea = () => chrome.storage.session;", "const queueArea = () => chrome.storage.local;", "restart",
     "the retry queue goes to chrome.storage.local: on disk, and copied into the content scripts' storage events"),
    ("queue-written-every-cycle", "background.js", "await drain(ALWAYS_SEND.has(reason), { stored, queue });", "await setQueue(queue); await drain(ALWAYS_SEND.has(reason));", None,
     "every sample is written to the queue first, also while the daemon takes it at once"),
    ("background-title-ticks-sent", "background.js", "return !tab || tab.active === true || tab.audible === true;", "return true;", "main",
     "a title or URL change of a background tab makes a sample at once"),
    ("content-hears-every-area", "content/teams.js", "chrome.storage.local.onChanged.addListener((changes) => {", "chrome.storage.onChanged.addListener((changes) => {", None,
     "a content script listens to chrome.storage.onChanged (the changes of every storage area are copied into the page)"),
    ("send-non-http-schemes", "lib/privacy.js", "return { kind: TAB_KIND.INTERNAL, url: null, directoryListing: false };",
     "return { kind: TAB_KIND.WEB, url: raw, directoryListing: false };", "main",
     "chrome://, view-source:, chrome-extension:// URLs are sent"),
    ("file-url-keeps-directory", "lib/privacy.js", "url: clip(`file:///${base}`, MAX_URL_CHARS),", "url: clip(u.pathname, MAX_URL_CHARS),", "main",
     "file:// URLs leak the directory part"),
    ("no-loopback-pinning", "lib/config.js", "if (!LOOPBACK_HOSTS.has(u.hostname)) return null;", "", "main",
     "any host is accepted as the daemon URL (manual and pairing)"),
    ("drop-401-samples", "background.js", "if (res.status === 401) return { kind: 'auth', status: res.status, error };", "", "paired",
     "a 401 drops the sample instead of keeping it for a retry (the old behaviour)"),
    ("no-pairing-reread-after-401", "background.js", "if (res.kind === 'auth' && config.source === 'pairing' && !rereadPairing) {", "if (false) {", "paired",
     "pairing.json is not re-read after a 401 (rotated token needs the back-off)"),
    ("pairing-read-from-cache", "lib/config.js", "{ cache: 'no-store' }", "{}", "paired",
     "pairing.json is read without cache: 'no-store' [equivalent in Chrome: it never caches chrome-extension:// files, "
     "so no browser test can tell; the unit test pins the option as a safeguard]"),
    ("no-stale-pruning", "background.js", "const stale = pruneStale(queue, Date.now() / 1000, MAX_SAMPLE_AGE_S);", "const stale = { queue, dropped: 0 };", "main",
     "10-minute-old samples are sent (and rejected with 400 bad_ts)"),
    ("send-token-in-url", "background.js", "const res = await fetch(`${baseUrl}/api/ingest/browser`, {", "const res = await fetch(`${baseUrl}/api/ingest/browser?token=${token}`, {", "main",
     "the token is put in the URL (it is only allowed in the header)"),
    ("no-tab-clamp", "lib/privacy.js", "if (tabs.length <= max) return tabs;", "return tabs;", None,
     "a window with more than 100 tabs is sent whole (the daemon answers 400 and the whole sample is lost)"),
    ("no-window-clamp", "lib/privacy.js", "if (windows.length <= max) return windows;", "return windows;", None,
     "more than 300 windows are sent (the daemon answers 400 and the whole sample is lost)"),
    ("clamp-active-not-first", "lib/privacy.js", "take(tabs.filter((t) => t.active));", "", None,
     "the tab clamp gives the active tab no slot of its own (lost when more than 100 tabs are pinned)"),
    ("clamp-ignores-audible", "lib/privacy.js", "take(tabs.filter((t) => t.audible));", "", None,
     "the tab clamp drops a call playing in a background tab"),
]


def run(cmd, cwd, env=None, timeout=900):
    """Run a suite; a hang counts as a failure (exit code 124), never as a silent pass."""
    started = time.time()
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        return 124, (exc.stdout or "") if isinstance(exc.stdout, str) else "", time.time() - started
    return p.returncode, p.stdout, time.time() - started


def copy_tree(dst):
    shutil.copytree(EXT, dst, ignore=shutil.ignore_patterns("__pycache__", "node_modules", "*.zip", "pairing.json", ".pairing.json*", "*.pem"))


def failed_checks(output):
    return [ln.strip()[len("FAIL  "):] for ln in output.splitlines() if ln.strip().startswith("FAIL  ")]


def failed_unit_tests(output):
    return [ln.split("-", 1)[1].strip() for ln in output.splitlines() if ln.startswith("not ok ")]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-e2e", action="store_true", help="unit tests only (no Chrome)")
    ap.add_argument("--only", help="comma separated mutant names")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()
    if args.list:
        for name, _f, _o, _n, phase, what in MUTANTS:
            print("%-30s e2e=%-9s %s" % (name, phase, what))
        return 0
    wanted = set(args.only.split(",")) if args.only else None
    tmp_root = tempfile.mkdtemp(prefix="kiply-mut.")
    rows = []
    try:
        control = os.path.join(tmp_root, "control", "chrome-extension")
        copy_tree(control)
        rc, out, secs = run(["node", "--test"] + sorted(os.path.join("test", f) for f in os.listdir(os.path.join(control, "test")) if f.endswith(".test.mjs")), control)
        print("control (unmodified copy): unit tests exit code %d (%.1f s)" % (rc, secs), flush=True)
        if rc != 0:
            print(out[-2000:])
            print("the control run must pass; fix the tests first")
            return 2
        for name, rel, old, new, phase, what in MUTANTS:
            if wanted and name not in wanted:
                continue
            root = os.path.join(tmp_root, name, "chrome-extension")
            copy_tree(root)
            path = os.path.join(root, rel)
            with open(path) as f:
                text = f.read()
            if text.count(old) != 1:
                print("mutant %s: pattern found %d times in %s, the mutant list is out of date" % (name, text.count(old), rel))
                rows.append((name, "BROKEN MUTANT", "", ""))
                continue
            with open(path, "w") as f:
                f.write(text.replace(old, new))
            units = sorted(os.path.join("test", f) for f in os.listdir(os.path.join(root, "test")) if f.endswith(".test.mjs"))
            rc_u, out_u, secs_u = run(["node", "--test"] + units, root, timeout=180)
            unit = "killed" if rc_u != 0 else "SURVIVED"
            unit_detail = "; ".join(failed_unit_tests(out_u)[:2])
            e2e = "-"
            e2e_detail = ""
            if phase and not args.no_e2e:
                env = dict(os.environ, KIPLY_FAIL_FAST="1", PYTHONDONTWRITEBYTECODE="1")
                rc_e, out_e, secs_e = run([sys.executable, "-I", "test/run_e2e.py", "--phases", phase], root, env=env)
                e2e = "killed" if rc_e != 0 else "SURVIVED"
                e2e_detail = "; ".join(failed_checks(out_e)[:1]) or ("phase crashed" if rc_e else "")
                e2e = "%s (%s, %.0f s)" % (e2e, phase, secs_e)
            if "equivalent in Chrome" in what and unit == "killed" and "SURVIVED" in e2e:
                e2e = e2e.replace("SURVIVED", "equivalent")
            print("%-30s unit: %-8s e2e: %s" % (name, unit, e2e), flush=True)
            if unit_detail:
                print("    unit failure: " + unit_detail[:200], flush=True)
            if e2e_detail:
                print("    e2e failure:  " + e2e_detail[:200], flush=True)
            if "equivalent in Chrome" in what and unit == "killed" and "SURVIVED" in e2e:
                e2e = e2e.replace("SURVIVED", "equivalent")
            rows.append((name, unit, e2e, what))
            shutil.rmtree(os.path.join(tmp_root, name), ignore_errors=True)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    print("\nmutant                         unit       e2e")
    for name, unit, e2e, _what in rows:
        print("%-30s %-10s %s" % (name, unit, e2e))
    survived = [r[0] for r in rows if "SURVIVED" in r[1] or "SURVIVED" in r[2] or r[1] == "BROKEN MUTANT"]
    print("\n%d mutants, %d with a surviving suite%s" % (len(rows), len(survived), (": " + ", ".join(survived)) if survived else ""))
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
